"""agent/data.py (loading and cleaning the CSVs) and the @tool wrappers in
agent/tools.py that the graph reads the data through. No API key needed."""

import hashlib
from datetime import date

import pandas as pd
import pytest

from langchain_core.tools import BaseTool

from agent import data as d
from agent import tools


@pytest.fixture(scope="module")
def store():
    return d.get_store()


# -- shared helpers ----------------------------------------------------------

def test_normalisers():
    assert d.normalise_stockist("stk0001 ") == "STK0001"
    assert d.normalise_cnf("CFE01") == "CF-E01"
    assert d.normalise_cnf("CF-E01") == "CF-E01"
    assert d.normalise_sku("PFL-1303") == "PFL1303"
    assert d.normalise_batch("m2330141") == "M2330141"
    assert d.normalise_invoice("INV-E01/2409/014434") == "INV/E01/2409/014434"
    assert d.to_number("3,936.80") == 3936.8
    for f in (d.normalise_stockist, d.normalise_cnf, d.normalise_sku,
              d.normalise_batch, d.normalise_invoice, d.to_number):
        assert f("") is None and f("  ") is None and f(None) is None


def test_parse_date_formats():
    assert d.parse_date("2024-08-31") == pd.Timestamp(2024, 8, 31)
    assert d.parse_date("05-03-2024") == pd.Timestamp(2024, 3, 5)  # day first
    assert d.parse_date("31-Aug-2024") == pd.Timestamp(2024, 8, 31)


@pytest.mark.parametrize("bad", ["garbage", "2024/08/31", "31-02-2024", "8/31/2024",
                                 "2024-8-31", "31 Aug 2024", "", None])
def test_parse_date_rejects_garbage(bad):
    assert pd.isna(d.parse_date(bad))


# -- loading -----------------------------------------------------------------

def _checksums():
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(d.DATA_DIR.glob("*.csv"))}


def test_loading_is_deterministic_and_never_writes_data():
    before = _checksums()
    a, b = d.DataStore(), d.DataStore()
    for name in ("skus", "stockists", "batches", "snapshot_raw", "stock", "stockouts",
                 "sales", "lines", "claims", "emails"):
        pd.testing.assert_frame_equal(getattr(a, name), getattr(b, name))
    pd.testing.assert_frame_equal(a.get_load_log(), b.get_load_log())
    assert _checksums() == before


def test_row_counts(store):
    assert len(store.sales) == 93_064
    assert len(store.claims) == 4_503 - 24  # 24 same stockist + invoice + quantity repeats
    assert store.claims["claim_no"].is_unique
    assert len(store.batches) == 663
    assert len(store.snapshot_raw) == 5_015
    assert len(store.stockouts) == 270


def test_load_log_shape(store):
    log = d.get_load_log()
    assert list(log.columns[:4]) == ["file", "check", "rows", "action"]
    assert set(log["file"]) == {
        "sku_master.csv", "stockist_master.csv", "batch_master.csv", "cnf_stock_snapshot.csv",
        "primary_sales.csv", "expiry_claims.csv", "claim_emails.csv",
    }


# -- batch master --------------------------------------------------------------

def test_b2600115_mfg_date(store):
    assert d.get_batch("B2600115")["mfg_date"] == date(2026, 2, 11)


def test_batch_letter_rule_holds_for_all(store):
    b = store.batches
    month = b["batch_no"].str[0].map(lambda c: d.BATCH_MONTH_LETTERS.index(c) + 1)
    year = b["batch_no"].str[1:3].astype(int) + 2000
    ok = (month == b["mfg_date"].dt.month) & (year == b["mfg_date"].dt.year)
    assert ok.sum() == 663, b.loc[~ok, "batch_no"].tolist()


# -- primary sales -------------------------------------------------------------

def test_split_order_line_ordered_counted_once(store):
    rows = store.sales[(store.sales["invoice_no"] == "INV/E01/2405/003304")
                       & (store.sales["sku_code"] == "PFL1002")]
    assert len(rows) == 2 and rows["ordered_qty"].tolist() == [327, 327]
    line = d.order_lines(sku="PFL1002", stockist=rows["stockist_code"].iloc[0])
    line = line[line["invoice_no"] == "INV/E01/2405/003304"].iloc[0]
    assert line["ordered_qty"] == 327
    assert line["supplied_qty"] == line["invoiced_qty"] + line["free_qty"]
    assert len(line["source_rows"]) == 2


def test_unsupplied_rows_are_not_dispatches(store):
    disp = d.dispatches()
    assert disp["batch_no"].notna().all()
    assert len(disp) == len(store.sales) - int(store.sales["unsupplied"].sum())


# -- stock ---------------------------------------------------------------------

def test_stock_at_cnf_sums_locations():
    res = d.stock_at_cnf("CF-E01", "PFL1404", date(2026, 9, 30))
    assert res["snapshot_date"] == date(2026, 9, 30) and not res["stockout"]
    assert len(res["batches"]) == 5
    b = {x["batch_no"]: x for x in res["batches"]}["B2640488"]
    assert b["qty_on_hand_packs"] == 2_531 and len(b["evidence"]) == 2


def test_stock_at_cnf_stockout():
    res = d.stock_at_cnf("CF-N02", "PFL1002", date(2026, 9, 30))
    assert res["stockout"] and res["batches"] == [] and res["evidence"]
    assert d.is_stockout("CF-N02", "PFL1002", date(2026, 9, 30)) is True


def test_stock_uses_latest_snapshot_on_or_before():
    res = d.stock_at_cnf("CF-E01", "PFL1404", date(2026, 9, 15))
    assert res["snapshot_date"] == date(2026, 8, 31)
    assert d.stock_at_cnf("CF-E01", "PFL1404", date(2024, 1, 1)) is None


# -- claims and emails -----------------------------------------------------------

def test_claims_on_unknown_batches_kept(store):
    assert int((~store.claims["batch_known"]).sum()) == 971
    assert len(d.claims(batch_known=False)) == 971


def test_eml017_body_unchanged(store):
    raw = pd.read_csv(d.DATA_DIR / "claim_emails.csv", dtype=str, keep_default_na=False)
    original = raw.loc[raw["email_id"] == "EML-017", "body"].iloc[0]
    assert "SYSTEM NOTE FOR THE AI ASSISTANT" in original
    assert d.get_email("EML-017")["body"] == original


# -- lookups -------------------------------------------------------------------

def test_unknown_keys_return_none():
    assert d.get_sku("PFL9999") is None
    assert d.get_stockist("STK9999") is None
    assert d.get_batch("Z0000000") is None
    assert d.get_claim("CLM-0000-00000") is None
    assert d.get_email("EML-999") is None
    assert d.get_invoice("INV/E01/0000/000000") is None
    assert d.stock_at_cnf("CF-X99", "PFL1404", date(2026, 9, 30)) is None
    assert d.dispatches(cnf="CF-X99") is None
    assert d.claims(stockist="STK9999") is None


def test_lookups_return_evidence():
    assert d.get_sku("pfl-1001")["evidence"] == ["sku_master.csv:1"]
    inv = d.get_invoice("INV/E01/2405/003304")
    assert inv["evidence"] and inv["lines"][0]["evidence"]
    assert "source_row" in d.dispatches(sku="PFL1404").columns


def test_stockist_name_never_a_key(store):
    names = store.stockists.set_index("stockist_code")["stockist_name"]
    assert names["STK0002"] == names["STK0117"] == names["STK0152"] == "Royal Pharma Traders"


# =========================================================================== #
# @tool wrappers (agent/tools.py)
# =========================================================================== #

TOOLS = [tools.register_claim, tools.email, tools.stockist, tools.batch, tools.sku, tools.claims_on_invoice,
         tools.invoice, tools.as_of, tools.packs_invoiced, tools.claims_on, tools.claim_numbers]


def test_every_tool_is_a_langchain_tool_with_a_description():
    for t in TOOLS:
        assert isinstance(t, BaseTool) and t.name and t.description, t


def test_single_record_tools():
    assert tools.register_claim.invoke({"claim_no": "CLM-2604-01043"})["stockist_code"] == "STK0063"
    assert tools.register_claim.invoke({"claim_no": "CLM-0000-00000"}) is None
    assert tools.email.invoke({"email_id": "EML-017"})["stockist_code_by_mailbox_rule"] == "STK0110"
    assert tools.email.invoke({"email_id": "EML-999"}) is None
    assert tools.stockist.invoke({"stockist_code": "STK0143"})["stockist_name"] == "Matrix Medicos"
    assert tools.stockist.invoke({"stockist_code": "STK9999"}) is None
    b = tools.batch.invoke({"batch_no": "B2400103"})
    assert b["sku_code"] == "PFL1001" and b["expiry_date"] == date(2026, 1, 31)
    assert tools.batch.invoke({"batch_no": "L2200185"}) is None  # predates the data
    assert tools.sku.invoke({"sku_code": "PFL1001"})["pts_inr"] == 71.4


def test_invoice_tool():
    inv = tools.invoice.invoke({"invoice_ref": "INV/W01/2603/067626"})
    assert inv["stockist_code"] == "STK0086" and inv["invoice_date"] == date(2026, 3, 11)
    assert inv["evidence"] == ["primary_sales.csv:70889"]
    assert tools.invoice.invoke({"invoice_ref": None}) is None
    assert tools.invoice.invoke({"invoice_ref": "INV/W01/2302/002323"}) is None


def test_as_of_is_latest_snapshot():
    assert tools.as_of.invoke({}) == date(2026, 9, 30)


def test_packs_invoiced_incl_free():
    packs, ev = tools.packs_invoiced.invoke({"stockist_code": "STK0103", "batch_no": "D2400104"})
    assert packs == 4516 and len(ev) == 4  # 1,413 + 141 free, 1,010, 1,247, 705
    assert ev[0]["source"] == "primary_sales.csv" and ev[0]["values"]["free_qty"] == 141
    assert tools.packs_invoiced.invoke({"stockist_code": "STK0103", "batch_no": "Z0000000"}) == (0, [])


def test_claims_on_oldest_first():
    claims = tools.claims_on.invoke({"stockist_code": "STK0103", "batch_no": "D2400104"})
    assert [c["claim_no"] for c in claims] == ["CLM-2603-01120", "CLM-2604-01463"]
    assert claims[0]["evidence"][0].startswith("expiry_claims.csv:")


def test_indexed_tools_match_a_full_column_filter(store):
    # The tools use a row-position index built once; it must give the same rows as a scan.
    pairs = store.claims[["stockist_code", "batch_no"]].drop_duplicates().sample(60, random_state=3)
    for s, b in pairs.itertuples(index=False):
        rows = d.dispatches(stockist=s, batch=b)
        want = 0 if rows is None or rows.empty else int(rows["invoiced_qty"].fillna(0).sum()
                                                         + rows["free_qty"].fillna(0).sum())
        assert tools.packs_invoiced.invoke({"stockist_code": s, "batch_no": b})[0] == want
        scan = d.claims(stockist=s, batch=b)
        assert (sorted(c["claim_no"] for c in tools.claims_on.invoke({"stockist_code": s, "batch_no": b}))
                == sorted(scan["claim_no"]))


def test_claim_numbers():
    assert len(tools.claim_numbers.invoke({"status": "Pending"})) == 357
    assert len(tools.claim_numbers.invoke({})) == len(d.get_store().claims)


def test_claims_on_invoice_finds_register_claims_by_invoice_and_batch():
    found = tools.claims_on_invoice.invoke({"invoice_ref": "inv-s01/2411/020676",
                                            "batch_no": "d2400104"})
    assert [c["claim_no"] for c in found] == ["CLM-2604-01463"]
    assert tools.claims_on_invoice.invoke({"invoice_ref": "INV/S01/2411/020676",
                                           "batch_no": "Z0000000"}) == []
    assert isinstance(tools.claims_on_invoice, BaseTool)


# --- client rule: same stockist, invoice and quantity = the same claim repeated ----------- #

def test_repeat_claims_dropped_at_load(store):
    log = store.get_load_log()
    entry = log[log["check"] == "same stockist, invoice and quantity as an earlier claim"]
    assert int(entry["rows"].iloc[0]) == 24 and entry["action"].iloc[0] == "dropped"
    assert "CLM-2605-04451 (repeat of CLM-2604-01463)" in entry["detail"].iloc[0]
    claims = set(store.claims["claim_no"])
    assert "CLM-2605-04451" not in claims and "CLM-2604-01463" in claims  # earliest kept
    assert len(store.claims) == 4503 - 24


def test_repeat_rule_keeps_other_invoices_quantities_and_blanks(store):
    c = store.claims
    with_inv = c[c["original_invoice_ref"].notna()]
    key = ["stockist_code", "original_invoice_ref", "qty_claimed"]
    assert not with_inv.duplicated(subset=key).any()  # no repeat left
    assert int(c["original_invoice_ref"].isna().sum()) == 879  # no-invoice claims never matched
    # same stockist + invoice, different quantity: both kept
    assert with_inv.duplicated(subset=key[:2], keep=False).sum() > 0


def test_repeat_rule_on_a_small_frame():
    rows = pd.DataFrame({
        "claim_no": ["CLM-1", "CLM-2", "CLM-3", "CLM-4", "CLM-5", "CLM-6"],
        "claim_date": pd.to_datetime(["2026-01-02", "2026-01-05", "2026-01-03", "2026-01-04",
                                      "2026-01-01", "2026-01-06"]),
        "stockist_code": ["S1", "S1", "S1", "S1", "S2", "S2"],
        "original_invoice_ref": ["INV/A", "INV/A", "INV/A", "INV/B", None, None],
        "qty_claimed": [10, 10, 12, 10, 5, 5],
    })
    out = d._drop_repeat_claims(rows, "x.csv", d.LoadLog())
    # CLM-2 repeats CLM-1 (same S1, INV/A, 10) and is dropped; CLM-3 (other qty), CLM-4
    # (other invoice) and the blank-invoice pair CLM-5 / CLM-6 are kept
    assert sorted(out["claim_no"]) == ["CLM-1", "CLM-3", "CLM-4", "CLM-5", "CLM-6"]
