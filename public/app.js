// Claims tab. Plain JS. Every value from the server is shown as text (textContent), never
// as HTML: email text and remarks are untrusted data.

const form = document.querySelector("#claim-form");
const qInput = document.querySelector("#q");
const stockistInput = document.querySelector("#stockist");
const receivedInput = document.querySelector("#received");
const checkBtn = document.querySelector("#check-btn");
const pendingBtn = document.querySelector("#pending-btn");
const stateBox = document.querySelector("#state");
const resultBox = document.querySelector("#result");

const STATUS_LABEL = {
  PASS: "Pass",
  NEEDS_PERSON: "Needs a person",
  NOT_FOUND: "Not found",
  NOT_ELIGIBLE: "Not eligible",
  ALREADY_SUBMITTED: "Already submitted",
  ELIGIBLE_IF_RECEIVED_BY: "Eligible if received by",
  NOT_SUPPORTED: "Not supported",
  REJECTED: "Rejected",
};
const INTENT_LABEL = { CLAIM: "a claim", ORDER_ELIGIBILITY: "an order question", OTHER: "something else" };

function statusLabel(r) {
  const label = STATUS_LABEL[r.status] || r.status;
  return r.status === "ELIGIBLE_IF_RECEIVED_BY" && r.deadline ? `${label} ${r.deadline.date}` : label;
}
const CHECK_LABEL = {
  window: "Window",
  invoice: "Invoice reference",
  quantity: "Quantity",
  earlier: "Earlier claim",
  no_invoice_rule: "No-invoice rule",
};
const ICON = { PASS: "✓", FAIL: "✗", UNKNOWN: "?", NEEDS_PERSON: "?" };
const CLAIM_ID = /(CLM-\d{4}-\d{5})/g;
const inr = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR", minimumFractionDigits: 2 });

// --- tiny DOM helper -------------------------------------------------------
function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") node.className = v;
    else if (k === "onclick") node.addEventListener("click", v);
    else node.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c === undefined || c === null || c === false) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

// Text with claim numbers turned into buttons that check that claim.
function withClaimLinks(text) {
  const parts = String(text).split(CLAIM_ID);
  return parts.map((p, i) =>
    i % 2 === 1
      ? el("button", { type: "button", class: "linklike", title: `Check ${p}`, onclick: () => checkId(p) }, p)
      : p
  );
}

function section(title, ...children) {
  return el("section", { class: "card" }, el("h2", {}, title), ...children);
}

// --- states ----------------------------------------------------------------
function setBusy(busy, message) {
  checkBtn.disabled = busy;
  pendingBtn.disabled = busy;
  stateBox.replaceChildren();
  if (busy) {
    stateBox.append(el("div", { class: "state state-loading", role: "status" },
      el("span", { class: "spinner", "aria-hidden": "true" }), message));
  }
}

function showError(message) {
  stateBox.replaceChildren(el("div", { class: "state state-error", role: "alert" }, message));
}

function markNeeded(missing) {
  const map = { stockist_code: stockistInput, received_date: receivedInput };
  for (const [key, input] of Object.entries(map)) {
    input.closest(".field").classList.toggle("is-needed", missing.includes(key));
  }
  const first = missing.map((m) => map[m]).find(Boolean);
  if (first) first.focus({ preventScroll: true });
}

// --- requests --------------------------------------------------------------
async function ask(body, busyMessage) {
  setBusy(true, busyMessage);
  resultBox.replaceChildren();
  try {
    const res = await fetch("/api/ask", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    let data = null;
    try { data = await res.json(); } catch { /* not JSON */ }
    setBusy(false);
    if (!res.ok) {
      const detail = data && (data.detail || data.error);
      showError(typeof detail === "string" ? detail : `The server answered ${res.status}. Please try again.`);
      return;
    }
    render(data);
  } catch {
    setBusy(false);
    showError("Could not reach the server. Check your connection and try again.");
  }
}

function checkId(id) {
  qInput.value = id;
  if (form.requestSubmit) form.requestSubmit();
  else form.dispatchEvent(new Event("submit", { cancelable: true }));
  window.scrollTo({ top: 0, behavior: "smooth" });
}

form.addEventListener("submit", (event) => {
  event.preventDefault();
  const question = qInput.value.trim();
  if (!question) {
    showError("Enter a claim number, an email ID, or paste the stockist's email.");
    qInput.focus();
    return;
  }
  const body = { question };
  if (stockistInput.value.trim()) body.stockist_code = stockistInput.value.trim().toUpperCase();
  if (receivedInput.value) body.received_date = receivedInput.value;
  ask(body, "Checking the claim…");
});

pendingBtn.addEventListener("click", () => {
  ask({ request_type: "claim_check", input: { status: "Pending" } },
    "Checking every pending claim. This takes about 10 to 30 seconds…");
});

// --- render ----------------------------------------------------------------
function render(r) {
  resultBox.replaceChildren();
  if (r.mode === "batch") renderBatch(r);
  else renderClaim(r);
  markNeeded(r.missing_fields || []);
}

function renderClaim(r) {
  // 1 decision
  const f = r.fields || {};
  const facts = [
    ["Claim", f.claim_no || f.query_email],
    ["Stockist", f.stockist_code],
    ["Batch", f.batch_no],
    ["Qty", f.qty != null ? `${f.qty} ${f.unit || "packs"}` : null],
    ["Type", f.claim_type],
    ["Claimed", f.claim_date],
    ["Value", r.value_inr != null ? inr.format(r.value_inr) : null],
  ].filter(([, v]) => v);
  const intake = r.intake || {};
  const understood = intake.intent
    ? `Understood as ${INTENT_LABEL[intake.intent] || intake.intent}` +
      (intake.confidence ? ` (${intake.confidence} confidence)` : "") +
      (intake.reason ? `: ${intake.reason}` : ".") +
      (intake.how && intake.how.startsWith("code") ? " Read by code; no model needed." : "")
    : null;
  resultBox.append(el("section", { class: "card decision" },
    el("span", { class: `badge badge-${r.status}` }, statusLabel(r)),
    el("p", { class: "recommendation" }, withClaimLinks(r.recommendation || "")),
    el("p", { class: "decided-by" }, `Decided by: ${r.decided_by || "Commercial Finance"}`),
    r.ask ? el("div", { class: "ask", role: "alert" }, r.ask) : null,
    (r.hints || []).map((h) => el("div", { class: "ask" }, h)),
    r.register ? el("div", { class: "register" }, withClaimLinks(r.register.text)) : null,
    r.deadline ? el("div", { class: "register" }, `Deadline: ${r.deadline.text} (${r.deadline.clause})`) : null,
    facts.length ? el("ul", { class: "facts" }, facts.map(([k, v]) => el("li", {}, `${k} `, el("b", {}, v)))) : null,
    understood ? el("p", { class: "cite" }, understood) : null,
    intake.email_received_on ? el("p", { class: "cite" }, `Email received on ${intake.email_received_on}.`) : null,
  ));

  // 2 checks
  const lines = r.lines || [];
  resultBox.append(section("Checks",
    lines.length
      ? el("ul", { class: "checks" }, lines.map((l) =>
          el("li", { class: "check" },
            el("span", { class: `icon icon-${l.outcome}`, "aria-label": l.outcome }, ICON[l.outcome] || "?"),
            el("div", {},
              el("div", {}, el("span", { class: "check-name" }, CHECK_LABEL[l.name] || l.name),
                el("span", { class: "check-outcome" }, l.outcome)),
              el("p", { class: "check-reason" }, withClaimLinks(l.reason)),
              el("div", { class: "cite" }, `${l.doc} ${l.clause}, p.${l.page}`)))))
      : el("p", { class: "cite" }, r.status === "NOT_FOUND"
          ? "No checks ran: the input was not found."
          : "No checks ran: see the reason above.")));

  // 3 evidence
  const ev = r.evidence || [];
  if (ev.length) {
    resultBox.append(section("Evidence",
      el("div", { class: "table-wrap" },
        el("table", { class: "stack" },
          el("thead", {}, el("tr", {}, el("th", {}, "File"), el("th", {}, "Row key"), el("th", {}, "Values used"))),
          el("tbody", {}, ev.map((e) => e.clause
            ? el("tr", {},
                el("td", { "data-label": "File" }, e.source),
                el("td", { "data-label": "Row key" }, `${e.clause}, p.${e.page}`),
                el("td", { "data-label": "Values used" }, "Policy clause"))
            : el("tr", {},
                el("td", { "data-label": "File" }, e.source),
                el("td", { "data-label": "Row key" }, `row ${e.row}`),
                el("td", { "data-label": "Values used" },
                  el("ul", { class: "vals" }, Object.entries(e.values || {}).map(([k, v]) =>
                    el("li", {}, el("span", { class: "k" }, `${k}: `), v === null ? "—" : String(v))))))))))));
  }

  // 4 notes (repeat link, overdue credit note, ignored instruction, ...)
  const notes = [...(r.notes || [])];
  const linked = lines.find((l) => l.name === "earlier" && l.link);
  resultBox.append(section("Notes",
    notes.length || linked
      ? el("ul", { class: "notes" },
          linked ? el("li", {}, "Linked claim: ", withClaimLinks(linked.link)) : null,
          notes.map((n) => el("li", {}, withClaimLinks(n))))
      : el("p", { class: "cite" }, "No notes.")));

  // 5 draft reply
  if (r.draft_reply) {
    const text = r.draft_reply.replace(/^DRAFT, not sent\s*/, "");
    const copyBtn = el("button", { type: "button", class: "btn btn-secondary btn-small" }, "Copy");
    copyBtn.addEventListener("click", () => copy(text, copyBtn));
    resultBox.append(section("Draft reply",
      el("div", { class: "draft" },
        el("div", { class: "draft-head" }, el("span", { class: "draft-mark" }, "DRAFT, not sent"), copyBtn),
        el("pre", {}, text))));
  }

  // 6 footer
  resultBox.append(footer(r.usage, r.audit_id));
}

function footer(u = {}, auditId) {
  const placeholder = (u.calls || []).some((c) => c.provider === "placeholder");
  return el("section", { class: "footer" },
    el("span", {}, `Model calls: ${u.model_calls ?? 0}${placeholder ? " (placeholder model)" : ""}`),
    el("span", {}, `Tokens: ${u.input_tokens ?? 0} in / ${u.output_tokens ?? 0} out`),
    el("span", {}, `Seconds: model ${u.model_seconds ?? 0}, run ${u.run_seconds ?? "—"}`),
    auditId ? el("span", {}, `Audit id: ${auditId}`) : null);
}

async function copy(text, btn) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    const area = el("textarea", {}, text);
    document.body.append(area);
    area.select();
    document.execCommand("copy");
    area.remove();
  }
  btn.textContent = "Copied";
  setTimeout(() => { btn.textContent = "Copy"; }, 1500);
}

// --- batch (Check pending claims) ------------------------------------------
function renderBatch(r) {
  const s = r.by_status || {};
  const kpi = (label, value, sub) =>
    el("div", { class: "kpi" }, el("div", { class: "label" }, label), el("div", { class: "value" }, value),
      sub ? el("div", { class: "sub" }, sub) : null);
  resultBox.append(el("section", { class: "card decision" },
    el("h2", {}, `Pending claims at ${r.as_of}`),
    el("div", { class: "kpis" },
      kpi("Checked", String(r.count), inr.format(r.total_inr)),
      kpi("Pass", String(s.PASS?.count ?? 0), inr.format(s.PASS?.inr ?? 0)),
      kpi("Needs a person", String(s.NEEDS_PERSON?.count ?? 0), inr.format(s.NEEDS_PERSON?.inr ?? 0)),
      kpi("Credit note overdue", String(r.credit_notes_overdue.count),
        `${inr.format(r.credit_notes_overdue.inr)} · over ${r.credit_notes_overdue.limit_days} days`)),
    el("p", { class: "decided-by" }, `Decided by: ${r.decided_by}`),
    el("p", { class: "cite" }, (r.notes || []).join(" "))));

  const labels = Object.fromEntries((r.by_reason || []).map((b) => [b.code, b.label]));
  resultBox.append(section("Needs a person, by reason",
    el("div", { class: "table-wrap" },
      el("table", { class: "stack" },
        el("thead", {}, el("tr", {}, el("th", {}, "Reason"), el("th", { class: "num" }, "Claims"), el("th", { class: "num" }, "INR"))),
        el("tbody", {}, (r.by_reason || []).map((b) => el("tr", {},
          el("td", { "data-label": "Reason" }, b.label),
          el("td", { "data-label": "Claims", class: "num" }, String(b.count)),
          el("td", { "data-label": "INR", class: "num" }, inr.format(b.inr)))))))));

  // claim list with a filter
  const order = { NEEDS_PERSON: 0, NOT_FOUND: 1, PASS: 2 };
  const claims = [...(r.claims || [])].sort((a, b) =>
    (order[a.status] ?? 3) - (order[b.status] ?? 3) || b.value_inr - a.value_inr);
  const body = el("tbody");
  const fill = (filter) => {
    body.replaceChildren(...claims.filter((c) => filter === "ALL" || c.status === filter).map((c) =>
      el("tr", {},
        el("td", { "data-label": "Claim" },
          el("button", { type: "button", class: "linklike", onclick: () => checkId(c.claim_no) }, c.claim_no)),
        el("td", { "data-label": "Decision" },
          el("span", { class: `mini-badge badge-${c.status}` }, statusLabel(c))),
        el("td", { "data-label": "Reasons" },
          c.reason_codes.length ? c.reason_codes.map((k) => labels[k] || k).join("; ") : "—",
          c.credit_note_overdue ? el("div", { class: "cite" }, `Credit note overdue: ${c.credit_note_days} days`) : null),
        el("td", { "data-label": "INR", class: "num" }, inr.format(c.value_inr)))));
  };
  const filters = el("div", { class: "filters", role: "group", "aria-label": "Filter claims" });
  for (const [key, label] of [["NEEDS_PERSON", "Needs a person"], ["PASS", "Pass"], ["ALL", "All"]]) {
    const b = el("button", { type: "button", class: "btn btn-secondary btn-small", "aria-pressed": key === "NEEDS_PERSON" ? "true" : "false" }, label);
    b.addEventListener("click", () => {
      filters.querySelectorAll("button").forEach((x) => x.setAttribute("aria-pressed", x === b ? "true" : "false"));
      fill(key);
    });
    filters.append(b);
  }
  fill("NEEDS_PERSON");
  resultBox.append(section("Claims", filters,
    el("div", { class: "table-wrap scroll" },
      el("table", { class: "stack" },
        el("thead", {}, el("tr", {}, el("th", {}, "Claim"), el("th", {}, "Decision"), el("th", {}, "Reasons"), el("th", { class: "num" }, "INR"))),
        body))));

  resultBox.append(footer(r.usage, null));
}
