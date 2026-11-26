"""@tool wrappers around agent/data.py: the graph reads the data only through these.

Each tool is a LangChain tool: it has a name, a docstring and typed arguments, and is
called with .invoke({...}), for example:

    tools.stockist.invoke({"stockist_code": "STK0110"})

Every tool is read-only and returns the source rows it used (evidence). Nothing writes.
"""

from __future__ import annotations

from datetime import date
from functools import lru_cache

import pandas as pd
from langchain_core.tools import tool

from agent import data


# --------------------------------------------------------------------------- #
# Single records
# --------------------------------------------------------------------------- #

@tool
def register_claim(claim_no: str) -> dict | None:
    """One claim from the register (expiry_claims.csv), or None if the number is unknown."""
    return data.get_claim(claim_no)


@tool
def email(email_id: str) -> dict | None:
    """One stockist email (claim_emails.csv), or None if the ID is unknown."""
    return data.get_email(email_id)


@tool
def stockist(stockist_code: str) -> dict | None:
    """One stockist (stockist_master.csv), or None if the code is unknown."""
    return data.get_stockist(stockist_code)


@tool
def batch(batch_no: str) -> dict | None:
    """One batch with its SKU, mfg and expiry dates (batch_master.csv), or None."""
    return data.get_batch(batch_no)


@tool
def sku(sku_code: str) -> dict | None:
    """One SKU with its pack and PTS (sku_master.csv), or None."""
    return data.get_sku(sku_code)


@tool
def invoice(invoice_ref: str | None) -> dict | None:
    """One invoice with all its rows (primary_sales.csv), or None if missing or unknown."""
    return data.get_invoice(invoice_ref) if invoice_ref else None


@tool
def as_of() -> date:
    """The default as-of date: the latest stock snapshot date (AGENTS.md §5)."""
    return pd.Timestamp(data.get_store().snapshot_dates[-1]).date()


# --------------------------------------------------------------------------- #
# Stockist + batch lookups
# --------------------------------------------------------------------------- #

@lru_cache(maxsize=1)
def _by_stockist_batch() -> dict:
    """Row positions per (stockist_code, batch_no), built once. Same rows, same order as a
    full-column filter, without scanning the tables on every claim (batch mode runs ~360)."""
    s = data.get_store()
    moved = s.sales[~s.sales["unsupplied"]]  # dispatches: cut rows that moved nothing excluded
    keys = ["stockist_code", "batch_no"]
    return {"moved": moved, "moved_ix": moved.groupby(keys, sort=False).indices,
            "claims": s.claims, "claims_ix": s.claims.groupby(keys, sort=False).indices,
            "claims_inv_ix": s.claims.groupby(["original_invoice_ref", "batch_no"],
                                              sort=False).indices}


def _key(stockist_code: str, batch_no: str) -> tuple:
    return data.normalise_stockist(stockist_code), data.normalise_batch(batch_no)


@tool
def packs_invoiced(stockist_code: str, batch_no: str) -> tuple[int, list[dict]]:
    """Packs of this batch invoiced to this stockist, all invoices, invoiced + free (§5.5),
    with one evidence row per invoice line."""
    ix = _by_stockist_batch()
    pos = ix["moved_ix"].get(_key(stockist_code, batch_no))
    if pos is None or len(pos) == 0:
        return 0, []
    rows = ix["moved"].iloc[pos]
    total = int((rows["invoiced_qty"].fillna(0) + rows["free_qty"].fillna(0)).sum())
    ev = [
        evidence_row(r["_ref"], {"invoice_no": r["invoice_no"],
                                 "invoice_date": r["invoice_date"].date().isoformat()
                                 if pd.notna(r["invoice_date"]) else None,
                                 "invoiced_qty": int(r["invoiced_qty"] or 0),
                                 "free_qty": int(r["free_qty"] or 0)})
        for _, r in rows.iterrows()
    ]
    return total, ev


@tool
def claims_on(stockist_code: str, batch_no: str) -> list[dict]:
    """Every register claim on this stockist + batch, any status, oldest first."""
    ix = _by_stockist_batch()
    return _claim_rows(ix["claims_ix"].get(_key(stockist_code, batch_no)))


@tool
def claims_on_invoice(invoice_ref: str, batch_no: str) -> list[dict]:
    """Every register claim quoting this invoice for this batch, any status, oldest first."""
    ix = _by_stockist_batch()
    key = (data.normalise_invoice(invoice_ref), data.normalise_batch(batch_no))
    return _claim_rows(ix["claims_inv_ix"].get(key))


def _claim_rows(pos) -> list[dict]:
    if pos is None or len(pos) == 0:
        return []
    out = []
    for _, r in _by_stockist_batch()["claims"].iloc[pos].iterrows():
        out.append({
            "claim_no": r["claim_no"],
            "claim_date": r["claim_date"].date() if pd.notna(r["claim_date"]) else None,
            "qty_claimed": int(r["qty_claimed"]) if pd.notna(r["qty_claimed"]) else None,
            "claim_type": r["claim_type"],
            "status": r["status"],
            "original_invoice_ref": r["original_invoice_ref"]
            if pd.notna(r["original_invoice_ref"]) else None,
            "evidence": [r["_ref"]],
        })
    return sorted(out, key=lambda c: (c["claim_date"] or date.min, c["claim_no"]))


@tool
def claim_numbers(status: str | None = None) -> list[str]:
    """Register claim numbers, optionally for one status (e.g. "Pending"), in register order."""
    c = data.get_store().claims
    if status is not None:
        c = c[c["status"] == status]
    return c["claim_no"].tolist()


# --------------------------------------------------------------------------- #
# Stockist sales lookups (stockist_sales flow)
# --------------------------------------------------------------------------- #

def _day(ts) -> date | None:
    return ts.date() if pd.notna(ts) else None


def _int(x) -> int | None:
    return int(x) if pd.notna(x) else None


def _text(x) -> str | None:
    return x if isinstance(x, str) and x else None


@tool
def stockist_order_lines(stockist_code: str, sku_code: str | None = None) -> list[dict]:
    """Every order line of this stockist (invoice_no + sku_code, Doc 1 §5.4), optionally for
    one SKU, oldest first: ordered (once per line), paid, free, scheme code, batches and the
    source rows. [] if the stockist or SKU is unknown or bought nothing."""
    df = data.order_lines(stockist=stockist_code, sku=sku_code)
    if df is None or df.empty:
        return []
    df = df.sort_values(["invoice_date", "invoice_no", "sku_code"])
    return [{"invoice_no": r["invoice_no"], "invoice_date": _day(r["invoice_date"]),
             "sku_code": r["sku_code"], "ordered": _int(r["ordered_qty"]),
             "paid": _int(r["invoiced_qty"]) or 0, "free": _int(r["free_qty"]) or 0,
             "scheme_code": _text(r["scheme_code"]), "batches": list(r["batches"]),
             "evidence": list(r["source_rows"])}
            for _, r in df.iterrows()]


@tool
def stockist_batch_invoices(stockist_code: str, batch_no: str) -> list[dict]:
    """Every invoice row of this batch to this stockist (primary_sales), oldest first: paid,
    free and scheme code. The same rows as packs_invoiced. [] if never invoiced to them."""
    ix = _by_stockist_batch()
    pos = ix["moved_ix"].get(_key(stockist_code, batch_no))
    if pos is None or len(pos) == 0:
        return []
    out = [{"invoice_no": r["invoice_no"], "invoice_date": _day(r["invoice_date"]),
            "paid": _int(r["invoiced_qty"]) or 0, "free": _int(r["free_qty"]) or 0,
            "scheme_code": _text(r["scheme_code"]), "evidence": [r["_ref"]]}
           for _, r in ix["moved"].iloc[pos].iterrows()]
    return sorted(out, key=lambda r: (r["invoice_date"] or date.min, r["invoice_no"]))


@tool
def stockist_invoice_rows(stockist_code: str, sku_code: str | None = None) -> list[dict]:
    """Every invoice row of this stockist (primary_sales, one row per invoice line per batch),
    optionally for one SKU: paid, free, the PTS billed, the net value and the scheme code."""
    df = data.dispatches(stockist=stockist_code, sku=sku_code)
    if df is None or df.empty:
        return []
    return [{"invoice_no": r["invoice_no"], "invoice_date": _day(r["invoice_date"]),
             "stockist_code": r["stockist_code"], "sku_code": r["sku_code"],
             "paid": _int(r["invoiced_qty"]) or 0, "free": _int(r["free_qty"]) or 0,
             "pts_inr": float(r["pts_inr"]) if pd.notna(r["pts_inr"]) else None,
             "net_value_inr": float(r["net_value_inr"]) if pd.notna(r["net_value_inr"]) else None,
             "scheme_code": _text(r["scheme_code"]), "evidence": [r["source_row"]]}
            for _, r in df.iterrows()]


@lru_cache(maxsize=1)
def _quarters() -> dict:
    s = data.get_store().sales
    d = s["invoice_date"]
    fy = (d.dt.year + (d.dt.month >= 4)).astype(int) % 100       # Indian FY: Apr-Mar
    q = ((d.dt.month - 4) % 12) // 3 + 1                          # Apr-Jun = Q1
    key = "FY" + fy.map("{:02d}".format) + "Q" + q.astype(str)
    free_value = s["free_qty"].fillna(0) * s["pts_inr"]
    g = pd.DataFrame({"key": key, "sales": s["net_value_inr"], "free": free_value}).groupby("key")
    return {k: {"sales_inr": round(float(v["sales"].sum()), 2),
                "free_inr": round(float(v["free"].sum()), 2)} for k, v in g}


@tool
def portfolio_scheme_quarters() -> dict:
    """Per quarter (e.g. "FY27Q2"), for the whole portfolio in primary_sales: the primary sales
    value (net value at PTS) and the free goods value at PTS (§4.4 cap base)."""
    return _quarters()


@tool
def stockist_claims(stockist_code: str, sku_code: str | None = None,
                    batch_no: str | None = None) -> list[dict]:
    """Every register claim by this stockist (expiry_claims, values at PTS), optionally for one
    SKU or batch, oldest first: number, date, type, batch, quantity, status, credit note, value."""
    df = data.claims(stockist=stockist_code, sku=sku_code, batch=batch_no)
    if df is None or df.empty:
        return []
    out = [{"claim_no": r["claim_no"], "claim_date": _day(r["claim_date"]),
            "claim_type": _text(r["claim_type"]), "sku_code": _text(r["sku_code"]),
            "batch_no": _text(r["batch_no"]), "qty_claimed": _int(r["qty_claimed"]),
            "status": _text(r["status"]), "credit_note_no": _text(r["credit_note_no"]),
            "credit_note_date": _day(r["credit_note_date"]),
            "claim_value_inr": float(r["claim_value_inr"]) if pd.notna(r["claim_value_inr"]) else None,
            "credit_value_inr": float(r["credit_value_inr"]) if pd.notna(r["credit_value_inr"]) else None,
            "evidence": [r["source_row"]]}
           for _, r in df.iterrows()]
    return sorted(out, key=lambda c: (c["claim_date"] or date.min, c["claim_no"]))


# --------------------------------------------------------------------------- #

def evidence_row(ref: str, values: dict | None = None) -> dict:
    """'primary_sales.csv:17483' -> {"source": "primary_sales.csv", "row": "17483", "values": {...}}"""
    source, _, row = ref.partition(":")
    return {"source": source, "row": row, "values": values or {}}
