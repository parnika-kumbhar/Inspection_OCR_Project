const byId = (id) => document.getElementById(id);
const form = byId("upload");
const templateSelect = byId("template_id");
const progress = byId("progress");
const notice = byId("notice");
let registeredProfiles = [];
let statusRequest;

function fieldError(name, message) {
  const input = byId(name);
  input.setAttribute("aria-invalid", String(Boolean(message)));
  byId(name + "-error").textContent = message;
}

function clearErrors() {
  for (const error of form.querySelectorAll(".error")) {
    fieldError(error.id.slice(0, -6), "");
  }
}

async function loadProfiles() {
  templateSelect.replaceChildren(new Option("Select a template", ""));
  registeredProfiles = [];
  byId("catalog-state").textContent = "Loading templates…";
  byId("reload").hidden = true;
  try {
    const response = await fetch("/template-profiles", { headers: { Accept: "application/json" } });
    if (!response.ok) throw new Error();
    const profiles = await response.json();
    if (!Array.isArray(profiles)) throw new Error();
    for (const profile of profiles) {
      if (![profile?.template_id, profile?.revision, profile?.workbook_filename].every(
        (value) => typeof value === "string" && value.trim()
      )) throw new Error();
    }
    registeredProfiles = profiles;
    for (const [index, profile] of profiles.entries()) {
      templateSelect.add(new Option(profile.template_id + " · " + profile.revision + " · " + profile.workbook_filename, String(index)));
    }
    byId("catalog-state").textContent = profiles.length ? "" : "No templates are registered. You can upload a workbook and mapping profile.";
    byId("reload").hidden = profiles.length > 0;
  } catch {
    byId("catalog-state").textContent = "Could not load registered templates. Reload the list or upload a workbook and mapping profile.";
    byId("reload").hidden = false;
  }
}

let catalogRequested = false;
function updateSource() {
  const registered = byId("source").value === "registered";
  byId("registered-template").hidden = !registered;
  templateSelect.disabled = !registered;
  byId("new-template").hidden = registered;
  byId("revision-field").hidden = registered;
  for (const name of ["workbook", "profile", "revision"]) byId(name).disabled = registered;
  clearErrors();
  if (registered && !catalogRequested) {
    catalogRequested = true;
    loadProfiles();
  }
}

function checkFile(name, extension, missing, invalid) {
  const file = byId(name).files[0];
  if (!file) fieldError(name, missing);
  else if (!file.size) fieldError(name, "This file is empty. Choose another file.");
  else if (!extension.test(file.name)) fieldError(name, invalid);
}

function validationPassed() {
  checkFile("report", /\.(pdf|png|jpe?g)$/i, "Choose an inspection report.", "Choose a PDF, PNG or JPEG report.");
  if (templateSelect.disabled) {
    checkFile("workbook", /\.xlsx$/i, "Choose a template workbook.", "Choose an XLSX workbook.");
    checkFile("profile", /\.json$/i, "Choose the mapping profile for this workbook.", "Choose a JSON mapping profile.");
  } else if (!templateSelect.value) {
    fieldError("template_id", "Select a registered template.");
  }
  const invalid = form.querySelector('[aria-invalid="true"]');
  invalid?.focus();
  return !invalid;
}

function showServerError(detail, status) {
  const fallback = "Upload failed (HTTP " + status + ").";
  if (!Array.isArray(detail)) {
    notice.textContent = typeof detail === "string" ? detail : fallback;
    return;
  }
  const general = [];
  for (const issue of detail) {
    const field = issue?.loc?.find((key) => typeof key === "string" && form.elements.namedItem(key));
    const name = field === "revision" && !templateSelect.disabled ? "template_id" : field;
    const message = typeof issue?.msg === "string" ? issue.msg : fallback;
    if (name && byId(name + "-error") && !byId(name).disabled) fieldError(name, message);
    else general.push(message);
  }
  notice.textContent = general.join(" ") || "Check the highlighted fields.";
}

async function refreshStatus() {
  statusRequest?.abort();
  const request = new AbortController();
  statusRequest = request;
  byId("refresh").disabled = true;
  try {
    const response = await fetch(byId("job-link").href, {
      headers: { Accept: "application/json" }, cache: "no-store", signal: request.signal
    });
    if (!response.ok) throw new Error();
    const job = await response.json();
    if (typeof job.status !== "string" || !job.status.trim()) throw new Error();
    const plan = byId("page-plan");
    plan.hidden = !job.page_plan_url;
    if (!plan.hidden) plan.href = byId("job-link").pathname + "/pages";
    const extracted = byId("native-text");
    extracted.hidden = !job.native_text_url;
    if (!extracted.hidden) extracted.href = byId("job-link").pathname + "/native-text";
    const preprocessing = byId("preprocessing");
    preprocessing.hidden = !job.preprocessing_url;
    if (!preprocessing.hidden) preprocessing.href = byId("job-link").pathname + "/preprocessing";
    const review = byId("review-page");
    review.hidden = !job.review_page_url;
    if (!review.hidden) review.href = job.review_page_url;
    for (const [id, url] of [["report-download", job.downloads?.xlsx?.report],
                              ["audit-download", job.downloads?.xlsx?.audit]]) {
      const link = byId(id);
      link.hidden = !url;
      if (url) link.href = url;
    }
    const details = [job.status.replaceAll("_", " "), job.active_stage, job.error];
    byId("job-status").textContent = details.filter((part) => typeof part === "string" && part).join(" · ");
  } catch {
    if (!request.signal.aborted) byId("job-status").textContent = "Status unavailable. Refresh to try again.";
  } finally {
    if (statusRequest === request) byId("refresh").disabled = false;
  }
}

function showReceipt(jobId, data, saved) {
  const link = byId("job-link");
  link.href = "/jobs/" + encodeURIComponent(jobId);
  link.textContent = jobId;
  byId("page-plan").hidden = true;
  byId("native-text").hidden = true;
  byId("preprocessing").hidden = true;
  byId("review-page").hidden = true;
  byId("report-download").hidden = true;
  byId("audit-download").hidden = true;
  byId("receipt-report").textContent = data.get("report").name;
  byId("receipt-workbook").textContent = saved ? saved.workbook_filename : data.get("workbook").name;
  byId("receipt-profile").textContent = saved ? saved.template_id + " · " + saved.revision : data.get("profile").name;
  byId("receipt").hidden = false;
  byId("receipt-title").focus();
  byId("job-status").textContent = "Checking status…";
  refreshStatus();
}

form.addEventListener("submit", (event) => {
  event.preventDefault();
  if (byId("inputs").disabled) return;
  clearErrors();
  notice.textContent = "";
  if (!validationPassed()) return;

  const data = new FormData(form);
  const saved = templateSelect.disabled ? null : registeredProfiles[templateSelect.value];
  if (saved) {
    data.set("template_id", saved.template_id);
    data.set("revision", saved.revision);
  }
  for (const key of ["part_number", "revision"]) {
    const value = data.get(key)?.trim();
    if (value) data.set(key, value);
    else data.delete(key);
  }

  const xhr = new XMLHttpRequest();
  xhr.open("POST", form.action);
  xhr.responseType = "json";
  xhr.setRequestHeader("Accept", "application/json");
  xhr.upload.onprogress = (event) => {
    if (event.lengthComputable && event.total > 0) {
      progress.value = Math.round(event.loaded / event.total * 100);
    }
  };
  xhr.upload.onload = () => { notice.textContent = "Files sent. Waiting for a job reference…"; };
  xhr.onload = () => {
    if (xhr.status < 200 || xhr.status >= 300) {
      showServerError(xhr.response?.detail, xhr.status);
      return;
    }
    const jobId = xhr.response?.job_id;
    if (typeof jobId !== "string" || !jobId.trim()) {
      notice.textContent = "The server did not return a job reference.";
      return;
    }
    notice.textContent = "Upload received.";
    showReceipt(jobId, data, saved);
  };
  xhr.onerror = () => { notice.textContent = "Connection lost. The server did not confirm the upload."; };
  xhr.onloadend = () => {
    progress.hidden = true;
    byId("inputs").disabled = false;
    form.querySelector('[aria-invalid="true"]')?.focus();
  };
  byId("inputs").disabled = true;
  progress.removeAttribute("value");
  progress.hidden = false;
  notice.textContent = "Uploading files…";
  xhr.send(data);
});

byId("source").addEventListener("change", updateSource);
byId("reload").addEventListener("click", loadProfiles);
byId("refresh").addEventListener("click", refreshStatus);
form.addEventListener("input", (event) => {
  if (byId(event.target.id + "-error")) fieldError(event.target.id, "");
});
updateSource();
