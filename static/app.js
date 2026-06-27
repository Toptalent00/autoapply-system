const state = {
  currentApplicationId: null,
  lastResult: null,
  profileExample: {},
  profileExists: false,
  autofillPollTimer: null,
  lastAutofillReview: null,
};

const $ = (selector) => document.querySelector(selector);

function showToast(message) {
  const toast = $("#toast");
  toast.textContent = message;
  toast.classList.remove("hidden");
  window.clearTimeout(showToast.timer);
  showToast.timer = window.setTimeout(() => toast.classList.add("hidden"), 5200);
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const details = data.details ? ` ${JSON.stringify(data.details)}` : "";
    throw new Error(`${data.error || "Request failed."}${details}`);
  }
  return data;
}

async function checkHealth() {
  const pill = $("#ollamaStatus");
  try {
    const health = await api("/api/health");
    pill.classList.remove("ok", "warn", "error");
    if (health.ok && health.modelAvailable) {
      pill.textContent = `Ollama ready: ${health.configuredModel}`;
      pill.classList.add("ok");
    } else if (health.ok && health.cloudModelAllowed) {
      pill.textContent = `Cloud model configured: ${health.configuredModel}`;
      pill.classList.add("ok");
    } else if (health.ok) {
      pill.textContent = `Model missing: ${health.configuredModel}`;
      pill.classList.add("warn");
    } else {
      pill.textContent = "Ollama offline";
      pill.classList.add("error");
    }
  } catch (error) {
    pill.textContent = "Ollama check failed";
    pill.classList.add("error");
  }
}

function prettyJson(value) {
  return JSON.stringify(value || {}, null, 2);
}

async function loadProfile() {
  const status = $("#profileStatus");
  try {
    const data = await api("/api/profile");
    state.profileExample = data.example || {};
    state.profileExists = Boolean(data.exists);
    $("#profileJson").value = prettyJson(data.exists ? data.profile : state.profileExample);
    status.textContent = data.exists ? "Saved" : "No saved profile";
  } catch (error) {
    status.textContent = "Profile load failed";
    showToast(error.message);
  }
}

function loadProfileExample() {
  $("#profileJson").value = prettyJson(state.profileExample);
  $("#profileStatus").textContent = "Example loaded";
}

async function saveProfile() {
  const button = $("#saveProfileButton");
  const status = $("#profileStatus");
  const raw = $("#profileJson").value.trim();
  if (!raw) {
    showToast("Paste profile JSON first.");
    return;
  }

  let profile;
  try {
    profile = JSON.parse(raw);
  } catch (error) {
    showToast(`Profile JSON is invalid: ${error.message}`);
    status.textContent = "Invalid JSON";
    return;
  }
  if (!profile || Array.isArray(profile) || typeof profile !== "object") {
    showToast("Profile must be a JSON object.");
    status.textContent = "Invalid profile";
    return;
  }

  button.disabled = true;
  button.textContent = "Saving...";
  try {
    const data = await api("/api/profile", {
      method: "POST",
      body: JSON.stringify({ profile }),
    });
    $("#profileJson").value = prettyJson(data.profile);
    status.textContent = "Saved";
    state.profileExists = true;
    showToast(data.message || "Profile saved.");
  } catch (error) {
    status.textContent = "Save failed";
    showToast(error.message);
  } finally {
    button.disabled = false;
    button.textContent = "Save Profile";
  }
}

async function createProfileFromResume(options = {}) {
  const silent = Boolean(options.silent);
  const button = $("#createProfileFromResumeButton");
  const status = $("#profileStatus");
  const resume = $("#baseResume").value.trim();
  if (!resume) {
    const error = new Error("Paste your resume first.");
    if (!silent) showToast(error.message);
    throw error;
  }

  if (!silent) {
    button.disabled = true;
    button.textContent = "Creating...";
  }
  try {
    const data = await api("/api/profile/from-resume", {
      method: "POST",
      body: JSON.stringify({ baseResume: resume }),
    });
    $("#profileJson").value = prettyJson(data.profile);
    status.textContent = "Saved from resume";
    state.profileExists = true;
    if (!silent) showToast(data.message || "Profile created from resume.");
    return data;
  } catch (error) {
    status.textContent = "Create failed";
    if (!silent) showToast(error.message);
    throw error;
  } finally {
    if (!silent) {
      button.disabled = false;
      button.textContent = "Create From Resume";
    }
  }
}

function parseJobUrls(value) {
  const matches = value.match(/https?:\/\/[^\s,]+/gi);
  if (matches?.length) {
    return [...new Set(matches.map((url) => url.trim().replace(/[).,;]+$/, "")))];
  }
  return [
    ...new Set(
      value
        .split(/\r?\n/)
        .map((line) => line.trim())
        .filter(Boolean),
    ),
  ];
}

function appResult(application, result = null) {
  return {
    updatedResume: result?.updatedResume || application.updated_resume || "",
    coverLetter: result?.coverLetter || application.cover_letter || "",
    changeSummary: result?.changeSummary || application.change_summary || [],
    warnings: result?.warnings || application.warnings || [],
    keywordsAdded: result?.keywordsAdded || application.keywords || [],
    missingSkills: result?.missingSkills || application.missing_skills || [],
    matchScore: result?.matchScore ?? application.match_score ?? 0,
    needsUserReview: result?.needsUserReview ?? application.needs_user_review ?? true,
  };
}

function setDownloadLink(selector, href, enabled) {
  const link = $(selector);
  link.href = enabled ? href : "#";
  link.classList.toggle("hidden", !enabled);
}

function updateOutputActions(application, view) {
  const id = application?.id;
  setDownloadLink(
    "#resumeDownloadLink",
    `/api/applications/${id}/outputs/resume`,
    Boolean(id && application.output_resume_path),
  );
  setDownloadLink(
    "#coverDownloadLink",
    `/api/applications/${id}/outputs/cover-letter`,
    Boolean(id && application.output_cover_letter_path),
  );
  setDownloadLink(
    "#resultDownloadLink",
    `/api/applications/${id}/outputs/result`,
    Boolean(id && application.output_result_path),
  );
  $("#copyResumeButton").disabled = !view.updatedResume;
  $("#copyCoverButton").disabled = !view.coverLetter;
}

async function copyText(value, label) {
  const text = String(value || "");
  if (!text) {
    showToast(`${label} is empty.`);
    return;
  }
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
    } else {
      const textarea = document.createElement("textarea");
      textarea.value = text;
      textarea.style.position = "fixed";
      textarea.style.opacity = "0";
      document.body.appendChild(textarea);
      textarea.select();
      document.execCommand("copy");
      textarea.remove();
    }
    showToast(`${label} copied.`);
  } catch (error) {
    showToast(`Copy failed: ${error.message}`);
  }
}

function stopAutofillPolling() {
  if (state.autofillPollTimer) {
    window.clearInterval(state.autofillPollTimer);
    state.autofillPollTimer = null;
  }
}

function suggestProfileKey(field) {
  const text = String(field || "").toLowerCase();
  const mappings = [
    ["requires_sponsorship", ["sponsor", "sponsorship"]],
    ["work_authorized", ["authorized", "authorization", "eligible to work", "work permit"]],
    ["desired_salary", ["salary", "compensation", "expected pay", "pay range"]],
    ["availability", ["notice period", "start date", "available", "availability"]],
    ["willing_to_relocate", ["relocate", "relocation"]],
    ["remote_ok", ["remote"]],
    ["linkedin", ["linkedin"]],
    ["github", ["github"]],
    ["portfolio", ["portfolio", "personal website", "website"]],
    ["phone", ["phone", "mobile"]],
    ["email", ["email", "e-mail"]],
    ["location", ["location", "address", "city", "country"]],
  ];
  for (const [key, terms] of mappings) {
    if (terms.some((term) => text.includes(term))) return key;
  }
  return (
    text
      .replace(/[^a-z0-9]+/g, "_")
      .replace(/^_+|_+$/g, "")
      .slice(0, 60) || "manual_answer"
  );
}

function reviewNotice(message, type = "") {
  const item = document.createElement("div");
  item.className = `notice ${type}`;
  item.textContent = message;
  return item;
}

function answerCandidateKey(item) {
  return `${item.type || "field"}:${item.field || ""}:${item.reason || ""}`;
}

function renderAutofillReview(data) {
  const panel = $("#autofillReview");
  const summary = $("#autofillReviewSummary");
  const blockers = $("#blockerList");
  const answers = $("#answerList");
  const skipped = $("#skippedList");
  const saveButton = $("#saveReviewAnswersButton");
  const screenshotLink = $("#screenshotLink");
  const screenshotPreview = $("#screenshotPreview");

  panel.classList.remove("hidden");
  summary.innerHTML = "";
  blockers.innerHTML = "";
  answers.innerHTML = "";
  skipped.innerHTML = "";
  saveButton.classList.add("hidden");
  screenshotLink.classList.add("hidden");
  screenshotPreview.classList.add("hidden");
  screenshotLink.href = "#";
  screenshotPreview.removeAttribute("src");
  state.lastAutofillReview = data || null;

  if (!data) {
    summary.appendChild(reviewNotice("No autofill review loaded yet."));
    return;
  }
  if (!data.ready) {
    summary.appendChild(reviewNotice(data.message || "Waiting for autofill result."));
    if (data.errorLog) summary.appendChild(reviewNotice(data.errorLog));
    return;
  }

  const validation = data.validation || {};
  const missing = Array.isArray(data.missingRequired) ? data.missingRequired : [];
  const blockerItems = Array.isArray(data.blockers) ? data.blockers : [];
  const skippedItems = Array.isArray(data.skipped) ? data.skipped : [];
  const filledItems = Array.isArray(data.filled) ? data.filled : [];
  const fillCount = filledItems.length;
  const platform = data.platform || data.result?.platform || "generic";
  const platformFillCount = filledItems.filter((item) => item.source === platform).length;
  const platformText = platformFillCount
    ? `${platform} adapter filled ${platformFillCount} fields.`
    : `${platform} platform detected.`;
  if (data.screenshotUrl) {
    const screenshotUrl = `${data.screenshotUrl}?t=${Date.now()}`;
    screenshotLink.href = screenshotUrl;
    screenshotPreview.src = screenshotUrl;
    screenshotLink.classList.remove("hidden");
    screenshotPreview.classList.remove("hidden");
  }

  if (validation.readyToSubmit) {
    summary.appendChild(reviewNotice(`Ready to submit. Filled ${fillCount} fields. ${platformText}`, "ok-notice"));
  } else {
    summary.appendChild(reviewNotice(`Needs review. Filled ${fillCount} fields; ${missing.length} required fields need attention. ${platformText}`));
  }

  blockerItems.forEach((item) => {
    const row = document.createElement("div");
    row.className = "review-row";
    row.innerHTML = `<strong>${escapeHtml(item.type || "Blocker")}</strong><span>${escapeHtml(item.field || item.selector || "")}</span>`;
    blockers.appendChild(row);
  });

  const answerCandidates = [...missing];
  const seen = new Set(answerCandidates.map(answerCandidateKey));
  skippedItems
    .filter((item) => /no safe|no safe option|no safe radio/i.test(item.reason || ""))
    .forEach((item) => {
      const candidate = { field: item.field || "Unknown field", type: "skipped", reason: item.reason || "" };
      const key = answerCandidateKey(candidate);
      if (!seen.has(key)) {
        seen.add(key);
        answerCandidates.push(candidate);
      }
    });

  answerCandidates.forEach((item) => {
    const field = item.field || "Unknown field";
    const row = document.createElement("div");
    row.className = "answer-row";
    row.dataset.field = field;
    row.innerHTML = `
      <div>
        <strong>${escapeHtml(field)}</strong>
        <span>${escapeHtml(item.type || item.reason || "manual answer")}</span>
      </div>
      <input data-answer-key value="${escapeHtml(suggestProfileKey(field))}" spellcheck="false">
      <input data-answer-value placeholder="Answer" spellcheck="true">
    `;
    answers.appendChild(row);
  });

  skippedItems
    .filter((item) => !/no safe|no safe option|no safe radio/i.test(item.reason || ""))
    .slice(0, 12)
    .forEach((item) => {
      const row = document.createElement("div");
      row.className = "review-row";
      row.innerHTML = `<strong>${escapeHtml(item.field || "Skipped field")}</strong><span>${escapeHtml(item.reason || "")}</span>`;
      skipped.appendChild(row);
    });

  if (answerCandidates.length) {
    saveButton.classList.remove("hidden");
  }
}

async function loadAutofillReview(id, options = {}) {
  if (!id) return null;
  try {
    const data = await api(`/api/applications/${id}/autofill-result`);
    if (state.currentApplicationId === id) renderAutofillReview(data);
    if (data.ready && options.refreshTracker !== false) {
      await refreshTracker();
    }
    return data;
  } catch (error) {
    renderAutofillReview({ ready: false, message: error.message });
    return null;
  }
}

function pollAutofillReview(id) {
  stopAutofillPolling();
  let attempts = 0;
  state.autofillPollTimer = window.setInterval(async () => {
    attempts += 1;
    const data = await loadAutofillReview(id, { refreshTracker: attempts % 3 === 0 });
    if (data?.ready || attempts >= 45 || state.currentApplicationId !== id) {
      stopAutofillPolling();
    }
  }, 2000);
}

async function saveReviewAnswers() {
  if (!state.currentApplicationId) {
    showToast("No application selected.");
    return;
  }
  const rows = Array.from(document.querySelectorAll("#answerList .answer-row"));
  const answers = rows
    .map((row) => ({
      field: row.dataset.field || "",
      key: row.querySelector("[data-answer-key]")?.value.trim() || "",
      value: row.querySelector("[data-answer-value]")?.value.trim() || "",
    }))
    .filter((item) => item.value);

  if (!answers.length) {
    showToast("Add at least one answer.");
    return;
  }

  const button = $("#saveReviewAnswersButton");
  button.disabled = true;
  button.textContent = "Saving...";
  try {
    const data = await api("/api/profile/answers", {
      method: "POST",
      body: JSON.stringify({ applicationId: state.currentApplicationId, answers }),
    });
    $("#profileJson").value = prettyJson(data.profile);
    $("#profileStatus").textContent = "Saved";
    state.profileExists = true;
    showToast(data.message || "Answers saved.");
  } catch (error) {
    showToast(error.message);
  } finally {
    button.disabled = false;
    button.textContent = "Save Answers";
  }
}

function renderResult(application, result = null, autofill = null) {
  const view = appResult(application, result);
  state.currentApplicationId = application.id;
  state.lastResult = view;

  $("#resultPanel").classList.remove("hidden");
  renderAutofillReview(null);
  $("#matchScore").textContent = `Match ${view.matchScore || 0}%`;
  $("#reviewFlag").textContent = application.status || (view.needsUserReview ? "Needs Review" : "Ready");
  $("#resumeOutput").textContent = view.updatedResume;
  $("#coverOutput").textContent = view.coverLetter;
  $("#changesOutput").textContent = view.changeSummary.join("\n");
  updateOutputActions(application, view);

  const autofillStatus = $("#autofillStatus");
  autofillStatus.innerHTML = "";
  if (autofill?.message) {
    const item = document.createElement("div");
    item.className = "notice ok-notice";
    item.textContent = `${autofill.message} PID: ${autofill.pid}`;
    autofillStatus.appendChild(item);
    pollAutofillReview(application.id);
  } else {
    loadAutofillReview(application.id, { refreshTracker: false });
  }

  const warnings = $("#warnings");
  warnings.innerHTML = "";
  [...view.warnings, ...view.missingSkills.map((skill) => `Missing skill: ${skill}`)]
    .filter(Boolean)
    .forEach((warning) => {
      const item = document.createElement("div");
      item.className = "notice";
      item.textContent = warning;
      warnings.appendChild(item);
    });

  const keywords = $("#keywords");
  keywords.innerHTML = "";
  view.keywordsAdded.forEach((keyword) => {
    const chip = document.createElement("span");
    chip.className = "chip";
    chip.textContent = keyword;
    keywords.appendChild(chip);
  });
}

function addBatchStatus(message, type = "") {
  const item = document.createElement("div");
  item.className = `notice ${type}`;
  item.textContent = message;
  $("#batchStatus").prepend(item);
}

function renderTracker(applications) {
  const list = $("#trackerList");
  list.innerHTML = "";
  if (!applications.length) {
    const empty = document.createElement("div");
    empty.className = "tracker-meta";
    empty.textContent = "No applications yet.";
    list.appendChild(empty);
    return;
  }

  applications.forEach((app) => {
    const item = document.createElement("div");
    item.className = "tracker-item";
    item.innerHTML = `
      <strong>${escapeHtml(app.job_title)} - ${escapeHtml(app.company)}</strong>
      <div class="tracker-status">
        <span class="tracker-meta">${escapeHtml(app.status)} - ${escapeHtml(app.mode)}</span>
        <span class="score">${app.match_score ?? 0}%</span>
      </div>
      <div class="tracker-meta">${escapeHtml(app.created_at || "")}</div>
    `;
    item.addEventListener("click", () => loadApplication(app.id));
    list.appendChild(item);
  });
}

async function refreshTracker() {
  const data = await api("/api/applications");
  renderTracker(data.applications || []);
}

async function loadApplication(id) {
  const data = await api(`/api/applications/${id}`);
  renderResult(data.application);
}

async function startAutoApplyBatch(event) {
  event.preventDefault();
  const resume = $("#baseResume").value.trim();
  const urls = parseJobUrls($("#jobUrlList").value);
  if (!resume) {
    showToast("Paste your resume first.");
    return;
  }
  if (!urls.length) {
    showToast("Paste at least one job URL.");
    return;
  }

  const button = $("#startApplyButton");
  button.disabled = true;
  button.textContent = "Starting...";
  $("#batchStatus").innerHTML = "";

  if (!state.profileExists) {
    try {
      const data = await createProfileFromResume({ silent: true });
      const label = data.profile.name || data.profile.email || "candidate profile";
      addBatchStatus(`Saved profile from resume: ${label}`, "ok-notice");
    } catch (error) {
      addBatchStatus(`Profile was not saved from resume: ${error.message}`);
    }
  }

  let successCount = 0;
  for (let index = 0; index < urls.length; index += 1) {
    const jobUrl = urls[index];
    addBatchStatus(`Starting ${index + 1}/${urls.length}: ${jobUrl}`, "ok-notice");
    try {
      const data = await api("/api/auto-apply/start", {
        method: "POST",
        body: JSON.stringify({
          baseResume: resume,
          jobUrl,
          tailorResume: true,
          mode: "safe",
        }),
      });
      successCount += 1;
      renderResult(data.application, data.result, data.autofill);
      pollAutofillReview(data.application.id);
      addBatchStatus(`Started: ${data.application.job_title} - ${data.application.company}`, "ok-notice");
      await refreshTracker();
    } catch (error) {
      addBatchStatus(`Failed: ${jobUrl} - ${error.message}`);
    }
  }

  button.disabled = false;
  button.textContent = "Start Auto Apply";
  showToast(`Started ${successCount}/${urls.length} applications.`);
}

async function startAutofillSelected() {
  if (!state.currentApplicationId) {
    showToast("No application selected.");
    return;
  }
  const button = $("#autofillSelectedButton");
  button.disabled = true;
  button.textContent = "Starting...";
  try {
    const data = await api("/api/auto-apply/start", {
      method: "POST",
      body: JSON.stringify({ applicationId: state.currentApplicationId }),
    });
    renderResult(data.application, data.result, data.autofill);
    pollAutofillReview(data.application.id);
    await refreshTracker();
    showToast("Browser autofill started.");
  } catch (error) {
    showToast(error.message);
  } finally {
    button.disabled = false;
    button.textContent = "Autofill Selected";
  }
}

async function regenerateResumeSelected() {
  if (!state.currentApplicationId) {
    showToast("No application selected.");
    return;
  }
  const button = $("#regenerateResumeButton");
  button.disabled = true;
  button.textContent = "Regenerating...";
  try {
    const data = await api(`/api/applications/${state.currentApplicationId}/resume/regenerate`, {
      method: "POST",
      body: JSON.stringify({}),
    });
    renderResult(data.application, data.result);
    await refreshTracker();
    showToast(data.message || "Resume regenerated.");
  } catch (error) {
    showToast(error.message);
  } finally {
    button.disabled = false;
    button.textContent = "Regenerate Resume";
  }
}

async function setStatus(status) {
  if (!state.currentApplicationId) {
    showToast("No application selected.");
    return;
  }
  const data = await api(`/api/applications/${state.currentApplicationId}/status`, {
    method: "POST",
    body: JSON.stringify({ status }),
  });
  renderResult(data.application);
  showToast(`Status updated: ${status}`);
  await refreshTracker();
}

function escapeHtml(value) {
  return String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function loadExample() {
  $("#baseResume").value = `Alex Morgan
Senior Software Engineer
Remote, United States | +1 555 010 0199 | alex@example.com | https://github.com/alexmorgan

Professional Summary
Software engineer with experience building backend services, APIs, and customer-facing web applications.

Work Experience
Senior Software Engineer, BrightCart Systems, 2022-Present
Built Python APIs and React features for commerce operations.
Improved PostgreSQL queries and fixed production issues.

Skills
Python, JavaScript, React, Node.js, PostgreSQL, Docker, AWS`;
  $("#jobUrlList").value = `${window.location.origin}/demo/job`;
}

document.querySelectorAll(".tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((item) => item.classList.remove("active"));
    document.querySelectorAll(".output").forEach((item) => item.classList.remove("active"));
    tab.classList.add("active");
    $(`#${tab.dataset.tab}Output`).classList.add("active");
  });
});

$("#batchForm").addEventListener("submit", startAutoApplyBatch);
$("#regenerateResumeButton").addEventListener("click", regenerateResumeSelected);
$("#autofillSelectedButton").addEventListener("click", startAutofillSelected);
$("#appliedButton").addEventListener("click", () => setStatus("applied"));
$("#copyResumeButton").addEventListener("click", () => copyText(state.lastResult?.updatedResume, "Resume text"));
$("#copyCoverButton").addEventListener("click", () => copyText(state.lastResult?.coverLetter, "Cover letter text"));
$("#refreshButton").addEventListener("click", refreshTracker);
$("#loadExampleButton").addEventListener("click", loadExample);
$("#saveProfileButton").addEventListener("click", saveProfile);
$("#createProfileFromResumeButton").addEventListener("click", () => createProfileFromResume());
$("#loadProfileExampleButton").addEventListener("click", loadProfileExample);
$("#refreshAutofillReviewButton").addEventListener("click", () => loadAutofillReview(state.currentApplicationId));
$("#saveReviewAnswersButton").addEventListener("click", saveReviewAnswers);

checkHealth();
loadProfile();
refreshTracker();
