# Sankalp pilot: claim check

A pilot for Commercial Finance's claims desk. It checks a stockist's claim (or email) against
CO-POL-014 section 5 and SC-AGR-CF-003 Schedule 2 §2.6 and returns PASS or NEEDS_PERSON with
the rule, the clause and the evidence rows. A person decides. It never creates or changes a
claim, raises a credit note, sends an email, or writes to `data/`.

## Run

```powershell
python -m pip install -r requirements.txt
python -m uvicorn app:app --reload        # then open http://127.0.0.1:8000
python -m pytest -q                       # tests, offline (placeholder model)
python checks/run_checks.py               # the 14 hand-checked cases
```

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
tests/              test_rules.py, test_tools.py, test_api.py
checks/             check_set.csv and run_checks.py
```

How a request flows: `app.py` -> `graph.handle_ask` -> `graph.run_claim_check` (the graph)
-> nodes in `graph.py` -> `tools` (data) and `rules` (checks) -> response.

## API: POST /api/ask

```json
{"request_type": "claim_check", "input": {"claim_no": "CLM-2604-04038"}}
{"request_type": "claim_check", "input": {"email_id": "EML-017"}}
{"request_type": "claim_check", "input": {"email_text": "...", "stockist_code": "STK0110", "received_date": "2026-10-15"}}
{"request_type": "claim_check", "input": {"status": "Pending"}}
{"question": "check claim CLM-2604-04038"}
```

The last form finds CLM-/EML- ids by regex first; the model is asked only when there is no
id, and only to choose a label (pending batch, pasted email, unclear). `{"status": "Pending"}`
runs every pending claim and returns a summary: count and INR by decision and by reason, and
overdue credit notes. Bad requests get HTTP 400 with the reason.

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

Three calls only: `extract_claim_fields` (reads an email into a fixed schema, structured
output), `draft_reply` (a short reply from decided facts, marked "DRAFT, not sent") and
`classify_question` (labels a typed request that names no claim or email ID).
The model never decides; code validates every value it returns against the email text
and the data. Prompts are in `agent/prompts.py` and contain no policy numbers.

- Set `OPENROUTER_API_KEY` (see `.env.example`). `MODEL_NAME` picks the model (default
  `openai/gpt-4o-mini`).
- No key, or `MODEL_PROVIDER=placeholder`: the placeholder returns the recorded outputs in
  `RECORDED_OUTPUTS` (agent/llm.py) for the test emails, and a template reply. Tests always
  use the placeholder, so they run offline.
- Every response has `usage`: model calls, input/output tokens, model seconds, run seconds.
