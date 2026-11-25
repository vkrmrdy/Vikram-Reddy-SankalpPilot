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

def evidence_row(ref: str, values: dict | None = None) -> dict:
    """'primary_sales.csv:17483' -> {"source": "primary_sales.csv", "row": "17483", "values": {...}}"""
    source, _, row = ref.partition(":")
    return {"source": source, "row": row, "values": values or {}}
