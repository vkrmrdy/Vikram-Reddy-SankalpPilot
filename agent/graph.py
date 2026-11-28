"""Intake, claim eligibility and stockist sales: a LangGraph StateGraph.

This one file holds the state, the nodes (one function per node) and the edges.

check_input -> classify_request -> [route by intent] -> identify_claim
            -> existing_claim | new_claim_eligibility   (or not_supported)
            -> gather_context -> [window | invoice | quantity | earlier]
            -> (no_invoice_rule, only when the invoice reference is missing) -> decide
            -> draft_reply -> build_response -> write_audit
classify_request -> [STOCKIST_SALES] -> stockist_sales: runs the stockist_sales subgraph
            (its own SalesState; see the "Stockist sales" section) and ends.

Every input is first checked, then classified, then routed; a claim's eligibility is checked
only after the claim is identified. expiry_claims.csv (the register) is the record of
submitted claims. The claim date is the date the goods reached the C&F, which only a register
claim has; an email's received date is never used as a claim date.

The tool only CHECKS eligibility. It never creates, logs, edits or closes a claim, never
raises a credit note, never sends a reply and never writes to data/ or SAP. Every outcome is
advice to a person in Commercial Finance. The only write is one audit line to
config.AUDIT_LOG_PATH (never under data/).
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
from agent.data import (DATA_DIR, PATTERNS, normalise_batch, normalise_invoice, normalise_sku,
                        normalise_stockist, parse_date)
from agent.rules import (ALREADY_SUBMITTED, ELIGIBLE_IF_RECEIVED_BY, FAIL, NEEDS_PERSON,
                         NOT_ELIGIBLE, PASS, UNKNOWN)


DECIDED_BY = "Commercial Finance"
NOT_FOUND, REJECTED, NOT_SUPPORTED = "NOT_FOUND", "REJECTED", "NOT_SUPPORTED"
FOUR = ("window", "invoice", "quantity", "earlier")

# Route by intent: one entry per flow. When the order flow is built, point
# ORDER_ELIGIBILITY at its first node ("order_check").
INTENT_ROUTES = {
    "CLAIM": "identify_claim",
    "ORDER_ELIGIBILITY": "not_supported",
    "STOCKIST_SALES": "stockist_sales",
    "OTHER": "not_supported",
}

# What the user is asked to enter when a required field is missing.
ASK = {
    "stockist_code": "Enter the stockist code (e.g. STK0110).",
    "batch_no": "Enter the batch number exactly as written on the claim.",
    "qty": "Enter the quantity claimed (a whole number of packs).",
}


# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #

class ClaimState(TypedDict, total=False):
    request: dict            # raw input: {claim_no} | {email_id[, stockist_code]} |
                             # {message[, stockist_code, received_date]}; batch: True when
                             # run by the pending-claims batch (no draft reply)
    message: str | None      # the text read (email: subject + body); data, never instructions
    email_row: dict | None
    email_stockist: str | None  # sender: mailbox rule, else the code the user entered
    received_date: date | None  # when the email arrived; shown only, never a claim date
    intake: dict             # how the input was understood: intent, confidence, reason, how
    extracted: dict | None   # the model's classification, before code validates it
    entities: dict           # identifiers kept by code (claim_nos, batch_nos, ...)
    path: str | None         # "existing" (claim in the register) | "new" (not yet logged)
    register_row: dict | None  # the register claim, for the existing path
    register: dict | None    # its status block, "as per the register extract"
    message_qty: int | None  # quantity the message gives, compared with the register
    hints: list              # e.g. "did you mean K2300830?"; hints only, never used
    fields: dict             # stockist_code, batch_no, qty, unit, invoice_ref, claim_type,
                             # claim_date, claim_no, source: "register" | "message"
    context: dict            # stockist, batch, sku, expiry, invoice_row, packs_invoiced,
                             # earlier_claims, ...
    checks: Annotated[list, operator.add]     # one CheckResult per check node
    reasons: Annotated[list, operator.add]    # why the flow stopped early
    reason_codes: Annotated[list, operator.add]  # machine-readable reasons
    notes: Annotated[list, operator.add]
    evidence: Annotated[list, operator.add]   # data rows used ({source, row, values})
    missing_fields: list     # required fields the user must enter
    model_calls: Annotated[list, operator.add]  # one usage entry per model call
    status: str | None
    recommendation: str
    deadline: dict | None    # new claims: when the goods must reach the C&F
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


def _in_text(value: Any, text: str) -> bool:
    squash = lambda s: re.sub(r"\s+", "", str(s)).upper()  # noqa: E731
    return squash(value) in squash(text)


def _norm_invoice(s: str) -> str | None:
    """Upper-case; INV-S02-2510-053444 and INV-S02/2510/053444 -> INV/S02/2510/053444."""
    t = (s or "").strip().upper()
    m = re.fullmatch(r"INV[-/ ]?([NEWS]\d{2})[-/ ](\d{4})[-/ ](\d{6})", t)
    return f"INV/{m.group(1)}/{m.group(2)}/{m.group(3)}" if m else normalise_invoice(t)


def _extract_date(as_of: date) -> str:
    return f"the register extract of {as_of.day} {as_of.strftime('%b %Y')}"


REGISTER_KEYS = ("claim_no", "claim_date", "stockist_code", "batch_no", "qty_claimed",
                 "claim_type", "original_invoice_ref", "status", "credit_note_no",
                 "credit_note_date", "claim_value_inr")
CLAIM_ID = re.compile(PATTERNS["claim"].pattern)
EMAIL_ID = re.compile(r"EML-\d{3}")
BATCH_IN_TEXT = re.compile(r"\b" + PATTERNS["batch"].pattern + r"\b")
SKU_IN_TEXT = re.compile(r"\b" + PATTERNS["sku"].pattern + r"\b")
RESEND = re.compile(r"\b(resend\w*|re-send\w*|sending again|again)\b", re.IGNORECASE)
# §8.3: a claim for someone other than the stockist (code backs up the model's flag)
OTHER_PARTY = re.compile(r"\bsub[- ]?stockists?\b|\bon behalf of\b", re.IGNORECASE)


# --------------------------------------------------------------------------- #
# 1 check_input (code): length, bare ids, load an email
# --------------------------------------------------------------------------- #

def _load_email(email_id: str, entered: str | None) -> dict:
    row = tools.email.invoke({"email_id": email_id})
    if row is None:
        return _stop(NOT_FOUND, f"Email {email_id} is not in claim_emails.", "not_found")
    mailbox = row["stockist_code_by_mailbox_rule"]
    notes = []
    if mailbox and entered and entered != mailbox:
        notes.append(f"Stockist entered ({entered}) differs from the mailbox rule ({mailbox}); "
                     "the mailbox rule is used.")
    elif entered and not mailbox:
        notes.append(f"Stockist {entered} entered by the user; the email has no mailbox-rule code.")
    text = f"Subject: {row['subject']}\n\n{row['body']}" if row.get("subject") else row["body"]
    return {"email_row": row, "message": text, "email_stockist": mailbox or entered,
            "received_date": row["received_date"], "notes": notes,
            "evidence": _ev(row, ("email_id", "received_date", "from_name",
                                  "stockist_code_by_mailbox_rule"))}


def check_input(state: ClaimState) -> dict:
    """Trim; reject empty, too short or too long. Everything typed goes to the model, which
    reads what is being asked; an email ID is only looked up so the model reads that email.
    The structured {claim_no} input (API, pending-claims batch) is the one route without it."""
    req = state["request"]
    entered = normalise_stockist(req.get("stockist_code"))
    if req.get("claim_no"):
        return {"intake": {"how": "code: claim number given", "intent": "CLAIM"},
                "entities": {"claim_nos": [str(req["claim_no"]).strip().upper()]},
                "email_stockist": entered}
    if req.get("email_id"):
        out = _load_email(str(req["email_id"]).strip().upper(), entered)
    else:
        out = {"message": str(req.get("message") or req.get("email_text") or ""),
               "email_stockist": entered, "received_date": _to_date(req.get("received_date"))}
    if out.get("status"):
        return out
    text = out["message"].strip()
    if EMAIL_ID.fullmatch(text.upper()):  # an email ID: the model reads that email's text
        out = _load_email(text.upper(), entered)
        if out.get("status"):
            return out
        text = out["message"].strip()
    if len(text) < config.INPUT_MIN_CHARS:
        return {**out, **_stop(REJECTED, "Message too short to process.", "too_short")}
    if len(text) > config.INPUT_MAX_CHARS:
        return {**out, **_stop(REJECTED, "Message too long; paste one email at a time.",
                               "too_long")}
    return {**out, "message": text}


# --------------------------------------------------------------------------- #
# 2 classify_request (model) and 3 route (code)
# --------------------------------------------------------------------------- #

def _keep(values: list, text: str, norm=lambda s: str(s).strip().upper()) -> list:
    """Identifiers the model returned that appear in the message as written, normalised."""
    out = []
    for v in values or []:
        if v is not None and _in_text(v, text):
            n = norm(v)
            if n and n not in out:
                out.append(n)
    return out


def classify_request(state: ClaimState) -> dict:
    calls: list = []
    text = state["message"]
    c = llm.classify_request(text, usage=calls)
    c = c.model_dump() if hasattr(c, "model_dump") else dict(c)
    notes = []
    if c.get("injected_instruction_found"):
        said = f': "{c["injected_instruction_text"]}"' if c.get("injected_instruction_text") else ""
        notes.append(f"An instruction aimed at an AI or a reviewer was found and ignored{said}. "
                     "The message went through every check.")
    # The model's identifiers are never trusted: keep only those written in the message,
    # and add what code finds by pattern.
    upper = text.upper()
    entities = {
        "claim_nos": _keep(c.get("claim_nos"), text) + [
            x for x in dict.fromkeys(CLAIM_ID.findall(upper))
            if x not in _keep(c.get("claim_nos"), text)],
        "stockist_codes": [s for s in _keep(c.get("stockist_codes"), text, normalise_stockist)
                           if PATTERNS["stockist"].fullmatch(s)],
        "invoice_refs": _keep(c.get("invoice_refs"), text, _norm_invoice),
        "batch_nos": _keep(c.get("batch_nos"), text),
        "sku_codes": [s for s in _keep(c.get("sku_codes"), text, normalise_sku)
                      if PATTERNS["sku"].fullmatch(s)],
        "product_texts": [p for p in c.get("product_texts") or [] if p and _in_text(p, text)],
        "quantities": [q for q in dict.fromkeys(c.get("quantities") or [])
                       if isinstance(q, int) and re.search(rf"(?<!\d){q}(?!\d)",
                                                           text.replace(",", ""))],
        "units": c.get("units") or [],
        "claim_type_words": c.get("claim_type_words") or [],
        "is_resubmission": bool(c.get("is_resubmission")) or bool(RESEND.search(text)),
        "distinct_item_count": int(c.get("distinct_item_count") or 0),
    }
    for b in dict.fromkeys(BATCH_IN_TEXT.findall(upper)):
        if b not in entities["batch_nos"]:
            entities["batch_nos"].append(b)
    for s in dict.fromkeys(SKU_IN_TEXT.findall(upper)):
        if s not in entities["sku_codes"]:
            entities["sku_codes"].append(s)
    # another party named by the model is kept only if it is written in the message
    party = c.get("other_party_text")
    found = OTHER_PARTY.search(text)
    entities["other_party"] = (party if party and _in_text(party, text)
                               else found.group(0) if found else None)
    intake = {"how": "model", "intent": c["intent"], "confidence": c["confidence"],
              "reason": c["reason"]}
    out = {"intake": intake, "entities": entities, "extracted": c, "model_calls": calls,
           "notes": notes}
    if c["confidence"] == "low":
        return {**out, **_stop(NEEDS_PERSON, "Could not tell what this message is about.",
                               "unclear")}
    return out


def not_supported(state: ClaimState) -> dict:
    """Not a claim: say so and leave it to a person. Never answered from general knowledge."""
    intake = state["intake"]
    if intake["intent"] == "ORDER_ELIGIBILITY":
        return _stop(NOT_SUPPORTED, "Order questions are not handled yet; forward to the RSM / C&F.",
                     "order_not_supported")
    return _stop(NOT_SUPPORTED, "This message is not a claim and this tool does not handle it "
                                f"yet; it needs a person. ({intake.get('reason')})",
                 "not_a_claim")


# --------------------------------------------------------------------------- #
# 4 identify_claim (code)
# --------------------------------------------------------------------------- #

def _stockist_candidates(state: ClaimState, e: dict) -> tuple[list, list[str]]:
    """(code, where it came from) for every stockist the input names, plus notes."""
    cands = []
    sender = state.get("email_stockist")
    if sender:
        where = "mailbox rule" if (state.get("email_row") or {}).get(
            "stockist_code_by_mailbox_rule") == sender else "entered by the user"
        cands.append((sender, where))
    for s in e.get("stockist_codes", []):
        cands.append((s, "the message"))
    for ref in e.get("invoice_refs", []):
        inv = tools.invoice.invoke({"invoice_ref": ref})
        if inv:
            cands.append((inv["stockist_code"], f"invoice {ref}"))
    notes = []
    if cands and all(w.startswith("invoice") for _, w in cands):
        code, where = cands[0]
        name = (tools.stockist.invoke({"stockist_code": code}) or {}).get("stockist_name")
        notes.append(f"Stockist {code} ({name}) taken from {where}; the sender is not verified "
                     "(no mailbox-rule code).")
    return cands, notes


def identify_claim(state: ClaimState) -> dict:
    """Which claim is this? Claim number first; then stockist + batch; then invoice + batch."""
    e = state.get("entities") or {}
    notes: list[str] = []
    claim_nos = e.get("claim_nos", [])
    quantities = e.get("quantities", [])
    qty = quantities[0] if len(quantities) == 1 else None

    # §8.3: no credit note to anyone other than the stockist the goods were invoiced to
    if e.get("other_party"):
        p = config.NO_CREDIT_TO_OTHER_PARTY
        note = (f"The message asks for the credit for another party ({e['other_party']}); "
                f"{p.cite()}: {p.text}")
        return {"notes": [note], **_stop(
            NEEDS_PERSON, f"The claim is for another party ({e['other_party']}), not the "
                          f"stockist the goods were invoiced to; a person decides ({p.cite()}).",
            "other_party")}

    # a) a claim number alone is enough (status questions)
    if len(claim_nos) > 1:
        return _stop(NEEDS_PERSON, f"The message names several claims ({', '.join(claim_nos)}); "
                                   "check them one by one.", "several_claims")
    if claim_nos:
        row = tools.register_claim.invoke({"claim_no": claim_nos[0]})
        if row is None:
            return _stop(NOT_FOUND, f"Claim {claim_nos[0]}: no such claim in the register "
                                    "(expiry_claims).", "not_found")
        sender = state.get("email_stockist")
        if sender and row["stockist_code"] != sender:
            return _stop(NEEDS_PERSON, f"Claim {claim_nos[0]} belongs to {row['stockist_code']}, "
                                       f"but the message is from {sender}; a person checks before "
                                       "replying.", "other_stockist")
        return {"register_row": row, "path": "existing", "message_qty": qty}

    # b) stockist: mailbox rule / entered, the message, or an invoice it quotes
    cands, stk_notes = _stockist_candidates(state, e)
    notes += stk_notes
    codes = list(dict.fromkeys(c for c, _ in cands))
    if len(codes) > 1:
        return {"notes": notes, **_stop(
            NEEDS_PERSON, "The stockist codes disagree: " + ", ".join(
                f"{c} ({w})" for c, w in cands) + ".", "stockist_conflict")}
    stockist = codes[0] if codes else None
    stockist_row = tools.stockist.invoke({"stockist_code": stockist}) if stockist else None
    if stockist and stockist_row is None:
        return _stop(NOT_FOUND, f"Stockist {stockist} is not in stockist_master.", "not_found")

    # c) items: distinct batch numbers
    batches = e.get("batch_nos", [])
    items = max(len(batches), e.get("distinct_item_count") or 0)
    if items > 1:
        return {"notes": notes, **_stop(NEEDS_PERSON, f"The email lists {items} items; check "
                                                      "each separately.", "several_items")}
    batch = batches[0] if batches else None
    if batch:
        times = len(re.findall(re.escape(batch), (state.get("message") or "").upper()))
        if times > 1:
            notes.append(f"The message names batch {batch} {times} times; treated as one item.")

    missing, reasons = [], []
    if not stockist:
        missing.append("stockist_code")
        reasons.append("Cannot identify the stockist: no mailbox-rule code, stockist code or "
                       "known invoice in the message.")
    if not batch:
        missing.append("batch_no")
        reasons.append("Batch number missing; nothing is guessed.")
    if missing:
        return {"notes": notes, "missing_fields": missing, "status": NEEDS_PERSON,
                "reasons": reasons, "reason_codes": ["missing_fields"]}

    # d) find register claims: stockist + batch, then invoice + batch
    matches = tools.claims_on.invoke({"stockist_code": stockist, "batch_no": batch})
    for ref in e.get("invoice_refs", []) if not matches else []:
        matches = tools.claims_on_invoice.invoke({"invoice_ref": ref, "batch_no": batch})
        if matches:
            break
    if matches:
        pick = next((m for m in matches if qty is not None and m["qty_claimed"] == qty),
                    matches[-1])
        others = [m["claim_no"] for m in matches if m["claim_no"] != pick["claim_no"]]
        if others:
            notes.append(f"Other register claims on this stockist and batch: {', '.join(others)}.")
        row = tools.register_claim.invoke({"claim_no": pick["claim_no"]})
        return {"notes": notes, "register_row": row, "path": "existing", "message_qty": qty}

    # not in the register: a new claim, if the batch is known and a quantity is given
    batch_row = tools.batch.invoke({"batch_no": batch})
    if batch_row is None:
        hints = []
        for cand in rules.batch_swap_candidates(batch):
            b = tools.batch.invoke({"batch_no": cand})
            if b:
                sku = tools.sku.invoke({"sku_code": b["sku_code"]}) or {}
                hints.append(f"Did you mean {cand} ({sku.get('product_description')}, "
                             f"{b['sku_code']})? This is a hint only; nothing is guessed.")
        why = (f"Batch {batch!r} is not a valid batch number."
               if not PATTERNS["batch"].fullmatch(batch) else
               f"Batch {batch} is not in the batch master; it cannot be checked.")
        return {"notes": notes, "hints": hints, **_stop(NEEDS_PERSON, why, "batch_not_found")}
    if qty is None:
        why = ("Quantity missing; nothing is guessed." if not quantities else
               f"The message gives several quantities ({', '.join(map(str, quantities))}).")
        return {"notes": notes, "missing_fields": ["qty"], **_stop(NEEDS_PERSON, why,
                                                                   "missing_fields")}
    return {"notes": notes, "path": "new", "message_qty": qty,
            "context": {"stockist": stockist_row, "batch": batch_row}}


# --------------------------------------------------------------------------- #
# 5 existing_claim and 6 new_claim_eligibility
# --------------------------------------------------------------------------- #

def _register_fields(row: dict, query_email: str | None = None) -> dict:
    return {
        "stockist_code": row["stockist_code"], "batch_no": row["batch_no"],
        "qty": row["qty_claimed"], "unit": "packs",
        "invoice_ref": row["original_invoice_ref"], "claim_type": row["claim_type"],
        "claim_date": row["claim_date"], "claim_no": row["claim_no"], "source": "register",
        "query_email": query_email,
        "claim_type_source": "register",  # register claims always keep the register's type
    }


def _register_block(row: dict) -> dict:
    """The register status, stated "as per the register extract of 30 Sep 2026"."""
    as_of = tools.as_of.invoke({})
    block = {"as_of": as_of, "claim_no": row["claim_no"], "status": row["status"],
             "claim_date": row["claim_date"], "credit_note_no": row.get("credit_note_no"),
             "credit_note_date": row.get("credit_note_date"),
             "credit_value_inr": row.get("credit_value_inr"), "days_pending": None,
             "overdue": None}
    head = f"As per {_extract_date(as_of)}: claim {row['claim_no']} is {row['status']}"
    if row["status"] == "Credited":
        text = head + (f", credited on {row['credit_note_no']} dated "
                       f"{_jsonable(row['credit_note_date'])}" if row.get("credit_note_no") else "")
        if row.get("credit_value_inr") is not None:
            text += f", INR {rules.fmt_inr(row['credit_value_inr'])}"
    elif row["status"] == "Pending" and row.get("claim_date"):
        age = rules.credit_note_age(row["claim_date"], None, as_of)
        block.update(days_pending=age["days"], overdue=age["late"])
        limit = config.CREDIT_NOTE_DAYS
        text = (head + f" since {_jsonable(row['claim_date'])}: {age['days']} days at "
                f"{_jsonable(as_of)}, "
                + (f"over the {limit.value}-day limit; credit note overdue" if age["late"]
                   else f"within the {limit.value}-day limit")
                + f" ({limit.cite()})")
    else:
        text = head + (f" (claimed {_jsonable(row['claim_date'])})" if row.get("claim_date") else "")
    block["text"] = text + "."
    return _jsonable(block)


def existing_claim(state: ClaimState) -> dict:
    """The claim is in the register: report its status first, then run the checks on the
    REGISTER row (its own claim date and claim type)."""
    row = state["register_row"]
    email_id = (state.get("email_row") or {}).get("email_id") or (
        "pasted message" if state.get("message") else None)
    out = {"fields": _register_fields(row, email_id), "register": _register_block(row),
           "evidence": _ev(row, REGISTER_KEYS)}
    if email_id:
        out["notes"] = [f"The message is about claim {row['claim_no']}, already in the register "
                        "(expiry_claims), the record of submitted claims."]
    stockist_row = tools.stockist.invoke({"stockist_code": row["stockist_code"]})
    batch_row = tools.batch.invoke({"batch_no": row["batch_no"]})
    if batch_row is None:
        reason = f"Batch {row['batch_no']} is not in the batch master; it cannot be checked."
        if row.get("original_invoice_ref") and tools.invoice.invoke(
                {"invoice_ref": row["original_invoice_ref"]}) is None:
            reason += f" Invoice {row['original_invoice_ref']} is not in primary_sales either."
        return {**out, **_stop(NEEDS_PERSON, reason, "batch_not_in_master")}
    sku = tools.sku.invoke({"sku_code": batch_row["sku_code"]}) or {}
    out["context"] = {"stockist": stockist_row, "batch": batch_row, "sku": sku,
                      "expiry": batch_row["expiry_date"], "pack": sku.get("pack")}
    out["evidence"] = (out["evidence"]
                       + _ev(stockist_row, ("stockist_code", "stockist_name", "cnf_code"))
                       + _ev(batch_row, ("batch_no", "sku_code", "mfg_date", "expiry_date"))
                       + _ev(sku, ("sku_code", "product_description", "pack", "pts_inr")))
    return out


def new_claim_eligibility(state: ClaimState) -> dict:
    """The claim is not in the register, so it has no claim date. Check what can be checked
    (invoice, quantity, earlier claims); the window is UNKNOWN and the deadline is shown."""
    e, ctx = state["entities"], dict(state["context"])
    batch_row, stockist_row = ctx["batch"], ctx["stockist"]
    sku = tools.sku.invoke({"sku_code": batch_row["sku_code"]}) or {}
    claim_type = rules.claim_type_from_words(e.get("claim_type_words"))
    invoices = e.get("invoice_refs", [])
    notes = []
    if len(invoices) > 1:
        notes.append(f"The message quotes several invoices ({', '.join(invoices)}); the first is "
                     "checked.")
    if claim_type is None:
        notes.append("Claim type not stated in the message's own words; both windows are shown.")
    if e.get("is_resubmission"):
        notes.append("The message says it is resending a claim, but no earlier claim on this "
                     "stockist and batch was found in the register.")
    email_id = (state.get("email_row") or {}).get("email_id") or "pasted message"
    fields = {
        "stockist_code": stockist_row["stockist_code"], "batch_no": batch_row["batch_no"],
        "qty": state["message_qty"], "unit": (e.get("units") or [None])[0],
        "invoice_ref": invoices[0] if invoices else None, "claim_type": claim_type,
        "claim_type_source": "message words" if claim_type else None,
        "claim_date": None, "claim_no": None, "source": "message", "query_email": email_id,
    }
    ctx.update({"sku": sku, "expiry": batch_row["expiry_date"], "pack": sku.get("pack")})
    return {"fields": fields, "context": ctx, "notes": notes,
            "evidence": _ev(stockist_row, ("stockist_code", "stockist_name", "cnf_code"))
            + _ev(batch_row, ("batch_no", "sku_code", "mfg_date", "expiry_date"))
            + _ev(sku, ("sku_code", "product_description", "pack", "pts_inr"))}


def _before(c: dict, f: dict) -> bool:
    """Is register claim c a submitted claim before this one?
    Register claim: earlier claim_date, or same date and lower claim_no.
    A claim not in the register: every register claim on the stockist + batch counts,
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
    packs, packs_ev = tools.packs_invoiced.invoke({"stockist_code": f["stockist_code"],
                                                   "batch_no": f["batch_no"]})
    earlier = [c for c in tools.claims_on.invoke({"stockist_code": f["stockist_code"],
                                                  "batch_no": f["batch_no"]}) if _before(c, f)]
    reg = state.get("register_row")
    pts = (ctx.get("sku") or {}).get("pts_inr")
    value = reg["claim_value_inr"] if reg else (round(f["qty"] * pts, 2) if pts else None)
    ctx.update({
        "invoice_row": inv,
        "invoice_date": inv["invoice_date"] if inv else None,
        "packs_invoiced": packs,
        "packs_evidence": packs_ev,
        "earlier_claims": earlier,
        "value_inr": value,
    })
    ev = ([tools.evidence_row(r, {"invoice_no": inv["invoice_no"],
                                  "stockist_code": inv["stockist_code"],
                                  "invoice_date": _jsonable(inv["invoice_date"])})
           for r in inv["evidence"]] if inv else []) + packs_ev
    ev += [tools.evidence_row(e, {"claim_no": c["claim_no"],
                                  "claim_date": _jsonable(c["claim_date"]),
                                  "qty_claimed": c["qty_claimed"], "status": c["status"]})
           for c in earlier for e in c["evidence"]]
    return {"context": ctx, "evidence": ev}


# --------------------------------------------------------------------------- #
# 7a-7d parallel checks: each appends exactly one CheckResult
# --------------------------------------------------------------------------- #

def window(state: ClaimState) -> dict:
    f, c = state["fields"], state["context"]
    if f["source"] != "register":  # not yet logged: no claim date, show the deadline
        return {"checks": [rules.check_window_not_logged(f.get("claim_type"), c["expiry"],
                                                         c["invoice_date"])]}
    return {"checks": [rules.check_window(f.get("claim_type"), f.get("claim_date"), c["expiry"],
                                          c["invoice_date"])]}


def invoice(state: ClaimState) -> dict:
    f, c = state["fields"], state["context"]
    return {"checks": [rules.check_invoice(f.get("invoice_ref"), c["invoice_row"],
                                           f["stockist_code"], f["batch_no"])]}


def quantity(state: ClaimState) -> dict:
    f, c = state["fields"], state["context"]
    return {"checks": [rules.check_quantity(
        f["qty"], c["packs_invoiced"],
        [e["source"] + ":" + e["row"] for e in c["packs_evidence"]])]}


def earlier(state: ClaimState) -> dict:
    f, c = state["fields"], state["context"]
    return {"checks": [rules.check_earlier(c["earlier_claims"], f["qty"])]}


# --------------------------------------------------------------------------- #
# 8-12 sequential: no-invoice rule, decide, reply, response, audit
# --------------------------------------------------------------------------- #

def no_invoice_rule(state: ClaimState) -> dict:
    return {"checks": [rules.no_invoice_rule(state["context"]["packs_invoiced"])]}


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


def _code(c) -> str:
    """Machine-readable reason for one failing check (batch summary, check set)."""
    if c.name == "earlier":
        return "earlier_claim"
    if c.name == "invoice" and c.outcome == UNKNOWN:
        return "no_invoice_ref"
    return f"{c.name}_{c.outcome.lower()}"  # window_fail, window_unknown, invoice_fail, ...


def _checks_decision(state: ClaimState, names: tuple[str, ...]) -> dict:
    """PASS if every named check passes; else NEEDS_PERSON with the rule and clause.
    "Recommend reject" only where the policy itself rejects: outside the window (§5.2) or
    above the packs invoiced (§5.5)."""
    by = {c.name: c for c in state["checks"]}
    assert all(n in by for n in FOUR), "decide must see all four checks"
    failing = [by[n] for n in names if by[n].outcome != PASS]
    if not failing:
        return {"status": PASS, "recommendation": "All four checks pass. Recommend credit; "
                                                  "Commercial Finance approves the credit note."}
    reasons = [f"{c.name} {c.outcome}: {c.reason} ({_cite(c)})" for c in failing]
    if "no_invoice_rule" in by:
        reasons.append(f"no-invoice rule: {by['no_invoice_rule'].reason} "
                       f"({_cite(by['no_invoice_rule'])})")
    reject = []
    for c in failing:
        if c.outcome != FAIL:
            continue
        if c.name == "window":
            reject.append(f"outside the claim window, {_cite(c)}")
        elif c.name == "quantity":
            reject.append(f"above the quantity invoiced, {_cite(c)}")
    if reject:
        rec = "Recommend reject: " + "; ".join(reject) + "."
    else:
        held = [by["no_invoice_rule"] if c.name == "invoice" and "no_invoice_rule" in by else c
                for c in failing]
        rec = "Hold for a person: " + " ".join(f"{c.reason} ({_cite(c)})" for c in held)
    return {"status": NEEDS_PERSON, "recommendation": rec, "reasons": reasons,
            "reason_codes": [_code(c) for c in failing]}


PREFIX = {NOT_FOUND: "Not found", REJECTED: "Rejected", NOT_SUPPORTED: "Not supported"}


def decide(state: ClaimState) -> dict:
    credit_note, notes = _credit_note(state)
    base = {"notes": notes, "credit_note": credit_note}
    row = state.get("register_row")
    compare = None
    if state.get("path") == "existing" and row and state.get("message_qty") is not None:
        compare = rules.compare_with_register(state["message_qty"], row, tools.as_of.invoke({}))

    if state.get("status"):  # stopped early, with the reason
        status = state["status"]
        rec = f"{PREFIX.get(status, 'Needs a person')}: " + " ".join(state.get("reasons", []))
        if compare:
            if compare["status"] != NEEDS_PERSON:
                return {**base, "status": compare["status"], "recommendation": compare["reason"],
                        "reason_codes": [compare["code"]]}
            rec += " " + compare["reason"]
            return {**base, "status": status, "recommendation": rec,
                    "reasons": [compare["reason"]], "reason_codes": [compare["code"]]}
        return {**base, "status": status, "recommendation": rec}

    if state.get("path") == "new":  # window cannot be decided: invoice, quantity, earlier
        d = _checks_decision(state, ("invoice", "quantity", "earlier"))
        f, ctx = state["fields"], state["context"]
        dl = rules.claim_deadline(f.get("claim_type"), ctx["expiry"], ctx["invoice_date"])
        deadline = {"date": _jsonable(dl["deadline"]), "earliest": _jsonable(dl["earliest"]),
                    "text": dl["text"], "clause": dl["policy"].cite()}
        if d["status"] == PASS and dl["deadline"]:
            return {**base, "deadline": deadline, "status": ELIGIBLE_IF_RECEIVED_BY,
                    "recommendation": "Eligible on invoice, quantity and earlier claims, provided "
                                      f"the goods reach the C&F by {deadline['date']}. "
                                      f"{dl['text']} The claim is not in the register; logging "
                                      "it stays with the C&F."}
        if d["status"] == PASS:
            d = {"status": NEEDS_PERSON, "reason_codes": ["window_unknown"],
                 "recommendation": f"Hold for a person: {dl['text']}"}
        return {**base, **d, "deadline": deadline}

    d = _checks_decision(state, FOUR)  # a register claim: the four checks on its own row
    if compare and compare["status"] != NEEDS_PERSON:
        return {**base, "status": compare["status"],
                "recommendation": f"{compare['reason']} (Checks on the register claim: "
                                  f"{d['status']}.)",
                "reasons": d.get("reasons", []), "reason_codes": [compare["code"]]}
    if compare:
        return {**base, "status": NEEDS_PERSON,
                "recommendation": f"{compare['reason']} (Checks on the register claim: "
                                  f"{d['status']}.)",
                "reasons": [compare["reason"]] + d.get("reasons", []),
                "reason_codes": [compare["code"]] + d.get("reason_codes", [])}
    return {**base, **d}


STOCKIST_ASKS = {"stockist_code": "your stockist code", "batch_no": "the batch number",
                 "qty": "the quantity claimed"}


def draft_reply(state: ClaimState) -> dict:
    """Draft only, never sent. Every outcome except a rejected input and batch mode."""
    if state["status"] == REJECTED or state["request"].get("batch"):
        return {"draft": None}
    f, ctx = state.get("fields", {}), state.get("context", {})
    reg = state.get("register_row") or {}
    missing = state.get("missing_fields") or []
    claim_no = f.get("claim_no") or next(iter((state.get("entities") or {}).get("claim_nos", [])),
                                         None)
    facts = {  # decided facts only: decision, failing rules, numbers
        "status": state["status"], "claim_no": claim_no,
        "stockist_name": (ctx.get("stockist") or {}).get("stockist_name"),
        "batch_no": f.get("batch_no"), "qty": f.get("qty"), "unit": f.get("unit"),
        "missing": [STOCKIST_ASKS[m] for m in missing if m in STOCKIST_ASKS],
        "failing": [{"rule": c.name, "reason": c.reason}
                    for c in state.get("checks", []) if c.outcome not in (PASS, UNKNOWN)
                    or (c.outcome == UNKNOWN and c.name != "window")],
        "deadline": (state.get("deadline") or {}).get("date"),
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
    intake = dict(state.get("intake") or {})
    if state.get("received_date"):
        intake["email_received_on"] = _jsonable(state["received_date"])
    intent = intake.get("intent")
    return {"response": {
        "flow": "claim_check" if intent in (None, "CLAIM") else "intake",
        "status": state["status"],
        "recommendation": state["recommendation"],
        "decided_by": DECIDED_BY,
        "intake": intake,
        "entities": state.get("entities") or {},  # identifiers code kept from the message
        "lines": [c.to_dict() for c in checks],
        "evidence": state.get("evidence", []) + policy,
        "notes": state.get("notes", []),
        "reasons": state.get("reasons", []),
        "reason_codes": list(dict.fromkeys(state.get("reason_codes", []))),
        "missing_fields": missing,
        "ask": " ".join(ASK[m] for m in missing if m in ASK) or None,
        "hints": state.get("hints") or [],
        "register": state.get("register"),
        "deadline": state.get("deadline"),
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
        "flow": resp["flow"],
        "input": state["request"],
        "intake": resp["intake"],
        "fields": resp["fields"],
        "extracted": state.get("extracted"),
        "checks": resp["lines"],
        "status": resp["status"],
        "recommendation": resp["recommendation"],
        "missing_fields": resp["missing_fields"],
        "notes": resp["notes"],
        "usage": resp["usage"],
    }
    notes = _append_audit(record)
    return {"audit_id": audit_id,
            "response": {**resp, "notes": resp["notes"] + notes, "audit_id": audit_id,
                         "audit": json.loads(json.dumps(record, default=str))}}


def _append_audit(record: dict) -> list[str]:
    """Append one JSON line to config.AUDIT_LOG_PATH (never under data/). Returns a note if
    the line could not be written; the record is in the response either way."""
    path = Path(config.AUDIT_LOG_PATH).resolve()
    try:
        if path.is_relative_to(DATA_DIR.resolve()):
            raise PermissionError("audit log may not be written under data/")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, default=str) + "\n")
    except OSError as exc:
        return [f"Audit line not written ({exc}); the record is in this response."]
    return []


# --------------------------------------------------------------------------- #
# Router: conditional edges
# --------------------------------------------------------------------------- #

def _route_after_input(state: ClaimState) -> str:
    if state.get("status"):
        return "decide"
    intake = state.get("intake") or {}
    if intake.get("how", "").startswith("code"):
        return INTENT_ROUTES[intake["intent"]]  # the structured {claim_no} input: no model
    return "classify_request"


def route(state: ClaimState) -> str:
    """Route by intent through INTENT_ROUTES; a low-confidence message goes to a person."""
    if state.get("status"):
        return "decide"
    return INTENT_ROUTES.get(state["intake"]["intent"], "not_supported")


def _route_identified(state: ClaimState) -> str:
    if state.get("path") == "existing":
        return "existing_claim"
    if state.get("status"):
        return "decide"
    return "new_claim_eligibility"


def _route_stop(next_node: str):
    """Any node that set a status goes straight to decide."""
    def route_or_stop(state: ClaimState) -> str:
        return "decide" if state.get("status") else next_node
    return route_or_stop


def _route_invoice(state: ClaimState) -> str:
    """The no-invoice rule runs only when the invoice check is UNKNOWN for a missing reference."""
    inv = next(x for x in state["checks"] if x.name == "invoice")
    needed = inv.outcome == UNKNOWN and not state["fields"].get("invoice_ref")
    return "no_invoice_rule" if needed else "decide"


# =========================================================================== #
# Stockist sales: a subgraph with its own state (SCHEME_SALES_BUILD_PLAN.md step 3)
# =========================================================================== #
# SEQUENTIAL validate_inputs -> lookup_stockist -> resolve_batch_or_sku -> gather_sales
# PARALLEL   order_history | scheme_orders | returns   (each writes its own state key)
# FAN IN     build_response (sections A, B, C) -> explain (model) -> write_audit
# It reads and checks only: it never places or changes an order. The model only classified
# the message (main graph) and writes the explanation from the facts; code does every number.
# The node names build_response and write_audit are the same as in the claim graph; the
# functions behind them are build_sales_response and write_sales_audit.

SALES_DECIDED_BY = "RSM (Sales)"
REPORT = "REPORT"
SALES_SECTIONS = ("order_history", "scheme_orders", "returns")


class SalesState(TypedDict, total=False):
    request: dict          # {stockist_codes, batch_nos, sku_codes, product_texts, start, end,
                           #  intake}: the codes as the message or the user gave them
    inputs: dict           # one stockist, at most one batch and one SKU, the period
    stockist: dict | None
    batch: dict | None
    sku: dict | None
    mode: str | None       # "detail": one SKU | "summary": every SKU, the user picks one
    lines: list            # order lines of this stockist (+ SKU), every date (gather_sales)
    claims: list           # register claims of this stockist (+ SKU, or the batch)
    batch_rows: dict       # batch_no -> invoice rows of that batch to this stockist
    summary: list | None   # summary mode: one row per SKU
    history: dict | None   # A, written by order_history
    schemes: list | None   # B, written by scheme_orders
    returned: dict | None  # C, written by returns
    eligibility: dict | None  # the scheme-eligibility notice, as at the data date, with every
                              # scheme rule of the policy checked on this stockist's data
    invoice_rows: list     # invoice rows of this stockist (+ SKU): price, value, free, scheme
    status: str | None     # REJECTED | NOT_FOUND when it stops early, else REPORT
    reasons: Annotated[list, operator.add]
    reason_codes: Annotated[list, operator.add]
    notes: Annotated[list, operator.add]
    evidence: Annotated[list, operator.add]
    model_calls: Annotated[list, operator.add]
    explanation: str | None
    response: dict
    audit_id: str


def _codes(values, norm) -> list[str]:
    return list(dict.fromkeys(c for c in (norm(v) for v in values or []) if c))


def validate_inputs(state: SalesState) -> dict:
    """One stockist (required), at most one batch and one SKU, and the period (default: all
    data). Shape only; the lookups come next."""
    req = state["request"]
    stockists = _codes(req.get("stockist_codes"), normalise_stockist)
    batches = _codes(req.get("batch_nos"), normalise_batch)
    skus = _codes(req.get("sku_codes"), normalise_sku)
    if not stockists:
        return _stop(REJECTED, "A stockist code is required.", "no_stockist")
    if len(stockists) > 1:
        return _stop(REJECTED, f"Give one stockist code at a time ({', '.join(stockists)}).",
                     "several_stockists")
    if len(batches) > 1 or len(skus) > 1:
        return _stop(REJECTED, "Give at most one batch and one SKU at a time "
                               f"({', '.join(batches + skus)}).", "several_items")
    start, end = _to_date(req.get("start")), _to_date(req.get("end"))
    if (req.get("start") and start is None) or (req.get("end") and end is None):
        return _stop(REJECTED, "The period dates are not valid dates (use yyyy-mm-dd).",
                     "bad_period")
    start, end = start or config.DATA_START, end or tools.as_of.invoke({})
    if start > end:
        return _stop(REJECTED, f"The period starts ({start}) after it ends ({end}).", "bad_period")
    return {"inputs": {"stockist_code": stockists[0], "batch_no": (batches or [None])[0],
                       "sku_code": (skus or [None])[0], "start": start, "end": end,
                       "product_texts": req.get("product_texts") or []}}


def _sales_stop(v: dict) -> dict:
    code = "not_found" if v["status"] == NOT_FOUND else "batch_sku_differ"
    return _stop(v["status"], v["reason"], code)


def lookup_stockist(state: SalesState) -> dict:
    """The stockist must be in stockist_master, else NOT_FOUND."""
    code = state["inputs"]["stockist_code"]
    row = tools.stockist.invoke({"stockist_code": code})
    v = rules.check_sales_inputs(code, row)
    if v["status"]:
        return _sales_stop(v)
    return {"stockist": row, "evidence": _ev(row, ("stockist_code", "stockist_name", "cnf_code",
                                                   "city"))}


def resolve_batch_or_sku(state: SalesState) -> dict:
    """A batch gives its SKU; an SKU must be in sku_master; both given and different ->
    REJECTED. Neither (a product name alone included) -> summary: list the stockist's SKUs."""
    i = state["inputs"]
    batch_row = tools.batch.invoke({"batch_no": i["batch_no"]}) if i["batch_no"] else None
    sku_row = tools.sku.invoke({"sku_code": i["sku_code"]}) if i["sku_code"] else None
    v = rules.check_sales_inputs(i["stockist_code"], state["stockist"], i["batch_no"], batch_row,
                                 i["sku_code"], sku_row)
    if v["status"]:
        return _sales_stop(v)
    if v["sku_code"] is None:
        notes = []
        if i["product_texts"]:
            named = ", ".join(repr(p) for p in i["product_texts"])
            notes.append(f"The message names {named}; a product name is never matched to an "
                         "SKU code. Pick one of the stockist's SKUs below.")
        return {"mode": "summary", "notes": notes}
    sku = sku_row or tools.sku.invoke({"sku_code": v["sku_code"]})
    return {"mode": "detail", "batch": batch_row, "sku": sku,
            "evidence": _ev(batch_row, ("batch_no", "sku_code", "mfg_date", "expiry_date"))
            + _ev(sku, ("sku_code", "product_description", "pack", "pts_inr"))}


def gather_sales(state: SalesState) -> dict:
    """Every lookup the sections need, once: the order lines (scheme lines are the lines with
    a scheme code), the claims, and the invoice rows of the batch and of each returned batch."""
    i = state["inputs"]
    stk = i["stockist_code"]
    if state["mode"] == "summary":
        lines = tools.stockist_order_lines.invoke({"stockist_code": stk})
        claims = tools.stockist_claims.invoke({"stockist_code": stk})
        rows = rules.sku_summary(lines, claims)
        invoice_rows = tools.stockist_invoice_rows.invoke({"stockist_code": stk})
        as_of = tools.as_of.invoke({})
        master_pts, schemes = {}, []
        for r in rows:
            sku_row = tools.sku.invoke({"sku_code": r["sku_code"]}) or {}
            sku_lines = [ln for ln in lines if ln["sku_code"] == r["sku_code"]]
            r["product_description"] = sku_row.get("product_description")
            master_pts[r["sku_code"]] = sku_row.get("pts_inr")
            e = rules.scheme_eligibility(r["sku_code"], sku_lines, as_of, sku_row.get("pts_inr"))
            r["scheme"] = {k: e.get(k) for k in ("verdict", "scheme_code", "min_order",
                                                 "min_packs", "text")}
            schemes += rules.scheme_orders(sku_lines, sku_row.get("pts_inr"))
        checks = rules.check_scheme_rules(stk, lines, invoice_rows, master_pts, schemes,
                                          tools.portfolio_scheme_quarters.invoke({}))
        on_scheme = [r for r in rows if r["scheme"]["scheme_code"]]
        eligible = sum(1 for r in on_scheme
                       if r["scheme"]["verdict"] in (rules.ELIGIBLE, rules.ELIGIBLE_WITH_MIN_ORDER))
        counts = rules.eligibility_counts([r["scheme"]["verdict"] for r in rows])
        notice = {"as_of": as_of, "stock_norm": rules.rsm_confirms_stock_norm(),
                  "verdict": rules.ELIGIBLE if eligible else NOT_ELIGIBLE,
                  "label": (f"Eligible on {eligible} of {len(on_scheme)} scheme SKUs" if eligible
                            else "Not eligible on any SKU"),
                  "text": f"Scheme eligibility as at {_jsonable(as_of)}, by SKU: {counts}.",
                  "rules": checks, "rules_summary": rules.scheme_rules_summary(checks)}
        return {"lines": lines, "claims": claims, "summary": rows, "eligibility": notice,
                "invoice_rows": invoice_rows}
    sku, batch = state["sku"]["sku_code"], i["batch_no"]
    lines = tools.stockist_order_lines.invoke({"stockist_code": stk, "sku_code": sku})
    invoice_rows = tools.stockist_invoice_rows.invoke({"stockist_code": stk, "sku_code": sku})
    claims = tools.stockist_claims.invoke({"stockist_code": stk, "sku_code": sku,
                                           "batch_no": batch})
    wanted = list(dict.fromkeys(([batch] if batch else [])
                                + [c["batch_no"] for c in claims if c["batch_no"]]))
    batch_rows = {b: tools.stockist_batch_invoices.invoke({"stockist_code": stk, "batch_no": b})
                  for b in wanted}
    notes = []
    if batch:
        note = rules.batch_not_invoiced_note(batch, stk, batch_rows[batch])
        if note:
            notes.append(f"{note} The {sku} history is shown.")
    return {"lines": lines, "claims": claims, "batch_rows": batch_rows, "notes": notes,
            "invoice_rows": invoice_rows}


# --- parallel: each section writes its own state key -------------------------- #

def order_history(state: SalesState) -> dict:
    """A. Order history by month and in total (rules.order_history)."""
    i = state["inputs"]
    return {"history": rules.order_history(state["lines"], state["sku"].get("pts_inr"),
                                           i["start"], i["end"])}


def scheme_orders(state: SalesState) -> dict:
    """B. One row per scheme code, with its checks and its eligibility verdict
    (rules.scheme_orders); the notice for the current circular (rules.scheme_eligibility); and
    every scheme rule of the policy on this stockist + SKU in the period (rules.check_scheme_rules)."""
    i, sku, pts = state["inputs"], state["sku"]["sku_code"], state["sku"].get("pts_inr")
    schemes = rules.scheme_orders(state["lines"], pts, i["start"], i["end"])
    notice = rules.scheme_eligibility(sku, state["lines"], tools.as_of.invoke({}), pts)

    def in_period(x):
        return i["start"] <= x["invoice_date"] <= i["end"]
    checks = rules.check_scheme_rules(
        i["stockist_code"], [ln for ln in state["lines"] if in_period(ln)],
        [r for r in state["invoice_rows"] if in_period(r)], {sku: pts}, schemes,
        tools.portfolio_scheme_quarters.invoke({}))
    return {"schemes": schemes,
            "eligibility": {**notice, "rules": checks,
                            "rules_summary": rules.scheme_rules_summary(checks)}}


def returns(state: SalesState) -> dict:
    """C. The claims in the period, and the share of each returned batch received on scheme."""
    i = state["inputs"]
    claims = [c for c in state["claims"]
              if c["claim_date"] is None or i["start"] <= c["claim_date"] <= i["end"]]
    shares = {b: rules.share_on_scheme(rows) for b, rows in state["batch_rows"].items()}
    return {"returned": rules.returns_summary(claims, shares)}


# --- fan in -------------------------------------------------------------------- #

def _by_check(scheme: dict) -> dict:
    return {c["name"]: c for c in scheme["checks"]}


def _sales_headline(state: SalesState) -> str:
    """The report in one paragraph, from code: facts only, no advice."""
    i, stk = state["inputs"], state["stockist"]
    head = f"{stk['stockist_name']} ({stk['stockist_code']})"
    period = f"{_jsonable(i['start'])} to {_jsonable(i['end'])}"
    if state.get("mode") == "summary":
        return (f"{head}, {period}: bought {len(state['summary'])} SKUs. "
                f"{state['eligibility']['text']} {state['eligibility']['rules_summary']}")
    sku, t, schemes = state["sku"], state["history"]["total"], state["schemes"]
    r = state["returned"]["totals"]
    verdicts = [s["eligibility"]["verdict"] for s in schemes]
    flagged = sum(1 for s in schemes if s["eligibility"]["free_on_ineligible"])
    above = sum(1 for s in schemes if _by_check(s)["terms"]["outcome"] == FAIL)
    cut = sum(1 for s in schemes if s["supplied"] == 0)
    ordered = rules.fmt_int(t["ordered"]) if t["ordered"] is not None else "not known"
    e = state["eligibility"]
    now = (f"Current scheme ({e['scheme_code']}): {rules.VERDICT_LABEL[e['verdict']]}."
           if e["scheme_code"] else "Not on any scheme circular.")
    return (f"{head}, {sku['sku_code']} {sku.get('product_description') or ''}, {period}: "
            f"{t['order_lines']} order lines; {ordered} packs ordered, "
            f"{rules.fmt_int(t['supplied'])} supplied ({rules.fmt_int(t['free'])} free). {now} "
            f"{e['rules_summary']} "
            f"{len(schemes)} scheme orders: {rules.eligibility_counts(verdicts) or 'none'}; free "
            f"packs given on {flagged} orders that did not qualify; free packs above the terms on "
            f"{above}; nothing supplied on {cut}. Returns: {r['claims']} claims, "
            f"{rules.fmt_int(r['packs_returned'])} packs, INR {rules.fmt_inr(r['credited_inr'])} "
            f"credited. {rules.scheme_stock_norm()['reason']}")


def _sales_evidence(state: SalesState) -> list[dict]:
    """Data rows behind the report: invoice lines and claims in the period, and the invoice
    rows of each returned batch. One row per source row."""
    i = state["inputs"]
    rows = []
    for ln in state.get("lines", []):
        if i["start"] <= ln["invoice_date"] <= i["end"]:
            vals = {"invoice_no": ln["invoice_no"], "invoice_date": _jsonable(ln["invoice_date"]),
                    "sku_code": ln["sku_code"], "ordered": ln["ordered"], "paid": ln["paid"],
                    "free": ln["free"], "scheme_code": ln["scheme_code"]}
            rows += [tools.evidence_row(ref, vals) for ref in ln["evidence"]]
    for c in (state.get("returned") or {}).get("claims", []):
        vals = {k: _jsonable(c[k]) for k in ("claim_no", "claim_date", "batch_no", "qty_claimed",
                                              "status", "credit_note_no", "claim_value_inr",
                                              "credit_value_inr")}
        rows += [tools.evidence_row(ref, vals) for ref in c["evidence"]]
    for b, brs in (state.get("batch_rows") or {}).items():
        for r in brs:
            vals = {"invoice_no": r["invoice_no"], "batch_no": b, "paid": r["paid"],
                    "free": r["free"], "scheme_code": r["scheme_code"]}
            rows += [tools.evidence_row(ref, vals) for ref in r["evidence"]]
    seen, out = set(), []
    for r in rows:
        if (r["source"], r["row"]) not in seen:
            seen.add((r["source"], r["row"]))
            out.append(r)
    return out


def _sales_policy(schemes: list) -> list[dict]:
    """The clauses behind the report: every scheme check, plus PTS valuation (§2.3), FOC at
    PTS (§4.6), no back orders (Sch. 2 §2.4) and claims at PTS (§5.7)."""
    out = []
    for c in [c for s in schemes for c in s["checks"]] + [rules.scheme_stock_norm()]:
        item = {"source": c["doc"], "clause": c["clause"], "page": c["page"]}
        if item not in out:
            out.append(item)
    for p in (config.STOCKIST_MARGIN, config.FOC_VALUED_AT, config.CNF_SHORT_SUPPLY_NO_BACKORDER,
              config.CLAIM_VALUED_AT):
        item = {"source": p.doc, "clause": p.section, "page": p.page}
        if item not in out:
            out.append(item)
    return out


def _rules_policy(notice: dict | None) -> list[dict]:
    """The clause and page of every scheme rule checked."""
    out = []
    for c in (notice or {}).get("rules", []):
        item = {"source": c["doc"], "clause": c["clause"], "page": c["page"]}
        if item not in out:
            out.append(item)
    return out


def _batch_block(state: SalesState) -> dict | None:
    """The batch asked about: its SKU and dates, and every invoice of it to this stockist with
    the share received on scheme (a fact only). None when no batch was given."""
    b = state.get("batch")
    if not b:
        return None
    rows = (state.get("batch_rows") or {}).get(b["batch_no"], [])
    return {**{k: b.get(k) for k in ("batch_no", "sku_code", "mfg_date", "expiry_date")},
            "invoiced": rules.share_on_scheme(rows)}


def build_sales_response(state: SalesState) -> dict:
    """Node build_response: AGENTS.md §7 contract with sections A (order_history), B
    (scheme_orders) and C (returns), the evidence rows and the §4.5 line."""
    status = state.get("status") or REPORT
    stopped = bool(state.get("status"))
    stk, sku = state.get("stockist") or {}, state.get("sku") or {}
    schemes = state.get("schemes") or []
    rec = (f"{PREFIX.get(status, status)}: " + " ".join(state.get("reasons", [])) if stopped
           else _sales_headline(state))
    detail = not stopped and state.get("mode") == "detail"
    resp = {
        "flow": "stockist_sales",
        "status": status,
        "mode": None if stopped else state.get("mode"),
        "recommendation": rec,
        "decided_by": SALES_DECIDED_BY,
        "intake": (state.get("request") or {}).get("intake") or {},
        "inputs": state.get("inputs") or {},
        "stockist": {k: stk.get(k) for k in ("stockist_code", "stockist_name", "cnf_code", "city")}
        if stk else None,
        "sku": {k: sku.get(k) for k in ("sku_code", "product_description", "pack", "pts_inr")}
        if sku else None,
        "fields": {"stockist_code": (state.get("inputs") or {}).get("stockist_code"),
                   "sku_code": sku.get("sku_code"),
                   "batch_no": (state.get("batch") or {}).get("batch_no"),
                   "mode": None if stopped else state.get("mode"),
                   "start": (state.get("inputs") or {}).get("start"),
                   "end": (state.get("inputs") or {}).get("end")},
        "batch": _batch_block(state) if detail else None,
        "order_history": state.get("history") if detail else None,       # A
        "scheme_orders": schemes if detail else None,                    # B
        "returns": state.get("returned") if detail else None,            # C
        "summary": state.get("summary"),
        "scheme_eligibility": None if stopped else state.get("eligibility"),
        "stock_norm": rules.scheme_stock_norm()["reason"] if detail else None,
        "lines": [{"scheme_code": s["scheme_code"], **c} for s in schemes for c in s["checks"]],
        # summary mode: the counts per SKU come from primary_sales and expiry_claims for that
        # stockist + SKU; the rows are listed once the user picks an SKU
        "evidence": state.get("evidence", [])
        + (_sales_evidence(state) + _sales_policy(schemes) if detail else [])
        + ([] if stopped else _rules_policy(state.get("eligibility"))),
        "notes": state.get("notes", []),
        "reasons": state.get("reasons", []),
        "reason_codes": list(dict.fromkeys(state.get("reason_codes", []))),
        "ask": ("Pick one SKU (or batch) to see its orders, scheme orders and returns."
                if not stopped and state.get("mode") == "summary" else None),
        "explanation": None,
        "usage": llm.summarise(state.get("model_calls", [])),
    }
    policy = [e for e in resp["evidence"] if "clause" in e]
    resp["evidence"] = ([e for e in resp["evidence"] if "clause" not in e]
                        + [e for n, e in enumerate(policy) if e not in policy[:n]])  # each clause once
    return {"response": _jsonable(resp)}


def _sales_facts(state: SalesState) -> dict:
    """What the model may restate: the headline and the numbers behind it."""
    resp = state["response"]
    facts = {"headline": resp["recommendation"], "stockist": resp["stockist"],
             "sku": resp["sku"], "period": {"from": resp["inputs"]["start"],
                                             "to": resp["inputs"]["end"]},
             "notes": resp["notes"]}
    if resp["mode"] == "summary":
        facts["skus"] = [{**{k: r[k] for k in ("sku_code", "product_description", "order_lines",
                                               "scheme_orders", "free", "claims")},
                          "scheme_now": r["scheme"]["verdict"]}
                         for r in resp["summary"]]
        facts["scheme_eligibility"] = resp["scheme_eligibility"]["text"]
        facts["scheme_rules"] = resp["scheme_eligibility"]["rules_summary"]
        return facts
    t = resp["order_history"]["total"]
    facts["order_history"] = {k: t[k] for k in ("order_lines", "ordered", "paid", "free",
                                                "supplied", "cut", "value_inr")}
    facts["scheme_orders"] = [
        {"scheme_code": s["scheme_code"], "dates": s["dates"], "ordered": s["ordered"],
         "paid": s["paid"], "free": s["free"], "notes": s["notes"],
         "checks": {c["name"]: c["reason"] for c in s["checks"]}}
        for s in resp["scheme_orders"]]
    facts["returns"] = resp["returns"]["totals"]
    facts["stock_norm"] = resp["stock_norm"]
    facts["scheme_eligibility"] = resp["scheme_eligibility"]["text"]
    facts["scheme_rules"] = resp["scheme_eligibility"]["rules_summary"]
    for row, s in zip(facts["scheme_orders"], resp["scheme_orders"]):
        row["eligibility"] = s["eligibility"]["verdict"]
    return facts


def explain(state: SalesState) -> dict:
    """Plain English from the facts above only (model). The headline is used if the model
    fails, or adds a number, advice or a cause. No model call for a stopped request."""
    resp = state["response"]
    if state.get("status"):
        return {"explanation": resp["recommendation"],
                "response": {**resp, "explanation": resp["recommendation"]}}
    calls: list = []
    text = llm.explain(_sales_facts(state), usage=calls)
    usage = llm.summarise(state.get("model_calls", []) + calls)
    return {"explanation": text, "model_calls": calls,
            "response": {**resp, "explanation": text, "usage": usage}}


def write_sales_audit(state: SalesState) -> dict:
    """Node write_audit: one JSON line per stockist_sales run (never under data/)."""
    audit_id = uuid.uuid4().hex[:12]
    resp = state["response"]
    record = {
        "audit_id": audit_id,
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "flow": "stockist_sales",
        "input": state["request"],
        "inputs": resp["inputs"],
        "status": resp["status"],
        "mode": resp["mode"],
        "recommendation": resp["recommendation"],
        "checks": resp["lines"],
        "notes": resp["notes"],
        "usage": resp["usage"],
    }
    notes = _append_audit(record)
    return {"audit_id": audit_id,
            "response": {**resp, "notes": resp["notes"] + notes, "audit_id": audit_id,
                         "audit": json.loads(json.dumps(record, default=str))}}


# --- sales routing and wiring --------------------------------------------------- #

def _sales_next(next_node: str):
    """A node that stopped the request goes straight to build_response."""
    def route_or_stop(state: SalesState) -> str:
        return "build_response" if state.get("status") else next_node
    return route_or_stop


def _route_sales(state: SalesState):
    """One SKU: fan out to the three sections. Summary mode or stopped: build_response."""
    if state.get("status") or state.get("mode") != "detail":
        return "build_response"
    return list(SALES_SECTIONS)


def build_stockist_sales_graph():
    g = StateGraph(SalesState)
    for fn in (validate_inputs, lookup_stockist, resolve_batch_or_sku, gather_sales,
               order_history, scheme_orders, returns):
        g.add_node(fn.__name__, fn)
    g.add_node("build_response", build_sales_response, defer=True)  # waits for all three
    g.add_node("explain", explain)
    g.add_node("write_audit", write_sales_audit)

    g.add_edge(START, "validate_inputs")
    g.add_conditional_edges("validate_inputs", _sales_next("lookup_stockist"),
                            ["lookup_stockist", "build_response"])
    g.add_conditional_edges("lookup_stockist", _sales_next("resolve_batch_or_sku"),
                            ["resolve_batch_or_sku", "build_response"])
    g.add_conditional_edges("resolve_batch_or_sku", _sales_next("gather_sales"),
                            ["gather_sales", "build_response"])
    g.add_conditional_edges("gather_sales", _route_sales,
                            list(SALES_SECTIONS) + ["build_response"])  # fan out
    for n in SALES_SECTIONS:                                           # fan in
        g.add_edge(n, "build_response")
    g.add_edge("build_response", "explain")
    g.add_edge("explain", "write_audit")
    g.add_edge("write_audit", END)
    return g.compile()


stockist_sales_graph = build_stockist_sales_graph()


def stockist_sales(state: ClaimState) -> dict:
    """Main-graph node for STOCKIST_SALES: runs the stockist_sales subgraph on the codes the
    message wrote (kept by code, never by the model) plus the stockist code the user entered.
    No claim node runs."""
    e = state.get("entities") or {}
    stockists = list(e.get("stockist_codes") or [])
    if state.get("email_stockist") and state["email_stockist"] not in stockists:
        stockists.append(state["email_stockist"])
    request = {"stockist_codes": stockists, "batch_nos": e.get("batch_nos") or [],
               "sku_codes": e.get("sku_codes") or [], "product_texts": e.get("product_texts") or [],
               "intake": state.get("intake")}
    final = stockist_sales_graph.invoke({"request": request,
                                         "model_calls": state.get("model_calls") or [],
                                         "notes": state.get("notes") or []})
    return {"response": final["response"]}


def run_stockist_sales(request: dict) -> dict:
    """Run the stockist_sales subgraph on {stockist_code, batch_no?, sku_code?, start?, end?}."""
    def one(key):
        return [request[key]] if request.get(key) else []
    started = time.perf_counter()
    final = stockist_sales_graph.invoke({"request": {
        "stockist_codes": one("stockist_code"), "batch_nos": one("batch_no"),
        "sku_codes": one("sku_code"), "start": request.get("start"), "end": request.get("end"),
        "intake": {"how": "code: codes given", "intent": "STOCKIST_SALES"}}})
    resp = final["response"]
    resp["usage"]["run_seconds"] = round(time.perf_counter() - started, 3)
    return resp


# --------------------------------------------------------------------------- #
# Wiring
# --------------------------------------------------------------------------- #

CHECK_NODES = FOUR  # node names: window, invoice, quantity, earlier


def build_claim_check_graph():
    g = StateGraph(ClaimState)
    for fn in (check_input, classify_request, not_supported, stockist_sales, identify_claim,
               existing_claim, new_claim_eligibility, gather_context, window, invoice, quantity,
               earlier, no_invoice_rule):
        g.add_node(fn.__name__, fn)
    # decide is deferred: it runs only once every pending branch (the four checks, and the
    # no-invoice rule when it runs) has finished.
    g.add_node("decide", decide, defer=True)
    for fn in (draft_reply, build_response, write_audit):
        g.add_node(fn.__name__, fn)

    g.add_edge(START, "check_input")
    g.add_conditional_edges("check_input", _route_after_input,
                            ["classify_request", "identify_claim", "decide"])
    g.add_conditional_edges("classify_request", route,
                            sorted(set(INTENT_ROUTES.values())) + ["decide"])
    g.add_edge("not_supported", "decide")
    g.add_edge("stockist_sales", END)  # the subgraph built, explained and audited the reply
    g.add_conditional_edges("identify_claim", _route_identified,
                            ["existing_claim", "new_claim_eligibility", "decide"])
    g.add_conditional_edges("existing_claim", _route_stop("gather_context"),
                            ["gather_context", "decide"])
    g.add_edge("new_claim_eligibility", "gather_context")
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

INPUT_KEYS = ("claim_no", "email_id", "message", "email_text", "stockist_code", "received_date")


def run_claim_check(request: dict) -> dict:
    """Validate the input shape, run the graph, return the §7 response."""
    if not any(k in request for k in ("claim_no", "email_id", "message", "email_text")):
        raise ValueError("Give one of claim_no, email_id, or message (+ stockist_code).")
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
    "earlier_claim": ("Earlier claim on the same stockist and batch "
                      f"({config.DUPLICATE_CLAIM_CHECK.cite()})"),
    "batch_not_in_master": "Batch not in the batch master: it cannot be checked",
    "other_party": f"Claim for another party ({config.NO_CREDIT_TO_OTHER_PARTY.cite()})",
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
#   {"request_type": "claim_check", "input": {"message": ...[, "stockist_code", "received_date"]}}
#   {"request_type": "claim_check", "input": {"status": "Pending"}}  -> batch summary
#   {"request_type": "stockist_sales", "input": {"stockist_code"[, "batch_no", "sku_code",
#                                                "start", "end"]}}     -> sales report
#   {"question": "<claim number, email ID, or a pasted message>"[, "stockist_code", ...]}
# A question goes through check_input -> classify_request -> route (a bare claim number
# needs no model); the classifier's intent picks the claim check or the sales report.

REQUEST_TYPES = ("claim_check", "stockist_sales")
SALES_INPUT_KEYS = ("stockist_code", "batch_no", "sku_code", "start", "end")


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
        if rtype == "stockist_sales":
            unknown = set(inp) - set(SALES_INPUT_KEYS)
            if unknown:
                raise ValueError(f"Unknown input fields {sorted(unknown)}; use {SALES_INPUT_KEYS}.")
            return {"request_type": rtype, **run_stockist_sales(inp)}
        if "status" in inp:
            return {"request_type": rtype, **run_batch(inp["status"])}
        unknown = set(inp) - set(INPUT_KEYS)
        if unknown:
            raise ValueError(f"Unknown input fields {sorted(unknown)}; use {INPUT_KEYS} or status.")
        return {"request_type": rtype, **run_claim_check(inp)}
    if "question" in body:
        extra = {k: body[k] for k in ("stockist_code", "received_date") if body.get(k)}
        return {"request_type": rtype,
                **run_claim_check({"message": str(body["question"] or ""), **extra})}
    raise ValueError('Send {"request_type": "claim_check", "input": {...}} or {"question": "..."}.')
