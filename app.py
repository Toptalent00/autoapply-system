import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path


ROOT = Path(__file__).resolve().parent
STATIC_DIR = ROOT / "static"
DATA_DIR = ROOT / "data"
OUTPUT_DIR = ROOT / "outputs"
DB_PATH = DATA_DIR / "apply_support.sqlite3"
PROFILE_PATH = DATA_DIR / "profile.json"
PROFILE_EXAMPLE_PATH = DATA_DIR / "profile.example.json"

APP_PORT = int(os.getenv("PORT", "8000"))
OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "gpt-oss:120b-cloud")
OLLAMA_TIMEOUT_SECONDS = int(os.getenv("OLLAMA_TIMEOUT_SECONDS", "600"))
OLLAMA_REQUIRE_LOCAL_MODEL = os.getenv("OLLAMA_REQUIRE_LOCAL_MODEL", "false").lower() in {
    "1",
    "true",
    "yes",
}
AUTO_APPLY_BROWSER_PATH = os.getenv("AUTO_APPLY_BROWSER_PATH", "").strip()


class AppError(Exception):
    def __init__(self, message, status=400, details=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.details = details or {}


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def init_db():
    DATA_DIR.mkdir(exist_ok=True)
    OUTPUT_DIR.mkdir(exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS applications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                candidate_name TEXT,
                company TEXT NOT NULL,
                job_title TEXT NOT NULL,
                job_url TEXT,
                status TEXT NOT NULL,
                mode TEXT NOT NULL,
                match_score INTEGER,
                needs_user_review INTEGER NOT NULL DEFAULT 1,
                warnings_json TEXT NOT NULL DEFAULT '[]',
                keywords_json TEXT NOT NULL DEFAULT '[]',
                missing_skills_json TEXT NOT NULL DEFAULT '[]',
                change_summary_json TEXT NOT NULL DEFAULT '[]',
                base_resume TEXT NOT NULL,
                job_description TEXT NOT NULL,
                user_facts TEXT,
                updated_resume TEXT,
                cover_letter TEXT,
                output_resume_path TEXT,
                output_cover_letter_path TEXT,
                output_result_path TEXT
            )
            """
        )
        conn.commit()


def db_connection():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def row_to_application(row):
    if row is None:
        return None
    item = dict(row)
    for key in [
        "warnings_json",
        "keywords_json",
        "missing_skills_json",
        "change_summary_json",
    ]:
        out_key = key.replace("_json", "")
        try:
            item[out_key] = json.loads(item.pop(key) or "[]")
        except json.JSONDecodeError:
            item[out_key] = []
    item["needs_user_review"] = bool(item["needs_user_review"])
    return item


def get_applications():
    with db_connection() as conn:
        rows = conn.execute(
            """
            SELECT id, created_at, updated_at, candidate_name, company, job_title,
                   job_url, status, mode, match_score, needs_user_review,
                   warnings_json, keywords_json, missing_skills_json,
                   change_summary_json, output_resume_path, output_cover_letter_path
            FROM applications
            ORDER BY id DESC
            """
        ).fetchall()
    return [row_to_application(row) for row in rows]


def get_application(application_id):
    with db_connection() as conn:
        row = conn.execute(
            "SELECT * FROM applications WHERE id = ?",
            (application_id,),
        ).fetchone()
    if not row:
        raise AppError("Application record not found.", status=404)
    return row_to_application(row)


def update_status(application_id, status):
    allowed = {
        "draft",
        "resume_updated",
        "ready_for_review",
        "approved",
        "autofill_started",
        "ready_to_submit",
        "needs_manual_review",
        "autofill_failed",
        "applied",
        "rejected",
        "interview",
        "blocked",
    }
    if status not in allowed:
        raise AppError(f"Unsupported status '{status}'.", status=400)
    with db_connection() as conn:
        conn.execute(
            "UPDATE applications SET status = ?, updated_at = ? WHERE id = ?",
            (status, now_iso(), application_id),
        )
        conn.commit()
    return get_application(application_id)


def normalize_payload(payload, require_job_description=True):
    required = ["baseResume", "jobTitle", "company"]
    if require_job_description:
        required.append("jobDescription")
    missing = [key for key in required if not str(payload.get(key, "")).strip()]
    if missing:
        raise AppError(
            "Missing required fields.",
            status=400,
            details={"fields": missing},
        )
    saved_profile = read_profile_file(PROFILE_PATH)
    if not saved_profile and not PROFILE_PATH.exists():
        saved_profile = write_profile(build_profile_from_resume(payload["baseResume"]))
    candidate_name = str(payload.get("candidateName", "")).strip()
    if not candidate_name:
        candidate_name = str(
            saved_profile.get("name")
            or saved_profile.get("candidateName")
            or saved_profile.get("fullName")
            or ""
        ).strip()
    user_facts = str(payload.get("userFacts", "")).strip()
    if not user_facts and saved_profile:
        user_facts = json.dumps(saved_profile, ensure_ascii=False)
    return {
        "candidate_name": candidate_name,
        "base_resume": str(payload["baseResume"]).strip(),
        "job_title": str(payload["jobTitle"]).strip(),
        "company": str(payload["company"]).strip(),
        "job_url": str(payload.get("jobUrl", "")).strip(),
        "job_description": str(payload.get("jobDescription", "")).strip(),
        "user_facts": user_facts,
        "cover_letter": str(payload.get("coverLetter", "")).strip(),
        "mode": str(payload.get("mode", "safe")).strip() or "safe",
    }


def ollama_tags():
    request = urllib.request.Request(f"{OLLAMA_HOST}/api/tags", method="GET")
    with urllib.request.urlopen(request, timeout=10) as response:
        data = json.loads(response.read().decode("utf-8"))
    return data.get("models", [])


def ollama_health():
    try:
        models = ollama_tags()
        installed = [model.get("name", "") for model in models if model.get("name")]
        return {
            "ok": True,
            "host": OLLAMA_HOST,
            "configuredModel": OLLAMA_MODEL,
            "modelAvailable": OLLAMA_MODEL in installed,
            "requiresLocalModel": OLLAMA_REQUIRE_LOCAL_MODEL,
            "cloudModelAllowed": not OLLAMA_REQUIRE_LOCAL_MODEL,
            "installedModels": installed,
            "localSetupCommand": f"ollama pull {OLLAMA_MODEL}",
        }
    except Exception as exc:
        return {
            "ok": False,
            "host": OLLAMA_HOST,
            "configuredModel": OLLAMA_MODEL,
            "modelAvailable": False,
            "requiresLocalModel": OLLAMA_REQUIRE_LOCAL_MODEL,
            "cloudModelAllowed": not OLLAMA_REQUIRE_LOCAL_MODEL,
            "installedModels": [],
            "localSetupCommand": f"ollama pull {OLLAMA_MODEL}",
            "error": str(exc),
        }


def normalize_job_url(url):
    clean = str(url or "").strip()
    if not clean:
        raise AppError("Job URL is required.", status=400)
    if not re.match(r"^https?://", clean, re.IGNORECASE):
        clean = "https://" + clean
    return clean


def normalize_application_url(url):
    clean = normalize_job_url(url)
    parsed = clean.lower()
    if "jobs.ashbyhq.com" in parsed and not parsed.rstrip("/").endswith("/application"):
        return clean.rstrip("/") + "/application"
    return clean


def require_ollama_model():
    health = ollama_health()
    if not health["ok"]:
        raise AppError(
            "Ollama is not reachable. Start Ollama and try again.",
            status=503,
            details=health,
        )
    if OLLAMA_REQUIRE_LOCAL_MODEL and not health["modelAvailable"]:
        raise AppError(
            f"Ollama model '{OLLAMA_MODEL}' is not installed.",
            status=503,
            details=health,
        )


def build_resume_prompt(data):
    return f"""
You are a senior technical resume editor for Senior Software Engineer applications.

Rewrite and improve the candidate's resume for the job below using only truthful, supported information.

Critical truthfulness rules:
- Do not invent fake experience, companies, dates, education, certifications, tools, metrics, or achievements.
- Use only information from the original resume and confirmed user facts.
- If something is missing or uncertain, write "Needs confirmation" in warnings or in the relevant section.
- Do not show, mention, or reference any source file, resource file, system message, or prompt.
- Provide final resume content directly.

Sections to update:
- Professional Summary
- Work Experience
- Skills
- Certifications
- Selected Projects

Professional Summary rules:
- Write one strong senior-level sentence within 400-500 characters.
- Mention the working industry, main technology version ranges where realistic, and overall professional value.
- Make it specific, ATS-friendly, and suitable for Senior Software Engineer roles.

Work Experience rules:
- Include every company from the original resume.
- Rewrite work experience as realistic, senior-level, achievement-focused paragraphs.
- Do not use bullet points for Work Experience.
- Do not start any Work Experience sentence with "I".
- Every Work Experience sentence must be over 100 characters.
- Use these sentence counts by company: most recent company 10, second company 9, third company 8, fourth company 7, all other companies 5 each.
- For the most recent 3 companies, include one realistic percentage-based measurable impact.
- Include realistic examples where appropriate: bugs, errors, production issues, performance problems, migrations, legacy upgrades, old-version modernization, new features, architecture improvements, API improvements, database improvements, cloud or DevOps improvements.
- Mention software versions only when realistic for the employment period.
- Do not mention too many versions.
- Only mention technology versions that were officially released at least one year before the start date of that job.

Skills rules:
- Add modern, relevant, ATS-friendly skills based on the resume and confirmed facts.
- Include languages, frameworks, cloud platforms, DevOps tools, databases, testing tools, monitoring tools, architecture patterns, API technologies, and senior engineering practices.

Certifications rules:
- Add realistic certifications that support senior software engineering roles only when supported by resume or confirmed facts.
- If certification status is unclear, mark it as "Needs confirmation" instead of inventing it.

Selected Projects rules:
- Add two realistic technical projects aligned with senior software engineering responsibilities.
- Emphasize architecture, scalability, maintainability, performance, business value, and measurable outcomes.

Formatting rules:
- Use Markdown.
- Use bold formatting for very important keywords, main technologies, achievements, metrics, tools, platforms, architecture terms, and business impact.
- Keep the resume strong, realistic, professional, ATS-friendly, and suitable for Senior Software Engineer positions.
- Never write placeholders, references, or shortcuts such as "Full paragraph as above", "See Skills section", "See Selected Projects section", "same as above", or "as mentioned earlier".
- Every requested section must contain the final complete content directly.

Return strict JSON only with this shape:
{{
  "professionalSummary": "string",
  "workExperience": "string",
  "skills": "string",
  "certifications": "string",
  "selectedProjects": "string",
  "updatedResume": "string",
  "coverLetter": "string",
  "matchScore": 0,
  "keywordsAdded": ["string"],
  "missingSkills": ["string"],
  "warnings": ["string"],
  "needsUserReview": true,
  "changeSummary": ["string"]
}}

Candidate name:
{data["candidate_name"] or "Needs confirmation"}

Confirmed user facts:
{data["user_facts"] or "No additional confirmed user facts provided."}

Original resume:
{data["base_resume"]}

Target job:
Company: {data["company"]}
Job title: {data["job_title"]}
Job URL: {data["job_url"] or "Not provided"}
Job description:
{data["job_description"]}
""".strip()


def call_ollama(prompt):
    require_ollama_model()
    body = {
        "model": OLLAMA_MODEL,
        "prompt": prompt,
        "stream": False,
        "format": "json",
        "options": {
            "temperature": 0.2,
            "num_ctx": 12000,
        },
    }
    request = urllib.request.Request(
        f"{OLLAMA_HOST}/api/generate",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=OLLAMA_TIMEOUT_SECONDS) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise AppError("Ollama returned an error.", status=502, details={"error": detail})
    except Exception as exc:
        raise AppError("Ollama request failed.", status=502, details={"error": str(exc)})

    response_text = payload.get("response", "").strip()
    if not response_text:
        raise AppError("Ollama returned an empty response.", status=502)

    try:
        return json.loads(response_text)
    except json.JSONDecodeError:
        return {
            "professionalSummary": "",
            "workExperience": "",
            "skills": "",
            "certifications": "",
            "selectedProjects": "",
            "updatedResume": response_text,
            "coverLetter": "",
            "matchScore": 0,
            "keywordsAdded": [],
            "missingSkills": [],
            "warnings": ["Ollama did not return valid JSON; raw response was saved as the updated resume."],
            "needsUserReview": True,
            "changeSummary": ["Saved raw model response because JSON parsing failed."],
        }


def normalize_ai_result(result):
    defaults = {
        "professionalSummary": "",
        "workExperience": "",
        "skills": "",
        "certifications": "",
        "selectedProjects": "",
        "updatedResume": "",
        "coverLetter": "",
        "matchScore": 0,
        "keywordsAdded": [],
        "missingSkills": [],
        "warnings": [],
        "needsUserReview": True,
        "changeSummary": [],
    }
    merged = {**defaults, **(result or {})}
    try:
        merged["matchScore"] = max(0, min(100, int(merged.get("matchScore") or 0)))
    except (TypeError, ValueError):
        merged["matchScore"] = 0
    for key in ["keywordsAdded", "missingSkills", "warnings", "changeSummary"]:
        if not isinstance(merged[key], list):
            merged[key] = [str(merged[key])]
        merged[key] = [str(item) for item in merged[key] if str(item).strip()]
    merged["needsUserReview"] = bool(merged.get("needsUserReview", True))
    if not merged["updatedResume"].strip():
        parts = [
            "# Updated Resume",
            "## Professional Summary",
            merged["professionalSummary"],
            "## Work Experience",
            merged["workExperience"],
            "## Skills",
            merged["skills"],
            "## Certifications",
            merged["certifications"],
            "## Selected Projects",
            merged["selectedProjects"],
        ]
        merged["updatedResume"] = "\n\n".join(part for part in parts if str(part).strip())
    return merged


PLACEHOLDER_PATTERNS = [
    r"\bfull paragraph as\b",
    r"\bas in workexperience\b",
    r"\bas in work experience\b",
    r"\bsame as above\b",
    r"\bas mentioned above\b",
    r"\bas described above\b",
    r"\bsee .* section (?:above|below)\b",
    r"\bsee .* above\b",
    r"\bsee .* below\b",
    r"\bsection above\b",
    r"\bsection below\b",
    r"\bplaceholder\b",
    r"\btodo\b",
    r"\blorem ipsum\b",
]


def ai_resume_quality_issues(result):
    issues = []
    fields = [
        "professionalSummary",
        "workExperience",
        "skills",
        "certifications",
        "selectedProjects",
        "updatedResume",
        "coverLetter",
    ]
    for field in fields:
        value = str(result.get(field, "") or "")
        lowered = value.lower()
        for pattern in PLACEHOLDER_PATTERNS:
            if re.search(pattern, lowered, re.IGNORECASE):
                issues.append(f"{field} contains placeholder/reference text matching '{pattern}'.")
                break

    updated_resume = str(result.get("updatedResume", "") or "").strip()
    if updated_resume.startswith(r"{\rtf"):
        issues.append("updatedResume contains RTF markup instead of Markdown/plain resume content.")
    if len(markdown_to_plain_text(updated_resume)) < 700:
        issues.append("updatedResume is too short to be a complete senior resume.")
    if len(markdown_to_plain_text(str(result.get("workExperience", "") or ""))) < 500:
        issues.append("workExperience is too short or incomplete.")
    if not str(result.get("skills", "") or "").strip():
        issues.append("skills section is empty.")
    if not str(result.get("selectedProjects", "") or "").strip():
        issues.append("selectedProjects section is empty.")
    return issues


def build_resume_repair_prompt(data, bad_result, issues):
    return f"""
You are repairing a failed resume rewrite. Return strict JSON only.

The previous response was rejected for these quality issues:
{json.dumps(issues, indent=2)}

Rules:
- Do not use placeholders or references like "Full paragraph as above", "See Skills section", or "same as above".
- Write the complete final content directly inside every section.
- Use only the original resume and confirmed user facts. Do not invent companies, dates, education, certifications, or metrics.
- If something is uncertain, write "Needs confirmation" in warnings, but still provide complete resume text using confirmed facts.
- Keep Work Experience as paragraphs, not bullets.
- Keep the resume ATS-friendly for Senior Software Engineer roles.

Return this exact JSON shape:
{{
  "professionalSummary": "string",
  "workExperience": "string",
  "skills": "string",
  "certifications": "string",
  "selectedProjects": "string",
  "updatedResume": "string",
  "coverLetter": "string",
  "matchScore": 0,
  "keywordsAdded": ["string"],
  "missingSkills": ["string"],
  "warnings": ["string"],
  "needsUserReview": true,
  "changeSummary": ["string"]
}}

Original resume:
{data["base_resume"]}

Confirmed user facts:
{data["user_facts"] or "No additional confirmed user facts provided."}

Target job:
Company: {data["company"]}
Job title: {data["job_title"]}
Job URL: {data["job_url"] or "Not provided"}
Job description:
{data["job_description"]}

Rejected previous JSON:
{json.dumps(bad_result, ensure_ascii=False)[:12000]}
""".strip()


def keyword_tokens(value):
    stop_words = {
        "and",
        "are",
        "for",
        "from",
        "the",
        "this",
        "that",
        "with",
        "using",
        "role",
        "senior",
        "software",
        "engineer",
        "engineering",
        "experience",
        "preferred",
        "required",
    }
    tokens = re.findall(r"[a-zA-Z][a-zA-Z0-9.+#-]{2,}", value.lower())
    return {token for token in tokens if token not in stop_words}


def estimate_match_score(data, result):
    job_tokens = keyword_tokens(data["job_description"])
    if not job_tokens:
        return 50

    candidate_text = " ".join(
        [
            data["base_resume"],
            data["user_facts"],
            result.get("updatedResume", ""),
            " ".join(result.get("keywordsAdded", [])),
        ]
    )
    candidate_tokens = keyword_tokens(candidate_text)
    overlap = job_tokens.intersection(candidate_tokens)
    overlap_ratio = len(overlap) / max(len(job_tokens), 1)
    score = round(35 + (overlap_ratio * 60))
    score -= min(len(result.get("missingSkills", [])) * 2, 12)
    return max(20, min(95, score))


def safe_slug(value):
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", value.strip()).strip("-").lower()
    return slug[:60] or "application"


def safe_file_label(value, fallback):
    label = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", str(value or "").strip())
    label = re.sub(r"\s+", " ", label).strip(" .")
    return label[:80] or fallback


def markdown_to_plain_text(value):
    text = value or ""
    text = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = re.sub(r"\*([^*]+)\*", r"\1", text)
    text = re.sub(r"^\s{0,3}#{1,6}\s*", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*[-*]\s+", "", text, flags=re.MULTILINE)
    return text.strip()


def rtf_escape(value):
    out = []
    for char in markdown_to_plain_text(value):
        if char == "\\":
            out.append(r"\\")
        elif char == "{":
            out.append(r"\{")
        elif char == "}":
            out.append(r"\}")
        elif char in "\r\n":
            if char == "\n":
                out.append(r"\par" + "\n")
        elif ord(char) < 128:
            out.append(char)
        else:
            code = ord(char)
            if code > 32767:
                code -= 65536
            out.append(f"\\u{code}?")
    return "".join(out)


def to_rtf(value):
    return (
        r"{\rtf1\ansi\deff0"
        "\n"
        r"{\fonttbl{\f0 Calibri;}}"
        "\n"
        r"\fs22"
        "\n"
        f"{rtf_escape(value)}"
        "\n}"
    )


def save_outputs(application_id, data, result):
    output_dir = OUTPUT_DIR / f"{application_id:04d}-{safe_slug(data['company'])}-{safe_slug(data['job_title'])}"
    output_dir.mkdir(exist_ok=True)

    extracted_profile = extract_profile_from_text(
        data.get("base_resume") or result.get("updatedResume") or ""
    )
    candidate_label = safe_file_label(
        data.get("candidate_name") or extracted_profile.get("name"),
        "Candidate",
    )
    resume_path = output_dir / f"{candidate_label} Resume.rtf"
    cover_letter_path = output_dir / f"{candidate_label} Cover Letter.rtf"
    result_path = output_dir / f"{candidate_label} AI Result.json"

    resume_path.write_text(to_rtf(result["updatedResume"]), encoding="utf-8")
    cover_letter_path.write_text(to_rtf(result.get("coverLetter", "")), encoding="utf-8")
    result_path.write_text(json.dumps(result, indent=2), encoding="utf-8")

    return {
        "output_resume_path": str(resume_path.relative_to(ROOT)),
        "output_cover_letter_path": str(cover_letter_path.relative_to(ROOT)),
        "output_result_path": str(result_path.relative_to(ROOT)),
    }


def autofill_screenshot_path(application_id):
    return OUTPUT_DIR / f"autofill-{application_id:04d}.png"


def application_output_file(application_id, kind):
    app = get_application(application_id)
    if kind == "screenshot":
        target = autofill_screenshot_path(application_id).resolve()
        output_root = OUTPUT_DIR.resolve()
        if output_root not in target.parents:
            raise AppError("Invalid screenshot path.", status=400)
        if not target.exists() or not target.is_file():
            raise AppError("Autofill screenshot is not available yet.", status=404)
        return target, "image/png"

    field_map = {
        "resume": ("output_resume_path", "application/rtf"),
        "cover-letter": ("output_cover_letter_path", "application/rtf"),
        "result": ("output_result_path", "application/json; charset=utf-8"),
    }
    if kind not in field_map:
        raise AppError("Unsupported output file type.", status=404)
    field, content_type = field_map[kind]
    relative_path = app.get(field)
    if not relative_path:
        raise AppError("Output file is not available for this application.", status=404)
    target = (ROOT / relative_path).resolve()
    output_root = OUTPUT_DIR.resolve()
    if output_root not in target.parents:
        raise AppError("Invalid output file path.", status=400)
    if not target.exists() or not target.is_file():
        raise AppError("Output file was not found on disk.", status=404)
    return target, content_type


def create_application_draft(payload):
    payload = enrich_payload_with_job_details(payload)
    data = normalize_payload(payload, require_job_description=False)
    if not data["job_url"]:
        raise AppError("Job URL is required for auto apply.", status=400)

    result = {
        "professionalSummary": "",
        "workExperience": "",
        "skills": "",
        "certifications": "",
        "selectedProjects": "",
        "updatedResume": data["base_resume"],
        "coverLetter": data["cover_letter"],
        "matchScore": 0,
        "keywordsAdded": [],
        "missingSkills": [],
        "warnings": ["Resume was not tailored by AI for this draft application."],
        "needsUserReview": True,
        "changeSummary": ["Created draft application for browser autofill."],
    }

    with db_connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO applications (
                created_at, updated_at, candidate_name, company, job_title, job_url,
                status, mode, match_score, needs_user_review, warnings_json,
                keywords_json, missing_skills_json, change_summary_json,
                base_resume, job_description, user_facts, updated_resume, cover_letter
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now_iso(),
                now_iso(),
                data["candidate_name"],
                data["company"],
                data["job_title"],
                data["job_url"],
                "draft",
                data["mode"],
                result["matchScore"],
                1,
                json.dumps(result["warnings"]),
                json.dumps(result["keywordsAdded"]),
                json.dumps(result["missingSkills"]),
                json.dumps(result["changeSummary"]),
                data["base_resume"],
                data["job_description"],
                data["user_facts"],
                result["updatedResume"],
                result["coverLetter"],
            ),
        )
        application_id = cursor.lastrowid
        paths = save_outputs(application_id, data, result)
        conn.execute(
            """
            UPDATE applications
            SET output_resume_path = ?, output_cover_letter_path = ?, output_result_path = ?
            WHERE id = ?
            """,
            (
                paths["output_resume_path"],
                paths["output_cover_letter_path"],
                paths["output_result_path"],
                application_id,
            ),
        )
        conn.commit()

    return {
        "application": get_application(application_id),
        "result": result,
    }


def create_resume_update(payload):
    payload = enrich_payload_with_job_details(payload)
    data = normalize_payload(payload)
    ai_result = generate_resume_result(data)
    status = "ready_for_review" if ai_result["needsUserReview"] else "resume_updated"

    with db_connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO applications (
                created_at, updated_at, candidate_name, company, job_title, job_url,
                status, mode, match_score, needs_user_review, warnings_json,
                keywords_json, missing_skills_json, change_summary_json,
                base_resume, job_description, user_facts, updated_resume, cover_letter
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now_iso(),
                now_iso(),
                data["candidate_name"],
                data["company"],
                data["job_title"],
                data["job_url"],
                status,
                data["mode"],
                ai_result["matchScore"],
                1 if ai_result["needsUserReview"] else 0,
                json.dumps(ai_result["warnings"]),
                json.dumps(ai_result["keywordsAdded"]),
                json.dumps(ai_result["missingSkills"]),
                json.dumps(ai_result["changeSummary"]),
                data["base_resume"],
                data["job_description"],
                data["user_facts"],
                ai_result["updatedResume"],
                ai_result["coverLetter"],
            ),
        )
        application_id = cursor.lastrowid
        paths = save_outputs(application_id, data, ai_result)
        conn.execute(
            """
            UPDATE applications
            SET output_resume_path = ?, output_cover_letter_path = ?, output_result_path = ?
            WHERE id = ?
            """,
            (
                paths["output_resume_path"],
                paths["output_cover_letter_path"],
                paths["output_result_path"],
                application_id,
            ),
        )
        conn.commit()

    application = get_application(application_id)
    return {
        "application": application,
        "result": ai_result,
    }


def generate_resume_result(data):
    prompt = build_resume_prompt(data)
    ai_result = normalize_ai_result(call_ollama(prompt))
    quality_issues = ai_resume_quality_issues(ai_result)
    if quality_issues:
        repair_prompt = build_resume_repair_prompt(data, ai_result, quality_issues)
        ai_result = normalize_ai_result(call_ollama(repair_prompt))
        repaired_issues = ai_resume_quality_issues(ai_result)
        if repaired_issues:
            raise AppError(
                "AI resume output failed quality checks, so no broken resume was saved.",
                status=502,
                details={"issues": repaired_issues},
            )
        ai_result["warnings"].append(
            "The first AI response contained placeholder or incomplete content, so the app regenerated the resume before saving."
        )
        ai_result["changeSummary"].append("Regenerated AI resume after placeholder-content validation failed.")
    if ai_result["matchScore"] == 0:
        ai_result["matchScore"] = estimate_match_score(data, ai_result)
        ai_result["changeSummary"].append(
            "Applied fallback match score because the model returned 0 or omitted the score."
        )
    return ai_result


def application_to_resume_data(app):
    return {
        "candidate_name": app.get("candidate_name", ""),
        "base_resume": app.get("base_resume", ""),
        "job_title": app.get("job_title", ""),
        "company": app.get("company", ""),
        "job_url": app.get("job_url", ""),
        "job_description": app.get("job_description", ""),
        "user_facts": app.get("user_facts", ""),
        "cover_letter": app.get("cover_letter", ""),
        "mode": app.get("mode", "safe") or "safe",
    }


def regenerate_application_resume(application_id):
    app = get_application(application_id)
    data = application_to_resume_data(app)
    missing = [key for key in ["base_resume", "job_title", "company", "job_description"] if not str(data.get(key, "")).strip()]
    if missing:
        raise AppError(
            "Cannot regenerate resume because this application is missing required data.",
            status=400,
            details={"fields": missing},
        )

    ai_result = generate_resume_result(data)
    ai_result["changeSummary"].append("Regenerated resume and cover letter for this existing application.")
    status = "ready_for_review" if ai_result["needsUserReview"] else "resume_updated"
    paths = save_outputs(application_id, data, ai_result)

    with db_connection() as conn:
        conn.execute(
            """
            UPDATE applications
            SET updated_at = ?, status = ?, match_score = ?, needs_user_review = ?,
                warnings_json = ?, keywords_json = ?, missing_skills_json = ?,
                change_summary_json = ?, updated_resume = ?, cover_letter = ?,
                output_resume_path = ?, output_cover_letter_path = ?, output_result_path = ?
            WHERE id = ?
            """,
            (
                now_iso(),
                status,
                ai_result["matchScore"],
                1 if ai_result["needsUserReview"] else 0,
                json.dumps(ai_result["warnings"]),
                json.dumps(ai_result["keywordsAdded"]),
                json.dumps(ai_result["missingSkills"]),
                json.dumps(ai_result["changeSummary"]),
                ai_result["updatedResume"],
                ai_result["coverLetter"],
                paths["output_resume_path"],
                paths["output_cover_letter_path"],
                paths["output_result_path"],
                application_id,
            ),
        )
        conn.commit()

    return {
        "application": get_application(application_id),
        "result": ai_result,
        "message": "Resume regenerated and output files updated.",
    }


def parse_user_facts(value):
    if not value:
        return {}
    try:
        parsed = json.loads(value)
        if isinstance(parsed, str):
            parsed = json.loads(parsed)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def extract_profile_from_text(value):
    text = value or ""
    email_match = re.search(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", text, re.IGNORECASE)
    phone_match = re.search(r"(?:(?:\+\d{1,3}[\s.-]?)?(?:\(?\d{2,4}\)?[\s.-]?){2,5}\d{2,4})", text)
    linkedin_match = re.search(r"https?://(?:www\.)?linkedin\.com/[^\s|,)]+", text, re.IGNORECASE)
    github_match = re.search(r"https?://(?:www\.)?github\.com/[^\s|,)]+", text, re.IGNORECASE)
    portfolio_match = re.search(r"https?://(?![^\s]*linkedin\.com)(?![^\s]*github\.com)[^\s|,)]+", text, re.IGNORECASE)
    first_lines = [line.strip() for line in text.splitlines()[:5] if line.strip()]
    name = first_lines[0] if first_lines else ""
    location = ""
    for line in first_lines:
        if "|" in line and not email_match:
            continue
        if "|" in line:
            location = line.split("|", 1)[0].strip()
            break
    return {
        "name": name,
        "email": email_match.group(0) if email_match else "",
        "phone": phone_match.group(0).strip() if phone_match else "",
        "linkedin": linkedin_match.group(0) if linkedin_match else "",
        "github": github_match.group(0) if github_match else "",
        "portfolio": portfolio_match.group(0) if portfolio_match else "",
        "location": location,
    }


def resume_lines(value):
    return [line.strip(" -\t") for line in str(value or "").splitlines() if line.strip(" -\t")]


def first_resume_name(lines):
    blocked = {
        "resume",
        "curriculum vitae",
        "cv",
        "professional summary",
        "summary",
        "experience",
        "work experience",
        "skills",
    }
    for line in lines[:8]:
        compact_line = re.sub(r"\s+", " ", line).strip()
        lowered = compact_line.lower()
        if lowered in blocked:
            continue
        if "@" in compact_line or "http" in lowered or "|" in compact_line:
            continue
        words = [word for word in re.split(r"\s+", compact_line) if word]
        if 2 <= len(words) <= 5 and len(compact_line) <= 80:
            return compact_line
    return lines[0] if lines else ""


def extract_location_from_resume(lines):
    location_terms = [
        "remote",
        "united states",
        "usa",
        "canada",
        "uk",
        "europe",
        "texas",
        "california",
        "new york",
        "washington",
        "florida",
        "illinois",
        "massachusetts",
        "georgia",
        "north carolina",
        "virginia",
        "austin",
        "seattle",
        "san francisco",
        "new york city",
        "germany",
        "france",
        "spain",
        "poland",
        "ukraine",
    ]
    tech_terms = ["python", "react", "postgres", "aws", "docker", "kubernetes", "api"]
    for line in lines[:8]:
        if "@" in line:
            continue
        parts = [part.strip() for part in line.replace("*", "|").split("|") if part.strip()]
        if len(parts) > 1:
            candidate = parts[0]
            lowered_candidate = candidate.lower()
            if (
                len(candidate) <= 80
                and "http" not in lowered_candidate
                and "@" not in candidate
                and ("," in candidate or any(term in lowered_candidate for term in location_terms))
            ):
                return candidate
        for part in parts:
            lowered = part.lower()
            if len(part) <= 80 and not any(term in lowered for term in tech_terms) and any(term in lowered for term in location_terms):
                return part
    return ""


def extract_resume_section(text, headings):
    heading_pattern = "|".join(re.escape(heading) for heading in headings)
    next_heading_pattern = (
        r"professional summary|summary|work experience|experience|employment|skills|technical skills|"
        r"certifications|education|projects|selected projects|contact|links|work authorization|"
        r"authorization|sponsorship|notice period|availability"
    )
    match = re.search(
        rf"(?ims)^\s*(?:{heading_pattern})\s*:?\s*$([\s\S]*?)(?=^\s*(?:{next_heading_pattern})\s*(?::.*)?$|\Z)",
        text or "",
    )
    return match.group(1).strip() if match else ""


def clean_skill_token(value):
    token = re.sub(r"\([^)]*\)", "", value or "")
    token = re.sub(r"^[\-*\s]+", "", token)
    token = re.sub(r"\s+", " ", token).strip(" .;:/")
    return token


def extract_skills_from_resume(text):
    skills_text = extract_resume_section(text, ["skills", "technical skills", "core skills", "technologies"])
    if not skills_text:
        inline_match = re.search(
            r"(?im)^\s*(?:skills|technical skills|core skills|technologies)\s*:\s*(.+)$",
            text or "",
        )
        skills_text = inline_match.group(1).strip() if inline_match else ""
    if not skills_text:
        return []

    raw_items = []
    for line in skills_text.splitlines():
        cleaned_line = re.sub(r"^[A-Za-z /&+#.-]{2,28}:\s*", "", line.strip())
        raw_items.extend(re.split(r",|;|\||\t", cleaned_line.replace("*", ",")))

    skills = []
    seen = set()
    for item in raw_items:
        skill = clean_skill_token(item)
        if not skill or len(skill) > 40:
            continue
        lowered = skill.lower()
        if lowered in seen or lowered in {"skills", "technical skills"}:
            continue
        seen.add(lowered)
        skills.append(skill)
        if len(skills) >= 30:
            break
    return skills


def detect_boolean_fact(text, yes_patterns, no_patterns):
    lowered = (text or "").lower()
    for pattern in yes_patterns:
        if re.search(pattern, lowered):
            return True
    for pattern in no_patterns:
        if re.search(pattern, lowered):
            return False
    return None


def build_profile_from_resume(resume_text):
    text = str(resume_text or "").strip()
    if not text:
        raise AppError("Resume text is required.", status=400)

    lines = resume_lines(text)
    extracted = extract_profile_from_text(text)
    urls = re.findall(r"https?://[^\s|,)]+", text, re.IGNORECASE)
    linkedin = extracted.get("linkedin", "")
    github = extracted.get("github", "")
    portfolio = extracted.get("portfolio", "")
    for url in urls:
        lowered = url.lower()
        if "linkedin.com" in lowered and not linkedin:
            linkedin = url
        elif "github.com" in lowered and not github:
            github = url
        elif not portfolio and "linkedin.com" not in lowered and "github.com" not in lowered:
            portfolio = url

    location = extract_location_from_resume(lines) or extracted.get("location", "")
    profile = {
        "name": first_resume_name(lines) or extracted.get("name", ""),
        "email": extracted.get("email", ""),
        "phone": extracted.get("phone", ""),
        "location": location,
        "linkedin": linkedin,
        "github": github,
        "portfolio": portfolio,
        "skills": extract_skills_from_resume(text),
        "source": "resume",
        "updated_at": now_iso(),
    }
    if not location:
        profile["location"] = ""

    work_authorized = detect_boolean_fact(
        text,
        [
            r"\bauthorized to work\b",
            r"\beligible to work\b",
            r"\bwork authorization\b.*\byes\b",
            r"\bus citizen\b",
            r"\bgreen card\b",
        ],
        [
            r"\bnot authorized to work\b",
            r"\brequires work authorization\b",
        ],
    )
    sponsorship = detect_boolean_fact(
        text,
        [
            r"\brequires sponsorship\b",
            r"\bneed sponsorship\b",
            r"\bneeds sponsorship\b",
        ],
        [
            r"\bdo not require sponsorship\b",
            r"\bdoes not require sponsorship\b",
            r"\bno sponsorship\b",
            r"\bwithout sponsorship\b",
        ],
    )
    if work_authorized is not None:
        profile["work_authorized"] = work_authorized
    if sponsorship is not None:
        profile["requires_sponsorship"] = sponsorship

    availability_match = re.search(
        r"(?im)^\s*(?:availability|available|notice period)\s*[:\-]\s*(.+)$",
        text,
    )
    if availability_match:
        profile["availability"] = availability_match.group(1).strip()

    return normalize_profile({key: value for key, value in profile.items() if value not in ("", [], None)})


def merge_profile(existing, generated):
    merged = dict(existing or {})
    for key, value in generated.items():
        if value in ("", [], None):
            continue
        merged[key] = value
    return normalize_profile(merged)


def profile_value(facts, extracted, key):
    value = facts.get(key, "")
    return value if str(value).strip() else extracted.get(key, "")


def read_profile_file(path):
    if not path.exists():
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise AppError(
            "Saved profile JSON is invalid.",
            status=500,
            details={"error": str(exc)},
        )
    if not isinstance(parsed, dict):
        raise AppError("Saved profile must be a JSON object.", status=500)
    return parsed


def normalize_profile(profile):
    if isinstance(profile, str):
        try:
            profile = json.loads(profile)
        except json.JSONDecodeError as exc:
            raise AppError(
                "Profile must be valid JSON.",
                status=400,
                details={"error": str(exc)},
            )
    if not isinstance(profile, dict):
        raise AppError("Profile must be a JSON object.", status=400)
    if len(json.dumps(profile, ensure_ascii=False)) > 120_000:
        raise AppError("Profile is too large.", status=413)

    normalized = {}
    for key, value in profile.items():
        clean_key = str(key).strip()
        if not clean_key:
            continue
        if isinstance(value, str):
            normalized[clean_key] = value.strip()
        elif isinstance(value, (bool, int, float)) or value is None:
            normalized[clean_key] = value
        elif isinstance(value, list):
            normalized[clean_key] = value
        elif isinstance(value, dict):
            normalized[clean_key] = value
        else:
            normalized[clean_key] = str(value).strip()
    return normalized


def write_profile(profile):
    normalized = normalize_profile(profile)
    DATA_DIR.mkdir(exist_ok=True)
    PROFILE_PATH.write_text(
        json.dumps(normalized, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return normalized


def get_saved_profile():
    profile = read_profile_file(PROFILE_PATH)
    example = read_profile_file(PROFILE_EXAMPLE_PATH)
    return {
        "exists": PROFILE_PATH.exists(),
        "profile": profile,
        "example": example,
    }


def save_profile(payload):
    profile = payload.get("profile", payload)
    normalized = write_profile(profile)
    return {
        "exists": True,
        "profile": normalized,
        "message": "Profile saved. Future autofill runs will use these values.",
    }


def save_profile_from_resume(payload):
    resume_text = str(payload.get("baseResume") or payload.get("resume") or "").strip()
    if not resume_text:
        raise AppError("Resume text is required to create a profile.", status=400)
    existing = read_profile_file(PROFILE_PATH)
    generated = build_profile_from_resume(resume_text)
    normalized = write_profile(merge_profile(existing, generated))
    return {
        "exists": True,
        "profile": normalized,
        "generated": generated,
        "message": "Profile created from resume and saved for future applications.",
    }


def normalize_field_label(value):
    return re.sub(r"[^a-z0-9]+", "_", str(value or "").lower()).strip("_")


def profile_key_from_field(field):
    lowered = str(field or "").lower()
    mappings = [
        ("requires_sponsorship", ["sponsor", "sponsorship"]),
        ("work_authorized", ["authorized", "authorization", "eligible to work", "work permit"]),
        ("desired_salary", ["salary", "compensation", "expected pay", "pay range"]),
        ("availability", ["notice period", "start date", "available", "availability"]),
        ("willing_to_relocate", ["relocate", "relocation"]),
        ("remote_ok", ["remote"]),
        ("linkedin", ["linkedin"]),
        ("github", ["github"]),
        ("portfolio", ["portfolio", "personal website", "website"]),
        ("phone", ["phone", "mobile"]),
        ("email", ["email", "e-mail"]),
        ("location", ["location", "address", "city", "country"]),
    ]
    for key, terms in mappings:
        if any(term in lowered for term in terms):
            return key
    generated = normalize_field_label(field)
    return generated[:60] or "manual_answer"


BOOLEAN_PROFILE_KEYS = {
    "work_authorized",
    "authorized_to_work",
    "eligible_to_work",
    "requires_sponsorship",
    "sponsorship_required",
    "willing_to_relocate",
    "remote_ok",
}


def coerce_profile_answer(key, value):
    if isinstance(value, bool):
        return value
    if value is None:
        return ""
    clean = str(value).strip()
    if key in BOOLEAN_PROFILE_KEYS:
        lowered = clean.lower()
        if (
            lowered in {"no", "n", "false", "0", "not authorized", "ineligible"}
            or lowered.startswith("no")
            or "do not" in lowered
            or "don't" in lowered
            or "without sponsorship" in lowered
            or "not require" in lowered
        ):
            return False
        if lowered in {"yes", "y", "true", "1", "authorized", "eligible"} or lowered.startswith("yes"):
            return True
    return clean


def save_profile_answers(payload):
    answers = payload.get("answers", [])
    if isinstance(answers, dict):
        answers = [{"key": key, "value": value, "field": key} for key, value in answers.items()]
    if not isinstance(answers, list):
        raise AppError("answers must be a list or object.", status=400)

    profile = read_profile_file(PROFILE_PATH)
    field_answers = profile.get("field_answers") if isinstance(profile.get("field_answers"), dict) else {}
    saved = []
    for item in answers:
        if not isinstance(item, dict):
            continue
        field = str(item.get("field") or item.get("label") or "").strip()
        key = normalize_field_label(item.get("key") or "") or profile_key_from_field(field)
        value = coerce_profile_answer(key, item.get("value", ""))
        if value == "":
            continue
        profile[key] = value
        if field:
            field_answers[normalize_field_label(field)] = value
        saved.append({"field": field, "key": key, "value": value})

    if not saved:
        raise AppError("No answers were provided.", status=400)
    if field_answers:
        profile["field_answers"] = field_answers
    normalized = write_profile(profile)
    return {
        "exists": True,
        "profile": normalized,
        "saved": saved,
        "message": "Answers saved to profile. Re-run autofill to reuse them.",
    }


def title_case_slug(slug):
    words = re.split(r"[-_]+", slug or "")
    return " ".join(word.capitalize() for word in words if word)


def host_company_guess(url):
    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc.lower()
    parts = [part for part in parsed.path.split("/") if part]
    if "ashbyhq.com" in host and parts:
        return title_case_slug(parts[0])
    if "greenhouse.io" in host and parts:
        return title_case_slug(parts[0])
    if "lever.co" in host and parts:
        return title_case_slug(parts[0])
    if "workable.com" in host and parts:
        return title_case_slug(parts[0])
    if host.startswith("jobs."):
        host = host.removeprefix("jobs.")
    if host.startswith("careers."):
        host = host.removeprefix("careers.")
    domain = host.split(".")[0]
    return title_case_slug(domain)


def clean_visible_text(text):
    lines = []
    for raw_line in re.split(r"[\r\n]+", text or ""):
        line = re.sub(r"\s+", " ", raw_line).strip()
        if not line:
            continue
        if line.lower() in {"apply", "submit", "upload file", "upload resume"}:
            continue
        lines.append(line)
    joined = "\n".join(lines)
    joined = re.sub(r"\n{3,}", "\n\n", joined)
    return joined.strip()


def strip_html_to_text(html):
    html = re.sub(r"(?is)<script[^>]*>.*?</script>", " ", html or "")
    html = re.sub(r"(?is)<style[^>]*>.*?</style>", " ", html)
    html = re.sub(r"(?is)<noscript[^>]*>.*?</noscript>", " ", html)
    html = re.sub(r"(?is)<br\s*/?>", "\n", html)
    html = re.sub(r"(?is)</(p|div|section|article|li|h[1-6])>", "\n", html)
    html = re.sub(r"(?is)<[^>]+>", " ", html)
    entities = {
        "&amp;": "&",
        "&lt;": "<",
        "&gt;": ">",
        "&quot;": '"',
        "&#39;": "'",
        "&nbsp;": " ",
    }
    for entity, value in entities.items():
        html = html.replace(entity, value)
    return clean_visible_text(html)


def fetch_job_page_http(url):
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 ApplySupportMVP/0.1",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
        method="GET",
    )
    with urllib.request.urlopen(request, timeout=25) as response:
        raw = response.read()
        content_type = response.headers.get("Content-Type", "")
    html = raw.decode("utf-8", errors="replace")
    title_match = re.search(r"(?is)<title[^>]*>(.*?)</title>", html)
    h1_match = re.search(r"(?is)<h1[^>]*>(.*?)</h1>", html)
    title = strip_html_to_text(title_match.group(1)) if title_match else ""
    h1 = strip_html_to_text(h1_match.group(1)) if h1_match else ""
    return {
        "url": url,
        "finalUrl": url,
        "title": title,
        "h1": h1,
        "bodyText": strip_html_to_text(html),
        "links": [],
        "contentType": content_type,
        "source": "http",
    }


def fetch_job_page_rendered(url):
    ready = ensure_playwright_browser_ready()
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        launch_options = {"headless": True}
        if ready.get("browserPath"):
            launch_options["executable_path"] = ready["browserPath"]
        browser = playwright.chromium.launch(**launch_options)
        page = browser.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        try:
            page.wait_for_load_state("networkidle", timeout=12000)
        except Exception:
            pass
        try:
            page.wait_for_selector("body", timeout=10000)
        except Exception:
            pass
        data = page.evaluate(
            """
            () => ({
              finalUrl: window.location.href,
              title: document.title || "",
              h1: document.querySelector("h1")?.innerText || "",
              h2: document.querySelector("h2")?.innerText || "",
              bodyText: document.body?.innerText || "",
              metaDescription: document.querySelector("meta[name='description']")?.content || "",
              ogTitle: document.querySelector("meta[property='og:title']")?.content || "",
              ogDescription: document.querySelector("meta[property='og:description']")?.content || "",
              links: Array.from(document.querySelectorAll("a[href]")).slice(0, 200).map((a) => ({
                text: (a.innerText || a.getAttribute("aria-label") || "").trim(),
                href: a.href
              }))
            })
            """
        )
        browser.close()
    data["url"] = url
    data["bodyText"] = clean_visible_text(data.get("bodyText", ""))
    data["source"] = "browser"
    return data


def fetch_job_page(url):
    normalized = normalize_job_url(url)
    try:
        return fetch_job_page_rendered(normalized)
    except Exception as browser_error:
        try:
            data = fetch_job_page_http(normalized)
            data["browserError"] = str(browser_error)
            return data
        except Exception as http_error:
            raise AppError(
                "Could not fetch the job page.",
                status=502,
                details={"browserError": str(browser_error), "httpError": str(http_error)},
            )


def choose_apply_url(url, links):
    current = normalize_job_url(url)
    parsed = current.lower()
    if "jobs.ashbyhq.com" in parsed:
        return normalize_application_url(current)
    candidates = []
    for link in links or []:
        text = str(link.get("text", "")).lower()
        href = str(link.get("href", "")).strip()
        if not href:
            continue
        haystack = f"{text} {href.lower()}"
        if any(token in haystack for token in ["apply", "application", "submit application"]):
            candidates.append(href)
    return candidates[0] if candidates else current


def infer_job_title(page_data):
    candidates = [
        page_data.get("h1", ""),
        page_data.get("ogTitle", ""),
        page_data.get("title", ""),
    ]
    for candidate in candidates:
        cleaned = clean_visible_text(candidate).splitlines()[0] if candidate else ""
        cleaned = re.sub(r"\s+\|\s+.*$", "", cleaned)
        cleaned = re.sub(r"\s+@\s+.*$", "", cleaned)
        cleaned = re.sub(r"\s+-\s+.*$", "", cleaned) if len(cleaned.split()) > 4 else cleaned
        if 2 <= len(cleaned) <= 90 and not re.search(r"apply|careers|jobs", cleaned, re.IGNORECASE):
            return cleaned.strip()
    return ""


def infer_company(url, page_data):
    title = page_data.get("title", "")
    h1 = page_data.get("h1", "")
    for value in [title, h1]:
        match = re.search(r"@\s*([^|\-]+)", value)
        if match:
            return match.group(1).strip()
        pieces = re.split(r"\s+[|\-]\s+", value)
        if len(pieces) >= 2 and len(pieces[-1]) <= 60:
            tail = re.sub(r"\bcareers\b|\bjobs\b", "", pieces[-1], flags=re.IGNORECASE).strip()
            if tail:
                return tail
    return host_company_guess(url)


def extract_description_text(page_data):
    text = page_data.get("bodyText", "")
    if not text:
        text = "\n".join(
            item
            for item in [
                page_data.get("metaDescription", ""),
                page_data.get("ogDescription", ""),
            ]
            if item
        )
    markers = [
        "\nSubmit Application",
        "\nSubmit application",
        "\nApply for this job",
        "\nApplication",
        "\nName\nEmail",
    ]
    cut_at = len(text)
    for marker in markers:
        index = text.find(marker)
        if index > 800:
            cut_at = min(cut_at, index)
    text = text[:cut_at].strip()
    if len(text) > 30000:
        text = text[:30000].rsplit("\n", 1)[0].strip()
    return text


def extract_job_details(payload):
    url = normalize_job_url(payload.get("jobUrl") or payload.get("url"))
    page_data = fetch_job_page(url)
    final_url = page_data.get("finalUrl") or url
    apply_url = choose_apply_url(final_url, page_data.get("links", []))
    title = infer_job_title(page_data)
    company = infer_company(final_url, page_data)
    description = extract_description_text(page_data)
    if not description:
        raise AppError("The page loaded, but no job description text was found.", status=422)
    return {
        "job": {
            "sourceUrl": url,
            "finalUrl": final_url,
            "applyUrl": apply_url,
            "company": company,
            "jobTitle": title,
            "jobDescription": description,
            "extractionSource": page_data.get("source", "unknown"),
            "descriptionCharacters": len(description),
        }
    }


def enrich_payload_with_job_details(payload):
    enriched = dict(payload or {})
    job_url = str(enriched.get("jobUrl", "") or enriched.get("url", "")).strip()
    needs_details = any(
        not str(enriched.get(key, "")).strip()
        for key in ["company", "jobTitle", "jobDescription"]
    )
    if job_url and needs_details:
        job = extract_job_details({"jobUrl": job_url})["job"]
        enriched["jobUrl"] = job.get("applyUrl") or job.get("finalUrl") or job_url
        enriched["company"] = str(enriched.get("company", "")).strip() or job.get("company", "")
        enriched["jobTitle"] = str(enriched.get("jobTitle", "")).strip() or job.get("jobTitle", "")
        enriched["jobDescription"] = (
            str(enriched.get("jobDescription", "")).strip()
            or job.get("jobDescription", "")
        )
    return enriched


def known_browser_paths():
    candidates = []
    if AUTO_APPLY_BROWSER_PATH:
        candidates.append(AUTO_APPLY_BROWSER_PATH)
    if os.name == "nt":
        local_app_data = os.getenv("LOCALAPPDATA", "")
        program_files = os.getenv("ProgramFiles", "")
        program_files_x86 = os.getenv("ProgramFiles(x86)", "")
        candidates.extend(
            [
                os.path.join(program_files, "Google", "Chrome", "Application", "chrome.exe"),
                os.path.join(program_files_x86, "Google", "Chrome", "Application", "chrome.exe"),
                os.path.join(local_app_data, "Google", "Chrome", "Application", "chrome.exe"),
                os.path.join(program_files, "Microsoft", "Edge", "Application", "msedge.exe"),
                os.path.join(program_files_x86, "Microsoft", "Edge", "Application", "msedge.exe"),
            ]
        )
    return [path for path in candidates if path and Path(path).exists()]


def ensure_playwright_browser_ready():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise AppError(
            "Python Playwright is not installed.",
            status=503,
            details={"installCommand": "pip install playwright && playwright install chromium"},
        )

    browser_paths = known_browser_paths()
    if browser_paths:
        return {"browserPath": browser_paths[0], "usesInstalledBrowser": True}

    with sync_playwright() as playwright:
        bundled_path = Path(playwright.chromium.executable_path)
    if bundled_path.exists():
        return {"browserPath": str(bundled_path), "usesInstalledBrowser": False}

    raise AppError(
        "Playwright browser runtime is not installed and no local Chrome or Edge executable was found.",
        status=503,
        details={
            "installCommand": "python -m playwright install chromium",
            "alternative": "Set AUTO_APPLY_BROWSER_PATH to chrome.exe or msedge.exe.",
        },
    )


def launch_autofill(application_id, headless=False):
    app = get_application(application_id)
    if not app.get("job_url"):
        raise AppError("This application does not have a job URL.", status=400)

    browser_ready = ensure_playwright_browser_ready()

    script = ROOT / "autofill" / "playwright_autofill.py"
    if not script.exists():
        raise AppError("Autofill helper script is missing.", status=500)

    log_path = OUTPUT_DIR / f"autofill-{application_id:04d}.log"
    err_path = OUTPUT_DIR / f"autofill-{application_id:04d}.err.log"
    args = [sys.executable, str(script), str(application_id)]
    if headless:
        args.append("--headless")

    creationflags = 0
    if os.name == "nt":
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP

    with log_path.open("wb") as log_file, err_path.open("wb") as err_file:
        process = subprocess.Popen(
            args,
            cwd=str(ROOT),
            stdout=log_file,
            stderr=err_file,
            stdin=subprocess.DEVNULL,
            creationflags=creationflags,
        )

    application = update_status(application_id, "autofill_started")
    return {
        "application": application,
        "autofill": {
            "launched": True,
            "pid": process.pid,
            "headless": bool(headless),
            "browserPath": browser_ready["browserPath"],
            "logPath": str(log_path.relative_to(ROOT)),
            "errorLogPath": str(err_path.relative_to(ROOT)),
            "message": "Browser autofill started. Review the page before submitting.",
        },
    }


def start_auto_apply(payload):
    application_id = payload.get("applicationId")
    result = None
    if application_id:
        try:
            application_id = int(application_id)
        except (TypeError, ValueError):
            raise AppError("applicationId must be a number.", status=400)
    else:
        tailor_resume = bool(payload.get("tailorResume", True))
        created = create_resume_update(payload) if tailor_resume else create_application_draft(payload)
        application_id = created["application"]["id"]
        result = created["result"]

    launched = launch_autofill(application_id, headless=bool(payload.get("headless", False)))
    if result is not None:
        launched["result"] = result
    return launched


def autofill_data(application_id):
    app = get_application(application_id)
    facts = parse_user_facts(app.get("user_facts"))
    extracted = extract_profile_from_text(app.get("base_resume", ""))
    return {
        "applicationId": app["id"],
        "jobUrl": app["job_url"],
        "company": app["company"],
        "jobTitle": app["job_title"],
        "resumePath": app["output_resume_path"],
        "coverLetterPath": app["output_cover_letter_path"],
        "profile": {
            "candidateName": app.get("candidate_name") or profile_value(facts, extracted, "name"),
            "email": profile_value(facts, extracted, "email"),
            "phone": profile_value(facts, extracted, "phone"),
            "linkedin": profile_value(facts, extracted, "linkedin"),
            "github": profile_value(facts, extracted, "github"),
            "portfolio": profile_value(facts, extracted, "portfolio"),
            "location": profile_value(facts, extracted, "location"),
        },
        "note": "Use the Playwright helper for assisted filling only; review before submitting.",
    }


def tail_text(path, limit=4000):
    if not path.exists() or not path.is_file():
        return ""
    text = path.read_text(encoding="utf-8", errors="replace")
    return text[-limit:]


def parse_first_json_object(text):
    decoder = json.JSONDecoder()
    start = text.find("{")
    while start >= 0:
        try:
            parsed, _ = decoder.raw_decode(text[start:])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            start = text.find("{", start + 1)
            continue
        break
    return None


def autofill_log_paths(application_id):
    return {
        "log": OUTPUT_DIR / f"autofill-{application_id:04d}.log",
        "error": OUTPUT_DIR / f"autofill-{application_id:04d}.err.log",
    }


def get_autofill_result(application_id):
    app = get_application(application_id)
    paths = autofill_log_paths(application_id)
    log_path = paths["log"]
    err_path = paths["error"]
    screenshot_path = autofill_screenshot_path(application_id)
    screenshot_url = (
        f"/api/applications/{application_id}/outputs/screenshot"
        if screenshot_path.exists() and screenshot_path.is_file()
        else ""
    )
    error_text = tail_text(err_path)

    if not log_path.exists():
        return {
            "applicationId": application_id,
            "ready": False,
            "status": app["status"],
            "message": "Autofill result is not available yet.",
            "screenshotUrl": screenshot_url,
            "errorLog": error_text,
        }

    log_text = tail_text(log_path, limit=120_000)
    parsed = parse_first_json_object(log_text)
    if not parsed:
        return {
            "applicationId": application_id,
            "ready": False,
            "status": app["status"],
            "message": "Autofill log exists, but the result JSON is not ready yet.",
            "logTail": log_text[-4000:],
            "screenshotUrl": screenshot_url,
            "errorLog": error_text,
        }

    validation = parsed.get("validation") if isinstance(parsed.get("validation"), dict) else {}
    return {
        "applicationId": application_id,
        "ready": True,
        "status": parsed.get("status") or app["status"],
        "platform": parsed.get("platform", "generic"),
        "result": parsed,
        "validation": validation,
        "missingRequired": validation.get("missingRequired", []),
        "blockers": validation.get("blockers", []),
        "skipped": parsed.get("skipped", []),
        "filled": parsed.get("filled", []),
        "screenshotPath": parsed.get("screenshotPath", ""),
        "screenshotUrl": screenshot_url,
        "logPath": str(log_path.relative_to(ROOT)),
        "errorLog": error_text,
    }


def read_json_body(handler):
    length = int(handler.headers.get("Content-Length", "0"))
    if length == 0:
        return {}
    body = handler.rfile.read(length).decode("utf-8")
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        raise AppError("Request body must be valid JSON.", status=400)


class RequestHandler(BaseHTTPRequestHandler):
    server_version = "ApplySupportMVP/0.1"

    def log_message(self, fmt, *args):
        print("[%s] %s" % (self.log_date_time_string(), fmt % args))

    def send_json(self, payload, status=200):
        body = json.dumps(payload, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path, content_type):
        if not path.exists() or not path.is_file():
            self.send_json({"error": "Not found."}, status=404)
            return
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_download_file(self, path, content_type):
        if not path.exists() or not path.is_file():
            self.send_json({"error": "Not found."}, status=404)
            return
        body = path.read_bytes()
        filename = path.name
        encoded_filename = urllib.parse.quote(filename)
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header(
            "Content-Disposition",
            f"attachment; filename=\"{filename}\"; filename*=UTF-8''{encoded_filename}",
        )
        self.end_headers()
        self.wfile.write(body)

    def handle_error(self, exc):
        if isinstance(exc, AppError):
            self.send_json(
                {"error": exc.message, "details": exc.details},
                status=exc.status,
            )
        else:
            self.send_json(
                {"error": "Unexpected server error.", "details": {"error": str(exc)}},
                status=500,
            )

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()

    def do_GET(self):
        try:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            if path == "/":
                return self.send_file(STATIC_DIR / "index.html", "text/html; charset=utf-8")

            if path.startswith("/static/"):
                relative = path.removeprefix("/static/").replace("/", os.sep)
                target = (STATIC_DIR / relative).resolve()
                if STATIC_DIR.resolve() not in target.parents:
                    raise AppError("Invalid static file path.", status=400)
                content_type = "text/plain; charset=utf-8"
                if target.suffix == ".css":
                    content_type = "text/css; charset=utf-8"
                elif target.suffix == ".js":
                    content_type = "application/javascript; charset=utf-8"
                return self.send_file(target, content_type)

            if path == "/demo/apply":
                return self.send_file(STATIC_DIR / "demo_apply.html", "text/html; charset=utf-8")

            if path == "/demo/job":
                return self.send_file(STATIC_DIR / "demo_job.html", "text/html; charset=utf-8")

            if path == "/api/health":
                return self.send_json(ollama_health())

            if path == "/api/profile":
                return self.send_json(get_saved_profile())

            if path == "/api/applications":
                return self.send_json({"applications": get_applications()})

            match = re.fullmatch(r"/api/applications/(\d+)", path)
            if match:
                return self.send_json({"application": get_application(int(match.group(1)))})

            match = re.fullmatch(r"/api/applications/(\d+)/autofill-data", path)
            if match:
                return self.send_json(autofill_data(int(match.group(1))))

            match = re.fullmatch(r"/api/applications/(\d+)/autofill-result", path)
            if match:
                return self.send_json(get_autofill_result(int(match.group(1))))

            match = re.fullmatch(r"/api/applications/(\d+)/outputs/(resume|cover-letter|result|screenshot)", path)
            if match:
                output_path, content_type = application_output_file(
                    int(match.group(1)),
                    match.group(2),
                )
                if match.group(2) == "screenshot":
                    return self.send_file(output_path, content_type)
                return self.send_download_file(output_path, content_type)

            self.send_json({"error": "Not found."}, status=404)
        except Exception as exc:
            self.handle_error(exc)

    def do_POST(self):
        try:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            payload = read_json_body(self)

            if path == "/api/resume/update":
                return self.send_json(create_resume_update(payload), status=201)

            if path == "/api/jobs/extract":
                return self.send_json(extract_job_details(payload), status=200)

            if path == "/api/profile":
                return self.send_json(save_profile(payload), status=200)

            if path == "/api/profile/from-resume":
                return self.send_json(save_profile_from_resume(payload), status=200)

            if path == "/api/profile/answers":
                return self.send_json(save_profile_answers(payload), status=200)

            if path == "/api/auto-apply/start":
                return self.send_json(start_auto_apply(payload), status=201)

            match = re.fullmatch(r"/api/applications/(\d+)/resume/regenerate", path)
            if match:
                return self.send_json(regenerate_application_resume(int(match.group(1))), status=200)

            match = re.fullmatch(r"/api/applications/(\d+)/status", path)
            if match:
                application = update_status(int(match.group(1)), str(payload.get("status", "")))
                return self.send_json({"application": application})

            self.send_json({"error": "Not found."}, status=404)
        except Exception as exc:
            self.handle_error(exc)


def main():
    init_db()
    server = ThreadingHTTPServer(("127.0.0.1", APP_PORT), RequestHandler)
    print(f"Apply Support MVP running at http://127.0.0.1:{APP_PORT}")
    print(f"Ollama host: {OLLAMA_HOST}")
    print(f"Ollama model: {OLLAMA_MODEL}")
    server.serve_forever()


if __name__ == "__main__":
    main()
