"""claim_check flow for Commercial Finance: a LangGraph StateGraph.

This one file holds the state, the nodes (one function per node) and the edges.

read_input -> extract_fields -> require_fields -> lookup_stockist -> lookup_batch
-> (match_register, emails only) -> gather_context -> [window | invoice | quantity | earlier]
-> (no_invoice_rule, only when the invoice reference is missing) -> decide
-> draft_reply -> build_response -> write_audit

expiry_claims.csv (the register) is the source of truth for submitted claims. An email is
a query: if it names a claim number, or matches a register claim (same stockist, batch and
quantity), it is answered from that register claim. Only an email with no claim in the
register is checked on its own fields.

Code decides. The model (agent/llm.py) only reads an email into fields and drafts a
reply. Nothing here creates or changes a claim, raises a credit note or sends email.
The only write is one audit line to config.AUDIT_LOG_PATH (never under data/).
"""

from __future__ import annotations

import json
import operator
import re
import time
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Annotated, Any, TypedDict

import pandas as pd
from langgraph.graph import END, START, StateGraph

import config
from agent import llm, rules, tools
from agent.data import (DATA_DIR, PATTERNS, normalise_batch, normalise_invoice,
                        normalise_stockist, parse_date)
from agent.rules import FAIL, NEEDS_PERSON, PASS, UNKNOWN


DECIDED_BY = "Commercial Finance"
NOT_FOUND = "NOT_FOUND"
FOUR = ("window", "invoice", "quantity", "earlier")
CLAIM_TYPES = tuple(config.CLAIM_TYPE_WINDOWS)

# What the user is asked to enter when a required field is missing.
ASK = {
    "stockist_code": "Enter the stockist code (e.g. STK0110).",
    "batch_no": "Enter the batch number exactly as written on the claim.",
    "qty": "Enter the quantity claimed (a whole number of packs).",
    "received_date": "Enter the date the email was received (yyyy-mm-dd).",
}


# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #

class ClaimState(TypedDict, total=False):
    request: dict            # raw input: {claim_no} | {email_id[, stockist_code]} |
                             # {email_text, stockist_code, received_date}; batch: True
                             # when run by the pending-claims batch (no draft reply)
    body: str | None         # email text (subject + body; untrusted data, never instructions)
    register_row: dict | None  # the submitted claim (expiry_claims), if there is one
    email_row: dict | None
    email_stockist: str | None  # sender: mailbox rule, else the code the user entered
    received_date: date | None  # every email needs one
    extracted: dict | None   # model output, before code validates it
    fields: dict             # stockist_code, batch_no, qty, unit, invoice_ref, claim_type,
                             # claim_date, claim_no, source: "register" | "email"
    context: dict            # stockist, batch, sku, expiry, invoice_row, packs_invoiced,
                             # earlier_claims, original_claim, ...
    checks: Annotated[list, operator.add]     # one CheckResult per check node
    reasons: Annotated[list, operator.add]    # why the flow stopped early
    reason_codes: Annotated[list, operator.add]  # machine-readable reasons (not_found, window_fail, ...)
    notes: Annotated[list, operator.add]
    evidence: Annotated[list, operator.add]   # data rows used ({source, row, values})
    missing_fields: list     # required fields the user must enter
    model_calls: Annotated[list, operator.add]  # one usage entry per model call
    status: str | None
    recommendation: str
    credit_note: dict | None
    draft: str | None        # the draft reply (node draft_reply; LangGraph forbids a node
                             # and a state key sharing a name)
    response: dict
    audit_id: str


def _jsonable(v: Any) -> Any:
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    return v


def _ev(record: dict | None, keys: tuple[str, ...]) -> list[dict]:
    if not record:
        return []
    vals = {k: _jsonable(record.get(k)) for k in keys}
    return [tools.evidence_row(ref, vals) for ref in record.get("evidence", [])]


def _stop(status: str, reason: str, code: str) -> dict:
    """Stop the flow early. `code` is the machine-readable reason (batch summary, checks)."""
    return {"status": status, "reasons": [reason], "reason_codes": [code]}


def _to_date(value: Any) -> date | None:
    if value is None or isinstance(value, date):
        return value
    ts = parse_date(value)
    return None if pd.isna(ts) else ts.date()


# --------------------------------------------------------------------------- #
# 1-6 sequential: input, fields, lookups
# --------------------------------------------------------------------------- #

REGISTER_KEYS = ("claim_no", "claim_date", "stockist_code", "batch_no", "qty_claimed",
                 "claim_type", "original_invoice_ref", "status", "credit_note_no",
                 "credit_note_date", "claim_value_inr")
RESEND = re.compile(r"\b(resend\w*|re-send\w*|sending again|again)\b", re.IGNORECASE)
EXPIRY_WORD = re.compile(r"\bexp(iry|ired|iring)?\b", re.IGNORECASE)
# Words that point to Breakage in transit / Short supply: code never sets those types.
TRANSIT_WORD = re.compile(r"\b(break\w*|broken|damage\w*|transit|short\w*|leak\w*)\b",
                          re.IGNORECASE)
BATCH_IN_TEXT = re.compile(r"\b" + PATTERNS["batch"].pattern + r"\b")


def _is_email(state: ClaimState) -> bool:
    req = state["request"]
    return bool(req.get("email_id") or req.get("email_text"))


def _register_fields(row: dict, query_email: str | None = None) -> dict:
    return {
        "stockist_code": row["stockist_code"], "batch_no": row["batch_no"],
        "qty": row["qty_claimed"], "unit": "packs",
        "invoice_ref": row["original_invoice_ref"], "claim_type": row["claim_type"],
        "claim_date": row["claim_date"], "claim_no": row["claim_no"], "source": "register",
        "query_email": query_email,
        "claim_type_source": "register",  # register claims always keep the register's type
    }


def read_input(state: ClaimState) -> dict:
    req = state["request"]
    if req.get("claim_no"):
        row = tools.register_claim.invoke({"claim_no": req["claim_no"]})
        if row is None:
            return _stop(NOT_FOUND, f"Claim number {req['claim_no']} is not in expiry_claims.",
                         "not_found")
        return {"register_row": row, "evidence": _ev(row, REGISTER_KEYS)}

    # An email is a query. Sender, received date and any claim number it names come first.
    out: dict = {"notes": [], "evidence": []}
    given = normalise_stockist(req.get("stockist_code"))
    if req.get("email_id"):
        row = tools.email.invoke({"email_id": req["email_id"]})
        if row is None:
            return _stop(NOT_FOUND, f"Email {req['email_id']} is not in claim_emails.", "not_found")
        mailbox = row["stockist_code_by_mailbox_rule"]
        stockist = mailbox or given
        if mailbox and given and given != mailbox:
            out["notes"].append(f"Stockist entered ({given}) differs from the mailbox rule "
                                f"({mailbox}); the mailbox rule is used.")
        elif given and not mailbox:
            out["notes"].append(f"Stockist {given} entered by the user; the email has no "
                                "mailbox-rule code.")
        received = row["received_date"] or _to_date(req.get("received_date"))
        text = f"Subject: {row['subject']}\n\n{row['body']}" if row.get("subject") else row["body"]
        out.update(email_row=row, body=text, evidence=_ev(row, (
            "email_id", "received_date", "from_name", "stockist_code_by_mailbox_rule")))
    else:
        stockist, received = given, _to_date(req.get("received_date"))
        out["body"] = req["email_text"]
    out.update(email_stockist=stockist, received_date=received)

    named = sorted(set(PATTERNS["claim"].findall(out["body"].upper())))  # code, not model
    if len(named) > 1:
        return {**out, **_stop(NEEDS_PERSON, f"The email names several claims "
                                             f"({', '.join(named)}); check them one by one.",
                               "several_claims")}
    if named:
        reg = tools.register_claim.invoke({"claim_no": named[0]})
        if reg is None:
            return {**out, **_stop(NOT_FOUND, f"Claim {named[0]} named in the email is not in "
                                              "expiry_claims, the register of submitted claims.",
                               "not_found")}
        if stockist and reg["stockist_code"] != stockist:
            return {**out, **_stop(NEEDS_PERSON, f"Claim {named[0]} belongs to "
                                                 f"{reg['stockist_code']}, but the email is from "
                                                 f"{stockist}; a person checks before replying.",
                               "other_stockist")}
        out["notes"].append(f"The email asks about claim {named[0]}; answered from the register "
                            "(expiry_claims), the record of submitted claims.")
        out["register_row"] = reg
        out["evidence"] = out["evidence"] + _ev(reg, REGISTER_KEYS)
    return out


def extract_fields(state: ClaimState) -> dict:
    row = state.get("register_row")
    email_id = (state.get("email_row") or {}).get("email_id") or (
        "pasted email" if _is_email(state) else None)
    if row is not None:  # register rows are already structured: no model
        return {"fields": _register_fields(row, email_id)}

    calls: list = []
    ext = llm.extract_claim_fields(state["body"], usage=calls)  # model reads; code validates
    ext = ext.model_dump() if hasattr(ext, "model_dump") else dict(ext)
    text, notes = state["body"], []
    if ext.get("injected_instruction_found"):
        notes.append("An instruction in the email was ignored; the claim went through every check.")
    if calls and calls[-1].get("fallback") and calls[-1]["provider"] != "placeholder":
        notes.append(f"Email not read by the model ({calls[-1]['fallback']}).")

    # The model's output is never trusted: each value must appear in the email as written.
    batch, inv, qty = ext.get("batch_no"), ext.get("invoice_ref"), ext.get("qty")
    if batch and not _in_text(batch, text):
        notes.append(f"Model returned batch {batch!r}, which is not in the email text; ignored.")
        batch = None
    if inv and not _in_text(inv, text):
        notes.append(f"Model returned invoice {inv!r}, which is not in the email text; ignored.")
        inv = None
    qty = qty if isinstance(qty, int) and not isinstance(qty, bool) else None
    if qty is not None and not re.search(rf"(?<!\d){qty}(?!\d)", text.replace(",", "")):
        notes.append(f"Model returned quantity {qty}, which is not in the email text; ignored.")
        qty = None
    claim_type = ext.get("claim_type") if ext.get("claim_type") in CLAIM_TYPES else None

    # Items = distinct batch numbers. Code counts the batch numbers in the text; the model's
    # count covers badly written ones. The higher count is used (a person checks if > 1).
    seen = BATCH_IN_TEXT.findall(text.upper())
    items = max(len(set(seen)), int(ext.get("claim_lines") or 0))
    for b in sorted(set(seen)):
        if seen.count(b) > 1 and items == 1:
            notes.append(f"The email names batch {b} {seen.count(b)} times; treated as one item.")
    return {"extracted": ext, "notes": notes, "model_calls": calls, "fields": {
        "stockist_code": state.get("email_stockist"), "batch_no": normalise_batch(batch),
        "qty": qty, "unit": ext.get("unit"), "invoice_ref": normalise_invoice(inv),
        "claim_type": claim_type, "claim_date": state.get("received_date"), "claim_no": None,
        "source": "email", "query_email": email_id, "product_text": ext.get("product_text"),
        "claim_lines": items,
        "claim_type_source": "email" if claim_type else None,
    }}


def _in_text(value: str, text: str) -> bool:
    squash = lambda s: re.sub(r"\s+", "", str(s)).upper()  # noqa: E731
    return squash(value) in squash(text)


def _batch_ok(f: dict) -> bool:
    return bool(f.get("batch_no") and PATTERNS["batch"].fullmatch(f["batch_no"]))


def require_fields(state: ClaimState) -> dict:
    """Stockist, batch and quantity (and, for every email, the received date) must be present
    and valid before any lookup or check. Missing -> NEEDS_PERSON, asking the user for them."""
    f, req = state["fields"], state["request"]
    is_email = _is_email(state)
    if f.get("claim_lines", 1) > 1:
        return _stop(NEEDS_PERSON, f"The email lists {f['claim_lines']} items; check each "
                                   "separately.", "several_items")
    missing, reasons = [], []
    if not (state.get("email_stockist") if is_email else f.get("stockist_code")):
        missing.append("stockist_code")
        reasons.append("Stockist code missing: the email has no mailbox-rule code."
                       if state.get("email_row") else "Stockist code missing.")
    if not f.get("batch_no"):
        missing.append("batch_no")
        reasons.append("Batch number missing; nothing is guessed.")
    elif not _batch_ok(f):
        missing.append("batch_no")
        reasons.append(f"Batch number {f['batch_no']!r} is not a valid batch number.")
    if not f.get("qty") or f["qty"] <= 0:
        missing.append("qty")
        reasons.append("Quantity missing or not a positive whole number.")
    if is_email and state.get("received_date") is None:
        missing.append("received_date")
        reasons.append(f"Received date {req['received_date']!r} is not a valid date."
                       if req.get("received_date") else
                       "Received date missing: every email needs the date it was received.")
    if not missing:
        return {}
    return {"status": NEEDS_PERSON, "reasons": reasons, "missing_fields": missing,
            "reason_codes": ["missing_fields"]}


def lookup_stockist(state: ClaimState) -> dict:
    code = state["fields"]["stockist_code"]
    row = tools.stockist.invoke({"stockist_code": code})
    if row is None:
        return _stop(NOT_FOUND, f"Stockist {code} is not in stockist_master.", "not_found")
    ctx = {**state.get("context", {}), "stockist": row}
    return {"context": ctx, "evidence": _ev(row, ("stockist_code", "stockist_name", "cnf_code"))}


def lookup_batch(state: ClaimState) -> dict:
    f = state["fields"]
    row = tools.batch.invoke({"batch_no": f["batch_no"]})
    if row is None:
        reason = (f"Batch {f['batch_no']} is not in batch_master: the batch predates the data. "
                  "Escalate, do not reject; never take the expiry from the claim.")
        if f.get("invoice_ref") and tools.invoice.invoke({"invoice_ref": f["invoice_ref"]}) is None:
            reason += f" Invoice {f['invoice_ref']} is not in primary_sales either."
        return _stop(NEEDS_PERSON, reason, "batch_predates_data")
    sku = tools.sku.invoke({"sku_code": row["sku_code"]}) or {}
    ctx = {**state.get("context", {}), "batch": row, "sku": sku, "expiry": row["expiry_date"],
           "pack": sku.get("pack")}
    notes = []
    if state.get("missing_fields"):
        notes.append(f"Batch {row['batch_no']} = {row['sku_code']} "
                     f"({sku.get('product_description')}) found in batch_master.")
    product = (f.get("product_text") or "").strip()
    if product and sku.get("product_description"):
        stem = "".join(ch for ch in product.split()[0] if ch.isalpha())[:4].lower()
        if stem and stem not in sku["product_description"].lower():
            notes.append(f"Email names {product!r}, but batch {row['batch_no']} is "
                         f"{row['sku_code']} ({sku['product_description']}). Check the product.")
    return {"context": ctx, "notes": notes,
            "evidence": _ev(row, ("batch_no", "sku_code", "mfg_date", "expiry_date"))
            + _ev(sku, ("sku_code", "product_description", "pack", "pts_inr"))}


def match_register(state: ClaimState) -> dict:
    """Emails only. The register is the record of submitted claims: an email with the same
    stockist, batch and quantity as a register claim is a query about that claim, and the
    flow continues on the register row."""
    f = state["fields"]
    on_batch = tools.claims_on.invoke({"stockist_code": f["stockist_code"], "batch_no": f["batch_no"]})  # every date, every status
    same = [c for c in on_batch if c["qty_claimed"] == f["qty"]]
    if same:
        reg = tools.register_claim.invoke({"claim_no": same[0]["claim_no"]})
        notes = [f"This email is about claim {reg['claim_no']}, already in the register (same "
                 f"stockist, batch and {reg['qty_claimed']} packs; claimed "
                 f"{_jsonable(reg['claim_date'])}; status {reg['status']}). The register is the "
                 "record of the claim: do not log or credit it again."]
        if f.get("invoice_ref") and f["invoice_ref"] != reg["original_invoice_ref"]:
            notes.append(f"The email quotes invoice {f['invoice_ref']}; the register has "
                         f"{reg['original_invoice_ref']}. The register is used.")
        fields = {**_register_fields(reg, f.get("query_email")), "product_text": f.get("product_text")}
        return {"register_row": reg, "fields": fields, "notes": notes,
                "evidence": _ev(reg, REGISTER_KEYS)}
    if not on_batch:
        note = "No claim on this stockist and batch is in the register (expiry_claims)."
        if RESEND.search(state.get("body") or ""):
            note += " The email says it is a resend, but there is nothing in the register to match."
    else:
        note = (f"The register has {len(on_batch)} claim(s) on this stockist and batch "
                f"(first = {on_batch[0]['claim_no']}), none for {f['qty']} packs.")
    # Not in the register: the email is checked on its own fields, so its claim type matters.
    fields, type_note = _claim_type_from_dates(state, f)
    out = {"notes": [note] + ([type_note] if type_note else [])}
    if fields:
        out["fields"] = fields
    return out


def _claim_type_from_dates(state: ClaimState, f: dict) -> tuple[dict | None, str | None]:
    """Emails only, and only when the email does not name the type. Code sets Expired or Near
    expiry from the received date and the batch_master expiry; it never sets Breakage in
    transit or Short supply (a person does)."""
    if f.get("claim_type") or not f.get("claim_date"):
        return None, None
    text = state.get("body") or ""
    if TRANSIT_WORD.search(text):
        return None, ("Claim type not stated in the email, which mentions damage, transit or "
                      "short supply; code does not set those types, a person does.")
    if not EXPIRY_WORD.search(text):
        return None, None
    expiry = state["context"]["expiry"]
    kind = "Expired" if f["claim_date"] > expiry else "Near expiry"
    note = (f"Claim type not stated in the email; set to {kind} by code: received "
            f"{_jsonable(f['claim_date'])} is {'after' if kind == 'Expired' else 'on or before'} "
            f"expiry {_jsonable(expiry)} (batch_master).")
    return {**f, "claim_type": kind, "claim_type_source": "dates"}, note


def _before(c: dict, f: dict) -> bool:
    """Is register claim c a submitted claim before this one?
    Register claim: earlier claim_date, or same date and lower claim_no.
    Email not in the register: every register claim on the stockist + batch counts,
    whatever its date (the register is the source of truth for submitted claims)."""
    if c["claim_no"] == f.get("claim_no"):
        return False
    if f.get("claim_no") is None:
        return True
    if c["claim_date"] is None:
        return False
    return rules.is_earlier(c, {"claim_no": f["claim_no"], "claim_date": f["claim_date"]})


def gather_context(state: ClaimState) -> dict:
    """Every lookup the four checks need. No check node looks anything up itself."""
    f, ctx = state["fields"], dict(state.get("context", {}))
    inv = tools.invoice.invoke({"invoice_ref": f.get("invoice_ref")})
    packs, packs_ev = tools.packs_invoiced.invoke({"stockist_code": f["stockist_code"], "batch_no": f["batch_no"]})
    earlier = [c for c in tools.claims_on.invoke({"stockist_code": f["stockist_code"], "batch_no": f["batch_no"]}) if _before(c, f)]
    not_rejected = [c for c in earlier if c["status"] != "Rejected"]
    original = next((c for c in earlier if c["qty_claimed"] == f["qty"]), None)
    reg = state.get("register_row")
    pts = (ctx.get("sku") or {}).get("pts_inr")
    value = reg["claim_value_inr"] if reg else (round(f["qty"] * pts, 2) if pts else None)
    ctx.update({
        "invoice_row": inv,
        "invoice_date": inv["invoice_date"] if inv else None,
        "packs_invoiced": packs,
        "packs_evidence": packs_ev,
        "earlier_claims": earlier,
        "qty_earlier_not_rejected": sum(c["qty_claimed"] or 0 for c in not_rejected),
        "original_claim": original,
        "ref_date": original["claim_date"] if original else f.get("claim_date"),
        "value_inr": value,
    })
    ev = ([tools.evidence_row(r, {"invoice_no": inv["invoice_no"], "stockist_code": inv["stockist_code"],
                              "invoice_date": _jsonable(inv["invoice_date"])})
           for r in inv["evidence"]] if inv else []) + packs_ev
    ev += [tools.evidence_row(e, {"claim_no": c["claim_no"], "claim_date": _jsonable(c["claim_date"]),
                              "qty_claimed": c["qty_claimed"], "status": c["status"]})
           for c in earlier for e in c["evidence"]]
    return {"context": ctx, "evidence": ev}


# --------------------------------------------------------------------------- #
# 7a-7d parallel checks: each appends exactly one CheckResult
# --------------------------------------------------------------------------- #

def window(state: ClaimState) -> dict:
    f, c = state["fields"], state["context"]
    return {"checks": [rules.check_window(f.get("claim_type"), c["ref_date"], c["expiry"],
                                          c["invoice_date"])]}


def invoice(state: ClaimState) -> dict:
    f, c = state["fields"], state["context"]
    return {"checks": [rules.check_invoice(f.get("invoice_ref"), c["invoice_row"],
                                           f["stockist_code"], f["batch_no"])]}


def quantity(state: ClaimState) -> dict:
    f, c = state["fields"], state["context"]
    return {"checks": [rules.check_quantity(f["qty"], c["qty_earlier_not_rejected"],
                                            c["packs_invoiced"],
                                            [e["source"] + ":" + e["row"] for e in c["packs_evidence"]])]}


def earlier(state: ClaimState) -> dict:
    f, c = state["fields"], state["context"]
    return {"checks": [rules.check_earlier(c["earlier_claims"], f["qty"])]}


# --------------------------------------------------------------------------- #
# 8-12 sequential: no-invoice rule, decide, reply, response, audit
# --------------------------------------------------------------------------- #

def no_invoice_rule(state: ClaimState) -> dict:
    f, c = state["fields"], state["context"]
    total = c["qty_earlier_not_rejected"] + f["qty"]
    return {"checks": [rules.no_invoice_rule(c["packs_invoiced"], total)]}


def _cite(c) -> str:
    return f"{c.doc} {c.clause}, p.{c.page}"


def _credit_note(state: ClaimState) -> tuple[dict | None, list[str]]:
    """Register status, credit note number and age, with the data behind it (§5.6 p4)."""
    row = state.get("register_row")
    if not row:
        return None, []
    note = f"Register status: {row['status']}"
    if row.get("credit_note_no"):
        note += f", credit note {row['credit_note_no']} on {_jsonable(row['credit_note_date'])}"
    notes = [note + "."]
    if row["status"] not in ("Pending", "Credited") or not row.get("claim_date"):
        return None, notes
    as_of = None if row.get("credit_note_date") else tools.as_of.invoke({})
    age = rules.credit_note_age(row["claim_date"], row.get("credit_note_date"), as_of,
                                row.get("credit_note_no"))
    rows = ", ".join(row.get("evidence", []))
    source = f"Source: {rows} (claim_date" + (", credit_note_date" if age["credit_note_date"] else "")
    source += ")"
    if as_of:
        source += f"; as_of {as_of.isoformat()} = latest cnf_stock_snapshot date"
    source += (f"; {age['doc']} {age['clause']}, p.{age['page']}: "
               f"{config.CREDIT_NOTE_DAYS.text}")
    notes.append(f"{age['reason']} {source}")
    return {**_jsonable(age), "evidence": row.get("evidence", []), "source": source}, notes


def decide(state: ClaimState) -> dict:
    credit_note, notes = _credit_note(state)
    if state.get("status"):  # stopped early: NOT_FOUND or NEEDS_PERSON with the reason
        status = state["status"]
        prefix = "Not found" if status == NOT_FOUND else "Needs a person"
        return {"status": status, "notes": notes, "credit_note": credit_note,
                "recommendation": f"{prefix}: " + " ".join(state.get("reasons", []))}

    by = {c.name: c for c in state["checks"]}
    assert all(n in by for n in FOUR), "decide must see all four checks"
    if all(by[n].outcome == PASS for n in FOUR):
        return {"status": PASS, "notes": notes, "credit_note": credit_note,
                "recommendation": "All four checks pass. Recommend credit; Commercial Finance "
                                  "approves the credit note."}

    failing = [by[n] for n in FOUR if by[n].outcome != PASS]
    reasons = [f"{c.name} {c.outcome}: {c.reason} ({_cite(c)})" for c in failing]
    if "no_invoice_rule" in by:
        reasons.append(f"no-invoice rule: {by['no_invoice_rule'].reason} "
                       f"({_cite(by['no_invoice_rule'])})")
    original = state["context"].get("original_claim")
    reject = []
    for c in failing:
        if c.outcome != FAIL:
            continue
        if c.name == "window":
            reject.append(f"outside the claim window, {_cite(c)}")
        elif c.name == "quantity":
            reject.append(f"above the quantity invoiced, {_cite(c)}")
        elif c.name == "earlier" and original:
            reject.append(f"exact repeat of {original['claim_no']}, {_cite(c)}")
    if reject:
        rec = "Recommend reject: " + "; ".join(reject) + "."
    else:
        held = [by["no_invoice_rule"] if c.name == "invoice" and "no_invoice_rule" in by else c
                for c in failing]
        rec = "Hold for a person: " + " ".join(f"{c.reason} ({_cite(c)})" for c in held)
    return {"status": NEEDS_PERSON, "recommendation": rec, "reasons": reasons, "notes": notes,
            "credit_note": credit_note, "reason_codes": [_code(c, original) for c in failing]}


def _code(c, original: dict | None) -> str:
    """Machine-readable reason for one failing check (batch summary, check set)."""
    if c.name == "earlier":
        return "exact_repeat" if original else "earlier_claim"
    if c.name == "invoice" and c.outcome == UNKNOWN:
        return "no_invoice_ref"
    return f"{c.name}_{c.outcome.lower()}"  # window_fail, window_unknown, invoice_fail, ...


STOCKIST_ASKS = {"batch_no": "the batch number", "qty": "the quantity claimed"}


def draft_reply(state: ClaimState) -> dict:
    """Draft only, never sent. Skipped when there is no one to reply to yet."""
    missing = state.get("missing_fields") or []
    if (state["status"] == NOT_FOUND or "stockist_code" in missing
            or state["request"].get("batch")):  # batch summary: no reply, no model call
        return {"draft": None}
    f, ctx = state.get("fields", {}), state.get("context", {})
    reg = state.get("register_row") or {}
    facts = {  # decided facts only: decision, failing rules, numbers
        "status": state["status"], "claim_no": f.get("claim_no"),
        "stockist_name": (ctx.get("stockist") or {}).get("stockist_name"),
        "batch_no": f.get("batch_no"), "qty": f.get("qty"), "unit": f.get("unit"),
        "missing": [STOCKIST_ASKS[m] for m in missing if m in STOCKIST_ASKS],
        "failing": [{"rule": c.name, "reason": c.reason}
                    for c in state.get("checks", []) if c.outcome != PASS],
        "register_status": reg.get("status"), "claim_date": _jsonable(reg.get("claim_date")),
        "credit_note_no": reg.get("credit_note_no"),
        "credit_note_date": _jsonable(reg.get("credit_note_date")),
    }
    calls: list = []
    text = llm.draft_reply(facts, usage=calls)
    notes = []
    if calls and calls[-1]["provider"] != "placeholder" and calls[-1].get("fallback"):
        notes.append(f"Model draft not used ({calls[-1]['fallback']}).")
    return {"draft": text, "model_calls": calls, "notes": notes}


def build_response(state: ClaimState) -> dict:
    """AGENTS.md §7 output contract."""
    order = FOUR + ("no_invoice_rule",)
    checks = sorted(state.get("checks", []), key=lambda c: order.index(c.name))
    policy = []
    for c in checks:
        item = {"source": c.doc, "clause": c.clause, "page": c.page}
        if item not in policy:
            policy.append(item)
    if state.get("credit_note"):
        cn = state["credit_note"]
        item = {"source": cn["doc"], "clause": cn["clause"], "page": cn["page"]}
        if item not in policy:
            policy.append(item)
    f = state.get("fields", {})
    ctx = state.get("context", {})
    missing = state.get("missing_fields") or []
    return {"response": {
        "flow": "claim_check",
        "status": state["status"],
        "recommendation": state["recommendation"],
        "decided_by": DECIDED_BY,
        "lines": [c.to_dict() for c in checks],
        "evidence": state.get("evidence", []) + policy,
        "notes": state.get("notes", []),
        "reasons": state.get("reasons", []),
        "reason_codes": list(dict.fromkeys(state.get("reason_codes", []))),
        "missing_fields": missing,
        "ask": " ".join(ASK[m] for m in missing) or None,
        "claim_type_note": next((n for n in state.get("notes", [])
                                 if n.startswith("Claim type not stated")), None),
        "credit_note": state.get("credit_note"),
        "fields": {k: _jsonable(v) for k, v in f.items()},
        "value_inr": ctx.get("value_inr"),
        "draft_reply": state.get("draft"),
        "explanation": " ".join(state.get("reasons", [])) or state["recommendation"],
        "usage": llm.summarise(state.get("model_calls", [])),
    }}


def write_audit(state: ClaimState) -> dict:
    audit_id = uuid.uuid4().hex[:12]
    resp = state["response"]
    record = {
        "audit_id": audit_id,
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "flow": "claim_check",
        "input": state["request"],
        "fields": resp["fields"],
        "extracted": state.get("extracted"),
        "checks": resp["lines"],
        "status": resp["status"],
        "recommendation": resp["recommendation"],
        "missing_fields": resp["missing_fields"],
        "notes": resp["notes"],
        "usage": resp["usage"],
    }
    notes = []
    path = Path(config.AUDIT_LOG_PATH).resolve()
    try:
        if path.is_relative_to(DATA_DIR.resolve()):
            raise PermissionError("audit log may not be written under data/")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, default=str) + "\n")
    except OSError as exc:
        notes.append(f"Audit line not written ({exc}); the record is in this response.")
    return {"audit_id": audit_id,
            "response": {**resp, "notes": resp["notes"] + notes, "audit_id": audit_id,
                         "audit": json.loads(json.dumps(record, default=str))}}


# --------------------------------------------------------------------------- #
# Router: conditional edges
# --------------------------------------------------------------------------- #

def _route_stop(next_node: str):
    """Any node that set a status (NOT_FOUND / NEEDS_PERSON) goes straight to decide."""
    def route(state: ClaimState) -> str:
        return "decide" if state.get("status") else next_node
    return route


def _route_require(state: ClaimState) -> str:
    if not state.get("missing_fields"):
        return "decide" if state.get("status") else "lookup_stockist"
    # Fields missing: no checks run. A valid batch is still described for the person.
    return "lookup_batch" if _batch_ok(state["fields"]) else "decide"


def _route_after_batch(state: ClaimState) -> str:
    if state.get("status"):
        return "decide"
    return "match_register" if state["fields"]["source"] == "email" else "gather_context"


def _route_invoice(state: ClaimState) -> str:
    """The no-invoice rule runs only when the invoice check is UNKNOWN for a missing reference."""
    inv = next(x for x in state["checks"] if x.name == "invoice")
    needed = inv.outcome == UNKNOWN and not state["fields"].get("invoice_ref")
    return "no_invoice_rule" if needed else "decide"


# --------------------------------------------------------------------------- #
# Wiring
# --------------------------------------------------------------------------- #

CHECK_NODES = FOUR  # node names: window, invoice, quantity, earlier


def build_claim_check_graph():
    g = StateGraph(ClaimState)
    for fn in (read_input, extract_fields, require_fields,
               lookup_stockist, lookup_batch, match_register,
               gather_context, window, invoice, quantity,
               earlier, no_invoice_rule):
        g.add_node(fn.__name__, fn)
    # decide is deferred: it runs only once every pending branch (the four checks, and the
    # no-invoice rule when it runs) has finished.
    g.add_node("decide", decide, defer=True)
    for fn in (draft_reply, build_response, write_audit):
        g.add_node(fn.__name__, fn)

    g.add_edge(START, "read_input")
    g.add_conditional_edges("read_input", _route_stop("extract_fields"),
                            ["extract_fields", "decide"])
    g.add_edge("extract_fields", "require_fields")
    g.add_conditional_edges("require_fields", _route_require,
                            ["lookup_stockist", "lookup_batch", "decide"])
    g.add_conditional_edges("lookup_stockist", _route_stop("lookup_batch"),
                            ["lookup_batch", "decide"])
    g.add_conditional_edges("lookup_batch", _route_after_batch,
                            ["match_register", "gather_context", "decide"])
    g.add_edge("match_register", "gather_context")
    for n in CHECK_NODES:                       # fan out
        g.add_edge("gather_context", n)
    for n in ("window", "quantity", "earlier"):  # fan in
        g.add_edge(n, "decide")
    g.add_conditional_edges("invoice", _route_invoice, ["no_invoice_rule", "decide"])
    g.add_edge("no_invoice_rule", "decide")
    g.add_edge("decide", "draft_reply")
    g.add_edge("draft_reply", "build_response")
    g.add_edge("build_response", "write_audit")
    g.add_edge("write_audit", END)
    return g.compile()


claim_check_graph = build_claim_check_graph()


def run_claim_check(request: dict) -> dict:
    """Validate the input shape, run the graph, return the §7 response."""
    if not any(request.get(k) for k in ("claim_no", "email_id", "email_text")):
        raise ValueError("Give one of claim_no, email_id, or email_text "
                         "(+ stockist_code and received_date).")
    started = time.perf_counter()
    final = claim_check_graph.invoke({"request": dict(request)})
    resp = final["response"]
    resp["usage"]["run_seconds"] = round(time.perf_counter() - started, 3)
    return resp


# --------------------------------------------------------------------------- #
# Batch mode: every pending claim through the same graph, then a summary
# --------------------------------------------------------------------------- #

BATCH_STATUSES = ("Pending",)

# reason code -> label shown in the summary (clauses from config, never typed here)
REASON_LABELS = {
    "window_fail": f"Outside the claim window ({config.NEAR_EXPIRY_WINDOW_DAYS.cite()})",
    "window_unknown": "Window cannot be measured (claim type or date missing)",
    "invoice_fail": f"Invoice reference does not match ({config.CLAIM_NEEDS_INVOICE_REF.cite()})",
    "no_invoice_ref": ("No invoice reference: needs a written Area Manager approval "
                       f"({config.NO_INVOICE_LEDGER_ROUTE_FROM.cite()})"),
    "quantity_fail": f"Above the quantity invoiced ({config.CLAIM_QTY_LIMIT.cite()})",
    "quantity_unknown": "Packs invoiced not known",
    "exact_repeat": f"Exact repeat of an earlier claim ({config.CNF_CLAIM_CHECKS.cite()})",
    "earlier_claim": f"Earlier claim on the same stockist and batch ({config.CNF_CLAIM_CHECKS.cite()})",
    "batch_predates_data": "Batch predates the data: escalate, do not reject",
    "missing_fields": "Required field missing",
    "not_found": "Not found",
}


def _inr(x: float) -> float:
    return round(x, 2)


def run_batch(status: str = "Pending") -> dict:
    """Run claim_check on every register claim with this status ("Pending") and sum the
    results: count and INR by decision, by reason, and overdue credit notes. Each claim goes
    through the same graph (and writes its own audit line); no draft reply, no model call."""
    if status not in BATCH_STATUSES:
        raise ValueError(f"Batch mode runs register claims with status {BATCH_STATUSES}; "
                         f"got {status!r}.")
    started = time.perf_counter()
    claims, calls = [], []
    for claim_no in tools.claim_numbers.invoke({"status": status}):
        r = run_claim_check({"claim_no": claim_no, "batch": True})
        calls += r["usage"]["calls"]
        cn = r.get("credit_note") or {}
        claims.append({
            "claim_no": claim_no, "status": r["status"], "reason_codes": r["reason_codes"],
            "value_inr": r["value_inr"] or 0.0, "recommendation": r["recommendation"],
            "credit_note_days": cn.get("days"), "credit_note_overdue": bool(cn.get("late")),
            "audit_id": r["audit_id"],
        })

    by_status: dict[str, dict] = {}
    by_reason: dict[str, dict] = {}
    for c in claims:
        s = by_status.setdefault(c["status"], {"count": 0, "inr": 0.0})
        s["count"] += 1
        s["inr"] += c["value_inr"]
        for code in c["reason_codes"]:
            b = by_reason.setdefault(code, {"code": code, "label": REASON_LABELS.get(code, code),
                                            "count": 0, "inr": 0.0})
            b["count"] += 1
            b["inr"] += c["value_inr"]
    overdue = [c for c in claims if c["credit_note_overdue"]]
    usage = llm.summarise(calls)
    usage["run_seconds"] = round(time.perf_counter() - started, 3)
    return {
        "flow": "claim_check",
        "mode": "batch",
        "register_status": status,
        "as_of": tools.as_of.invoke({}).isoformat(),
        "decided_by": DECIDED_BY,
        "count": len(claims),
        "total_inr": _inr(sum(c["value_inr"] for c in claims)),
        "by_status": {k: {"count": v["count"], "inr": _inr(v["inr"])}
                      for k, v in sorted(by_status.items())},
        "by_reason": sorted(({**v, "inr": _inr(v["inr"])} for v in by_reason.values()),
                            key=lambda v: (-v["inr"], v["code"])),
        "credit_notes_overdue": {
            "count": len(overdue), "inr": _inr(sum(c["value_inr"] for c in overdue)),
            "limit_days": config.CREDIT_NOTE_DAYS.value, "clause": config.CREDIT_NOTE_DAYS.cite(),
        },
        "notes": ["A claim with more than one failing rule is counted under each reason.",
                  "Nothing was changed: each claim is a recommendation; a person decides."],
        "claims": claims,
        "usage": usage,
    }


# --------------------------------------------------------------------------- #
# /api/ask: turn a request into a run (app.py only routes here)
# --------------------------------------------------------------------------- #
# Accepted bodies:
#   {"request_type": "claim_check", "input": {"claim_no": ...}}
#   {"request_type": "claim_check", "input": {"email_id": ...[, "stockist_code": ...]}}
#   {"request_type": "claim_check", "input": {"email_text": ..., "stockist_code": ...,
#                                             "received_date": ...}}
#   {"request_type": "claim_check", "input": {"status": "Pending"}}  -> batch summary
#   {"question": "check claim CLM-2604-04038"[, "stockist_code", "received_date"]}
# Code first: CLM-/EML- ids are found by regex. The model is asked only when no id is
# found, and only to choose one of three labels (pending batch, pasted email, unclear).

REQUEST_TYPES = ("claim_check",)
INPUT_KEYS = ("claim_no", "email_id", "email_text", "stockist_code", "received_date")
IDS = re.compile(rf"\b({PATTERNS['claim'].pattern}|EML-\d{{3}})\b")


def handle_ask(body: dict) -> dict:
    if not isinstance(body, dict):
        raise ValueError("Send a JSON object.")
    rtype = body.get("request_type") or "claim_check"
    if rtype not in REQUEST_TYPES:
        raise ValueError(f"Unknown request_type {rtype!r}; this pilot serves {REQUEST_TYPES}.")
    if body.get("input") is not None:
        inp = body["input"]
        if not isinstance(inp, dict):
            raise ValueError("input must be an object.")
        if "status" in inp:
            return {"request_type": rtype, **run_batch(inp["status"])}
        unknown = set(inp) - set(INPUT_KEYS)
        if unknown:
            raise ValueError(f"Unknown input fields {sorted(unknown)}; use {INPUT_KEYS} or status.")
        return {"request_type": rtype, **run_claim_check(inp)}
    if body.get("question"):
        return {"request_type": rtype, **_from_question(body)}
    raise ValueError('Send {"request_type": "claim_check", "input": {...}} or {"question": "..."}.')


def _from_question(body: dict) -> dict:
    text = str(body["question"]).strip()
    extra = {k: body[k] for k in ("stockist_code", "received_date") if body.get(k)}
    ids = list(dict.fromkeys(m.upper() for m in IDS.findall(text.upper())))
    if len(ids) > 1:
        raise ValueError(f"Name one claim number or email ID at a time (found {', '.join(ids)}).")
    if ids:
        key = "claim_no" if ids[0].startswith("CLM-") else "email_id"
        inp = {key: ids[0], **({"stockist_code": extra["stockist_code"]}
                               if key == "email_id" and "stockist_code" in extra else {})}
        return {**run_claim_check(inp), "parsed": {"how": "code: id found in the text",
                                                   "input": inp}}

    calls: list = []
    intent = llm.classify_question(text, usage=calls).intent  # model: one of three labels
    parsed = {"how": "model: no id in the text", "intent": intent}
    if intent == "claim_check_pending":
        out = run_batch("Pending")
    elif intent == "claim_check_email":
        out = run_claim_check({"email_text": text, **extra})
    else:
        raise ValueError("No claim number (CLM-yymm-nnnnn) or email ID (EML-nnn) found. Enter "
                         "one, paste the stockist's email with a stockist code, or ask to check "
                         "the pending claims.")
    usage = llm.summarise(calls + out["usage"]["calls"])
    usage["run_seconds"] = out["usage"].get("run_seconds")
    return {**out, "usage": usage, "parsed": parsed}
