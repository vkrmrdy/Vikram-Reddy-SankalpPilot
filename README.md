# Sankalp pilot: claim check

A pilot for Commercial Finance's claims desk. It checks a stockist's claim against
CO-POL-014 section 5 and SC-AGR-CF-003 Schedule 2 §2.6 and returns PASS or NEEDS_PERSON with
the rule, the clause and the evidence rows. A person decides. It never creates or changes a
claim, raises a credit note, sends an email, or writes to `data/`.

## Run

```powershell
python -m venv .venv                      # once; every package is pinned in requirements.txt
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m uvicorn app:app --reload   # then open http://127.0.0.1:8000
.venv\Scripts\python -m pytest -q                  # tests, offline (placeholder model)
.venv\Scripts\python checks/run_checks.py          # the 33 hand-checked cases
```

Run the tests in `.venv`, so they use the same pinned packages as the deployed site.

## Project structure

```
app.py              API routes only, no logic (/api/health, /api/ask)
config.py           every policy number, with its page reference
agent/
  llm.py            the model provider, in one place
  data.py           loads the CSVs once; typed lookups
  rules.py          plain Python rules, each with a test
  tools.py          @tool wrappers around data.py
  graph.py          state, nodes and edges (LangGraph StateGraph)
  prompts.py        every prompt, in one file
data/               the CSVs from the pack
public/             index.html, app.js, style.css
tests/              test_rules.py, test_tools.py, test_api.py, test_sales.py
checks/             check_set.csv and run_checks.py
```

How a request flows: `app.py` -> `graph.handle_ask` -> `graph.run_claim_check` (the graph)
-> nodes in `graph.py` -> `tools` (data) and `rules` (checks) -> response.

## Screen

One screen for claims and stockist sales. Type a claim number, a stockist code or a question,
or paste the stockist's message. Everything typed or clicked goes to the model, which reads what is
being asked (CLAIM, STOCKIST_SALES, ORDER_ELIGIBILITY or OTHER); code then checks it against the
data and the policy. Each result starts with "Understood as ..." with the model's confidence and
reason. "Check pending claims" runs every pending claim by claim number (no model).

## API: POST /api/ask

```json
{"question": "<claim number, stockist code, or a pasted message>", "stockist_code": "STK0110"}
{"request_type": "claim_check", "input": {"claim_no": "CLM-2604-04038"}}
{"request_type": "claim_check", "input": {"message": "...", "stockist_code": "STK0110"}}
{"request_type": "claim_check", "input": {"status": "Pending"}}
{"request_type": "stockist_sales", "input": {"stockist_code": "STK0007", "sku_code": "PFL1301"}}
{"request_type": "stockist_sales", "input": {"stockist_code": "STK0007", "batch_no": "B2430142",
                                             "start": "2026-04-01", "end": "2026-09-30"}}
```

`stockist_sales` is a read-only sales report for one stockist: A order history, B scheme
orders (minimum order, free-pack terms, window and SKU list, CO-POL-014 §4 and Annexure B; the
§4.5 stock norm is always "cannot be verified"), C returns and the share of each returned batch
received on scheme. A stockist alone lists one row per SKU to pick from. Status `REPORT`, or
`REJECTED` / `NOT_FOUND` for bad or unknown codes. It never places or changes an order.

Scheme eligibility (as at the data date, 30 Sep 2026): the report says whether the stockist is
eligible for the current circular on the SKU (Annexure B: SKU on the circular, inside its window,
ordered at least 1.5 x the average monthly purchase of the previous three months), and gives each
past scheme order a verdict: `ELIGIBLE` (on the data), `ELIGIBLE_WITH_MIN_ORDER` (no order yet;
shows the minimum), `NOT_ELIGIBLE` or `CANNOT_CHECK`. Free packs given on an order that did not
qualify are flagged. §4.5 cannot be checked from the data; the RSM confirms it with the stockist.

Every report (a stockist alone, or with an SKU) also checks all 11 scheme rules of CO-POL-014 on
the stockist's own invoices: quarter-end circulars only (§4.1), free packs only on scheme lines
and at zero value (§4.6), no net-rate deal or discount (§2.4), the circular's window and SKU list
(Annexure B), the minimum order and the "10 + n free" terms (§4.2, Annexure B), only the invoiced
stockist (§8.3), the stock norm (§4.5, cannot be checked) and the quarterly 3% cap with the CFO's
approval above it (§4.4, §4.3; the approval is not in the data). Each rule shows met, broken or
cannot be checked, with its clause, page and the orders that break it.

Every input is checked (7 to 5,000 characters), then classified by the model (CLAIM,
ORDER_ELIGIBILITY, STOCKIST_SALES, OTHER), then routed; IDs typed alone go to the model too.
A claim is identified (claim number; stockist + batch; invoice + batch) before its
eligibility is checked. Only a register claim has a claim date: a claim not yet in the
register gets the deadline for the goods to reach the C&F instead of a window verdict.

Outcomes: `PASS`, `ELIGIBLE_IF_RECEIVED_BY`, `NOT_ELIGIBLE`, `ALREADY_SUBMITTED`,
`NEEDS_PERSON`, `NOT_FOUND`, `NOT_SUPPORTED`, `REJECTED`. `{"status": "Pending"}` runs every
pending claim and returns a summary. Bad request shapes get HTTP 400. The tool never logs or
changes a claim; a person in Commercial Finance decides.

When a claim needs a person and the stockist has other claims on the same batch, the result
shows "Possible duplicate claims": every claim on that stockist + batch, earlier and later,
with date, quantity, status and credit note (CO-POL-014 §5.6). It is shown for the person and
changes no outcome. The pending batch tags those claims and counts them.

## claim_check audit log

Every claim_check run appends one JSON line (input, fields, every check, decision,
timestamp) to `AUDIT_LOG_PATH` (see `config.py`; override with the `AUDIT_LOG_PATH`
environment variable). The same record is also returned in the response as `audit`.

- Local: `logs/claim_audit.jsonl` (git-ignored).
- Vercel: `/tmp/claim_audit.jsonl`. On Vercel only `/tmp` is writable and it is **not kept
  between runs**, so the log there is temporary. Keep the `audit` record from the
  response if you need it.
- The log is never written under `data/`. If the write fails, the response says so
  in `notes`.

## Model (agent/llm.py)

Two calls only: `classify_request` (one intent plus the identifiers as written, structured
output) and `draft_reply` (a short reply from decided facts, marked "DRAFT, not sent").
The model never decides; code keeps an identifier only if it appears in the message, and
checks everything against the data. Prompts are in `agent/prompts.py` and contain no policy numbers.

- Set `OPENROUTER_API_KEY` (see `.env.example`). `MODEL_NAME` picks the model (default
  `openai/gpt-4o-mini`).
- No key, or `MODEL_PROVIDER=placeholder`: the placeholder returns the recorded outputs in
  `RECORDED_OUTPUTS` (agent/llm.py) for the test messages, and a template reply. Tests always
  use the placeholder, so they run offline.
- Every response has `usage`: model calls, input/output tokens, model seconds, run seconds.
