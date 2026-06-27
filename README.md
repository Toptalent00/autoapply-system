# Apply Support MVP

Local MVP for an auto-apply workflow with Ollama resume preparation, Playwright browser autofill, and application tracking.

## What It Does

- Starts an application from a job URL, profile facts, resume, and job description.
- Fetches job title, company, application URL, and job description from a job link.
- Optionally tailors the resume with Ollama model `gpt-oss:120b-cloud`.
- Rejects placeholder AI output such as `Full paragraph as above` or `See Skills section`, retries once, and blocks saving if the repaired output is still incomplete.
- Launches a Playwright browser, clicks the initial apply button when needed, and fills common application fields.
- Uses optional saved profile facts from `data/profile.json` for stable answers such as contact links, availability, work authorization, and sponsorship.
- Validates the filled form before final submit and marks it as `ready_to_submit`, `needs_manual_review`, or `blocked`.
- Saves a post-autofill screenshot so the filled form can be reviewed visually from the dashboard.
- Detects common ATS platforms and runs platform adapters before generic autofill. Current adapters: Ashby, Greenhouse, and Lever.
- Saves each application in SQLite and writes resume/cover letter files into `outputs/`.
- Tracks statuses such as `draft`, `ready_for_review`, `autofill_started`, `ready_to_submit`, `needs_manual_review`, `blocked`, and `applied`.

## Run

```powershell
python app.py
```

Open:

```text
http://127.0.0.1:8000
```

## Use

1. Paste your resume.
2. Paste one or more job URLs, one per line.
3. Click `Start Auto Apply`.
4. The service fetches job details from each URL, tailors the resume, opens the apply page, clicks the initial apply button when needed, and fills common fields.
5. Review the `Autofill Review` panel for missing fields, blockers, and skipped safe-answer fields.
6. Add missing answers once and click `Save Answers`; the profile is updated for future applications.
7. Click `Regenerate Resume` on an application if the AI resume needs to be recreated without making a duplicate application.
8. Download the generated resume, cover letter, or AI JSON from the selected application when needed.
9. Re-run autofill when needed, review each browser form manually before submitting, then mark applications as `applied`.

## Ollama Setup

The configured model is:

```text
gpt-oss:120b-cloud
```

The app treats this as a cloud/routable Ollama model by default, so it does not require the model to appear in `ollama list`.

Only install it locally if you intentionally want local-model enforcement:

```powershell
ollama pull gpt-oss:120b-cloud
```

To require the model to exist locally before requests are sent:

```powershell
$env:OLLAMA_REQUIRE_LOCAL_MODEL="true"
python app.py
```

If the model name should be different, set:

```powershell
$env:OLLAMA_MODEL="your-model-name"
python app.py
```

## Browser Setup

The autofill service uses installed Chrome or Edge when available. To force a browser path:

```powershell
$env:AUTO_APPLY_BROWSER_PATH="C:\Program Files\Google\Chrome\Application\chrome.exe"
python app.py
```

## Saved Profile

The UI only needs your resume and job URLs. For repeated applications, save confirmed profile facts in the `Saved Profile` panel or click `Create From Resume` after pasting your resume.

If no saved profile exists yet, `Start Auto Apply` also creates `data/profile.json` from the pasted resume before launching the first application.

You can also create the profile file manually:

```powershell
Copy-Item data\profile.example.json data\profile.json
notepad data\profile.json
```

The resume extractor saves profile JSON with fields such as `name`, `email`, `phone`, `location`, `linkedin`, `github`, `portfolio`, `skills`, and explicit work authorization or sponsorship answers when they appear in the resume. The autofill helper uses the saved profile first for stable values, then falls back to contact details extracted from the pasted resume. New applications also use the saved profile as confirmed user facts when no per-request facts are provided. Sensitive answers such as work authorization, sponsorship, and salary are only filled when they are explicitly present in the profile or request facts.

## API

Health:

```http
GET /api/health
```

Profile:

```http
GET /api/profile
POST /api/profile
POST /api/profile/from-resume
POST /api/profile/answers
```

Update resume:

```http
POST /api/resume/update
```

Start auto apply:

```http
POST /api/auto-apply/start
```

Extract job details:

```http
POST /api/jobs/extract
```

Request:

```json
{
  "candidateName": "Alex Morgan",
  "company": "Northstar Commerce",
  "jobTitle": "Senior Software Engineer",
  "jobUrl": "https://example.com/jobs/senior-software-engineer",
  "userFacts": "{\"email\":\"alex@example.com\",\"skills\":[\"Python\",\"React\"]}",
  "baseResume": "Resume text...",
  "jobDescription": "Job description...",
  "tailorResume": true,
  "mode": "safe"
}
```

Tracker:

```http
GET /api/applications
GET /api/applications/{id}
POST /api/applications/{id}/status
POST /api/applications/{id}/resume/regenerate
GET /api/applications/{id}/autofill-data
GET /api/applications/{id}/autofill-result
GET /api/applications/{id}/outputs/resume
GET /api/applications/{id}/outputs/cover-letter
GET /api/applications/{id}/outputs/result
GET /api/applications/{id}/outputs/screenshot
```

## Assisted Autofill

Install Playwright if it is missing:

```powershell
pip install playwright
```

If Chrome or Edge is not installed, install Playwright's Chromium runtime:

```powershell
python -m playwright install chromium
```

Run:

```powershell
python autofill/playwright_autofill.py 1
```

The helper opens the job URL, fills common fields where possible, uploads the generated resume file, and stays open for manual review. It does not bypass CAPTCHA, login, 2FA, or anti-bot systems.

The autofill helper detects the apply platform from the loaded URL. Ashby, Greenhouse, and Lever get a platform-specific pass for contact fields, profile URLs, resume upload, and cover letter/comment fields before the generic field filler runs.

Generated resume and cover-letter upload files are saved as `.rtf`. Open them with Word, WordPad, or another rich-text editor; opening an `.rtf` in a plain text editor will show raw `{\rtf...}` markup.

After filling, the helper writes a validation block into `outputs/autofill-####.log` and updates the application status:

- `ready_to_submit`: required visible fields are filled and no login/CAPTCHA blocker was detected.
- `needs_manual_review`: required fields still need safe human input.
- `blocked`: the page appears to require login, CAPTCHA, or another blocker.

The dashboard reads that log through `GET /api/applications/{id}/autofill-result`. Missing answers saved from the review panel are stored in `data/profile.json` under both reusable profile keys and `field_answers`, so similar future fields can be filled automatically.

The helper also writes `outputs/autofill-####.png` after filling. The review panel shows it inline when available.

## MVP Boundary

This project intentionally keeps final submission approval-first. Full automatic submission should only be enabled after stronger site-specific validation, user approval rules, and compliance checks are added.
