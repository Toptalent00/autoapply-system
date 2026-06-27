import argparse
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DB_PATH = ROOT / "data" / "apply_support.sqlite3"
PROFILE_PATH = ROOT / "data" / "profile.json"


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def load_application(application_id):
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM applications WHERE id = ?",
            (application_id,),
        ).fetchone()
    if not row:
        raise SystemExit(f"Application {application_id} was not found.")
    return dict(row)


def update_application_status(application_id, status, needs_user_review=True):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            UPDATE applications
            SET status = ?, needs_user_review = ?, updated_at = ?
            WHERE id = ?
            """,
            (status, 1 if needs_user_review else 0, now_iso(), application_id),
        )
        conn.commit()


def load_saved_profile():
    if not PROFILE_PATH.exists():
        return {}
    try:
        parsed = json.loads(PROFILE_PATH.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    aliases = {
        "candidateName": "name",
        "fullName": "name",
        "linkedIn": "linkedin",
        "website": "portfolio",
        "personalWebsite": "portfolio",
        "authorizedToWork": "work_authorized",
        "requiresSponsorship": "requires_sponsorship",
        "salaryExpectation": "desired_salary",
        "noticePeriod": "notice_period",
    }
    normalized = dict(parsed)
    for source, target in aliases.items():
        if source in parsed and target not in normalized:
            normalized[target] = parsed[source]
    return normalized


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


def clean_profile_value(value):
    if isinstance(value, (list, tuple)):
        value = ", ".join(str(item).strip() for item in value if str(item).strip())
    if isinstance(value, bool):
        return "Yes" if value else "No"
    return str(value or "").strip()


def profile_value(*sources_and_key):
    *sources, key = sources_and_key
    for source in sources:
        if not isinstance(source, dict):
            continue
        value = clean_profile_value(source.get(key, ""))
        if value:
            return value
    return ""


def first_last_name(name):
    parts = [part for part in name.split(" ") if part.strip()]
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0], ""
    return parts[0], " ".join(parts[1:])


def find_browser_executable():
    candidates = []
    configured = os.getenv("AUTO_APPLY_BROWSER_PATH", "").strip()
    if configured:
        candidates.append(configured)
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
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return candidate
    return None


def fill_if_visible(page, selectors, value):
    if not value:
        return None
    for selector in selectors:
        try:
            locator = page.locator(selector).first
            if locator.count() and locator.is_visible(timeout=1000):
                locator.fill(value, timeout=2000)
                return selector
        except Exception:
            continue
    return None


def fill_by_label(page, labels, value):
    if not value:
        return None
    for label in labels:
        try:
            locator = page.get_by_label(label, exact=False).first
            if locator.count() and locator.is_visible(timeout=1000):
                locator.fill(value, timeout=2000)
                return f"label:{label}"
        except Exception:
            continue
    return None


def compact(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()


def normalize_field_label(value):
    return re.sub(r"[^a-z0-9]+", "_", str(value or "").lower()).strip("_")


def saved_field_answer(profile, text):
    field_answers = profile.get("field_answers") if isinstance(profile, dict) else {}
    if not isinstance(field_answers, dict):
        return ""
    normalized = normalize_field_label(text)
    if not normalized:
        return ""
    if normalized in field_answers:
        return clean_profile_value(field_answers.get(normalized))
    for key, value in field_answers.items():
        key_text = normalize_field_label(key)
        if key_text and (key_text in normalized or normalized in key_text):
            answer = clean_profile_value(value)
            if answer:
                return answer
    return ""


def split_location(location):
    parts = [part.strip() for part in re.split(r"[,|]", location or "") if part.strip()]
    city = parts[0] if parts else ""
    country = parts[-1] if len(parts) > 1 else ""
    return city, country


def field_context(locator):
    try:
        return locator.evaluate(
            """
            (el) => {
              const labelParts = [];
              const pushShort = (value) => {
                const text = (value || "").replace(/\\s+/g, " ").trim();
                if (text && text.length <= 180) labelParts.push(text);
              };
              if (el.labels) {
                for (const label of el.labels) pushShort(label.innerText || label.textContent || "");
              }
              if (el.id) {
                for (const label of Array.from(document.querySelectorAll("label"))) {
                  if (label.htmlFor === el.id) pushShort(label.innerText || label.textContent || "");
                }
              }
              const closestLabel = el.closest("label");
              if (closestLabel) pushShort(closestLabel.innerText || closestLabel.textContent || "");
              if (el.previousElementSibling) {
                pushShort(el.previousElementSibling.innerText || el.previousElementSibling.textContent || "");
              }
              const parent = el.parentElement;
              if (parent) {
                for (const child of Array.from(parent.children)) {
                  if (child === el) break;
                  if (["LABEL", "SPAN", "DIV", "P"].includes(child.tagName)) {
                    pushShort(child.innerText || child.textContent || "");
                  }
                }
              }
              return {
                tag: el.tagName.toLowerCase(),
                type: (el.getAttribute("type") || "").toLowerCase(),
                id: el.id || "",
                name: el.getAttribute("name") || "",
                placeholder: el.getAttribute("placeholder") || "",
                ariaLabel: el.getAttribute("aria-label") || "",
                autocomplete: el.getAttribute("autocomplete") || "",
                required: Boolean(el.required || el.getAttribute("aria-required") === "true"),
                checked: Boolean(el.checked),
                value: el.value || "",
                labels: labelParts.join(" ")
              };
            }
            """
        )
    except Exception:
        return {}


def context_text(context):
    return compact(
        " ".join(
            [
                context.get("labels", ""),
                context.get("name", ""),
                context.get("id", ""),
                context.get("placeholder", ""),
                context.get("ariaLabel", ""),
                context.get("autocomplete", ""),
            ]
        )
    )


def is_sensitive_or_legal(text):
    lowered = text.lower()
    sensitive_terms = [
        "visa",
        "sponsor",
        "sponsorship",
        "authorized",
        "authorization",
        "work permit",
        "security clearance",
        "conviction",
        "criminal",
        "salary",
        "compensation",
        "expected pay",
    ]
    return any(term in lowered for term in sensitive_terms)


def is_voluntary_identity(text):
    lowered = text.lower()
    terms = [
        "gender",
        "race",
        "ethnicity",
        "veteran",
        "disability",
        "pronoun",
        "sexual orientation",
        "self-identify",
        "demographic",
    ]
    return any(term in lowered for term in terms)


def normalize_boolean(value):
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    if (
        text in {"0", "false", "no", "n", "not authorized", "ineligible"}
        or text.startswith("no")
        or "do not" in text
        or "don't" in text
        or "without sponsorship" in text
        or "not require" in text
    ):
        return False
    if text in {"1", "true", "yes", "y", "authorized", "eligible"} or text.startswith("yes"):
        return True
    return None


def explicit_answer_for_context(profile, text):
    lowered = text.lower()
    if any(term in lowered for term in ["notice period", "start date", "available to start", "availability"]):
        return profile_value(profile, "availability") or profile_value(profile, "notice_period")
    if any(term in lowered for term in ["salary", "compensation", "expected pay", "pay range"]):
        return profile_value(profile, "desired_salary") or profile_value(profile, "salary_expectation")

    if any(term in lowered for term in ["sponsor", "sponsorship"]):
        for key in ["requires_sponsorship", "sponsorship_required"]:
            if key in profile:
                answer = normalize_boolean(profile.get(key))
                if answer is not None:
                    return "Yes" if answer else "No"
        return profile_value(profile, "sponsorship")

    if any(term in lowered for term in ["authorized", "authorization", "eligible to work", "work permit"]):
        for key in ["work_authorized", "authorized_to_work", "eligible_to_work"]:
            if key in profile:
                answer = normalize_boolean(profile.get(key))
                if answer is not None:
                    return "Yes" if answer else "No"
        return profile_value(profile, "work_authorization") or profile_value(profile, "visa_status")

    return ""


def answer_matches_option(answer, label):
    answer_text = clean_profile_value(answer).lower()
    label_text = clean_profile_value(label).lower()
    if not answer_text or not label_text:
        return False
    if answer_text == label_text or answer_text in label_text:
        return True
    if answer_text in {"yes", "no"}:
        first_word = re.split(r"[^a-z]+", label_text, maxsplit=1)[0]
        return first_word == answer_text
    return False


def infer_text_answer(context, profile, resume_text, cover_letter):
    text = context_text(context)
    lowered = text.lower()
    city, country = split_location(profile.get("location", ""))

    saved_answer = saved_field_answer(profile, text)
    if saved_answer:
        return saved_answer
    explicit_answer = explicit_answer_for_context(profile, lowered)
    if explicit_answer:
        return explicit_answer
    if any(term in lowered for term in ["email", "e-mail"]):
        return profile.get("email", "")
    if "phone" in lowered or "mobile" in lowered:
        return profile.get("phone", "")
    if "first name" in lowered or "given name" in lowered:
        return profile.get("first_name", "")
    if any(term in lowered for term in ["last name", "family name", "surname"]):
        return profile.get("last_name", "")
    if "full name" in lowered or lowered == "name":
        return profile.get("name", "")
    if "linkedin" in lowered:
        return profile.get("linkedin", "")
    if "github" in lowered:
        return profile.get("github", "")
    if any(term in lowered for term in ["portfolio", "personal website", "website", "url"]):
        return profile.get("portfolio") or profile.get("github") or profile.get("linkedin", "")
    if "city" in lowered:
        return city
    if "country" in lowered:
        return country
    if any(term in lowered for term in ["location", "address"]):
        return profile.get("location", "")
    if "cover letter" in lowered:
        return cover_letter or "Please see my resume for details about my relevant experience."
    if any(term in lowered for term in ["why", "interest", "motivation", "tell us", "anything else", "additional information", "additional info"]):
        return cover_letter or "Please see my resume for details about my relevant experience."
    if any(term in lowered for term in ["notice period", "start date", "available to start", "availability"]):
        return "Available to discuss"
    if is_voluntary_identity(lowered):
        return "Prefer not to say"
    if is_sensitive_or_legal(lowered):
        return ""
    if context.get("required"):
        return "N/A"
    return "N/A"


def fill_remaining_text_fields(page, profile, resume_text, cover_letter):
    filled = []
    skipped = []
    selectors = [
        "input:not([type='hidden']):not([type='file']):not([type='radio']):not([type='checkbox']):not([type='button']):not([type='submit']):not([type='reset'])",
        "textarea",
        "[contenteditable='true']",
    ]
    try:
        fields = page.locator(", ".join(selectors)).all()
    except Exception:
        return filled, skipped

    for field in fields:
        try:
            if not field.is_visible(timeout=500) or not field.is_enabled(timeout=500):
                continue
            context = field_context(field)
            current_value = compact(context.get("value", ""))
            if current_value:
                continue
            answer = infer_text_answer(context, profile, resume_text, cover_letter)
            label = context_text(context)[:120]
            if not answer:
                skipped.append({"field": label, "reason": "no safe answer"})
                continue
            if context.get("tag") == "div":
                field.fill(answer, timeout=1500)
            else:
                field.fill(answer, timeout=1500)
            filled.append({"field": label, "value": answer[:120]})
        except Exception as exc:
            skipped.append({"field": "unknown text field", "reason": str(exc)[:160]})
    return filled, skipped


def option_rank(option_text, preferred_terms):
    lowered = option_text.lower()
    for index, term in enumerate(preferred_terms):
        if term in lowered:
            return index
    return None


def choose_option(options, context, profile):
    text = context_text(context).lower()
    city, country = split_location(profile.get("location", ""))
    available = [
        option
        for option in options
        if option.get("value") is not None and compact(option.get("text") or option.get("value"))
    ]
    if not available:
        return None

    saved_answer = saved_field_answer(profile, text)
    if saved_answer:
        for option in available:
            label = compact(option.get("text") or option.get("value"))
            if answer_matches_option(saved_answer, label):
                return option

    explicit_answer = explicit_answer_for_context(profile, text)
    if explicit_answer:
        for option in available:
            label = compact(option.get("text") or option.get("value"))
            if answer_matches_option(explicit_answer, label):
                return option

    if "country" in text and country:
        for option in available:
            if country.lower() in compact(option.get("text") or option.get("value")).lower():
                return option

    preference_sets = []
    if any(term in text for term in ["hear", "source", "found us"]):
        preference_sets.append(["company website", "careers page", "website", "linkedin", "other"])
    if is_voluntary_identity(text):
        preference_sets.append(["prefer not", "decline", "i do not wish", "do not wish", "not disclose"])
    if "pronoun" in text:
        preference_sets.append(["prefer not", "they", "other"])
    if any(term in text for term in ["visa", "sponsor", "authorization", "work permit"]):
        preference_sets.append(["prefer not", "not disclose"])
    preference_sets.append(["prefer not", "decline", "not applicable", "n/a", "other"])

    for preferences in preference_sets:
        ranked = []
        for option in available:
            label = compact(option.get("text") or option.get("value"))
            rank = option_rank(label, preferences)
            if rank is not None:
                ranked.append((rank, option))
        if ranked:
            ranked.sort(key=lambda item: item[0])
            return ranked[0][1]

    if context.get("required") and not is_sensitive_or_legal(text):
        return available[0]
    return None


def fill_selects(page, profile):
    filled = []
    skipped = []
    try:
        selects = page.locator("select").all()
    except Exception:
        return filled, skipped
    for select in selects:
        try:
            if not select.is_visible(timeout=500) or not select.is_enabled(timeout=500):
                continue
            context = field_context(select)
            if compact(context.get("value")):
                continue
            options = select.evaluate(
                """
                (el) => Array.from(el.options).map((option) => ({
                  value: option.value,
                  text: option.innerText || option.textContent || "",
                  disabled: option.disabled
                })).filter((option) => !option.disabled)
                """
            )
            option = choose_option(options, context, profile)
            label = context_text(context)[:120]
            if not option:
                skipped.append({"field": label, "reason": "no safe option"})
                continue
            select.select_option(value=option["value"], timeout=1500)
            filled.append({"field": label, "value": compact(option.get("text") or option.get("value"))})
        except Exception as exc:
            skipped.append({"field": "unknown select", "reason": str(exc)[:160]})
    return filled, skipped


def option_label(locator):
    context = field_context(locator)
    return context_text(context)


def choose_radio_option(options, group_text, profile=None):
    lowered = group_text.lower()
    safe_decline_terms = ["prefer not", "decline", "do not wish", "not disclose"]
    saved_answer = saved_field_answer(profile or {}, group_text)
    if saved_answer:
        for option in options:
            if answer_matches_option(saved_answer, option["label"]):
                return option
    explicit_answer = explicit_answer_for_context(profile or {}, lowered)
    if explicit_answer:
        for option in options:
            if answer_matches_option(explicit_answer, option["label"]):
                return option
    if is_voluntary_identity(lowered) or is_sensitive_or_legal(lowered):
        for option in options:
            if any(term in option["label"].lower() for term in safe_decline_terms):
                return option
        return None
    if any(term in lowered for term in ["hear", "source", "found us"]):
        for term in ["company website", "careers", "website", "linkedin", "other"]:
            for option in options:
                if term in option["label"].lower():
                    return option
    if "remote" in lowered:
        for option in options:
            if "yes" in option["label"].lower():
                return option
    for option in options:
        if any(term in option["label"].lower() for term in safe_decline_terms + ["n/a", "not applicable", "other"]):
            return option
    return None


def fill_radio_groups(page, profile=None):
    filled = []
    skipped = []
    try:
        radios = page.locator("input[type='radio']").all()
    except Exception:
        return filled, skipped

    groups = {}
    for radio in radios:
        try:
            if not radio.is_visible(timeout=500) or not radio.is_enabled(timeout=500):
                continue
            context = field_context(radio)
            key = context.get("name") or context.get("id") or context_text(context)
            groups.setdefault(key, []).append({"locator": radio, "label": option_label(radio), "context": context})
        except Exception:
            continue

    for key, options in groups.items():
        try:
            if any(option["locator"].is_checked(timeout=300) for option in options):
                continue
            group_text = " ".join(option["label"] for option in options)
            choice = choose_radio_option(options, group_text, profile=profile)
            if not choice:
                skipped.append({"field": group_text[:120], "reason": "no safe radio option"})
                continue
            choice["locator"].check(timeout=1500)
            filled.append({"field": group_text[:120], "value": choice["label"][:120]})
        except Exception as exc:
            skipped.append({"field": str(key)[:120], "reason": str(exc)[:160]})
    return filled, skipped


def check_safe_checkboxes(page):
    filled = []
    skipped = []
    try:
        boxes = page.locator("input[type='checkbox']").all()
    except Exception:
        return filled, skipped
    for box in boxes:
        try:
            if not box.is_visible(timeout=500) or not box.is_enabled(timeout=500) or box.is_checked(timeout=300):
                continue
            context = field_context(box)
            text = context_text(context).lower()
            label = context_text(context)[:120]
            should_check = any(
                term in text
                for term in [
                    "privacy",
                    "terms",
                    "consent",
                    "data processing",
                    "candidate privacy",
                    "i agree",
                    "i accept",
                ]
            ) and not any(term in text for term in ["marketing", "newsletter", "job alerts"])
            if should_check or context.get("required"):
                box.check(timeout=1500)
                filled.append({"field": label, "value": "checked"})
            else:
                skipped.append({"field": label, "reason": "optional checkbox left unchecked"})
        except Exception as exc:
            skipped.append({"field": "unknown checkbox", "reason": str(exc)[:160]})
    return filled, skipped


def count_form_fields(page):
    try:
        return page.locator("input:not([type='hidden']), textarea, [contenteditable='true']").count()
    except Exception:
        return 0


def click_initial_apply_button(page):
    before_count = count_form_fields(page)
    clicked = []
    apply_texts = [
        "Apply",
        "Apply now",
        "Apply for this job",
        "Start application",
        "Start Application",
        "Continue",
    ]
    for text in apply_texts:
        for role in ["link", "button"]:
            try:
                locator = page.get_by_role(role, name=text, exact=False).first
                if not locator.count() or not locator.is_visible(timeout=1200):
                    continue
                destination = locator.get_attribute("href", timeout=1000) if role == "link" else None
                lowered = (destination or "").lower()
                if any(blocked in lowered for blocked in ["mailto:", "linkedin.com/share", "twitter.com/share"]):
                    continue
                locator.click(timeout=3000)
                clicked.append({"role": role, "text": text, "href": destination})
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=8000)
                except Exception:
                    pass
                try:
                    page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:
                    pass
                try:
                    page.wait_for_selector("input, textarea, [contenteditable='true']", timeout=12000)
                except Exception:
                    pass
                after_count = count_form_fields(page)
                if after_count >= before_count:
                    return clicked
            except Exception:
                continue
    return clicked


def normalize_application_url(url):
    clean = url.strip()
    parsed = clean.lower()
    if "jobs.ashbyhq.com" in parsed and not parsed.rstrip("/").endswith("/application"):
        return clean.rstrip("/") + "/application"
    return clean


def detect_platform(url):
    lowered = (url or "").lower()
    if "jobs.ashbyhq.com" in lowered:
        return "ashby"
    if "greenhouse.io" in lowered or "job-boards.greenhouse.io" in lowered or "boards.greenhouse.io" in lowered:
        return "greenhouse"
    if "jobs.lever.co" in lowered or "lever.co" in lowered:
        return "lever"
    if "workable.com" in lowered:
        return "workable"
    return "generic"


def set_file_input(page, selectors, path, field_name):
    if not path.exists() or not path.is_file():
        return None
    for selector in selectors:
        try:
            locator = page.locator(selector).first
            if locator.count():
                locator.set_input_files(str(path), timeout=3000)
                return {"field": field_name, "selector": selector, "file": str(path)}
        except Exception:
            continue
    return None


def fill_platform_field_map(page, field_map, source):
    filled = []
    for field_name, selectors, value in field_map:
        selector = fill_if_visible(page, selectors, value)
        if selector:
            filled.append({"field": field_name, "selector": selector, "source": source})
    return filled


def fill_ashby_fields(page, profile, resume_path, cover_path, cover_letter):
    filled = []
    resume_uploaded = False
    cover_uploaded = False
    field_map = [
        ("full_name", ["input[name='_systemfield_name' i]", "#_systemfield_name"], profile.get("name", "")),
        ("email", ["input[name='_systemfield_email' i]", "#_systemfield_email"], profile.get("email", "")),
        ("phone", ["input[name='phone' i]", "#phone", "input[name*='phone' i]"], profile.get("phone", "")),
        ("linkedin", ["input[name*='linkedin' i]", "input[id*='linkedin' i]"], profile.get("linkedin", "")),
        ("github", ["input[name*='github' i]", "input[id*='github' i]"], profile.get("github", "")),
        (
            "portfolio",
            ["input[name*='portfolio' i]", "input[id*='portfolio' i]", "input[name*='website' i]", "input[id*='website' i]"],
            profile.get("portfolio", ""),
        ),
    ]
    for field_name, selectors, value in field_map:
        selector = fill_if_visible(page, selectors, value)
        if selector:
            filled.append({"field": field_name, "selector": selector, "source": "ashby"})

    upload = set_file_input(
        page,
        [
            "input[type='file'][name='_systemfield_resume' i]",
            "#_systemfield_resume",
            "input[type='file'][name*='resume' i]",
        ],
        resume_path,
        "resume",
    )
    if upload:
        upload["source"] = "ashby"
        filled.append(upload)
        resume_uploaded = True

    upload = set_file_input(
        page,
        [
            "input[type='file'][name='cover_letter' i]",
            "#cover_letter",
            "input[type='file'][name*='cover' i]",
        ],
        cover_path,
        "cover_letter_file",
    )
    if upload:
        upload["source"] = "ashby"
        filled.append(upload)
        cover_uploaded = True

    if not cover_uploaded:
        selector = fill_if_visible(
            page,
            ["textarea[name='cover_letter' i]", "#cover_letter", "textarea[name*='cover' i]", "textarea[id*='cover' i]"],
            cover_letter,
        )
        if selector:
            filled.append({"field": "cover_letter", "selector": selector, "source": "ashby"})

    return {
        "filled": filled,
        "resumeUploaded": resume_uploaded,
        "coverUploaded": cover_uploaded,
    }


def fill_greenhouse_fields(page, profile, resume_path, cover_path, cover_letter):
    filled = []
    field_map = [
        ("first_name", ["#first_name", "input[name='job_application[first_name]' i]", "input[name='first_name' i]"], profile.get("first_name", "")),
        ("last_name", ["#last_name", "input[name='job_application[last_name]' i]", "input[name='last_name' i]"], profile.get("last_name", "")),
        ("email", ["#email", "input[name='job_application[email]' i]", "input[type='email']"], profile.get("email", "")),
        ("phone", ["#phone", "input[name='job_application[phone]' i]", "input[type='tel']"], profile.get("phone", "")),
        ("linkedin", ["input[name*='linkedin' i]", "input[id*='linkedin' i]"], profile.get("linkedin", "")),
        ("github", ["input[name*='github' i]", "input[id*='github' i]"], profile.get("github", "")),
        (
            "portfolio",
            ["input[name*='portfolio' i]", "input[id*='portfolio' i]", "input[name*='website' i]", "input[id*='website' i]"],
            profile.get("portfolio", ""),
        ),
    ]
    filled.extend(fill_platform_field_map(page, field_map, "greenhouse"))

    resume_upload = set_file_input(
        page,
        [
            "#resume",
            "input[type='file'][name='job_application[resume]' i]",
            "input[type='file'][name*='resume' i]",
            "input[type='file'][id*='resume' i]",
        ],
        resume_path,
        "resume",
    )
    resume_uploaded = bool(resume_upload)
    if resume_upload:
        resume_upload["source"] = "greenhouse"
        filled.append(resume_upload)

    cover_upload = set_file_input(
        page,
        [
            "#cover_letter",
            "input[type='file'][name='job_application[cover_letter]' i]",
            "input[type='file'][name*='cover' i]",
            "input[type='file'][id*='cover' i]",
        ],
        cover_path,
        "cover_letter_file",
    )
    cover_uploaded = bool(cover_upload)
    if cover_upload:
        cover_upload["source"] = "greenhouse"
        filled.append(cover_upload)

    if not cover_uploaded:
        selector = fill_if_visible(
            page,
            ["#cover_letter_text", "textarea[name*='cover' i]", "textarea[id*='cover' i]"],
            cover_letter,
        )
        if selector:
            filled.append({"field": "cover_letter", "selector": selector, "source": "greenhouse"})

    return {
        "filled": filled,
        "resumeUploaded": resume_uploaded,
        "coverUploaded": cover_uploaded,
    }


def fill_lever_fields(page, profile, resume_path, cover_path, cover_letter):
    filled = []
    field_map = [
        ("full_name", ["input[name='name' i]", "input[id='name' i]", "input[autocomplete='name' i]"], profile.get("name", "")),
        ("email", ["input[name='email' i]", "input[type='email']", "input[autocomplete='email' i]"], profile.get("email", "")),
        ("phone", ["input[name='phone' i]", "input[type='tel']", "input[autocomplete='tel' i]"], profile.get("phone", "")),
        ("linkedin", ["input[name='urls[LinkedIn]' i]", "input[name*='linkedin' i]", "input[id*='linkedin' i]"], profile.get("linkedin", "")),
        ("github", ["input[name='urls[GitHub]' i]", "input[name*='github' i]", "input[id*='github' i]"], profile.get("github", "")),
        (
            "portfolio",
            ["input[name='urls[Portfolio]' i]", "input[name='urls[Personal Website]' i]", "input[name*='portfolio' i]", "input[name*='website' i]"],
            profile.get("portfolio", ""),
        ),
        ("location", ["input[name='location' i]", "input[id*='location' i]"], profile.get("location", "")),
    ]
    filled.extend(fill_platform_field_map(page, field_map, "lever"))

    resume_upload = set_file_input(
        page,
        [
            "input[type='file'][name='resume' i]",
            "input[type='file'][name*='resume' i]",
            "input[type='file'][id*='resume' i]",
            "input[type='file']",
        ],
        resume_path,
        "resume",
    )
    resume_uploaded = bool(resume_upload)
    if resume_upload:
        resume_upload["source"] = "lever"
        filled.append(resume_upload)

    cover_upload = set_file_input(
        page,
        [
            "input[type='file'][name='coverLetter' i]",
            "input[type='file'][name*='cover' i]",
            "input[type='file'][id*='cover' i]",
        ],
        cover_path,
        "cover_letter_file",
    )
    cover_uploaded = bool(cover_upload)
    if cover_upload:
        cover_upload["source"] = "lever"
        filled.append(cover_upload)

    if not cover_uploaded:
        selector = fill_if_visible(
            page,
            ["textarea[name='comments' i]", "textarea[name*='cover' i]", "textarea[id*='cover' i]"],
            cover_letter,
        )
        if selector:
            filled.append({"field": "cover_letter_or_comments", "selector": selector, "source": "lever"})

    return {
        "filled": filled,
        "resumeUploaded": resume_uploaded,
        "coverUploaded": cover_uploaded,
    }


def fill_platform_fields(platform, page, profile, resume_path, cover_path, cover_letter):
    if platform == "ashby":
        return fill_ashby_fields(page, profile, resume_path, cover_path, cover_letter)
    if platform == "greenhouse":
        return fill_greenhouse_fields(page, profile, resume_path, cover_path, cover_letter)
    if platform == "lever":
        return fill_lever_fields(page, profile, resume_path, cover_path, cover_letter)
    return {"filled": [], "resumeUploaded": False, "coverUploaded": False}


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


def read_upload_document_text(path):
    if not path.exists():
        return ""
    text = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix.lower() != ".rtf":
        return markdown_to_plain_text(text)
    text = re.sub(r"{\\fonttbl.*?}", "", text, flags=re.DOTALL)
    text = re.sub(r"\\par[d]?", "\n", text)
    text = re.sub(r"\\u(-?\d+)\?", lambda match: chr(int(match.group(1)) % 65536), text)
    text = re.sub(r"\\'[0-9a-fA-F]{2}", "", text)
    text = re.sub(r"\\[a-zA-Z]+\d* ?", "", text)
    text = text.replace("{", "").replace("}", "").replace("\\", "")
    return markdown_to_plain_text(text)


def uploadable_document_path(path):
    if not path.exists() or not path.is_file() or path.suffix.lower() in {".pdf", ".doc", ".docx", ".odt", ".rtf"}:
        return path
    txt_path = path.with_suffix(".txt")
    rtf_path = path.with_suffix(".rtf")
    rtf_path.write_text(to_rtf(path.read_text(encoding="utf-8")), encoding="utf-8")
    if txt_path.exists():
        return rtf_path
    return rtf_path


def validation_blockers(page):
    blockers = []
    captcha_selectors = [
        "iframe[src*='recaptcha']",
        "iframe[src*='hcaptcha']",
        ".g-recaptcha",
        ".h-captcha",
        "textarea[name*='g-recaptcha' i]",
        "[data-sitekey]",
    ]
    for selector in captcha_selectors:
        try:
            if page.locator(selector).count():
                blockers.append({"type": "captcha_or_bot_check", "selector": selector})
                break
        except Exception:
            continue
    try:
        passwords = page.locator("input[type='password']").all()
        for password in passwords:
            if password.is_visible(timeout=300):
                blockers.append({"type": "login_required", "field": context_text(field_context(password))[:120]})
                break
    except Exception:
        pass
    return blockers


def validate_required_fields(page):
    try:
        return page.evaluate(
            """
            () => {
              const compact = (value) => String(value || "").replace(/\\s+/g, " ").trim();
              const visible = (el) => {
                const style = window.getComputedStyle(el);
                return style.visibility !== "hidden" && style.display !== "none" &&
                  (el.offsetWidth > 0 || el.offsetHeight > 0 || el.getClientRects().length > 0);
              };
              const pushLabel = (parts, value) => {
                const text = compact(value);
                if (text && text.length <= 220 && !parts.includes(text)) parts.push(text);
              };
              const labelFor = (el) => {
                const parts = [];
                if (el.labels) {
                  for (const label of Array.from(el.labels)) pushLabel(parts, label.innerText || label.textContent);
                }
                if (el.id) {
                  for (const label of Array.from(document.querySelectorAll(`label[for="${CSS.escape(el.id)}"]`))) {
                    pushLabel(parts, label.innerText || label.textContent);
                  }
                }
                const closestLabel = el.closest("label");
                if (closestLabel) pushLabel(parts, closestLabel.innerText || closestLabel.textContent);
                pushLabel(parts, el.getAttribute("aria-label"));
                pushLabel(parts, el.getAttribute("placeholder"));
                pushLabel(parts, el.getAttribute("name"));
                pushLabel(parts, el.id);
                return compact(parts.join(" ")) || "Unnamed field";
              };
              const isRequired = (el) => Boolean(
                el.required ||
                el.getAttribute("aria-required") === "true" ||
                el.closest("[aria-required='true'], .required")
              );
              const controls = Array.from(document.querySelectorAll("input, textarea, select"));
              const missing = [];
              const seenRadioGroups = new Set();

              for (const el of controls) {
                if (el.disabled || !visible(el) || !isRequired(el)) continue;
                const tag = el.tagName.toLowerCase();
                const type = (el.getAttribute("type") || "").toLowerCase();
                if (["hidden", "button", "submit", "reset"].includes(type)) continue;

                if (type === "file") {
                  if (!el.files || el.files.length === 0) {
                    missing.push({ field: labelFor(el), type: "file" });
                  }
                  continue;
                }
                if (type === "checkbox") {
                  if (!el.checked) missing.push({ field: labelFor(el), type: "checkbox" });
                  continue;
                }
                if (type === "radio") {
                  const group = el.name || el.id || labelFor(el);
                  if (seenRadioGroups.has(group)) continue;
                  seenRadioGroups.add(group);
                  const radios = controls.filter((candidate) =>
                    (candidate.getAttribute("type") || "").toLowerCase() === "radio" &&
                    (candidate.name || candidate.id || labelFor(candidate)) === group &&
                    !candidate.disabled &&
                    visible(candidate)
                  );
                  if (!radios.some((radio) => radio.checked)) {
                    missing.push({ field: radios.map(labelFor).join(" / "), type: "radio" });
                  }
                  continue;
                }
                if (tag === "select") {
                  if (!compact(el.value)) missing.push({ field: labelFor(el), type: "select" });
                  continue;
                }
                if (!compact(el.value)) {
                  missing.push({ field: labelFor(el), type: tag });
                }
              }
              return missing;
            }
            """
        )
    except Exception as exc:
        return [{"field": "validation", "type": "error", "reason": str(exc)[:160]}]


def visible_submit_buttons(page):
    try:
        return page.evaluate(
            """
            () => {
              const compact = (value) => String(value || "").replace(/\\s+/g, " ").trim();
              const visible = (el) => {
                const style = window.getComputedStyle(el);
                return !el.disabled && style.visibility !== "hidden" && style.display !== "none" &&
                  (el.offsetWidth > 0 || el.offsetHeight > 0 || el.getClientRects().length > 0);
              };
              const candidates = Array.from(document.querySelectorAll("button, input[type='submit'], input[type='button'], a[role='button']"));
              return candidates
                .filter(visible)
                .map((el) => compact(el.innerText || el.value || el.getAttribute("aria-label") || el.textContent))
                .filter((text) => /submit|send application|apply|complete|finish/i.test(text))
                .slice(0, 5);
            }
            """
        )
    except Exception:
        return []


def validate_form(page):
    blockers = validation_blockers(page)
    missing_required = validate_required_fields(page)
    submit_buttons = visible_submit_buttons(page)
    return {
        "readyToSubmit": not blockers and not missing_required,
        "missingRequired": missing_required,
        "blockers": blockers,
        "submitButtons": submit_buttons,
        "pageUrl": page.url,
    }


def capture_review_screenshot(page, application_id):
    path = ROOT / "outputs" / f"autofill-{application_id:04d}.png"
    try:
        page.screenshot(path=str(path), full_page=True, timeout=10000)
        return {
            "path": str(path.relative_to(ROOT)),
            "error": "",
        }
    except Exception as exc:
        return {
            "path": "",
            "error": str(exc)[:180],
        }


def main():
    parser = argparse.ArgumentParser(description="Assisted job form autofill for Apply Support MVP.")
    parser.add_argument("application_id", type=int)
    parser.add_argument("--headless", action="store_true")
    args = parser.parse_args()

    app = load_application(args.application_id)
    if not app.get("job_url"):
        raise SystemExit("This application does not have a job URL.")

    saved_profile = load_saved_profile()
    facts = parse_user_facts(app.get("user_facts"))
    extracted = extract_profile_from_text(app.get("base_resume", ""))
    candidate_name = app.get("candidate_name") or profile_value(facts, saved_profile, extracted, "name")
    first_name, last_name = first_last_name(candidate_name)
    profile = {
        "name": candidate_name,
        "first_name": first_name,
        "last_name": last_name,
        "email": profile_value(facts, saved_profile, extracted, "email"),
        "phone": profile_value(facts, saved_profile, extracted, "phone"),
        "linkedin": profile_value(facts, saved_profile, extracted, "linkedin"),
        "github": profile_value(facts, saved_profile, extracted, "github"),
        "portfolio": profile_value(facts, saved_profile, extracted, "portfolio"),
        "location": profile_value(facts, saved_profile, extracted, "location"),
    }
    for source in [saved_profile, facts]:
        for key, value in source.items():
            if key not in profile and clean_profile_value(value):
                profile[key] = value
    resume_text = markdown_to_plain_text(app.get("base_resume", ""))
    resume_path = uploadable_document_path(ROOT / (app.get("output_resume_path") or ""))
    cover_path = ROOT / (app.get("output_cover_letter_path") or "")
    cover_upload_path = uploadable_document_path(cover_path)
    cover_letter = read_upload_document_text(cover_path)

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise SystemExit("Install Playwright first: pip install playwright && playwright install chromium")

    with sync_playwright() as playwright:
        launch_options = {"headless": args.headless}
        browser_path = find_browser_executable()
        if browser_path:
            launch_options["executable_path"] = browser_path
        browser = playwright.chromium.launch(**launch_options)
        page = browser.new_page()
        page.goto(normalize_application_url(app["job_url"]), wait_until="domcontentloaded", timeout=45000)
        try:
            page.wait_for_load_state("networkidle", timeout=10000)
        except Exception:
            pass
        apply_clicks = click_initial_apply_button(page)
        try:
            page.wait_for_selector("input, textarea, [contenteditable='true']", timeout=20000)
        except Exception:
            pass

        platform = detect_platform(page.url or app["job_url"])
        filled = []
        resume_uploaded = False
        cover_uploaded = False
        platform_result = fill_platform_fields(platform, page, profile, resume_path, cover_upload_path, cover_letter)
        filled.extend(platform_result["filled"])
        resume_uploaded = platform_result["resumeUploaded"]
        cover_uploaded = platform_result["coverUploaded"]

        field_map = [
            ("full_name", ["input[name='name' i]", "input[id='name' i]", "input[name*='full_name' i]", "input[id*='full_name' i]", "input[autocomplete='name' i]"], candidate_name),
            ("first_name", ["input[name*='first' i]", "input[id*='first' i]"], first_name),
            ("last_name", ["input[name*='last' i]", "input[id*='last' i]"], last_name),
            ("email", ["input[type='email']", "input[name*='email' i]", "input[autocomplete='email' i]"], profile.get("email", "")),
            ("phone", ["input[type='tel']", "input[name*='phone' i]", "input[autocomplete='tel' i]"], profile.get("phone", "")),
            ("linkedin", ["input[name*='linkedin' i]", "input[id*='linkedin' i]"], profile.get("linkedin", "")),
            ("github", ["input[name*='github' i]", "input[id*='github' i]"], profile.get("github", "")),
            ("portfolio", ["input[name*='portfolio' i]", "input[id*='portfolio' i]", "input[name*='website' i]", "input[id*='website' i]"], profile.get("portfolio", "")),
        ]
        for name, selectors, value in field_map:
            selector = fill_if_visible(page, selectors, value)
            if not selector:
                label_options = {
                    "full_name": ["Name", "Full name", "Full legal name"],
                    "first_name": ["First name", "Given name"],
                    "last_name": ["Last name", "Family name", "Surname"],
                    "email": ["Email", "Email address"],
                    "phone": ["Phone", "Phone number"],
                    "linkedin": ["LinkedIn", "LinkedIn URL", "LinkedIn profile"],
                    "github": ["GitHub", "Github URL", "GitHub profile"],
                    "portfolio": ["Portfolio", "Website", "Personal website"],
                }.get(name, [])
                selector = fill_by_label(page, label_options, value)
            if selector:
                filled.append({"field": name, "selector": selector})

        if not resume_uploaded:
            upload = set_file_input(
                page,
                ["input[type='file'][name*='resume' i]", "input[type='file'][id*='resume' i]", "input[type='file']"],
                resume_path,
                "resume",
            )
            if upload:
                filled.append(upload)
                resume_uploaded = True

        if not cover_uploaded:
            upload = set_file_input(
                page,
                ["input[type='file'][name*='cover' i]", "input[type='file'][id*='cover' i]"],
                cover_upload_path,
                "cover_letter_file",
            )
            if upload:
                filled.append(upload)
                cover_uploaded = True

        if not cover_uploaded:
            cover_selector = fill_if_visible(
                page,
                ["textarea[name*='cover' i]", "textarea[id*='cover' i]"],
                cover_letter,
            )
            if cover_selector:
                filled.append({"field": "cover_letter", "selector": cover_selector})

        more_text, skipped_text = fill_remaining_text_fields(page, profile, resume_text, cover_letter)
        more_selects, skipped_selects = fill_selects(page, profile)
        more_radios, skipped_radios = fill_radio_groups(page, profile)
        more_checks, skipped_checks = check_safe_checkboxes(page)
        filled.extend(
            [
                *[{"field": item["field"], "value": item["value"], "source": "optional_text"} for item in more_text],
                *[{"field": item["field"], "value": item["value"], "source": "select"} for item in more_selects],
                *[{"field": item["field"], "value": item["value"], "source": "radio"} for item in more_radios],
                *[{"field": item["field"], "value": item["value"], "source": "checkbox"} for item in more_checks],
            ]
        )
        skipped = [*skipped_text, *skipped_selects, *skipped_radios, *skipped_checks]
        validation = validate_form(page)
        screenshot = capture_review_screenshot(page, args.application_id)
        if validation["blockers"]:
            final_status = "blocked"
        elif validation["readyToSubmit"]:
            final_status = "ready_to_submit"
        else:
            final_status = "needs_manual_review"
        update_application_status(args.application_id, final_status, needs_user_review=final_status != "ready_to_submit")

        print(
            json.dumps(
                {
                    "platform": platform,
                    "applyClicks": apply_clicks,
                    "filled": filled,
                    "skipped": skipped,
                    "validation": validation,
                    "screenshotPath": screenshot["path"],
                    "screenshotError": screenshot["error"],
                    "status": final_status,
                },
                indent=2,
            ),
            flush=True,
        )
        print("Autofill attempt complete. Review the page manually before submitting.", flush=True)
        if args.headless:
            browser.close()
            return

        print("Close the browser window when you are finished.", flush=True)
        while not page.is_closed():
            time.sleep(1)
        try:
            browser.close()
        except Exception:
            pass


if __name__ == "__main__":
    try:
        main()
    except Exception:
        if len(sys.argv) > 1 and str(sys.argv[1]).isdigit():
            update_application_status(int(sys.argv[1]), "autofill_failed", needs_user_review=True)
        raise
