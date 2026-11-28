// One screen for claims and stockist sales. Everything typed or clicked goes to the
// server's model, which reads what is being asked; the result is drawn by its flow.
// Plain JS. Every value from the server is shown as text (textContent), never as HTML: message
// text and remarks are untrusted data.

const form = document.querySelector("#ask-form");
const qInput = document.querySelector("#q");
const stockistInput = document.querySelector("#stockist");
const checkBtn = document.querySelector("#check-btn");
const pendingBtn = document.querySelector("#pending-btn");
const stateBox = document.querySelector("#state");
const resultBox = document.querySelector("#result");
const examples = document.querySelector("#examples");
const moreBox = document.querySelector("#more");

const STATUS_LABEL = {
  PASS: "Pass",
  NEEDS_PERSON: "Needs a person",
  NOT_FOUND: "Not found",
  NOT_ELIGIBLE: "Not eligible",
  ALREADY_SUBMITTED: "Already submitted",
  ELIGIBLE_IF_RECEIVED_BY: "Eligible if received by",
  NOT_SUPPORTED: "Not supported",
  REJECTED: "Rejected",
  REPORT: "Report",
};
const INTENT_LABEL = {
  CLAIM: "Claim", STOCKIST_SALES: "Stockist sales", ORDER_ELIGIBILITY: "Order question",
  OTHER: "Something else",
};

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
const VERDICT_LABEL = {
  ELIGIBLE: "Eligible on the data",
  ELIGIBLE_WITH_MIN_ORDER: "Eligible with a minimum order",
  NOT_ELIGIBLE: "Not eligible",
  CANNOT_CHECK: "Cannot be checked",
};
const SCHEME_RULE_LABEL = {
  circular: "Quarter-end circulars only",
  free_with_scheme: "Free packs only on scheme lines",
  zero_value: "Free packs at zero value",
  price: "No net-rate deal or discount",
  window: "Inside the circular's window",
  sku_list: "SKU on the circular",
  moq: "Minimum order",
  terms: "Free-pack terms",
  stockist_only: "Only to the invoiced stockist",
  stock_norm: "Stock norm (2.5 months)",
  cap: "Quarterly cap and CFO approval",
};
const SALES_CHECK_LABEL = {
  moq: "Minimum order (MOQ)",
  terms: "Free-pack terms",
  window: "Window and SKU list",
  stock_norm: "Stock norm",
};
const ICON = { PASS: "✓", FAIL: "✗", UNKNOWN: "?", NEEDS_PERSON: "?" };
const CLAIM_ID = /(CLM-\d{4}-\d{5})/g;
const inr = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR", minimumFractionDigits: 2 });
const whole = new Intl.NumberFormat("en-IN");
const dec = (x, places) => (x === null || x === undefined ? "—"
  : new Intl.NumberFormat("en-IN", { minimumFractionDigits: places, maximumFractionDigits: places }).format(x));
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const n = (x) => (x === null || x === undefined ? "—" : whole.format(x));
const monthName = (key) => `${MONTHS[Number(key.slice(5, 7)) - 1]} ${key.slice(0, 4)}`; // "2026-09" -> "Sep 2026"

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
  for (const b of [checkBtn, pendingBtn, ...examples.querySelectorAll("button")]) b.disabled = busy;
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
  const map = { stockist_code: stockistInput };
  for (const [key, input] of Object.entries(map)) {
    input.closest(".field").classList.toggle("is-needed", missing.includes(key));
  }
  const first = missing.map((m) => map[m]).find(Boolean);
  if (first) {
    moreBox.open = true;  // the field to fill is under "More options"
    first.focus({ preventScroll: true });
  }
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

function submitQuestion(text) {
  qInput.value = text;
  if (form.requestSubmit) form.requestSubmit();
  else form.dispatchEvent(new Event("submit", { cancelable: true }));
  window.scrollTo({ top: 0, behavior: "smooth" });
}

// A claim number anywhere (also in a sales report) checks that claim.
function checkId(id) {
  submitQuestion(id);
}

form.addEventListener("submit", (event) => {
  event.preventDefault();
  const question = qInput.value.trim();
  if (!question) {
    showError("Type a claim number, a stockist code or your question, or paste a message.");
    qInput.focus();
    return;
  }
  const body = { question };
  if (stockistInput.value.trim()) body.stockist_code = stockistInput.value.trim().toUpperCase();
  ask(body, "Reading your request…");
});

examples.addEventListener("click", (event) => {
  const chip = event.target.closest("button[data-q]");
  if (chip) submitQuestion(chip.dataset.q);
});

// From the SKU list of a sales report: ask for that SKU's report, as a question to the model.
function showSales(stockist, sku) {
  submitQuestion(`order summary for ${stockist} ${sku}`);
}

pendingBtn.addEventListener("click", () => {
  ask({ request_type: "claim_check", input: { status: "Pending" } },
    "Checking every pending claim. This takes about 10 to 30 seconds…");
});

// --- render ----------------------------------------------------------------
// What the request was understood as, and by whom: the model, or code reading an ID.
function intentStrip(r) {
  const i = r.intake || {};
  if (!i.intent) return null;
  const byCode = (i.how || "").startsWith("code");
  return el("section", { class: `intent intent-${i.intent}`, role: "status" },
    el("span", { class: "intent-label" }, "Understood as"),
    el("span", { class: "intent-name" }, INTENT_LABEL[i.intent] || i.intent),
    el("span", { class: "cite" }, byCode
      ? "read by code from the ID; no model needed"
      : `by the model, ${i.confidence || "unknown"} confidence${i.reason ? `: ${i.reason}` : ""}`));
}

function render(r) {
  resultBox.replaceChildren();
  const strip = r.mode === "batch" ? null : intentStrip(r);
  if (strip) resultBox.append(strip);
  if (r.flow === "stockist_sales") renderSales(r);
  else if (r.mode === "batch") renderBatch(r);
  else renderClaim(r);
  markNeeded(r.missing_fields || []);
}

function renderClaim(r) {
  // 1 decision
  const f = r.fields || {};
  const facts = [
    ["Claim", f.claim_no],
    ["Stockist", f.stockist_code],
    ["Batch", f.batch_no],
    ["Qty", f.qty != null ? `${f.qty} ${f.unit || "packs"}` : null],
    ["Type", f.claim_type],
    ["Claimed", f.claim_date],
    ["Value", r.value_inr != null ? inr.format(r.value_inr) : null],
  ].filter(([, v]) => v);
  const intake = r.intake || {};
  resultBox.append(el("section", { class: "card decision" },
    el("span", { class: `badge badge-${r.status}` }, statusLabel(r)),
    el("p", { class: "recommendation" }, withClaimLinks(r.recommendation || "")),
    el("p", { class: "decided-by" }, `Decided by: ${r.decided_by || "Commercial Finance"}`),
    r.possible_duplicates ? duplicatesBox(r.possible_duplicates) : null,
    r.ask ? el("div", { class: "ask", role: "alert" }, r.ask) : null,
    (r.hints || []).map((h) => el("div", { class: "ask" }, h)),
    r.register ? el("div", { class: "register" }, withClaimLinks(r.register.text)) : null,
    r.deadline ? el("div", { class: "register" }, `Deadline: ${r.deadline.text} (${r.deadline.clause})`) : null,
    facts.length ? el("ul", { class: "facts" }, facts.map(([k, v]) => el("li", {}, `${k} `, el("b", {}, v)))) : null,
  ));

  // 2 checks
  const lines = r.lines || [];
  resultBox.append(section("Checks",
    lines.length
      ? el("ul", { class: "checks" }, lines.map((l) => checkItem(l, CHECK_LABEL)))
      : el("p", { class: "cite" }, r.status === "NOT_FOUND"
          ? "No checks ran: the input was not found."
          : "No checks ran: see the reason above.")));

  // 3 evidence
  if ((r.evidence || []).length) resultBox.append(evidenceSection(r.evidence));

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

// Needs a person, and the stockist has other claims on the same batch: list every one (earlier
// and later), this claim in bold, same quantity marked. A fact for the person; no verdict.
function duplicatesBox(d) {
  return el("div", { class: "dups", role: "note" },
    el("p", { class: "dups-head" }, d.heading),
    el("ul", {}, d.claims.map((c) => el("li", {},
      c.this_claim ? el("b", {}, `${c.claim_no} (this claim)`) : withClaimLinks(c.claim_no),
      // each fact on one line: a date or credit note number never breaks
      ...[c.claim_date || "date not known", `${n(c.qty_claimed)} packs`, c.status || "status not known",
        c.credit_note_no].filter(Boolean).flatMap((x) => [" · ", el("span", { class: "nw" }, x)]),
      c.same_qty ? el("span", { class: "same-qty" }, " · same quantity as this claim") : null))),
    el("p", { class: "cite" }, `${d.source} asks for this check but does not say when two claims are the same goods; a person decides.`));
}

// One check as a row: icon, name, outcome, reason, clause and page. extra: more lines under it.
function checkItem(l, labels, extra) {
  return el("li", { class: "check" },
    el("span", { class: `icon icon-${l.outcome}`, "aria-label": l.outcome }, ICON[l.outcome] || "?"),
    el("div", {},
      el("div", {}, el("span", { class: "check-name" }, labels[l.name] || l.name),
        el("span", { class: "check-outcome" }, l.outcome)),
      el("p", { class: "check-reason" }, withClaimLinks(l.reason)),
      extra || null,
      el("div", { class: "cite" }, `${l.doc} ${l.clause}, p.${l.page}`)));
}

// File + row key + the values used, or the policy clause and page.
function evidenceSection(ev) {
  return section("Evidence",
    el("div", { class: ev.length > 20 ? "table-wrap scroll" : "table-wrap" },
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
                  el("li", {}, el("span", { class: "k" }, `${k}: `), v === null ? "—" : withClaimLinks(String(v))))))))))));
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
        `${inr.format(r.credit_notes_overdue.inr)} · over ${r.credit_notes_overdue.limit_days} days`),
      r.possible_duplicates ? kpi("Possible duplicates", String(r.possible_duplicates.count),
        `${inr.format(r.possible_duplicates.inr)} · needs a person`) : null),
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
          c.credit_note_overdue ? el("div", { class: "cite" }, `Credit note overdue: ${c.credit_note_days} days`) : null,
          c.possible_duplicate ? el("div", { class: "dup-tag" }, c.possible_duplicate) : null),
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

// --- stockist sales ------------------------------------------------------------
function renderSales(r) {
  const stopped = r.status !== "REPORT";
  const f = r.fields || {};
  const stk = r.stockist;
  const sku = r.sku;
  const b = r.batch;
  const facts = [
    ["Stockist", stk ? `${stk.stockist_name} (${stk.stockist_code})` : f.stockist_code],
    ["C&F", stk && stk.cnf_code],
    ["SKU", sku ? `${sku.sku_code} ${sku.product_description || ""}` : null],
    ["Pack", sku && sku.pack],
    ["PTS", sku && sku.pts_inr != null ? inr.format(sku.pts_inr) : null],
    ["Batch", b ? `${b.batch_no} (mfg ${b.mfg_date}, expiry ${b.expiry_date})` : f.batch_no],
    ["Period", !stopped && f.start ? `${f.start} to ${f.end}` : null],
  ].filter(([, v]) => v);
  resultBox.append(el("section", { class: "card decision" },
    el("span", { class: `badge badge-${r.status}` }, STATUS_LABEL[r.status] || r.status),
    facts.length ? el("ul", { class: "facts" }, facts.map(([k, v]) => el("li", {}, `${k} `, el("b", {}, v)))) : null,
    el("p", { class: stopped ? "recommendation" : "headline" }, withClaimLinks(r.recommendation || "")),
    r.explanation && r.explanation !== r.recommendation ? el("p", {}, r.explanation) : null,
    el("p", { class: "decided-by" }, `For: ${r.decided_by}. Read and check only; no order is placed or changed.`),
    r.ask ? el("div", { class: "ask", role: "alert" }, r.ask) : null,
    (r.notes || []).map((x) => el("div", { class: "register" }, withClaimLinks(x))),
  ));
  if (r.scheme_eligibility) resultBox.append(eligibilityNotice(r.scheme_eligibility));
  if (r.mode === "summary") renderSkuSummary(r);
  if (r.mode === "detail") {
    renderHistory(r.order_history);
    renderSchemes(r.scheme_orders || []);
    renderReturns(r.returns, b);
  }
  if (!stopped && (r.evidence || []).length) resultBox.append(evidenceSection(r.evidence));
  resultBox.append(footer(r.usage, r.audit_id));
}

// The scheme-eligibility notice (CO-POL-014 §4, Annexure B), as at the data date. With one
// SKU it judges the current circular; with no SKU it counts the verdicts per SKU.
function eligibilityNotice(e) {
  const v = e.verdict;
  const facts = e.scheme_code ? [
    ["Circular", `${e.scheme_code} (${e.circular}, ${e.terms})`],
    ["Window", `${e.valid_from} to ${e.valid_to}, ${e.window_open ? "open" : "closed"}`],
    ["Minimum order", e.min_order != null ? `${dec(e.min_order, 1)} packs (at least ${n(e.min_packs)})` : "cannot be worked out"],
    ["Ordered", e.order ? `${n(e.order.ordered)} on ${e.order.dates.join(", ")}` : "no order yet"],
  ] : [];
  const ruleRows = e.rules || [];
  return el("section", { class: `card notice notice-${v || "SUMMARY"}`, role: "status" },
    el("h2", {}, "Scheme eligibility"),
    v ? el("span", { class: `badge badge-${v}` }, e.label || VERDICT_LABEL[v] || v) : null,
    el("p", { class: "notice-text" }, e.text),
    facts.length ? el("ul", { class: "facts" }, facts.map(([k, x]) => el("li", {}, `${k} `, el("b", {}, x)))) : null,
    (e.months || []).length && e.min_order != null
      ? el("p", { class: "months" }, e.months.map((m) => `${monthName(m.month)}: ${n(m.packs)}`).join(" · ") +
          ` → average ${dec(e.average, 2)} → minimum ${dec(e.min_order, 1)}`)
      : null,
    ruleRows.length ? null : el("p", { class: "cite" }, e.stock_norm),
    e.clause ? el("p", { class: "cite" }, `${e.doc} ${e.clause}, p.${e.page}`) : null,
    ruleRows.length ? el("details", { class: "rules", open: true },
      el("summary", {}, e.rules_summary),
      el("ul", { class: "checks" }, ruleRows.map((c) => checkItem(c, SCHEME_RULE_LABEL, ruleItems(c)))))
      : null);
}

// The items that break a rule (or cannot be checked): the first five, then a count.
function ruleItems(c) {
  const items = c.items || [];
  if (!items.length || items.every((x) => (c.reason || "").includes(x))) return null;  // already in the sentence
  return el("ul", { class: "rule-items" },
    items.slice(0, 5).map((x) => el("li", {}, x)),
    items.length > 5 ? el("li", { class: "cite" }, `and ${items.length - 5} more`) : null);
}

// No batch or SKU given: one row per SKU; "Show" opens that SKU's report.
function renderSkuSummary(r) {
  const stockist = (r.fields || {}).stockist_code;
  resultBox.append(section("SKUs this stockist bought",
    el("div", { class: "table-wrap" },
      el("table", { class: "stack compact" },
        el("thead", {}, el("tr", {}, ["SKU", "Product", "Scheme now", "Order lines", "Supplied", "Free", "Scheme orders", "Claims", "Packs returned"]
          .map((h, i) => el("th", i > 2 ? { class: "num" } : {}, h)))),
        el("tbody", {}, (r.summary || []).map((row) => el("tr", {},
          el("td", { "data-label": "SKU", class: "code" },
            el("button", { type: "button", class: "linklike", title: `Show ${row.sku_code}`,
              onclick: () => showSales(stockist, row.sku_code) }, row.sku_code)),
          el("td", { "data-label": "Product", class: "wide" }, row.product_description || "—"),
          el("td", { "data-label": "Scheme now", class: "wide" },
            el("span", { class: `mini-badge badge-${row.scheme.verdict}`, title: row.scheme.text },
              VERDICT_LABEL[row.scheme.verdict] || row.scheme.verdict),
            row.scheme.scheme_code
              ? el("div", { class: "cite" }, `${row.scheme.scheme_code}` +
                  (row.scheme.min_packs != null ? ` · minimum ${n(row.scheme.min_packs)}` : ""))
              : el("div", { class: "cite" }, "not on a circular")),
          el("td", { "data-label": "Order lines", class: "num" }, n(row.order_lines)),
          el("td", { "data-label": "Supplied", class: "num" }, n(row.supplied)),
          el("td", { "data-label": "Free", class: "num" }, n(row.free)),
          el("td", { "data-label": "Scheme orders", class: "num" }, n(row.scheme_orders)),
          el("td", { "data-label": "Claims", class: "num" }, n(row.claims)),
          el("td", { "data-label": "Packs returned", class: "num" }, n(row.packs_returned)))))))));
}

// A: one row per month, then the totals.
function renderHistory(h) {
  const cells = (m, label) => [
    el("td", { "data-label": "Month" }, label),
    el("td", { "data-label": "Lines", class: "num" }, n(m.order_lines)),
    el("td", { "data-label": "Ordered", class: "num" }, n(m.ordered)),
    el("td", { "data-label": "Paid", class: "num" }, n(m.paid)),
    el("td", { "data-label": "Free", class: "num" }, n(m.free)),
    el("td", { "data-label": "Supplied", class: "num" }, n(m.supplied)),
    el("td", { "data-label": "Cut", class: "num" }, n(m.cut)),
    el("td", { "data-label": "Value (paid x PTS)", class: "num" }, m.value_inr == null ? "—" : inr.format(m.value_inr)),
    el("td", { "data-label": "Scheme" }, (m.scheme_codes || []).join(", ") || "—"),
  ];
  resultBox.append(section("A  Order history",
    el("div", { class: "table-wrap scroll" },
      el("table", { class: "stack compact" },
        el("thead", {}, el("tr", {}, ["Month", "Lines", "Ordered", "Paid", "Free", "Supplied", "Cut", "Value (paid x PTS)", "Scheme"]
          .map((x, i) => el("th", i > 0 && i < 8 ? { class: "num" } : {}, x)))),
        el("tbody", {},
          h.months.map((m) => el("tr", {}, cells(m, monthName(m.month)))),
          el("tr", { class: "total" }, cells(h.total, "Total"))))),
    el("p", { class: "cite" }, h.basis)));
}

// B: one card per scheme order, its four checks; the MOQ shows its three months.
function renderSchemes(list) {
  const months = (c) => (c.months || []).length
    ? el("p", { class: "months" },
        c.months.map((m) => `${monthName(m.month)}: ${n(m.packs)}`).join(" · ") +
        (c.moq != null ? ` → average ${dec(c.average, 2)} → MOQ ${dec(c.moq, 1)}` : ""))
    : null;
  resultBox.append(section("B  Scheme orders",
    list.length
      ? list.map((s) => el("article", { class: "scheme" },
          el("div", { class: "scheme-head" }, el("b", {}, s.scheme_code),
            el("span", { class: `mini-badge badge-${s.eligibility.verdict}` },
              VERDICT_LABEL[s.eligibility.verdict] || s.eligibility.verdict),
            el("span", { class: "cite" }, `circular ${s.circular || "—"} · ${s.dates.join(", ")}`)),
          el("p", { class: "scheme-text" }, s.text),
          el("p", { class: "verdict-reason" }, s.eligibility.reason),
          s.eligibility.free_on_ineligible
            ? el("div", { class: "flag", role: "note" }, s.eligibility.free_on_ineligible) : null,
          (s.notes || []).map((x) => el("div", { class: "ask" }, x)),
          el("ul", { class: "checks" }, s.checks.map((c) =>
            checkItem(c, SALES_CHECK_LABEL, c.name === "moq" ? months(c) : null)))))
      : el("p", { class: "cite" }, "No scheme orders in the period.")));
}

// C: what came back, and how much of each returned batch was received on scheme.
function renderReturns(ret, batch) {
  const claims = ret.claims || [];
  resultBox.append(section("C  Returns",
    batch ? el("div", { class: "register" },
      el("b", {}, `Batch ${batch.batch_no}`),
      el("p", {}, batch.invoiced.invoices_text),
      el("p", {}, batch.invoiced.text)) : null,
    el("p", { class: "scheme-text" }, ret.text),
    claims.length ? el("div", { class: "table-wrap" },
      el("table", { class: "stack compact" },
        el("thead", {}, el("tr", {}, ["Claim", "Date", "Type", "Batch", "Qty", "Status", "Credit note", "Claimed", "Credited"]
          .map((x, i) => el("th", [4, 7, 8].includes(i) ? { class: "num" } : {}, x)))),
        el("tbody", {}, claims.map((c) => el("tr", {},
          el("td", { "data-label": "Claim", class: "code" }, withClaimLinks(c.claim_no)),
          el("td", { "data-label": "Date", class: "code" }, c.claim_date || "—"),
          el("td", { "data-label": "Type" }, c.claim_type || "—"),
          el("td", { "data-label": "Batch", class: "code" }, c.batch_no || "—"),
          el("td", { "data-label": "Qty", class: "num" }, n(c.qty_claimed)),
          el("td", { "data-label": "Status" }, c.status || "—"),
          el("td", { "data-label": "Credit note" }, c.credit_note_no ? `${c.credit_note_no} (${c.credit_note_date})` : "—"),
          el("td", { "data-label": "Claimed", class: "num" }, c.claim_value_inr == null ? "—" : inr.format(c.claim_value_inr)),
          el("td", { "data-label": "Credited", class: "num" }, c.credit_value_inr == null ? "—" : inr.format(c.credit_value_inr)))))))
      : null,
    (ret.batches || []).length ? el("h3", {}, "Received on scheme, per returned batch") : null,
    (ret.batches || []).length ? el("ul", { class: "notes" }, ret.batches.map((x) =>
      el("li", {}, el("b", {}, x.batch_no || "No batch"),
        ` · ${n(x.packs_returned)} packs returned on ${x.claims.length} claim${x.claims.length === 1 ? "" : "s"}. `,
        x.text, x.invoices_text && x.invoices_text !== x.text ? el("div", { class: "cite" }, x.invoices_text) : null)))
      : null,
    el("p", { class: "cite" }, "The share received on scheme is a fact from the invoices; it does not say why goods came back.")));
}
