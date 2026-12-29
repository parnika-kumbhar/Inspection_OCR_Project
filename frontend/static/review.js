const byId = (id) => document.getElementById(id);

const params = new URLSearchParams(window.location.search);
let currentJobId = (params.get("job_id") || "").trim();
let currentRevision = null;

function setNotice(message, isError = false) {
  const el = byId("review-notice");
  el.textContent = message;
  el.classList.toggle("notice-error", isError);
  el.hidden = !message;
}

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null) continue;
    if (key === "className") node.className = value;
    else if (key === "textContent") node.textContent = value;
    else if (key === "hidden") node.hidden = Boolean(value);
    else if (key === "disabled") node.disabled = Boolean(value);
    else if (key.startsWith("on") && typeof value === "function") {
      node.addEventListener(key.slice(2).toLowerCase(), value);
    } else {
      node.setAttribute(key, String(value));
    }
  }
  for (const child of children) {
    if (child !== null && child !== undefined) node.append(child);
  }
  return node;
}

function showEmpty(message, rulesUrl = null) {
  byId("fields").replaceChildren();
  byId("summary").hidden = true;
  byId("empty-message").textContent = message;
  const rulesLink = byId("rules-link");
  rulesLink.hidden = !rulesUrl;
  if (rulesUrl) rulesLink.href = rulesUrl;
  byId("empty-state").hidden = false;
}

function readingRow(label, valueText, extra, onUse) {
  const valueCell = el("td", {
    className: valueText ? "reading-value" : "reading-muted",
    textContent: valueText || "—",
  });
  const noteCell = el("td", { textContent: extra || "" });
  const actionCell = el("td");
  if (onUse) {
    actionCell.append(
      el("button", {
        type: "button",
        className: "secondary small-btn",
        textContent: "Use",
        onClick: onUse,
      }),
    );
  }
  return el("tr", {}, el("th", { scope: "row", textContent: label }), valueCell, noteCell, actionCell);
}

function buildFieldCard(fieldId, data) {
  const mapping = data.mapping || {};
  const verification = data.verification || null;
  const candidate = data.candidate || null;
  const vision = data.vision_reading || null;
  const fallback = data.fallback_reading || null;
  const rule = data.rule_result || null;

  const destination = mapping.worksheet && mapping.cell
    ? `${mapping.worksheet}!${mapping.cell}`
    : "Unassigned cell";

  const tags = el(
    "div",
    { className: "tag-row" },
    el("span", { className: "tag", textContent: mapping.field_kind || "field" }),
    el("span", { className: mapping.required ? "tag tag-required" : "tag", textContent: mapping.required ? "Required" : "Optional" }),
    el("span", { className: "tag", textContent: `Mapping: ${mapping.mapping_status || "unknown"}` }),
  );

  const reasons = [];
  if (verification?.reason) reasons.push(`Verification: ${verification.reason.replaceAll("_", " ")}`);
  if (mapping.reason) reasons.push(`Mapping: ${mapping.reason}`);
  if (rule?.status === "incomplete") reasons.push(`Rule check: ${rule.reason.replaceAll("_", " ")}`);

  const metaParts = [];
  if (mapping.item_id) metaParts.push(`Item ${mapping.item_id}`);
  if (mapping.drawing_number) metaParts.push(`B-No ${mapping.drawing_number}`);
  if (mapping.sample_index) metaParts.push(`Sample ${mapping.sample_index}`);

  const header = el(
    "div",
    { className: "field-header" },
    el("div", {}, el("h2", { textContent: `${fieldId} (${destination})` }), metaParts.length ? el("small", { textContent: metaParts.join(" · ") }) : null),
    tags,
  );

  const reasonBox = reasons.length
    ? el("p", { className: "reason-banner", textContent: reasons.join(" · ") })
    : null;

  const evidence = el("div", { className: "evidence-box" });
  if (data.crop_url) {
    evidence.append(
      el("img", {
        src: data.crop_url,
        alt: `Source crop for ${fieldId}`,
        className: "crop-image",
      }),
    );
  } else {
    evidence.append(el("p", { className: "reading-muted", textContent: "No cell crop image available for this field." }));
  }
  if (data.page_url) {
    evidence.append(el("a", { href: data.page_url, target: "_blank", rel: "noopener", textContent: "Open full source page" }));
  }

  const statusSelect = el(
    "select",
    { id: `status-${fieldId}`, name: "status" },
    el("option", { value: "confirmed", textContent: "Confirm reading" }),
    el("option", { value: "corrected", textContent: "Correct reading manually" }),
    el("option", { value: "confirmed_blank", textContent: "Confirm blank cell" }),
    el("option", { value: "unresolved", textContent: "Leave unresolved" }),
  );
  const valueInput = el("input", {
    id: `value-${fieldId}`,
    name: "value",
    type: "text",
    placeholder: "Exact value written on report",
  });
  const reasonInput = el("input", {
    id: `reason-${fieldId}`,
    name: "reason",
    type: "text",
    value: "Verified against source crop",
    required: "required",
  });
  const errorText = el("small", { className: "error", role: "alert" });
  const saveButton = el("button", { type: "submit", textContent: "Save decision" });

  function syncValueField() {
    const needsValue = statusSelect.value === "confirmed" || statusSelect.value === "corrected";
    valueInput.disabled = !needsValue;
    if (!needsValue) valueInput.value = "";
  }
  statusSelect.addEventListener("change", syncValueField);

  function useReading(text, defaultReason) {
    if (text === null || text === undefined) return;
    statusSelect.value = "confirmed";
    syncValueField();
    valueInput.value = text;
    reasonInput.value = defaultReason;
    valueInput.focus();
  }

  const tbody = el("tbody");
  tbody.append(
    readingRow(
      "OCR / PDF text",
      candidate?.raw_text || null,
      candidate ? `${candidate.source}${candidate.confidence != null ? ` (${candidate.confidence})` : ""}` : "Not found",
      candidate?.raw_text ? () => useReading(candidate.raw_text, "Confirmed OCR reading from crop") : null,
    ),
    readingRow(
      "Groq vision",
      vision?.state === "read" ? vision.raw_text : vision?.state || null,
      vision ? vision.model : "No reading",
      vision?.state === "read" && vision.raw_text ? () => useReading(vision.raw_text, "Confirmed Groq reading from crop") : null,
    ),
    readingRow(
      "Qwen fallback",
      fallback?.state === "read" ? fallback.raw_text : fallback?.state || null,
      fallback ? `${fallback.model} · suggestion only` : "No suggestion",
      fallback?.state === "read" && fallback.raw_text ? () => useReading(fallback.raw_text, "Confirmed Qwen suggestion from crop") : null,
    ),
  );

  const table = el(
    "table",
    { className: "readings-table" },
    el("thead", {}, el("tr", {}, el("th", { textContent: "Reader" }), el("th", { textContent: "Reading" }), el("th", { textContent: "Source" }), el("th", { textContent: "" }))),
    tbody,
  );

  const form = el(
    "form",
    { className: "decision-form", noValidate: "novalidate" },
    el("div", { className: "options" },
      el("div", {}, el("label", { for: `status-${fieldId}`, textContent: "Decision" }), statusSelect),
      el("div", {}, el("label", { for: `value-${fieldId}`, textContent: "Value" }), valueInput),
    ),
    el("label", { for: `reason-${fieldId}`, textContent: "Reason" }),
    reasonInput,
    errorText,
    saveButton,
  );

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    errorText.textContent = "";
    const reviewerId = byId("reviewer-id").value.trim();
    if (!reviewerId) {
      errorText.textContent = "Enter a Reviewer ID at the top of the page first.";
      byId("reviewer-id").focus();
      return;
    }
    sessionStorage.setItem("inspection_reviewer_id", reviewerId);

    const status = statusSelect.value;
    const needsValue = status === "confirmed" || status === "corrected";
    const value = needsValue ? valueInput.value.trim() : null;
    const reason = reasonInput.value.trim();
    if (needsValue && !value) {
      errorText.textContent = "Enter a value for confirmed or corrected readings.";
      valueInput.focus();
      return;
    }
    if (!reason) {
      errorText.textContent = "Enter a short reason for your decision.";
      reasonInput.focus();
      return;
    }

    saveButton.disabled = true;
    try {
      const response = await fetch(`/jobs/${encodeURIComponent(currentJobId)}/review`, {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify({
          expected_revision: currentRevision,
          reviewer_id: reviewerId,
          decisions: { [fieldId]: { status, value, reason } },
        }),
      });
      const body = await response.json().catch(() => ({}));
      if (response.status === 409) {
        const message = typeof body.detail === "object" && body.detail?.message
          ? body.detail.message
          : (typeof body.detail === "string" ? body.detail : "Conflict while saving decision. Reload the latest review.");
        errorText.textContent = message;
        setNotice(message, true);
        byId("reload-bar").hidden = false;
        return;
      }
      if (!response.ok) {
        const msg = typeof body.detail === "string"
          ? body.detail
          : (Array.isArray(body.detail) && body.detail[0]?.msg) || `Save failed (HTTP ${response.status}).`;
        errorText.textContent = msg;
        return;
      }
      currentRevision = body.revision;
      if (body.remaining_count === 0) {
        setNotice("All fields reviewed. Job queued for rule validation.");
        byId("reload-bar").hidden = true;
        showEmpty("All decisions were saved. The worker will now run rule validation (Block 12).");
      } else {
        setNotice(`Saved decision for ${fieldId}. ${body.remaining_count} field(s) remaining.`);
        renderFields(body.fields);
        byId("summary-revision").textContent = String(body.revision);
        byId("summary-count").textContent = String(body.remaining_count);
      }
    } catch {
      errorText.textContent = "Connection lost. Refresh and try again.";
    } finally {
      saveButton.disabled = false;
    }
  });

  syncValueField();
  return el("article", { className: "panel field-card" }, header, reasonBox, evidence, table, form);
}

function renderFields(fields) {
  const container = byId("fields");
  container.replaceChildren();
  const entries = Object.entries(fields || {});
  if (!entries.length) {
    showEmpty("No pending fields remain for review.");
    return;
  }
  byId("empty-state").hidden = true;
  for (const [fieldId, data] of entries) {
    container.append(buildFieldCard(fieldId, data));
  }
}

async function loadReview() {
  if (!currentJobId) {
    byId("lookup").hidden = false;
    return;
  }
  byId("lookup").hidden = true;
  setNotice("Loading review queue…");
  byId("report-download").hidden = true;
  byId("audit-download").hidden = true;
  try {
    const response = await fetch(`/jobs/${encodeURIComponent(currentJobId)}/review`, {
      headers: { Accept: "application/json" },
      cache: "no-store",
    });
    if (response.status === 409) {
      const statusResponse = await fetch(`/jobs/${encodeURIComponent(currentJobId)}`, {
        headers: { Accept: "application/json" },
        cache: "no-store",
      });
      const job = await statusResponse.json().catch(() => ({}));
      for (const [id, url] of [["report-download", job.downloads?.xlsx?.report],
                                ["audit-download", job.downloads?.xlsx?.audit]]) {
        const link = byId(id);
        link.hidden = !url;
        if (url) link.href = url;
      }
      setNotice("");
      byId("reload-bar").hidden = false;
      showEmpty(
        job.status
          ? `Job status is "${job.status.replaceAll("_", " ")}" at stage "${job.active_stage}".`
          : "This job is not awaiting review.",
        job.rules_url || null,
      );
      return;
    }
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      setNotice(body.detail || `Could not load review queue (HTTP ${response.status}).`, true);
      byId("reload-bar").hidden = false;
      return;
    }
    const payload = await response.json();
    currentRevision = payload.revision;
    const statusLink = byId("job-status-link");
    statusLink.href = `/jobs/${encodeURIComponent(payload.job_id)}`;
    statusLink.textContent = payload.job_id;
    byId("summary-template").textContent = `${payload.template_id} · ${payload.template_revision}`;
    byId("summary-part").textContent = payload.part_number || "—";
    byId("summary-revision").textContent = String(payload.revision);
    byId("summary-count").textContent = String(Object.keys(payload.fields || {}).length);
    byId("summary").hidden = false;
    byId("reload-bar").hidden = false;
    setNotice("");
    renderFields(payload.fields);
  } catch {
    setNotice("Could not connect to the server.", true);
    byId("reload-bar").hidden = false;
  }
}

byId("lookup-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const id = byId("job-id-input").value.trim();
  if (!id) return;
  window.location.search = `?job_id=${encodeURIComponent(id)}`;
});

byId("reload-review").addEventListener("click", loadReview);

const savedReviewer = sessionStorage.getItem("inspection_reviewer_id");
if (savedReviewer) byId("reviewer-id").value = savedReviewer;
loadReview();
