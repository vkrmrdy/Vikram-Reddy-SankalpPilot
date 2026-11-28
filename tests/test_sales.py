"""Stockist sales: the scheme rules (CO-POL-014 §4, Annexure B) at, just below and just above
every limit, and the sales lookups over the data. No API key needed."""

from datetime import date

import pytest
from langchain_core.tools import BaseTool

import config as cfg
from agent import data, rules, tools
from agent.rules import (
    FAIL, NOT_FOUND, PASS, REJECTED, UNKNOWN,
    batch_not_invoiced_note, check_sales_inputs, check_scheme_moq, check_scheme_terms,
    check_scheme_window, fmt_dec, months_before, order_history, purchases_by_month,
    returns_summary, scheme_order, scheme_orders, scheme_stock_norm, scheme_terms_free,
    share_on_scheme, sku_summary,
)


def line(invoice_date, paid, free=0, ordered=None, code=None, sku="PFL1301", inv="INV/1"):
    return {"invoice_no": inv, "invoice_date": invoice_date, "sku_code": sku,
            "ordered": paid + free if ordered is None else ordered, "paid": paid, "free": free,
            "scheme_code": code, "evidence": []}


# --- config ----------------------------------------------------------------- #

def test_config_values_and_sources():
    assert cfg.SCHEME_MOQ_MULTIPLIER.value == 1.5 and cfg.SCHEME_MOQ_MONTHS.value == 3
    assert cfg.SCHEME_MOQ_MONTHS.section == "Annexure B" and cfg.SCHEME_MOQ_MONTHS.page == 5
    assert cfg.SCHEME_VALID_FROM_DAY.value == 22 and cfg.SCHEME_VALID_FROM_DAY.page == 5
    assert cfg.SCHEME_CAP_PCT.value == 3.0 and cfg.SCHEME_CAP_PCT.cite() == "CO-POL-014 v4.2 §4.4, p.2"
    assert cfg.DATA_START == date(2024, 4, 1)
    assert data.get_store().sales["invoice_date"].min().date() == cfg.DATA_START  # first invoice


def test_scheme_terms_from_annexure_b():
    t = cfg.SCHEME_TERMS
    assert len(t) == 18
    assert t["QS-FY25Q1-A"] == t["QS-FY25Q2-A"] == (10, 1)
    assert all(v == (10, 2) for k, v in t.items()
               if k.endswith("-A") and k not in ("QS-FY25Q1-A", "QS-FY25Q2-A"))
    assert all(v == (10, 1) for k, v in t.items() if k.endswith("-B"))
    assert "PFL1301" in cfg.SCHEME_SKUS["QS-FY27Q2-A"] and "PFL1301" not in cfg.SCHEME_SKUS["QS-FY27Q2-B"]


def test_scheme_register_is_cited_from_config():
    p = cfg.SCHEME_CIRCULARS
    assert p.cite() == "CO-POL-014 v4.2 Annexure B, p.5" and set(p.value) == set(cfg.SCHEME_REGISTER)
    # the quarter of each scheme code is its circular's Indian FY quarter
    assert all(code[3:9] == rules.fy_quarter(s.valid_from) for code, s in cfg.SCHEME_REGISTER.items())
    assert rules.SCHEME_RULE_LABEL["stock_norm"] == "Stock norm (2.5 months)"


def test_scheme_codes_in_the_data_are_all_in_annexure_b():
    codes = set(data.get_store().sales["scheme_code"].dropna())
    assert codes == set(cfg.SCHEME_REGISTER)


# --- inputs ----------------------------------------------------------------- #

STK = {"stockist_code": "STK0007"}
B2430142 = {"batch_no": "B2430142", "sku_code": "PFL1301"}
PFL1301, PFL1001 = {"sku_code": "PFL1301"}, {"sku_code": "PFL1001"}


@pytest.mark.parametrize("args, status, phrase", [
    ((None, None), REJECTED, "A stockist code is required"),
    (("", None), REJECTED, "A stockist code is required"),
    (("STK9999", None), NOT_FOUND, "Stockist STK9999 is not in stockist_master"),
    (("STK0007", STK, "Z9999999", None), NOT_FOUND, "Batch Z9999999 is not in batch_master"),
    (("STK0007", STK, None, None, "PFL9999", None), NOT_FOUND, "SKU PFL9999 is not in sku_master"),
    (("STK0007", STK, "B2430142", B2430142, "PFL1001", PFL1001), REJECTED,
     "Batch B2430142 belongs to PFL1301, not PFL1001"),  # T13
])
def test_sales_inputs_rejected_or_not_found(args, status, phrase):
    r = check_sales_inputs(*args)
    assert r["status"] == status and phrase in r["reason"] and r["sku_code"] is None


def test_sales_inputs_give_the_sku():
    assert check_sales_inputs("STK0007", STK, "B2430142", B2430142)["sku_code"] == "PFL1301"
    assert check_sales_inputs("STK0007", STK, sku_code="PFL1301", sku_row=PFL1301)["sku_code"] == "PFL1301"
    same = check_sales_inputs("STK0007", STK, "B2430142", B2430142, "PFL1301", PFL1301)
    assert same["status"] is None and same["sku_code"] == "PFL1301"
    neither = check_sales_inputs("STK0007", STK)  # list every SKU
    assert neither["status"] is None and neither["sku_code"] is None


def test_unknown_codes_through_the_lookups():
    assert tools.stockist.invoke({"stockist_code": "STK9999"}) is None
    assert tools.stockist_order_lines.invoke({"stockist_code": "STK9999"}) == []
    assert tools.stockist_order_lines.invoke({"stockist_code": "STK0007", "sku_code": "PFL9999"}) == []
    assert tools.stockist_claims.invoke({"stockist_code": "STK9999"}) == []
    assert tools.stockist_batch_invoices.invoke({"stockist_code": "STK0007", "batch_no": "Z9999999"}) == []


def test_batch_never_invoiced_to_the_stockist():  # T9
    rows = tools.stockist_batch_invoices.invoke({"stockist_code": "STK0007", "batch_no": "G2530151"})
    assert rows == [] and tools.batch.invoke({"batch_no": "G2530151"})["sku_code"] == "PFL1301"
    assert batch_not_invoiced_note("G2530151", "STK0007", rows) == \
        "Batch G2530151 was never invoiced to STK0007."
    assert batch_not_invoiced_note("B2430142", "STK0007", [{"paid": 1}]) is None


# --- A order history ---------------------------------------------------------- #

def test_order_history_counts_each_line_once_and_values_paid_at_pts():
    lines = [line(date(2026, 8, 3), 90, 0, ordered=100, inv="INV/A"),
             line(date(2026, 8, 20), 50, 10, code="QS-FY27Q2-A", inv="INV/B"),
             line(date(2026, 9, 27), 0, 0, ordered=40, inv="INV/C")]  # all cut
    h = order_history(lines, 157.6)
    aug, sep = h["months"]
    assert aug["month"] == "2026-08" and aug["ordered"] == 160 and aug["supplied"] == 150
    assert aug["cut"] == 10 and aug["value_inr"] == round(140 * 157.6, 2)
    assert aug["scheme_codes"] == ["QS-FY27Q2-A"] and aug["invoices"] == ["INV/A", "INV/B"]
    assert sep["cut"] == 40 and sep["supplied"] == 0
    assert h["total"]["order_lines"] == 3 and h["total"]["cut"] == 50
    assert "Sch. 2 §2.4" in h["basis"]


def test_order_history_period():
    lines = [line(date(2026, 7, 31), 10), line(date(2026, 8, 1), 20), line(date(2026, 9, 1), 30)]
    h = order_history(lines, 1.0, start=date(2026, 8, 1), end=date(2026, 8, 31))
    assert [m["month"] for m in h["months"]] == ["2026-08"] and h["total"]["paid"] == 20


def test_stk0007_pfl1301_history():
    lines = tools.stockist_order_lines.invoke({"stockist_code": "STK0007", "sku_code": "PFL1301"})
    t = order_history(lines, 157.6)["total"]
    assert t["order_lines"] == 40 and t["paid"] == 17124 and t["free"] == 1031
    assert t["cut"] == t["ordered"] - t["supplied"] and t["value_inr"] == round(17124 * 157.6, 2)
    assert all(ln["invoice_date"] >= cfg.DATA_START for ln in lines)


# --- B scheme orders: MOQ ------------------------------------------------------- #

SEP_2026 = date(2026, 9, 1)
FLAT = {"2026-06": 100, "2026-07": 100, "2026-08": 100}  # average 100 -> MOQ 150


@pytest.mark.parametrize("ordered, outcome", [(149, FAIL), (150, PASS), (151, PASS)])
def test_moq_just_below_at_above(ordered, outcome):
    r = check_scheme_moq(ordered, SEP_2026, FLAT)
    assert r["outcome"] == outcome and r["moq"] == 150.0 and r["average"] == 100.0
    assert [m["month"] for m in r["months"]] == ["2026-06", "2026-07", "2026-08"]
    assert ("not met" in r["reason"]) == (outcome == FAIL)


def test_moq_history_before_apr_2024_cannot_be_checked():
    r = check_scheme_moq(428, date(2024, 6, 1), {"2024-04": 271, "2024-05": 483})  # T3
    assert r["outcome"] == UNKNOWN and r["moq"] is None
    assert r["reason"] == "MOQ cannot be checked: purchase history starts Apr 2024 (Mar 2024 missing)."
    # July 2024 looks back at Apr, May, Jun 2024: all in the data, so it is checked
    july = check_scheme_moq(1, date(2024, 7, 1), {"2024-04": 100, "2024-05": 100, "2024-06": 100})
    assert july["outcome"] == FAIL and july["moq"] == 150.0


def test_months_before_crosses_the_year():
    assert months_before(date(2025, 2, 1), 3) == [date(2024, 11, 1), date(2024, 12, 1), date(2025, 1, 1)]


def test_moq_has_no_float_drift():
    # 1.5 x 2,074 / 3 = 1,037.0 exactly: 1,037 ordered meets it
    r = check_scheme_moq(1037, SEP_2026, {"2026-06": 1064, "2026-07": 459, "2026-08": 551})
    assert r["outcome"] == PASS and r["moq"] == 1037.0


# --- B scheme orders: terms, window, §4.5 ----------------------------------------- #

def test_terms_floor_19_paid_gives_2_free_not_3_8():
    assert scheme_terms_free(19, 2) == 2 and scheme_terms_free(9, 2) == 0 and scheme_terms_free(20, 2) == 4


@pytest.mark.parametrize("free, outcome, phrase", [
    (1, PASS, "1 fewer than the terms give"), (2, PASS, "as the terms give"),
    (3, FAIL, "1 free pack above terms"),
])
def test_terms_given_vs_by_terms(free, outcome, phrase):
    r = check_scheme_terms("QS-FY27Q2-A", [line(date(2026, 9, 27), 19, free)])
    assert r["outcome"] == outcome and r["free_by_terms"] == 2 and phrase in r["reason"]
    assert "10 + 2 free: floor(19 / 10) x 2" in r["reason"] and r["clause"] == "Annexure B"


def test_terms_floor_is_per_invoice_line():
    lines = [line(date(2026, 9, 23), 19, 2, inv="INV/1"), line(date(2026, 9, 24), 19, 2, inv="INV/2")]
    r = check_scheme_terms("QS-FY27Q2-A", lines)  # 2 + 2, not floor(38 / 10) x 2 = 6
    assert r["free_by_terms"] == 4 and r["outcome"] == PASS


@pytest.mark.parametrize("day, outcome", [(21, FAIL), (22, PASS), (30, PASS)])
def test_window_22nd_to_month_end(day, outcome):
    r = check_scheme_window("QS-FY27Q2-A", [line(date(2026, 9, day), 10)])
    assert r["outcome"] == outcome and r["clause"] == "Annexure B" and r["page"] == 5


def test_window_sku_not_on_the_circular():
    r = check_scheme_window("QS-FY27Q2-B", [line(date(2026, 9, 25), 10, sku="PFL1301")])
    assert r["outcome"] == FAIL and "not on circular SC/26/09's SKU list" in r["reason"]


def test_stock_norm_is_never_verified():
    r = scheme_stock_norm()
    assert r["outcome"] == UNKNOWN and r["clause"] == "§4.5" and r["page"] == 3
    assert r["reason"] == ("Cannot be verified from the data. §4.5 compares closing stock with "
                           "average secondary sales; the policy notes that secondary sales (SSS) "
                           "are not received for this portfolio.")


def test_all_cut_scheme_order_earned_no_free_packs():
    r = scheme_order("QS-FY27Q2-A", [line(date(2026, 9, 26), 0, 0, ordered=848)], {}, 157.6)
    assert r["supplied"] == 0 and r["free"] == 0 and r["free_value_inr"] == 0.0
    assert r["notes"] == ["Nothing was supplied (all cut); no free packs were earned."]
    assert [c["name"] for c in r["checks"]] == ["moq", "terms", "window", "stock_norm"]


def test_scheme_code_not_in_annexure_b():
    r = scheme_order("QS-FY99Q1-A", [line(date(2026, 9, 26), 10, 2)], {}, 1.0)
    assert [c["outcome"] for c in r["checks"]] == [UNKNOWN] * 4
    assert "not in Annexure B" in r["checks"][0]["reason"]


# --- B on the data: STK0007 + PFL1301 (T1-T4), STK0063 + PFL1101 (T7, T8) ---------- #

@pytest.fixture(scope="module")
def stk0007_schemes():
    lines = tools.stockist_order_lines.invoke({"stockist_code": "STK0007", "sku_code": "PFL1301"})
    return {s["scheme_code"]: s for s in scheme_orders(lines, 157.6)}


def by_check(s):
    return {c["name"]: c for c in s["checks"]}


def test_t1_qs_fy27q2_a(stk0007_schemes):
    s = stk0007_schemes["QS-FY27Q2-A"]
    assert s["dates"] == ["2026-09-27"] and (s["ordered"], s["paid"], s["free"]) == (887, 739, 148)
    moq = by_check(s)["moq"]
    assert [m["packs"] for m in moq["months"]] == [1064, 459, 551]
    assert moq["average"] == 691.33 and moq["moq"] == 1037.0 and moq["outcome"] == FAIL
    terms = by_check(s)["terms"]
    assert terms["free_by_terms"] == 146 and terms["excess"] == 2 and terms["outcome"] == FAIL
    assert s["free_value_inr"] == 23324.80


def test_t2_all_cut_scheme_orders(stk0007_schemes):
    for code, ordered, day in (("QS-FY26Q3-A", 1372, "2025-12-26"), ("QS-FY26Q2-A", 848, "2025-09-26")):
        s = stk0007_schemes[code]
        assert s["ordered"] == ordered and s["supplied"] == 0 and s["dates"] == [day]
        assert "no free packs were earned" in s["notes"][0]


def test_t3_moq_before_the_data(stk0007_schemes):
    moq = by_check(stk0007_schemes["QS-FY25Q1-A"])["moq"]
    assert moq["outcome"] == UNKNOWN and "Mar 2024 missing" in moq["reason"]


def test_t4_qs_fy26q4_a_met(stk0007_schemes):
    s = stk0007_schemes["QS-FY26Q4-A"]
    assert s["dates"] == ["2026-03-30"] and s["ordered"] == 827
    assert by_check(s)["moq"]["moq"] == 714.5 and by_check(s)["moq"]["outcome"] == PASS
    assert by_check(s)["terms"]["free_given"] == 138 and by_check(s)["terms"]["free_by_terms"] == 136


def test_every_scheme_row_says_stock_norm_cannot_be_verified(stk0007_schemes):
    assert len(stk0007_schemes) == 10
    assert all(by_check(s)["stock_norm"]["outcome"] == UNKNOWN for s in stk0007_schemes.values())


def test_t7_t8_stk0063_pfl1101():
    lines = tools.stockist_order_lines.invoke({"stockist_code": "STK0063", "sku_code": "PFL1101"})
    s = {r["scheme_code"]: r for r in scheme_orders(lines, 1.0)}
    dec = by_check(s["QS-FY26Q3-A"])["moq"]  # T7: Dec 2025, ordered 3,866 >= 3,057.0
    assert s["QS-FY26Q3-A"]["ordered"] == 3866 and dec["moq"] == 3057.0 and dec["outcome"] == PASS
    sep = by_check(s["QS-FY27Q2-A"])["moq"]  # T8: Sep 2026, 1,898 vs 2,952.5
    assert s["QS-FY27Q2-A"]["ordered"] == 1898 and sep["moq"] == 2952.5 and sep["outcome"] == FAIL


def test_purchases_by_month_counts_paid_and_free():
    p = purchases_by_month([line(date(2026, 6, 2), 10, 2), line(date(2026, 6, 30), 5)])
    assert p == {"2026-06": 17}


# --- C returns ------------------------------------------------------------------- #

def test_share_on_scheme_is_a_fact():
    rows = tools.stockist_batch_invoices.invoke({"stockist_code": "STK0007", "batch_no": "B2430142"})
    sh = share_on_scheme(rows)  # T6: 463 + 344 + 487 paid + 49 free on QS-FY25Q2-A
    assert (sh["paid"], sh["free"], sh["packs_invoiced"]) == (1294, 49, 1343)
    assert sh["packs_on_scheme"] == 536 and sh["share_on_scheme_pct"] == 39.9
    assert sh["text"] == ("Share of this batch received on scheme: 536 of 1,343 packs (39.9%), "
                          "QS-FY25Q2-A on INV/N01/2409/013462.")
    assert "caus" not in sh["text"]
    assert share_on_scheme([])["text"] == "Batch was not invoiced to this stockist in the data."


def test_t6_returns_on_b2430142():
    claims = tools.stockist_claims.invoke({"stockist_code": "STK0007", "batch_no": "B2430142"})
    assert [c["claim_no"] for c in claims] == ["CLM-2512-00853", "CLM-2603-00726", "CLM-2605-04493"]
    rows = tools.stockist_batch_invoices.invoke({"stockist_code": "STK0007", "batch_no": "B2430142"})
    r = returns_summary(claims, {"B2430142": share_on_scheme(rows)})
    t = r["totals"]
    assert t["claims"] == 3 and t["packs_returned"] == 317 and t["credited_inr"] == 49959.20
    assert t["packs_on_batches_partly_on_scheme"] == 317
    assert r["batches"][0]["share_on_scheme_pct"] == 39.9


def test_t5_claims_for_stk0007_pfl1301():
    claims = tools.stockist_claims.invoke({"stockist_code": "STK0007", "sku_code": "PFL1301"})
    assert len(claims) == 7 and claims[-1]["claim_no"] == "CLM-2606-01574"
    assert claims[-1]["batch_no"] == "H2430145" and claims[-1]["status"] == "Pending"
    assert claims[-1]["credit_note_no"] is None and claims[0]["evidence"][0].startswith("expiry_claims.csv:")


def test_returns_summary_on_a_small_set():
    claims = [{"claim_no": "C1", "batch_no": "B1", "qty_claimed": 10, "claim_value_inr": 100.0,
               "credit_value_inr": 100.0},
              {"claim_no": "C2", "batch_no": "B2", "qty_claimed": 5, "claim_value_inr": 50.0,
               "credit_value_inr": None}]  # pending: not credited yet
    shares = {"B1": share_on_scheme([{"invoice_no": "I1", "invoice_date": None, "paid": 10,
                                      "free": 2, "scheme_code": "QS-FY27Q2-A"}]),
              "B2": share_on_scheme([{"invoice_no": "I2", "invoice_date": None, "paid": 8,
                                      "free": 0, "scheme_code": None}])}
    t = returns_summary(claims, shares)["totals"]
    assert t["packs_returned"] == 15 and t["value_inr"] == 150.0 and t["credited_inr"] == 100.0
    assert t["packs_on_batches_partly_on_scheme"] == 10
    assert t["value_on_batches_partly_on_scheme_inr"] == 100.0


# --- no batch or SKU: one row per SKU (T10) ------------------------------------------ #

def test_t10_one_summary_row_per_sku():
    lines = tools.stockist_order_lines.invoke({"stockist_code": "STK0007"})
    claims = tools.stockist_claims.invoke({"stockist_code": "STK0007"})
    rows = sku_summary(lines, claims)
    assert len(rows) == 18
    pfl1301 = next(r for r in rows if r["sku_code"] == "PFL1301")
    assert pfl1301["order_lines"] == 40 and pfl1301["scheme_orders"] == 10
    assert pfl1301["claims"] == 7 and pfl1301["free"] == 1031


def test_sales_lookups_are_tools():
    for t in (tools.stockist_order_lines, tools.stockist_batch_invoices, tools.stockist_claims):
        assert isinstance(t, BaseTool)


def test_fmt_dec():
    assert fmt_dec(1037) == "1,037.0" and fmt_dec(691.3333, 2) == "691.33"
    assert fmt_dec(295250.5) == "2,95,250.5"


# =========================================================================== #
# The stockist_sales subgraph and routing (step 3)
# =========================================================================== #

import json  # noqa: E402

import httpx  # noqa: E402

from agent import graph, llm  # noqa: E402
from agent.graph import run_claim_check, run_stockist_sales, stockist_sales_graph  # noqa: E402


@pytest.fixture(autouse=True)
def audit_to_tmp(tmp_path, monkeypatch):
    path = tmp_path / "audit.jsonl"
    monkeypatch.setattr(cfg, "AUDIT_LOG_PATH", str(path))
    return path


def sales_order(request):
    return [node for chunk in stockist_sales_graph.stream({"request": request},
                                                          stream_mode="updates") for node in chunk]


def test_sales_node_names_follow_the_spec():
    nodes = set(stockist_sales_graph.get_graph().nodes) - {"__start__", "__end__"}
    assert nodes == {"validate_inputs", "lookup_stockist", "resolve_batch_or_sku", "gather_sales",
                     "order_history", "scheme_orders", "returns", "build_response", "explain",
                     "write_audit"}


def test_sales_fan_out_and_fan_in_edges():
    edges = {(e.source, e.target) for e in stockist_sales_graph.get_graph().edges}
    for n in graph.SALES_SECTIONS:
        assert ("gather_sales", n) in edges and (n, "build_response") in edges
    assert ("build_response", "explain") in edges and ("explain", "write_audit") in edges


def test_three_sections_run_before_build_response_once():
    order = sales_order({"stockist_codes": ["STK0007"], "sku_codes": ["PFL1301"]})
    assert order[:4] == ["validate_inputs", "lookup_stockist", "resolve_batch_or_sku", "gather_sales"]
    assert set(order[4:7]) == set(graph.SALES_SECTIONS)
    assert order.count("build_response") == 1
    assert order[7:] == ["build_response", "explain", "write_audit"]


def test_summary_mode_skips_the_sections():
    order = sales_order({"stockist_codes": ["STK0007"]})
    assert not set(graph.SALES_SECTIONS) & set(order)
    assert order[-3:] == ["build_response", "explain", "write_audit"]


def test_stopped_request_skips_to_build_response():
    order = sales_order({"batch_nos": ["B2430142"]})
    assert order == ["validate_inputs", "build_response", "explain", "write_audit"]


# --- routing from a message ---------------------------------------------------- #

def test_sales_report_message_routes_to_the_sales_node():  # S1, T10
    r = run_claim_check({"message": "sales report for STK0007"})
    assert r["flow"] == "stockist_sales" and r["intake"]["intent"] == "STOCKIST_SALES"
    assert r["status"] == "REPORT" and r["mode"] == "summary" and len(r["summary"]) == 18
    assert r["ask"].startswith("Pick one SKU") and r["order_history"] is None
    assert [c["call"] for c in r["usage"]["calls"]] == ["classify_request", "explain"]


def test_a_product_name_is_never_turned_into_an_sku():  # S2
    r = run_claim_check({"message": "show sales for STK0007 Montelukast"})
    assert r["mode"] == "summary" and r["inputs"]["sku_code"] is None
    assert "a product name is never matched to an SKU code" in r["notes"][0]


def test_model_sku_not_in_the_text_is_dropped(monkeypatch):
    # the model "helpfully" turns Montelukast into PFL1301; code drops it (not in the text)
    out = llm.RequestClassification(**{**llm.EMPTY_ENTITIES, "intent": "STOCKIST_SALES",
                                       "confidence": "high", "reason": "test",
                                       "stockist_codes": ["STK0007"], "sku_codes": ["PFL1301"]})
    monkeypatch.setattr(llm, "classify_request", lambda message, usage=None: out)
    r = run_claim_check({"message": "show sales for STK0007 Montelukast"})
    assert r["mode"] == "summary" and r["inputs"]["sku_code"] is None


def test_order_summary_for_one_sku():  # S3, T1-T5
    r = run_claim_check({"message": "order summary for STK0007 PFL1301"})
    assert r["flow"] == "stockist_sales" and r["status"] == "REPORT" and r["mode"] == "detail"
    assert r["sku"]["sku_code"] == "PFL1301" and r["decided_by"] == "RSM (Sales)"
    assert r["order_history"]["total"]["order_lines"] == 40                  # A
    schemes = {s["scheme_code"]: s for s in r["scheme_orders"]}               # B
    assert len(schemes) == 10 and schemes["QS-FY27Q2-A"]["free_value_inr"] == 23324.8
    assert all(c["outcome"] == "UNKNOWN" for s in r["scheme_orders"] for c in s["checks"]
               if c["name"] == "stock_norm")
    assert r["returns"]["totals"]["claims"] == 7                             # C
    assert r["stock_norm"].startswith("Cannot be verified from the data.")
    assert len(r["lines"]) == 40  # 10 scheme orders x 4 checks


def test_sales_by_batch_narrows_returns_to_the_batch():  # S4, T6b
    r = run_claim_check({"message": "sales report for STK0007 batch B2430142"})
    assert r["sku"]["sku_code"] == "PFL1301" and r["fields"]["batch_no"] == "B2430142"
    assert r["batch"]["expiry_date"] == "2026-01-31" and r["batch"]["invoiced"]["packs_invoiced"] == 1343
    assert [c["claim_no"] for c in r["returns"]["claims"]] == [
        "CLM-2512-00853", "CLM-2603-00726", "CLM-2605-04493"]
    assert r["returns"]["batches"][0]["share_on_scheme_pct"] == 39.9
    assert len(r["scheme_orders"]) == 10  # the SKU's scheme orders, as for PFL1301


def test_claim_message_still_goes_to_the_claim_node():  # R1
    r = run_claim_check({"message": "check claim CLM-2604-01043"})
    assert r["flow"] == "claim_check" and r["status"] == "PASS"  # C1, unchanged


# --- evidence, explanation, audit ---------------------------------------------- #

def test_report_shows_its_sources():
    r = run_stockist_sales({"stockist_code": "STK0007", "sku_code": "PFL1301"})
    sources = {e["source"] for e in r["evidence"]}
    assert {"stockist_master.csv", "sku_master.csv", "primary_sales.csv", "expiry_claims.csv",
            "CO-POL-014 v4.2", "SC-AGR-CF-003"} <= sources
    clauses = {(e["source"], e.get("clause"), e.get("page")) for e in r["evidence"] if "clause" in e}
    assert ("CO-POL-014 v4.2", "§4.5", 3) in clauses
    assert ("CO-POL-014 v4.2", "Annexure B", 5) in clauses
    rows = [(e["source"], e["row"]) for e in r["evidence"] if "row" in e]
    assert len(rows) == len(set(rows))  # each source row once
    for line in r["lines"]:
        assert line["clause"] and line["page"]


def test_placeholder_explanation_is_the_headline():
    r = run_stockist_sales({"stockist_code": "STK0007", "sku_code": "PFL1301"})
    assert r["explanation"] == r["recommendation"] and not llm.ADVICE.search(r["explanation"])
    assert r["usage"]["calls"][-1]["call"] == "explain"


def test_audit_line_written_for_the_sales_flow(audit_to_tmp):
    r = run_stockist_sales({"stockist_code": "STK0007", "sku_code": "PFL1301"})
    rows = [json.loads(x) for x in audit_to_tmp.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1 and rows[0]["flow"] == "stockist_sales"
    assert rows[0]["audit_id"] == r["audit_id"] and rows[0]["status"] == "REPORT"


@pytest.fixture
def live_model(monkeypatch):
    monkeypatch.setenv("MODEL_PROVIDER", "openrouter")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")

    def install(content):
        class Resp:
            status_code = 200

            def raise_for_status(self):
                pass

            def json(self):
                return {"choices": [{"message": {"content": content}}],
                        "usage": {"prompt_tokens": 100, "completion_tokens": 30}}
        monkeypatch.setattr(llm.httpx, "post", lambda *a, **k: Resp())
    return install


FACTS = {"headline": "STK0007 bought 1,343 packs; the stock norm cannot be verified.",
         "packs": 1343}


def test_explain_uses_model_text_that_keeps_to_the_facts(live_model):
    live_model("STK0007 bought 1,343 packs. The stock norm cannot be verified.")
    usage = []
    text = llm.explain(FACTS, usage=usage)
    assert text == "STK0007 bought 1,343 packs. The stock norm cannot be verified."
    assert usage[0]["fallback"] is None and usage[0]["call"] == "explain"


@pytest.mark.parametrize("text, why", [
    ("STK0007 bought 1,344 packs.", "number 1,344"),
    ("STK0007 bought 1,343 packs; the RSM should stop the scheme.", "advice"),
    ("Returns rose because of the scheme.", "advice or a cause"),
])
def test_explain_guard_falls_back_to_the_headline(live_model, text, why):
    live_model(text)
    usage = []
    assert llm.explain(FACTS, usage=usage) == FACTS["headline"]
    assert why in usage[0]["fallback"]


def test_explain_model_error_falls_back(monkeypatch):
    monkeypatch.setenv("MODEL_PROVIDER", "openrouter")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")

    def boom(*a, **k):
        raise httpx.ConnectError("down")
    monkeypatch.setattr(llm.httpx, "post", boom)
    usage = []
    assert llm.explain(FACTS, usage=usage) == FACTS["headline"] and usage[0]["error"]


# --- inputs through the graph (T9, T11, T12, T13) ------------------------------- #

@pytest.mark.parametrize("request_, status, code, phrase", [
    ({"batch_no": "B2430142"}, "REJECTED", "no_stockist", "A stockist code is required."),  # T11
    ({"stockist_code": "STK9999", "sku_code": "PFL1301"}, "NOT_FOUND", "not_found",          # T12
     "Stockist STK9999 is not in stockist_master."),
    ({"stockist_code": "STK0007", "batch_no": "B2430142", "sku_code": "PFL1001"}, "REJECTED",
     "batch_sku_differ", "Batch B2430142 belongs to PFL1301, not PFL1001."),                # T13
    ({"stockist_code": "STK0007", "batch_no": "Z9999999"}, "NOT_FOUND", "not_found",
     "Batch Z9999999 is not in batch_master."),
    ({"stockist_code": "STK0007", "start": "2026-13-01"}, "REJECTED", "bad_period",
     "not valid dates"),
    ({"stockist_code": "STK0007", "start": "2026-09-01", "end": "2026-08-01"}, "REJECTED",
     "bad_period", "after it ends"),
])
def test_sales_stops(request_, status, code, phrase):
    r = run_stockist_sales(request_)
    assert r["status"] == status and r["reason_codes"] == [code] and phrase in r["recommendation"]
    assert r["usage"]["model_calls"] == 0 and r["explanation"] == r["recommendation"]


def test_several_stockists_rejected():
    out = stockist_sales_graph.invoke({"request": {"stockist_codes": ["STK0007", "STK0063"]}})
    assert out["response"]["status"] == "REJECTED"
    assert out["response"]["reason_codes"] == ["several_stockists"]


def test_t9_batch_never_invoiced_still_shows_the_sku_history():
    r = run_stockist_sales({"stockist_code": "STK0007", "batch_no": "G2530151"})
    assert r["status"] == "REPORT" and r["sku"]["sku_code"] == "PFL1301"
    assert "Batch G2530151 was never invoiced to STK0007. The PFL1301 history is shown." in r["notes"]
    assert r["order_history"]["total"]["order_lines"] == 40


def test_period_limits_the_report():
    r = run_stockist_sales({"stockist_code": "STK0007", "sku_code": "PFL1301",
                            "start": "2026-07-01", "end": "2026-09-30"})
    assert all(m["month"] >= "2026-07" for m in r["order_history"]["months"])
    assert [s["scheme_code"] for s in r["scheme_orders"]] == ["QS-FY27Q2-A"]
    moq = next(c for c in r["scheme_orders"][0]["checks"] if c["name"] == "moq")
    assert moq["moq"] == 1037.0  # the MOQ still looks back at Jun-Aug, outside the period


# =========================================================================== #
# Texts for the check set, and /api/ask request_type "stockist_sales" (step 4)
# =========================================================================== #

from fastapi.testclient import TestClient  # noqa: E402

from app import app  # noqa: E402

client = TestClient(app)


def test_batch_invoices_text_lists_every_invoice():  # T6
    rows = tools.stockist_batch_invoices.invoke({"stockist_code": "STK0007", "batch_no": "B2430142"})
    sh = share_on_scheme(rows)
    assert sh["invoices_text"] == (
        "Invoiced to this stockist: 463 on INV/N01/2408/010896 (2024-08-24); 344 on "
        "INV/N01/2409/013458 (2024-09-26); 487 + 49 free on INV/N01/2409/013462 (2024-09-27, "
        "QS-FY25Q2-A) = 1,343 packs.")
    assert [i["paid"] for i in sh["invoices"]] == [463, 344, 487]


def test_scheme_order_text(stk0007_schemes):  # T1
    assert stk0007_schemes["QS-FY27Q2-A"]["text"] == (
        "QS-FY27Q2-A (2026-09-27): ordered 887, paid 739, free 148; free value INR 23,324.80 at PTS.")


def test_returns_with_no_claims():  # T7
    r = returns_summary([], {})
    assert r["text"] == "No claims by this stockist in the register for this selection."
    assert r["totals"]["claims"] == 0 and r["batches"] == []


def test_ask_stockist_sales():
    d = client.post("/api/ask", json={"request_type": "stockist_sales",
                                      "input": {"stockist_code": "STK0007", "sku_code": "PFL1301"}})
    body = d.json()
    assert d.status_code == 200 and body["request_type"] == "stockist_sales"
    assert body["flow"] == "stockist_sales" and body["status"] == "REPORT" and body["audit_id"]
    assert body["fields"]["sku_code"] == "PFL1301" and len(body["scheme_orders"]) == 10


@pytest.mark.parametrize("inp, status", [
    ({"stockist_code": "STK0007"}, "REPORT"),                             # T10
    ({"batch_no": "B2430142"}, "REJECTED"),                               # T11
    ({"stockist_code": "STK9999", "sku_code": "PFL1301"}, "NOT_FOUND"),   # T12
])
def test_ask_stockist_sales_outcomes(inp, status):
    d = client.post("/api/ask", json={"request_type": "stockist_sales", "input": inp})
    assert d.status_code == 200 and d.json()["status"] == status


def test_ask_stockist_sales_unknown_field_is_400():
    d = client.post("/api/ask", json={"request_type": "stockist_sales",
                                      "input": {"stockist_code": "STK0007", "claim_no": "CLM-1"}})
    assert d.status_code == 400 and "Unknown input fields ['claim_no']" in d.json()["detail"]


def test_ask_question_about_sales_goes_through_intake():
    d = client.post("/api/ask", json={"question": "order summary for STK0007 PFL1301"}).json()
    assert d["flow"] == "stockist_sales" and d["intake"]["intent"] == "STOCKIST_SALES"
    assert d["fields"]["sku_code"] == "PFL1301"


# =========================================================================== #
# Scheme eligibility (CO-POL-014 §4.2, §4.5, Annexure B)
# =========================================================================== #

from agent.rules import (  # noqa: E402
    CANNOT_CHECK, ELIGIBLE, ELIGIBLE_WITH_MIN_ORDER, NOT_ELIGIBLE, current_circular, min_packs,
    scheme_eligibility,
)

AS_OF = date(2026, 9, 30)
JUN_AUG = [line(date(2026, 6, 10), 100), line(date(2026, 7, 10), 100), line(date(2026, 8, 10), 100)]


def test_min_packs_rounds_up():
    assert min_packs(714.5) == 715 and min_packs(1037.0) == 1037 and min_packs(0) == 0


@pytest.mark.parametrize("sku, as_of, code", [
    ("PFL1301", AS_OF, "QS-FY27Q2-A"),
    ("PFL1301", date(2026, 9, 21), "QS-FY27Q1-A"),   # the Sep window opens on the 22nd
    ("PFL1104", AS_OF, "QS-FY27Q2-B"),               # a Tier B SKU
    ("PFL1104", date(2024, 10, 1), None),             # Tier B circulars start in Dec 2024
    ("PFL1006", AS_OF, None),                        # on no circular
])
def test_current_circular(sku, as_of, code):
    s = current_circular(sku, as_of)
    assert (s.code if s else None) == code


@pytest.mark.parametrize("ordered, day, verdict", [
    (149, 25, NOT_ELIGIBLE),   # just below the minimum of 150
    (150, 25, ELIGIBLE),       # at the minimum
    (151, 25, ELIGIBLE),
    (200, 21, NOT_ELIGIBLE),   # a day before the window
])
def test_order_eligibility(ordered, day, verdict):
    order = line(date(2026, 9, day), ordered - 20, 20, ordered=ordered, code="QS-FY27Q2-A")
    row = scheme_order("QS-FY27Q2-A", [order], FLAT, 10.0)
    e = row["eligibility"]
    assert e["verdict"] == verdict
    if verdict == ELIGIBLE:
        assert e["reason"].startswith("Eligible on the data") and "the RSM confirms it" in e["reason"]
        assert e["free_on_ineligible"] is None
    else:
        assert e["free_on_ineligible"] == ("20 free packs (INR 200.00 at PTS) were given on an "
                                           "order that did not qualify.")


def test_order_eligibility_cannot_be_checked_before_the_data():
    order = line(date(2024, 6, 29), 389, 39, ordered=428, code="QS-FY25Q1-A")
    e = scheme_order("QS-FY25Q1-A", [order], {}, 1.0)["eligibility"]
    assert e["verdict"] == CANNOT_CHECK and "Mar 2024 missing" in e["reason"]


def test_no_order_yet_is_eligible_with_a_minimum_order():
    e = scheme_eligibility("PFL1301", JUN_AUG, AS_OF, 10.0)
    assert e["verdict"] == ELIGIBLE_WITH_MIN_ORDER and e["min_order"] == 150.0 and e["min_packs"] == 150
    assert e["window_open"] and e["order"] is None
    assert "an order of at least 150 packs dated by 2026-09-30 qualifies" in e["text"]
    assert "the RSM confirms it with the stockist" in e["text"]


def test_window_closed_and_no_order_is_not_eligible():
    e = scheme_eligibility("PFL1301", JUN_AUG, date(2026, 10, 5), 10.0)
    assert e["verdict"] == NOT_ELIGIBLE and not e["window_open"]
    assert "the next circular is not in Annexure B yet, so no scheme is open" in e["text"]


def test_minimum_order_cannot_be_worked_out_before_the_data():
    e = scheme_eligibility("PFL1301", [], date(2024, 6, 25), 10.0)
    assert e["scheme_code"] == "QS-FY25Q1-A" and e["verdict"] == CANNOT_CHECK
    assert "purchase history starts Apr 2024 (Mar 2024 missing)" in e["text"]


def test_sku_on_no_circular_is_not_eligible():
    e = scheme_eligibility("PFL1006", JUN_AUG, AS_OF, 10.0)
    assert e["verdict"] == NOT_ELIGIBLE and e["scheme_code"] is None
    assert "PFL1006 is not on any quarter-end scheme circular (Annexure B)" in e["text"]


def test_stk0007_pfl1301_current_scheme_not_eligible():  # T14
    lines = tools.stockist_order_lines.invoke({"stockist_code": "STK0007", "sku_code": "PFL1301"})
    e = scheme_eligibility("PFL1301", lines, AS_OF, 157.6)
    assert e["verdict"] == NOT_ELIGIBLE and e["min_order"] == 1037.0 and e["min_packs"] == 1037
    assert e["order"]["ordered"] == 887 and e["order"]["dates"] == ["2026-09-27"]
    assert e["order"]["free_on_ineligible"] == ("148 free packs (INR 23,324.80 at PTS) were given "
                                                "on an order that did not qualify.")


def test_stk0007_pfl1001_current_scheme_eligible():  # T15
    lines = tools.stockist_order_lines.invoke({"stockist_code": "STK0007", "sku_code": "PFL1001"})
    e = scheme_eligibility("PFL1001", lines, AS_OF, None)
    assert e["verdict"] == ELIGIBLE and e["min_order"] == 1434.5 and e["order"]["ordered"] == 1519


def test_report_shows_the_eligibility_notice_and_a_verdict_per_order():
    r = run_stockist_sales({"stockist_code": "STK0007", "sku_code": "PFL1301"})
    assert r["scheme_eligibility"]["verdict"] == "NOT_ELIGIBLE"
    assert "Current scheme (QS-FY27Q2-A): not eligible." in r["recommendation"]
    verdicts = [s["eligibility"]["verdict"] for s in r["scheme_orders"]]
    assert (verdicts.count("ELIGIBLE"), verdicts.count("NOT_ELIGIBLE"), verdicts.count("CANNOT_CHECK")) == (3, 6, 1)


def test_sku_list_shows_eligibility_per_sku():  # T17
    r = run_stockist_sales({"stockist_code": "STK0007"})
    rows = {x["sku_code"]: x["scheme"] for x in r["summary"]}
    assert rows["PFL1001"]["verdict"] == "ELIGIBLE" and rows["PFL1301"]["verdict"] == "NOT_ELIGIBLE"
    assert rows["PFL1006"]["scheme_code"] is None
    assert r["scheme_eligibility"]["text"] == ("Scheme eligibility as at 2026-09-30, by SKU: "
                                               "eligible on the data 4, not eligible 14.")


def test_stopped_request_has_no_eligibility_notice():
    assert run_stockist_sales({"stockist_code": "STK9999"})["scheme_eligibility"] is None


# =========================================================================== #
# Every scheme rule of the policy, for a stockist (§2.4, §4.1-§4.6, Annexure B, §8.3)
# =========================================================================== #

from agent.rules import check_scheme_rules, fy_quarter, scheme_rules_summary  # noqa: E402

RULE_NAMES = ["circular", "free_with_scheme", "zero_value", "price", "window", "sku_list", "moq",
              "terms", "stockist_only", "stock_norm", "cap"]


def inv_row(paid, free, code=None, pts=10.0, net=None, stockist="STK0007", sku="PFL1301", inv="INV/1"):
    return {"invoice_no": inv, "invoice_date": date(2026, 9, 25), "stockist_code": stockist,
            "sku_code": sku, "paid": paid, "free": free, "pts_inr": pts,
            "net_value_inr": paid * pts if net is None else net, "scheme_code": code, "evidence": []}


def run_rules(lines=None, rows=None, schemes=None, quarters=None):
    lines = lines if lines is not None else [line(date(2026, 9, 25), 150, 30, code="QS-FY27Q2-A")]
    rows = rows if rows is not None else [inv_row(150, 30, "QS-FY27Q2-A")]
    schemes = schemes if schemes is not None else [scheme_order("QS-FY27Q2-A", lines, FLAT, 10.0)]
    quarters = quarters if quarters is not None else {"FY27Q2": {"sales_inr": 100.0, "free_inr": 2.0}}
    return {c["name"]: c for c in check_scheme_rules("STK0007", lines, rows, {"PFL1301": 10.0},
                                                     schemes, quarters)}


def test_fy_quarter():
    assert fy_quarter(date(2026, 9, 27)) == "FY27Q2" and fy_quarter(date(2026, 4, 1)) == "FY27Q1"
    assert fy_quarter(date(2025, 3, 31)) == "FY25Q4" and fy_quarter(date(2024, 12, 25)) == "FY25Q3"


def test_every_rule_is_checked_and_a_clean_order_meets_them():
    r = run_rules()
    assert list(r) == RULE_NAMES
    assert all(r[n]["outcome"] == "PASS" for n in RULE_NAMES if n != "stock_norm")
    assert r["stock_norm"]["outcome"] == "UNKNOWN"   # §4.5 is never checkable
    for c in r.values():
        assert c["clause"] and c["page"] and c["doc"] == "CO-POL-014 v4.2"


def test_scheme_code_not_in_annexure_b_breaks_the_circular_rule():
    lines = [line(date(2026, 9, 25), 150, 30, code="QS-FY99Q1-A")]
    r = run_rules(lines=lines, schemes=[])
    assert r["circular"]["outcome"] == "FAIL" and r["circular"]["items"] == ["QS-FY99Q1-A"]
    assert r["circular"]["clause"] == "§4.1"


def test_free_packs_without_a_scheme_code():
    r = run_rules(rows=[inv_row(100, 5)])
    assert r["free_with_scheme"]["outcome"] == "FAIL" and r["free_with_scheme"]["clause"] == "§4.6"
    assert r["free_with_scheme"]["items"] == ["INV/1 PFL1301: 5 free"]


def test_free_packs_charged_breaks_the_zero_value_rule():
    r = run_rules(rows=[inv_row(100, 10, "QS-FY27Q2-A", net=1100.0)])  # 110 packs charged
    assert r["zero_value"]["outcome"] == "FAIL"


def test_price_below_master_pts_is_a_net_rate_deal():
    r = run_rules(rows=[inv_row(100, 0, pts=9.5)])
    assert r["price"]["outcome"] == "FAIL" and r["price"]["clause"] == "§2.4"
    assert "PTS 9.50 vs 10.00" in r["price"]["items"][0]


def test_scheme_line_outside_the_window_and_off_the_list():
    lines = [line(date(2026, 9, 21), 150, 30, code="QS-FY27Q2-A"),
             line(date(2026, 9, 25), 150, 30, code="QS-FY27Q2-B")]  # PFL1301 is Tier A
    r = run_rules(lines=lines, schemes=[])
    assert r["window"]["outcome"] == "FAIL" and "(2026-09-21, QS-FY27Q2-A" in r["window"]["items"][0]
    assert r["sku_list"]["outcome"] == "FAIL" and "QS-FY27Q2-B" in r["sku_list"]["items"][0]


def test_minimum_order_and_terms_broken():
    lines = [line(date(2026, 9, 25), 100, 40, ordered=140, code="QS-FY27Q2-A")]  # < 150; 40 > 20
    r = run_rules(lines=lines, schemes=[scheme_order("QS-FY27Q2-A", lines, FLAT, 10.0)])
    assert r["moq"]["outcome"] == "FAIL" and r["moq"]["free_on_orders_below"] == 40
    assert r["moq"]["items"] == ["PFL1301 QS-FY27Q2-A 2026-09-25: ordered 140 < 150.0"]
    assert r["terms"]["outcome"] == "FAIL" and r["terms"]["excess_packs"] == 20


def test_free_packs_to_another_stockist_break_8_3():
    r = run_rules(rows=[inv_row(150, 30, "QS-FY27Q2-A"), inv_row(10, 2, "QS-FY27Q2-A", stockist="STK0099")])
    assert r["stockist_only"]["outcome"] == "FAIL" and r["stockist_only"]["items"] == ["STK0099"]
    assert r["stockist_only"]["clause"] == "§8.3" and r["stockist_only"]["page"] == 4


@pytest.mark.parametrize("free, outcome", [(3.0, "PASS"), (3.01, "UNKNOWN")])
def test_cap_at_and_just_above_3_percent(free, outcome):
    r = run_rules(quarters={"FY27Q2": {"sales_inr": 100.0, "free_inr": free}})
    assert r["cap"]["outcome"] == outcome and r["cap"]["clause"] == "§4.4"
    if outcome == "UNKNOWN":
        assert "CFO's approval, which is not in the data" in r["cap"]["reason"]


def test_no_scheme_orders():
    r = run_rules(lines=[line(date(2026, 9, 25), 100)], rows=[inv_row(100, 0)], schemes=[])
    assert r["circular"]["reason"] == "No scheme orders in the data."
    assert r["moq"]["outcome"] == "PASS" and r["cap"]["outcome"] == "PASS"


def test_rules_summary_text():
    assert scheme_rules_summary(list(run_rules().values())) == (
        "Scheme rules (11, CO-POL-014): 10 met; 1 cannot be checked (stock norm (2.5 months)).")


def test_portfolio_quarters():
    q = tools.portfolio_scheme_quarters.invoke({})
    assert round(100 * q["FY25Q3"]["free_inr"] / q["FY25Q3"]["sales_inr"], 2) == 4.95
    assert round(100 * q["FY27Q2"]["free_inr"] / q["FY27Q2"]["sales_inr"], 2) == 2.82


def test_stockist_search_checks_every_scheme_rule():  # T18
    r = run_stockist_sales({"stockist_code": "STK0007"})
    e = r["scheme_eligibility"]
    assert e["label"] == "Eligible on 4 of 9 scheme SKUs" and e["verdict"] == "ELIGIBLE"
    rules_ = {c["name"]: c for c in e["rules"]}
    assert list(rules_) == RULE_NAMES
    assert [n for n in RULE_NAMES if rules_[n]["outcome"] == "FAIL"] == ["moq", "terms"]
    assert rules_["moq"]["reason"].startswith("Below the minimum order on 52 of 82 scheme orders, "
                                              "with 5,172 free packs (INR 3,88,908.50 at PTS)")
    assert rules_["terms"]["excess_packs"] == 57 and len(rules_["cap"]["items"]) == 7
    assert e["rules_summary"] in r["recommendation"]
    clauses = {x["clause"] for x in r["evidence"] if "clause" in x}
    assert {"§2.4", "§4.1", "§4.4", "§4.5", "§4.6", "§8.3", "Annexure B"} <= clauses


# =========================================================================== #
# One screen: everything typed goes to the model, which reads what is being asked
# =========================================================================== #

@pytest.mark.parametrize("text, flow, intent", [
    ("STK0007", "stockist_sales", "STOCKIST_SALES"),            # a stockist code alone
    ("  STK0007  ", "stockist_sales", "STOCKIST_SALES"),
    ("CLM-2604-04038", "claim_check", "CLAIM"),                 # a claim number alone
    ("EML-017", "claim_check", "CLAIM"),                        # an email ID: the model reads it
    ("order summary for STK0007 PFL1301", "stockist_sales", "STOCKIST_SALES"),
])
def test_everything_typed_is_read_by_the_model(text, flow, intent):
    r = run_claim_check({"message": text})
    assert r["flow"] == flow and r["intake"]["how"] == "model" and r["intake"]["intent"] == intent
    assert r["usage"]["calls"][0]["call"] == "classify_request"


def test_stockist_code_alone_gives_the_sku_list():
    r = run_claim_check({"message": "STK0007"})
    assert r["status"] == "REPORT" and r["mode"] == "summary" and len(r["summary"]) == 18


def test_unknown_stockist_code_from_the_model_is_not_found(monkeypatch):
    out = llm.RequestClassification(**{**llm.EMPTY_ENTITIES, "intent": "STOCKIST_SALES",
                                       "confidence": "high", "reason": "test",
                                       "stockist_codes": ["STK9999"]})
    monkeypatch.setattr(llm, "classify_request", lambda message, usage=None: out)
    r = run_claim_check({"message": "STK9999"})
    assert r["flow"] == "stockist_sales" and r["status"] == "NOT_FOUND"


def test_no_route_skips_the_model_for_typed_text():
    from agent.graph import claim_check_graph
    edges = {(e.source, e.target) for e in claim_check_graph.get_graph().edges}
    assert ("check_input", "stockist_sales") not in edges          # no shortcut to sales
    assert ("classify_request", "stockist_sales") in edges
    assert ("check_input", "identify_claim") in edges              # only the structured {claim_no}


@pytest.mark.parametrize("text", ["hello", "STK07"])
def test_shorter_than_the_shortest_id_is_too_short(text):
    r = run_claim_check({"message": text})
    assert r["status"] == "REJECTED" and r["reason_codes"] == ["too_short"]
