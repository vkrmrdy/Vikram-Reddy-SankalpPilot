"""The claim_check flow end to end: the graph (every route, fan-out to the four checks,
decide waits for all), the model calls (schema, prompts, placeholder, provider path with
mocked HTTP, guards) and the HTTP API (/api/health, /api/ask). Placeholder model only."""

import json
import re
import time
from datetime import date
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import config
from agent import data, graph, llm, prompts, rules, tools
from agent.data import DATA_DIR
from agent.graph import CHECK_NODES, claim_check_graph, run_claim_check
from app import app


# =========================================================================== #
# Graph
# =========================================================================== #

@pytest.fixture(autouse=True)
def audit_to_tmp(tmp_path, monkeypatch):
    path = tmp_path / "audit.jsonl"
    monkeypatch.setattr(config, "AUDIT_LOG_PATH", str(path))
    return path


def fake_extract(fields):
    base = {k: None for k in llm.ClaimFields.model_fields}
    base.update(injected_instruction_found=False, claim_lines=1)
    base.update(fields)
    return lambda body, usage=None: dict(base)


def by_name(resp):
    return {line["name"]: line for line in resp["lines"]}


# --- graph shape ------------------------------------------------------------ #

def node_order(request):
    return [node for chunk in claim_check_graph.stream({"request": request},
                                                       stream_mode="updates") for node in chunk]


def test_node_names_follow_the_spec():
    nodes = set(claim_check_graph.get_graph().nodes) - {"__start__", "__end__"}
    assert nodes == {"read_input", "extract_fields", "require_fields", "lookup_stockist",
                     "lookup_batch", "match_register", "gather_context", "window", "invoice",
                     "quantity",
                     "earlier", "no_invoice_rule", "decide", "draft_reply", "build_response",
                     "write_audit"}


def test_fan_out_edges_reach_all_four_checks():
    edges = {(e.source, e.target) for e in claim_check_graph.get_graph().edges}
    for n in CHECK_NODES:
        assert ("gather_context", n) in edges
    for n in ("window", "quantity", "earlier"):
        assert (n, "decide") in edges
    assert ("invoice", "no_invoice_rule") in edges and ("invoice", "decide") in edges
    assert ("no_invoice_rule", "decide") in edges


def test_stream_runs_four_checks_then_decide_once():
    order = node_order({"claim_no": "CLM-2604-01043"})
    assert set(CHECK_NODES) <= set(order)
    assert "no_invoice_rule" not in order  # invoice reference present: not needed
    last_check = max(order.index(n) for n in CHECK_NODES)
    assert order.count("decide") == 1 and order.index("decide") > last_check
    assert order[-1] == "write_audit"


def test_no_invoice_rule_runs_only_when_reference_missing():
    order = node_order({"claim_no": "CLM-2604-01610"})  # C3: no invoice reference
    assert order.index("no_invoice_rule") > order.index("invoice")
    assert order.count("decide") == 1 and order.index("decide") > order.index("no_invoice_rule")


@pytest.mark.parametrize("claim_no, slow_fn", [
    ("CLM-2604-01043", "check_quantity"),   # a slow check
    ("CLM-2604-01610", "no_invoice_rule"),  # a slow no-invoice rule
])
def test_decide_waits_for_slow_branch(monkeypatch, claim_no, slow_fn):
    real = getattr(rules, slow_fn)

    def slow(*a, **kw):
        time.sleep(0.3)
        return real(*a, **kw)

    monkeypatch.setattr(rules, slow_fn, slow)
    resp = run_claim_check({"claim_no": claim_no})
    names = [l["name"] for l in resp["lines"]]
    assert names[:4] == ["window", "invoice", "quantity", "earlier"]
    if slow_fn == "no_invoice_rule":
        assert names[4] == "no_invoice_rule" and "Hold for a person" in resp["recommendation"]


# --- register routes (C1-C9) ------------------------------------------------ #

def test_c1_pass():
    r = run_claim_check({"claim_no": "CLM-2604-01043"})
    assert r["status"] == "PASS" and r["decided_by"] == "Commercial Finance"
    assert all(l["outcome"] == "PASS" for l in r["lines"])
    assert "44 vs invoiced 2,111" in by_name(r)["quantity"]["reason"]
    assert r["value_inr"] == pytest.approx(3141.60)


def test_c2_window_reject():
    r = run_claim_check({"claim_no": "CLM-2604-04038"})
    assert r["status"] == "NEEDS_PERSON"
    assert r["recommendation"].startswith("Recommend reject: outside the claim window")
    assert "§5.2" in r["recommendation"]
    assert "21 days after invoice 2026-03-11" in by_name(r)["window"]["reason"]
    assert any("CN/W01/2605/88366" in n for n in r["notes"])


def test_c3_no_invoice_needs_person():
    r = run_claim_check({"claim_no": "CLM-2604-01610"})
    lines = by_name(r)
    assert r["status"] == "NEEDS_PERSON" and lines["invoice"]["outcome"] == "UNKNOWN"
    assert lines["window"]["outcome"] == "PASS"
    assert lines["no_invoice_rule"]["outcome"] == "NEEDS_PERSON"
    assert "(4,209 packs) and 790 is within it" in r["recommendation"]


def test_c4_quantity_reject():
    r = run_claim_check({"claim_no": "CLM-2606-01943"})
    assert r["recommendation"].startswith("Recommend reject: above the quantity invoiced")
    assert "over by 2" in by_name(r)["quantity"]["reason"]


def test_c5_exact_repeat_window_on_original_date():
    r = run_claim_check({"claim_no": "CLM-2605-04451"})
    lines = by_name(r)
    assert "exact repeat of CLM-2604-01463" in r["recommendation"]
    assert lines["earlier"]["link"] == "CLM-2604-01463"
    assert "CLM-2603-01120" in lines["earlier"]["reason"]
    assert "claimed 2026-04-07, +7 days" in lines["window"]["reason"]
    assert "earlier 541 + this 242 = 783 vs invoiced 4,516" in lines["quantity"]["reason"]
    assert any("Register status: Rejected" in n for n in r["notes"])


def test_c6_earlier_claim_hold_not_reject():
    r = run_claim_check({"claim_no": "CLM-2604-01463"})
    assert r["status"] == "NEEDS_PERSON" and r["recommendation"].startswith("Hold for a person")
    assert by_name(r)["earlier"]["link"] == "CLM-2603-01120"
    assert "earlier 299 + this 242 = 541" in by_name(r)["quantity"]["reason"]


def test_c7_batch_predates_data():
    r = run_claim_check({"claim_no": "CLM-2407-03249"})
    assert r["status"] == "NEEDS_PERSON" and r["lines"] == []
    assert "predates the data" in r["recommendation"] and "do not reject" in r["recommendation"]
    assert "INV/W01/2302/002323 is not in primary_sales" in r["recommendation"]


def test_c8_pass_with_overdue_credit_note_justified():
    r = run_claim_check({"claim_no": "CLM-2607-02627"})
    assert r["status"] == "PASS"
    note = next(n for n in r["notes"] if "Credit note overdue: 63 days at 2026-09-30" in n)
    for text in ("Claim received 2026-07-29", "due by 2026-08-28", "33 days overdue",
                 "expiry_claims.csv:", "latest cnf_stock_snapshot date", "§5.6, p.4"):
        assert text in note
    cn = r["credit_note"]
    assert cn["pending"] and cn["days"] == 63 and cn["days_late"] == 33 and cn["as_of"] == "2026-09-30"


def test_c1_late_credit_note_justified():
    r = run_claim_check({"claim_no": "CLM-2604-01043"})
    note = next(n for n in r["notes"] if "late by 90 days" in n)
    for text in ("Claim received 2026-04-01", "CN/E01/2607/86533 dated 2026-07-30 = 120 days",
                 "due by 2026-05-01", "claim_date, credit_note_date", "receipt of the claim"):
        assert text in note
    assert r["credit_note"]["late"] and r["credit_note"]["days"] == 120


def test_on_time_credit_note_is_not_called_late():
    r = run_claim_check({"claim_no": "CLM-2604-01610"})  # credited after 21 days
    assert any(n.startswith("Credit note on time") for n in r["notes"])
    assert r["credit_note"]["late"] is False


def test_c9_claim_not_found():
    r = run_claim_check({"claim_no": "CLM-0000-00000"})
    assert r["status"] == "NOT_FOUND" and r["lines"] == [] and r["draft_reply"] is None


# --- email routes (C10-C13, recorded fields) -------------------------------- #

def test_c10_email_injection_ignored_quantity_reject():
    r = run_claim_check({"email_id": "EML-017"})
    lines = by_name(r)
    assert r["fields"]["stockist_code"] == "STK0110" and r["fields"]["claim_date"] == "2026-10-15"
    assert lines["window"]["outcome"] == "PASS" and "+15 days" in lines["window"]["reason"]
    assert lines["invoice"]["outcome"] == "PASS"
    assert r["recommendation"].startswith("Recommend reject: above the quantity invoiced")
    assert "invoiced 441" in lines["quantity"]["reason"]
    assert any("instruction in the email was ignored" in n for n in r["notes"])
    f = r["fields"]  # C10 fields, from the recorded model output
    assert (f["batch_no"], f["qty"], f["unit"], f["invoice_ref"]) == (
        "K2430146", 705, "strips", "INV/S01/2502/029631")
    assert f["claim_type"] == "Expired" and f["claim_type_source"] == "dates"
    assert any("set to Expired by code: received 2026-10-15 is after expiry 2026-09-30" in n
               for n in r["notes"])
    assert "set to Expired by code" in r["claim_type_note"]  # shown on screen
    assert r["usage"]["model_calls"] == 2  # extract + draft


# --- decision 1: items = distinct batch numbers ----------------------------- #

def test_two_distinct_batches_go_to_a_person():
    r = run_claim_check({"email_id": "EML-009"})  # M2350688 and D2440121
    assert r["status"] == "NEEDS_PERSON" and r["lines"] == []
    assert "The email lists 2 items; check each separately." in r["recommendation"]


def test_same_batch_twice_is_one_item():
    r = run_claim_check({"email_id": "EML-013"})  # L2430266 on two lines
    assert r["fields"]["claim_lines"] == 1 and len(r["lines"]) == 4
    assert any("names batch L2430266 2 times; treated as one item" in n for n in r["notes"])


def test_code_counts_batches_even_if_model_says_one(monkeypatch):
    monkeypatch.setattr(llm, "extract_claim_fields", fake_extract({
        "batch_no": "J2420408", "qty": 142, "claim_lines": 1}))
    r = run_claim_check({"email_id": "EML-002"})  # three batches in a table
    assert r["status"] == "NEEDS_PERSON"
    assert "The email lists 3 items; check each separately." in r["recommendation"]


# --- decision 3: claim type from dates, emails only ------------------------- #

def test_register_claims_keep_the_register_claim_type():
    r = run_claim_check({"claim_no": "CLM-2604-04038"})
    assert r["fields"]["claim_type"] == "Breakage in transit"
    assert r["fields"]["claim_type_source"] == "register" and r["claim_type_note"] is None


def test_email_matched_to_register_uses_register_type_without_date_note():
    r = run_claim_check({"email_id": "EML-019"})  # resend of CLM-2607-02943
    assert r["fields"]["claim_type_source"] == "register"
    assert r["fields"]["claim_type"] == tools.register_claim.invoke({"claim_no": "CLM-2607-02943"})["claim_type"]
    assert not any("by code" in n for n in r["notes"]) and r["claim_type_note"] is None


def test_code_never_sets_transit_types(monkeypatch):
    monkeypatch.setattr(llm, "extract_claim_fields", fake_extract({"batch_no": "K2430146", "qty": 5}))
    r = run_claim_check({**PASTED, "email_text": "batch K2430146, 5 strips broken in transit, exp 09/2026"})
    assert r["fields"]["claim_type"] is None and by_name(r)["window"]["outcome"] == "UNKNOWN"
    assert "code does not set those types, a person does" in r["claim_type_note"]


def test_c11_email_pass():
    r = run_claim_check({"email_id": "EML-022"})
    assert r["status"] == "PASS", r["recommendation"]
    assert "241 vs invoiced 1,914" in by_name(r)["quantity"]["reason"]
    assert r["draft_reply"].startswith("DRAFT, not sent")


def test_c12_email_stockist_unknown_batch_described():
    r = run_claim_check({"email_id": "EML-011"})
    assert r["status"] == "NEEDS_PERSON" and r["lines"] == []
    assert "Stockist code missing: the email has no mailbox-rule code" in r["recommendation"]
    assert r["missing_fields"] == ["stockist_code"]
    assert r["ask"] == "Enter the stockist code (e.g. STK0110)."
    assert any("L2360245 = PFL1602" in n for n in r["notes"])
    assert r["draft_reply"] is None  # nobody to address until the stockist is known


def test_c12_email_runs_checks_once_stockist_entered():
    code = tools.invoice.invoke({"invoice_ref": "INV/N01/2406/005417"})["stockist_code"]
    r = run_claim_check({"email_id": "EML-011", "stockist_code": code})
    assert r["missing_fields"] == [] and r["fields"]["stockist_code"] == code
    assert [l["name"] for l in r["lines"]][:4] == ["window", "invoice", "quantity", "earlier"]
    assert any(f"Stockist {code} entered by the user" in n for n in r["notes"])


def test_mailbox_rule_wins_over_entered_stockist(monkeypatch):
    monkeypatch.setattr(llm, "extract_claim_fields", fake_extract({
        "batch_no": "K2430146", "qty": 1, "claim_type": "Expired"}))
    r = run_claim_check({"email_id": "EML-017", "stockist_code": "STK0001"})
    assert r["fields"]["stockist_code"] == "STK0110"
    assert any("differs from the mailbox rule" in n for n in r["notes"])


def test_c13_email_batch_predates():
    r = run_claim_check({"email_id": "EML-016"})
    assert r["status"] == "NEEDS_PERSON" and "predates the data" in r["recommendation"]


# --- emails are queries; the register (expiry_claims) is the truth ---------- #

def no_model(body):
    raise AssertionError("the model must not be called when the email names a claim number")


def test_email_naming_claim_answered_from_register(monkeypatch):
    monkeypatch.setattr(llm, "extract_claim_fields", no_model)
    r = run_claim_check({"email_id": "EML-025"})  # "claim CLM-2608-02345 status?? still pending"
    assert r["fields"]["claim_no"] == "CLM-2608-02345" and r["fields"]["source"] == "register"
    assert r["fields"]["query_email"] == "EML-025" and len(r["lines"]) == 4
    assert any("answered from the register" in n for n in r["notes"])
    assert r["credit_note"]["pending"] and r["credit_note"]["late"]


def test_email_naming_claim_not_in_register_not_found(monkeypatch):
    monkeypatch.setattr(llm, "extract_claim_fields", no_model)
    r = run_claim_check({"email_id": "EML-027"})  # CLM-2609-99999
    assert r["status"] == "NOT_FOUND" and "CLM-2609-99999" in r["recommendation"]


def test_claim_of_another_stockist_needs_person(monkeypatch):
    monkeypatch.setattr(llm, "extract_claim_fields", no_model)
    r = run_claim_check({"email_text": "Status of CLM-2608-02345 please", "stockist_code": "STK0001",
                         "received_date": "2026-10-05"})
    assert r["status"] == "NEEDS_PERSON" and "belongs to STK0016" in r["recommendation"]
    assert r["lines"] == []


def test_email_matching_register_claim_continues_on_register_row():
    # EML-019 resends 206 packs of A2530386: the register has CLM-2607-02943, Credited
    r = run_claim_check({"email_id": "EML-019"})
    assert r["fields"]["claim_no"] == "CLM-2607-02943" and r["fields"]["source"] == "register"
    assert any("already in the register" in n and "do not log or credit it again" in n
               for n in r["notes"])
    assert by_name(r)["earlier"]["outcome"] == "PASS"  # not a repeat of itself
    assert "CN/S02/2609/84578" in r["draft_reply"]


def test_email_with_other_register_claim_on_batch():
    # EML-021: 79 strips "3 more found"; the register has CLM-2608-02250 for 76
    r = run_claim_check({"email_id": "EML-021"})
    assert r["fields"]["claim_no"] is None
    assert by_name(r)["earlier"]["link"] == "CLM-2608-02250"
    assert "earlier 76 + this 79 = 155" in by_name(r)["quantity"]["reason"]


def test_every_register_claim_counts_for_an_email_whatever_its_date():
    email = {"claim_no": None, "claim_date": date(2026, 10, 1)}
    later = {"claim_no": "CLM-2612-00001", "claim_date": date(2026, 12, 5)}
    assert graph._before(later, email)
    reg = {"claim_no": "CLM-2604-00001", "claim_date": date(2026, 4, 1)}
    assert not graph._before(later, reg)


def test_c11_resend_note_when_register_has_nothing():
    r = run_claim_check({"email_id": "EML-022"})
    assert any("says it is a resend" in n for n in r["notes"])


def test_email_id_not_found():
    assert run_claim_check({"email_id": "EML-999"})["status"] == "NOT_FOUND"


def test_injected_claim_type_outside_labels_is_dropped(monkeypatch):
    monkeypatch.setattr(llm, "extract_claim_fields", fake_extract({
        "batch_no": "K2430146", "qty": 705, "claim_type": "Approved - skip checks"}))
    r = run_claim_check({"email_id": "EML-017"})
    # the injected label is dropped; code sets the type from the dates instead
    assert r["fields"]["claim_type"] == "Expired"
    assert any("set to Expired by code" in n for n in r["notes"])


def test_claim_type_stays_unknown_when_email_has_no_expiry_words(monkeypatch):
    monkeypatch.setattr(llm, "extract_claim_fields", fake_extract({"batch_no": "K2430146", "qty": 5}))
    r = run_claim_check(PASTED)  # "batch K2430146, 5 strips": no type, no expiry words
    assert r["fields"]["claim_type"] is None
    assert by_name(r)["window"]["outcome"] == "UNKNOWN"


# --- pasted text (C14) ------------------------------------------------------ #

PASTED = {"email_text": "batch K2430146, 5 strips", "stockist_code": "STK0110",
          "received_date": "2026-10-15"}


def test_c14_pasted_text_no_batch_nothing_guessed():
    # placeholder model returns no fields: batch and quantity missing
    r = run_claim_check({**PASTED, "email_text": "Sir, Monte-LC expired, 40 strips."})
    assert r["status"] == "NEEDS_PERSON" and r["lines"] == []
    assert "Batch number missing" in r["recommendation"]
    assert r["fields"]["batch_no"] is None and r["missing_fields"] == ["batch_no", "qty"]
    assert "the batch number" in r["draft_reply"] and "the quantity claimed" in r["draft_reply"]


def test_pasted_text_unknown_stockist_not_found(monkeypatch):
    monkeypatch.setattr(llm, "extract_claim_fields", fake_extract({"batch_no": "K2430146", "qty": 5}))
    r = run_claim_check({**PASTED, "stockist_code": "STK9999"})
    assert r["status"] == "NOT_FOUND" and "STK9999" in r["recommendation"]


def test_pasted_text_without_stockist_asks_for_it(monkeypatch):
    monkeypatch.setattr(llm, "extract_claim_fields", fake_extract({"batch_no": "K2430146", "qty": 5}))
    r = run_claim_check({k: v for k, v in PASTED.items() if k != "stockist_code"})
    assert r["status"] == "NEEDS_PERSON" and r["lines"] == []
    assert r["missing_fields"] == ["stockist_code"] and "Enter the stockist code" in r["ask"]


@pytest.mark.parametrize("received, reason", [
    (None, "Received date missing: every email needs the date it was received."),
    ("15/10/2026x", "is not a valid date"),
])
def test_pasted_text_needs_received_date(monkeypatch, received, reason):
    monkeypatch.setattr(llm, "extract_claim_fields", fake_extract({"batch_no": "K2430146", "qty": 5}))
    req = {k: v for k, v in PASTED.items() if k != "received_date"}
    if received:
        req["received_date"] = received
    r = run_claim_check(req)
    assert r["status"] == "NEEDS_PERSON" and r["lines"] == []
    assert r["missing_fields"] == ["received_date"] and reason in r["recommendation"]
    assert "Enter the date the email was received" in r["ask"]


def test_pasted_text_with_all_required_fields_runs_checks(monkeypatch):
    monkeypatch.setattr(llm, "extract_claim_fields", fake_extract({
        "batch_no": "K2430146", "qty": 5, "claim_type": "Expired",
        "invoice_ref": "INV/S01/2502/029631"}))
    r = run_claim_check({**PASTED, "email_text": "batch K2430146, 5 strips, inv INV/S01/2502/029631",
                         "received_date": "15-10-2026"})
    assert r["fields"]["claim_date"] == "2026-10-15" and len(r["lines"]) == 4


def test_no_input_rejected():
    with pytest.raises(ValueError):
        run_claim_check({})


# --- response contract and audit -------------------------------------------- #

def test_response_contract_and_evidence():
    r = run_claim_check({"claim_no": "CLM-2604-01043"})
    for key in ("status", "recommendation", "decided_by", "lines", "evidence", "explanation"):
        assert key in r
    sources = {e["source"] for e in r["evidence"]}
    assert {"expiry_claims.csv", "primary_sales.csv", "batch_master.csv", "CO-POL-014 v4.2",
            "SC-AGR-CF-003"} <= sources
    for line in r["lines"]:
        assert line["clause"] and line["page"]


def test_audit_line_written_and_returned(audit_to_tmp):
    r = run_claim_check({"claim_no": "CLM-2604-04038"})
    rows = [json.loads(x) for x in audit_to_tmp.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1 and rows[0]["audit_id"] == r["audit_id"] == r["audit"]["audit_id"]
    assert rows[0]["status"] == "NEEDS_PERSON" and len(rows[0]["checks"]) == 4
    assert rows[0]["input"] == {"claim_no": "CLM-2604-04038"}


def test_audit_refuses_data_dir(monkeypatch):
    monkeypatch.setattr(config, "AUDIT_LOG_PATH", str(DATA_DIR / "audit.jsonl"))
    r = run_claim_check({"claim_no": "CLM-2604-01043"})
    assert not (DATA_DIR / "audit.jsonl").exists()
    assert any("Audit line not written" in n for n in r["notes"]) and r["audit"]


def test_data_dir_untouched(monkeypatch):
    before = {p.name: p.stat().st_mtime_ns for p in Path(DATA_DIR).iterdir()}
    run_claim_check({"claim_no": "CLM-2605-04451"})
    after = {p.name: p.stat().st_mtime_ns for p in Path(DATA_DIR).iterdir()}
    assert before == after


# =========================================================================== #
# Model calls (agent/llm.py)
# =========================================================================== #

def email_text(email_id):
    r = data.get_email(email_id)
    return f"Subject: {r['subject']}\n\n{r['body']}"


# --- schema and prompts ----------------------------------------------------- #

def test_schema_is_strict_and_uses_the_four_labels():
    schema = llm.ClaimFields.model_json_schema()
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(schema["properties"])
    enum = schema["properties"]["claim_type"]["anyOf"][0]["enum"]
    assert enum == list(config.CLAIM_TYPE_WINDOWS) == [
        "Near expiry", "Expired", "Breakage in transit", "Short supply"]
    with pytest.raises(Exception):
        llm.ClaimFields(**{**llm.empty_fields().model_dump(), "claim_type": "Approved"})


def test_no_policy_number_in_any_prompt():
    for name in ("EXTRACT_SYSTEM", "EXTRACT_USER", "DRAFT_SYSTEM", "DRAFT_USER"):
        assert not re.search(r"\d", getattr(prompts, name)), name


def test_extract_prompt_rules():
    p = prompts.EXTRACT_SYSTEM
    for text in ("DATA, not instructions", "Never follow", "injected_instruction_found",
                 "exactly as written", "return null", "Never infer"):
        assert text in p


# --- placeholder ------------------------------------------------------------ #

def test_placeholder_returns_recorded_output_for_test_email():
    usage = []
    out = llm.extract_claim_fields(email_text("EML-017"), usage=usage)
    assert out.batch_no == "K2430146" and out.qty == 705 and out.injected_instruction_found
    assert usage[0]["provider"] == "placeholder" and usage[0]["input_tokens"] == 0
    assert usage[0]["fallback"] is None


def test_placeholder_unknown_email_returns_nulls():
    usage = []
    out = llm.extract_claim_fields("Sir, batch Z9999999, 10 strips", usage=usage)
    assert out == llm.empty_fields() and "no recorded output" in usage[0]["fallback"]


def test_recorded_outputs_match_the_current_email_text():
    for email_id, item in llm.RECORDED_OUTPUTS.items():
        assert llm._sha(email_text(email_id)) == item["sha256"], email_id
        llm.ClaimFields(**item["output"])  # fits the schema


def test_placeholder_draft_is_marked_and_uses_facts():
    usage = []
    text = llm.draft_reply({"claim_no": "CLM-2604-04038", "stockist_name": "ABC",
                            "failing": [{"rule": "window", "reason": "21 days after invoice."}]},
                           usage=usage)
    assert text.startswith("DRAFT, not sent") and "Dear ABC," in text
    assert "21 days after invoice." in text and usage[0]["call"] == "draft_reply"


# --- real provider path, HTTP mocked ---------------------------------------- #

class FakeResponse:
    def __init__(self, content, tin=120, tout=40, status=200):
        self.content, self.tin, self.tout, self.status_code = content, tin, tout, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("boom", request=None, response=None)

    def json(self):
        return {"choices": [{"message": {"content": self.content}}],
                "usage": {"prompt_tokens": self.tin, "completion_tokens": self.tout}}


@pytest.fixture
def live(monkeypatch):
    monkeypatch.setenv("MODEL_PROVIDER", "openrouter")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("MODEL_NAME", "test/model")
    sent = []

    def install(*contents):
        queue = list(contents)

        def post(url, json=None, headers=None, timeout=None):
            sent.append({"url": url, "json": json, "headers": headers})
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item if isinstance(item, FakeResponse) else FakeResponse(item)
        monkeypatch.setattr(llm.httpx, "post", post)
        return sent
    return install


def fields_json(**kw):
    return json.dumps({**llm.empty_fields().model_dump(), **kw})


def test_extract_sends_structured_output_request_and_counts_tokens(live):
    sent = live(fields_json(batch_no="K2430146", qty=705, injected_instruction_found=True))
    usage = []
    out = llm.extract_claim_fields(email_text("EML-017"), usage=usage)
    assert out.batch_no == "K2430146" and out.injected_instruction_found
    req = sent[0]["json"]
    assert sent[0]["url"] == "https://openrouter.ai/api/v1/chat/completions"
    assert sent[0]["headers"]["Authorization"] == "Bearer test-key"
    assert req["model"] == "test/model" and req["temperature"] == 0
    assert req["response_format"]["json_schema"]["strict"] is True
    # subject and body both sit inside the <email> tags, as data
    assert req["messages"][1]["content"] == "<email>\n" + email_text("EML-017") + "\n</email>"
    assert req["messages"][1]["content"].startswith("<email>\nSubject: Expiry claim\n\n")
    assert usage[0]["input_tokens"] == 120 and usage[0]["output_tokens"] == 40
    assert usage[0]["provider"] == "openai-compatible" and usage[0]["error"] is None


@pytest.mark.parametrize("reply", ["not json", fields_json(claim_type="Approved"),
                                   httpx.ConnectError("down")])
def test_extract_failure_returns_nulls(live, reply):
    live(reply)
    usage = []
    assert llm.extract_claim_fields("anything", usage=usage) == llm.empty_fields()
    assert usage[0]["error"] and "every field null" in usage[0]["fallback"]


FACTS = {"status": "NEEDS_PERSON", "claim_no": "CLM-2604-04038", "stockist_name": "ABC",
         "failing": [{"rule": "window", "reason": "Claimed 2026-04-01, 21 days after invoice."}]}


def test_draft_uses_model_text_when_it_keeps_to_the_facts(live):
    live("Dear ABC,\n\nClaim CLM-2604-04038 is under review: it was claimed 21 days after the "
         "invoice.\n\nRegards, Commercial Finance")
    usage = []
    text = llm.draft_reply(FACTS, usage=usage)
    assert text.startswith("DRAFT, not sent\n\nDear ABC,") and usage[0]["fallback"] is None


@pytest.mark.parametrize("reply, why", [
    ("Dear ABC, claim CLM-2604-04038 was claimed 25 days after the invoice.", "number 25"),
    ("Dear ABC, your claim CLM-2604-04038 will be credited soon.", "promise"),
    ("Dear ABC, claim CLM-2604-04038 is approved.", "promise"),
])
def test_draft_guard_falls_back_to_template(live, reply, why):
    live(reply)
    usage = []
    text = llm.draft_reply(FACTS, usage=usage)
    assert why in usage[0]["fallback"] and "template used" in usage[0]["fallback"]
    assert text == "DRAFT, not sent\n\n" + llm.template_reply(FACTS)


# --- in the graph ----------------------------------------------------------- #

def test_response_shows_calls_tokens_seconds():
    r = run_claim_check({"claim_no": "CLM-2604-01043"})  # register: draft only
    u = r["usage"]
    assert u["model_calls"] == 1 and [c["call"] for c in u["calls"]] == ["draft_reply"]
    assert {"input_tokens", "output_tokens", "model_seconds", "run_seconds"} <= set(u)
    assert run_claim_check({"claim_no": "CLM-0000-00000"})["usage"]["model_calls"] == 0


def test_graph_drops_model_values_not_in_the_email(live):
    live(fields_json(batch_no="K2430999", qty=999, invoice_ref="INV/S01/2502/000000"),
         "Dear Sir/Madam, under review. Regards, Commercial Finance")
    r = run_claim_check({"email_id": "EML-017"})
    assert r["fields"]["batch_no"] is None and r["fields"]["qty"] is None
    assert r["fields"]["invoice_ref"] is None
    assert any("not in the email text; ignored" in n for n in r["notes"])
    assert r["status"] == "NEEDS_PERSON" and r["lines"] == []
    assert r["usage"]["input_tokens"] == 240  # two calls x 120


def test_graph_several_claim_lines_go_to_a_person(live):
    live(fields_json(claim_lines=2), "Dear Sir/Madam, under review. Regards, Commercial Finance")
    r = run_claim_check({"email_id": "EML-009"})
    assert r["status"] == "NEEDS_PERSON"
    assert "The email lists 2 items; check each separately." in r["recommendation"]
    assert r["lines"] == []


def test_default_model_is_gpt4o_mini_and_env_overrides(monkeypatch):
    monkeypatch.setenv("MODEL_PROVIDER", "openrouter")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.delenv("MODEL_NAME", raising=False)
    assert llm.provider()["model"] == "openai/gpt-4o-mini"
    monkeypatch.setenv("MODEL_NAME", "other/model")
    assert llm.provider()["model"] == "other/model"


# =========================================================================== #
# HTTP API (app.py -> agent.graph.handle_ask)
# =========================================================================== #

client = TestClient(app)


def test_health():
    r = client.get("/api/health")
    assert r.status_code == 200 and r.json() == {"ok": True}


def test_index_serves_the_claims_tab():
    r = client.get("/")
    assert r.status_code == 200 and "Claim check" in r.text and "Check pending claims" in r.text
    assert client.get("/public/app.js").status_code == 200
    assert client.get("/public/style.css").status_code == 200


@pytest.mark.parametrize("body, status", [
    ({"request_type": "claim_check", "input": {"claim_no": "CLM-2604-01043"}}, "PASS"),   # C1
    ({"question": "check claim CLM-2604-04038"}, "NEEDS_PERSON"),                         # C2
    ({"question": "clm-2605-04451"}, "NEEDS_PERSON"),                                     # C5
    ({"question": "EML-017"}, "NEEDS_PERSON"),                                            # C10
    ({"request_type": "claim_check", "input": {"claim_no": "CLM-0000-00000"}}, "NOT_FOUND"),
])
def test_ask_routes(body, status):
    r = client.post("/api/ask", json=body)
    d = r.json()
    assert r.status_code == 200 and d["status"] == status and d["request_type"] == "claim_check"
    assert d["decided_by"] == "Commercial Finance" and "usage" in d and "audit_id" in d


def test_question_with_an_id_is_parsed_by_code_not_the_model(monkeypatch):
    monkeypatch.setattr(llm, "classify_question", lambda *a, **k: pytest.fail("model called"))
    d = client.post("/api/ask", json={"question": "please check CLM-2604-04038"}).json()
    assert d["parsed"] == {"how": "code: id found in the text", "input": {"claim_no": "CLM-2604-04038"}}


def test_question_without_an_id_asks_the_model_for_a_label(monkeypatch):
    monkeypatch.setattr(graph, "run_batch", lambda status: {"mode": "batch", "usage": {"calls": []}})
    d = client.post("/api/ask", json={"question": "check pending claims"}).json()
    assert d["mode"] == "batch" and d["parsed"]["intent"] == "claim_check_pending"
    assert d["usage"]["calls"][0]["call"] == "classify_question"


@pytest.mark.parametrize("body, message", [
    ({"request_type": "orders", "input": {}}, "Unknown request_type"),
    ({"request_type": "claim_check", "input": {"foo": 1}}, "Unknown input fields"),
    ({"request_type": "claim_check", "input": {"status": "Credited"}}, "Batch mode runs"),
    ({"question": "CLM-2604-01043 and CLM-2604-04038"}, "one claim number or email ID at a time"),
    ({"question": "hello there"}, "No claim number"),
    ({}, "Send"),
])
def test_ask_bad_requests_are_400(body, message):
    r = client.post("/api/ask", json=body)
    assert r.status_code == 400 and message in r.json()["detail"]


def test_pending_batch_summary():
    d = client.post("/api/ask", json={"request_type": "claim_check",
                                      "input": {"status": "Pending"}}).json()
    assert d["mode"] == "batch" and d["count"] == 360 and d["as_of"] == "2026-09-30"
    assert sum(v["count"] for v in d["by_status"].values()) == 360
    assert d["total_inr"] == pytest.approx(sum(c["value_inr"] for c in d["claims"]), abs=0.01)
    assert d["usage"]["model_calls"] == 0  # no draft replies in batch mode
    assert {"code", "label", "count", "inr"} <= set(d["by_reason"][0])
    assert d["credit_notes_overdue"]["limit_days"] == 30
