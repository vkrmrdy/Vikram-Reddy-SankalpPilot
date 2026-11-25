"""Plain Python rules. No I/O, no lookups, no model: values in, CheckResult out.

Every threshold comes from config.py with its clause and page.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from typing import Iterable

import config as cfg
from config import Policy

PASS, FAIL, UNKNOWN, NEEDS_PERSON = "PASS", "FAIL", "UNKNOWN", "NEEDS_PERSON"
# Outcomes for a claim found in, or not yet in, the register (intake)
NOT_ELIGIBLE, ALREADY_SUBMITTED = "NOT_ELIGIBLE", "ALREADY_SUBMITTED"
ELIGIBLE_IF_RECEIVED_BY = "ELIGIBLE_IF_RECEIVED_BY"


@dataclass
class CheckResult:
    name: str
    outcome: str  # PASS | FAIL | UNKNOWN (no_invoice_rule: PASS | NEEDS_PERSON)
    reason: str   # one sentence
    clause: str
    page: int
    doc: str
    evidence: list = field(default_factory=list)
    link: str | None = None  # claim_no a repeat / earlier claim points to

    def to_dict(self) -> dict:
        return asdict(self)


def _result(name: str, outcome: str, reason: str, policy: Policy,
            evidence: Iterable | None = None, link: str | None = None) -> CheckResult:
    return CheckResult(name, outcome, reason, policy.section, policy.page, policy.doc,
                       list(evidence or []), link)


def fmt_int(n: float | int) -> str:
    """Indian digit grouping: 4516 -> 4,516; 1039214 -> 10,39,214."""
    neg, n = n < 0, abs(int(round(n)))
    s = str(n)
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        s = ",".join(([head] if head else []) + groups + [tail])
    return ("-" if neg else "") + s


def fmt_inr(x: float) -> str:
    """Rupees with Indian grouping and paise: 16216 -> 16,216.00; 1039214.4 -> 10,39,214.40."""
    paise = int(round(abs(x) * 100))
    return ("-" if x < 0 else "") + f"{fmt_int(paise // 100)}.{paise % 100:02d}"


def _d(x: date) -> str:
    return x.isoformat()


# --------------------------------------------------------------------------- #
# Claim check (CO-POL-014 §5; SC-AGR-CF-003 Sch. 2 §2.6)
# --------------------------------------------------------------------------- #

TRANSIT_TYPES = ("Breakage in transit", "Short supply")


def check_window(claim_type: str | None, ref_date: date | None, expiry_date: date | None,
                 invoice_date: date | None, evidence: Iterable | None = None) -> CheckResult:
    """§5.2 p3. ref_date = claim_date, or the ORIGINAL claim's date for an exact repeat."""
    name = "window"
    if ref_date is None:
        return _result(name, UNKNOWN, "No claim date to measure the window.",
                       cfg.NEAR_EXPIRY_DAYS_BEFORE, evidence)

    if claim_type == "Near expiry":
        p = cfg.NEAR_EXPIRY_DAYS_BEFORE
        if expiry_date is None:
            return _result(name, UNKNOWN, "No expiry date to measure the window.", p, evidence)
        start = expiry_date - timedelta(days=p.value)
        gap = (ref_date - expiry_date).days
        ok = start <= ref_date <= expiry_date
        reason = (f"Near expiry claimed {_d(ref_date)}, {gap:+d} days from expiry "
                  f"{_d(expiry_date)}; allowed from -{p.value} to 0 days.")
        return _result(name, PASS if ok else FAIL, reason, p, evidence)

    if claim_type == "Expired":
        p = cfg.EXPIRED_DAYS_AFTER
        if expiry_date is None:
            return _result(name, UNKNOWN, "No expiry date to measure the window.", p, evidence)
        gap = (ref_date - expiry_date).days
        ok = 0 < gap <= p.value
        reason = (f"Expired claimed {_d(ref_date)}, {gap:+d} days from expiry "
                  f"{_d(expiry_date)}; allowed from +1 to +{p.value} days.")
        return _result(name, PASS if ok else FAIL, reason, p, evidence)

    if claim_type in TRANSIT_TYPES:
        p = cfg.TRANSIT_CLAIM_DAYS
        if invoice_date is None:
            return _result(name, UNKNOWN, f"No invoice date to measure the {p.value} days.",
                           p, evidence)
        gap = (ref_date - invoice_date).days
        ok = 0 <= gap <= p.value
        reason = (f"{claim_type} claimed {_d(ref_date)}, {gap} days after invoice "
                  f"{_d(invoice_date)}; limit {p.value} days.")
        return _result(name, PASS if ok else FAIL, reason, p, evidence)

    return _result(name, UNKNOWN, f"Unknown claim type {claim_type!r}; window cannot be set.",
                   cfg.NEAR_EXPIRY_DAYS_BEFORE, evidence)


def check_invoice(invoice_ref: str | None, invoice_row: dict | None,
                  stockist_code: str, batch_no: str) -> CheckResult:
    """§5.3 p3. invoice_row is agent.data.get_invoice(...) or None."""
    name, p = "invoice", cfg.CLAIM_NEEDS_INVOICE_REF
    if not invoice_ref:
        return _result(name, UNKNOWN, "No invoice reference on the claim.", p)
    if invoice_row is None:
        return _result(name, FAIL, f"Invoice {invoice_ref} is not in primary_sales.", p)
    ev = invoice_row.get("evidence", [])
    if invoice_row.get("stockist_code") != stockist_code:
        return _result(name, FAIL, f"Invoice {invoice_ref} was billed to "
                       f"{invoice_row.get('stockist_code')}, not {stockist_code}.", p, ev)
    batches = {r.get("batch_no") for r in invoice_row.get("rows", [])}
    if batch_no not in batches:
        return _result(name, FAIL, f"Batch {batch_no} is not on invoice {invoice_ref}.", p, ev)
    ev = [e for r in invoice_row["rows"] if r.get("batch_no") == batch_no
          for e in r.get("evidence", [])] or ev
    return _result(name, PASS, f"Invoice {invoice_ref} is for {stockist_code} and carries "
                   f"batch {batch_no}.", p, ev)


def check_quantity(qty_this: int, qty_earlier_not_rejected: int,
                   packs_invoiced_incl_free: int | None,
                   evidence: Iterable | None = None) -> CheckResult:
    """§5.5 p3. Packs = all invoices of this batch to this stockist, incl. free."""
    name, p = "quantity", cfg.CLAIM_QTY_LIMIT
    if packs_invoiced_incl_free is None:
        return _result(name, UNKNOWN, "Packs invoiced for this batch and stockist are not "
                       "known.", p, evidence)
    total = qty_earlier_not_rejected + qty_this
    sums = (f"earlier {fmt_int(qty_earlier_not_rejected)} + this {fmt_int(qty_this)} = "
            f"{fmt_int(total)}" if qty_earlier_not_rejected else f"this {fmt_int(qty_this)}")
    inv = fmt_int(packs_invoiced_incl_free)
    if total <= packs_invoiced_incl_free:
        return _result(name, PASS, f"Claimed {sums} vs invoiced {inv} incl. free.", p, evidence)
    over = fmt_int(total - packs_invoiced_incl_free)
    return _result(name, FAIL, f"Claimed {sums} vs invoiced {inv} incl. free; over by "
                   f"{over}.", p, evidence)


def is_earlier(a: dict, b: dict) -> bool:
    """True if claim a comes before claim b: earlier claim_date, or same date, lower claim_no."""
    return (a["claim_date"], a["claim_no"]) < (b["claim_date"], b["claim_no"])


def check_earlier(earlier_claims: list[dict], qty_this: int) -> CheckResult:
    """Sch. 2 §2.6 p3. earlier_claims: same stockist + batch, already filtered by is_earlier.
    Each dict needs claim_no, claim_date, qty_claimed; optional status, evidence."""
    name, p = "earlier", cfg.CNF_CLAIM_CHECKS
    if not earlier_claims:
        return _result(name, PASS, "No earlier claim on this stockist and batch.", p)
    ordered = sorted(earlier_claims, key=lambda c: (c["claim_date"], c["claim_no"]))
    first = ordered[0]
    ev = [e for c in ordered for e in c.get("evidence", [])]
    repeats = [c for c in ordered if c.get("qty_claimed") == qty_this]
    if repeats:
        orig = repeats[0]
        tail = "" if orig is first else f"; first claim on the batch = {first['claim_no']}"
        return _result(name, FAIL, f"Exact repeat of {orig['claim_no']} "
                       f"({fmt_int(qty_this)} packs, {_d(orig['claim_date'])}){tail}.",
                       p, ev, link=orig["claim_no"])
    return _result(name, FAIL, f"Earlier claim exists; first = {first['claim_no']} "
                   f"({first.get('claim_type') or 'claim'}, {fmt_int(first['qty_claimed'])} "
                   f"packs, {_d(first['claim_date'])}); may be legitimate, a person decides.",
                   p, ev, link=first["claim_no"])


def no_invoice_rule(packs_invoiced_to_stockist: int | None, qty_claimed_total: int,
                    written_approval_naming_claim: bool = False,
                    evidence: Iterable | None = None) -> CheckResult:
    """§5.4 p3 (Neha). Passes only with all three: the batch was invoiced to this stockist,
    the quantity is within it, and a written Area Manager approval names the claim number.
    The data holds no approvals, so in practice this is always NEEDS_PERSON."""
    name, p = "no_invoice_rule", cfg.NO_INVOICE_LEDGER_ROUTE_FROM
    sold = bool(packs_invoiced_to_stockist)
    within = sold and qty_claimed_total <= packs_invoiced_to_stockist
    if sold:
        part = (f"Batch was sold to this stockist ({fmt_int(packs_invoiced_to_stockist)} packs) "
                f"and {fmt_int(qty_claimed_total)} is "
                f"{'within it' if within else 'above it'}")
    else:
        part = "Batch was not invoiced to this stockist in the data"
    if sold and within and written_approval_naming_claim:
        return _result(name, PASS, part + ", with a written Area Manager approval naming the "
                       "claim.", p, evidence)
    return _result(name, NEEDS_PERSON, part + "; needs a written Area Manager approval naming "
                   "the claim number. An email saying 'Approved.' is not enough.", p, evidence)


def credit_note_age(claim_date: date, credit_note_date: date | None = None,
                    as_of: date | None = None, credit_note_no: str | None = None) -> dict:
    """§5.6 p4: credit note due within 30 days of receipt of the claim (receipt = claim_date,
    Neha). Credited: age = credit_note_date - claim_date. Pending: age = as_of - claim_date.
    The reason shows the dates, the day count, the limit, the due date and the days late."""
    p = cfg.CREDIT_NOTE_DAYS
    end = credit_note_date or as_of
    base = {"limit_days": p.value, "clause": p.section, "page": p.page, "doc": p.doc,
            "claim_date": claim_date, "credit_note_no": credit_note_no,
            "credit_note_date": credit_note_date, "as_of": None if credit_note_date else as_of,
            "pending": credit_note_date is None}
    if claim_date is None or end is None:
        return {**base, "days": None, "late": None, "due_date": None, "days_late": None,
                "reason": "Credit note age cannot be measured: a date is missing."}
    days = (end - claim_date).days
    due = claim_date + timedelta(days=p.value)
    late = days > p.value
    days_late = max(0, days - p.value)
    rule = (f"the limit is {p.value} days from receipt of the claim, so it was due by "
            f"{_d(due)}")
    cn = f"credit note {credit_note_no}" if credit_note_no else "credit note"
    if credit_note_date is None:
        if late:
            reason = (f"Credit note overdue: {days} days at {_d(as_of)}. Claim received "
                      f"{_d(claim_date)}, no credit note by {_d(as_of)}; {rule}, "
                      f"{days_late} days overdue.")
        else:
            reason = (f"Pending {days} days at {_d(as_of)}. Claim received {_d(claim_date)}; "
                      f"{rule}.")
    elif late:
        reason = (f"Credit note late by {days_late} days. Claim received {_d(claim_date)}, "
                  f"{cn} dated {_d(credit_note_date)} = {days} days; {rule}.")
    else:
        reason = (f"Credit note on time: claim received {_d(claim_date)}, {cn} dated "
                  f"{_d(credit_note_date)} = {days} days; limit {p.value}.")
    return {**base, "days": days, "late": late, "due_date": due, "days_late": days_late,
            "reason": reason}


# --------------------------------------------------------------------------- #
# Intake: a claim named in a message (CO-POL-014 §5.2, §5.6)
# --------------------------------------------------------------------------- #
# The claim date is the date the complete claim WITH THE GOODS reached the C&F (§5.6
# "receipt of the claim"; Neha). Only a register claim has one. An email's received date
# is not a claim date, so a claim that is not yet in the register cannot be judged on the
# window: the tool shows the deadline instead.

# The email's own words -> claim type. Dates are never used to set the type.
CLAIM_TYPE_WORDS = {
    "Near expiry": ("near expiry", "near-expiry", "nearing expiry", "expiring", "short expiry",
                    "short-expiry", "short dated", "short-dated"),
    "Expired": ("expired",),
    "Breakage in transit": ("breakage", "broken", "damaged", "damage in transit"),
    "Short supply": ("short supply", "short supplied", "short-supplied", "short received",
                     "received short", "less received", "received less"),
}


def claim_type_from_words(words: Iterable[str] | None) -> str | None:
    """One claim type if the words name exactly one, else None ("expiry claim" names none)."""
    found = set()
    for w in words or []:
        text = " ".join(str(w).lower().split())
        for label, phrases in CLAIM_TYPE_WORDS.items():
            if any(p in text for p in phrases):
                found.add(label)
    return found.pop() if len(found) == 1 else None


def claim_deadline(claim_type: str | None, expiry_date: date | None,
                   invoice_date: date | None = None) -> dict:
    """When must the goods reach the C&F for the claim to be in its window (§5.2)?
    Returns {deadline, earliest, text, policy}. deadline is None when it cannot be set."""
    if claim_type in TRANSIT_TYPES:
        p = cfg.TRANSIT_CLAIM_DAYS
        if invoice_date is None:
            return {"deadline": None, "earliest": None, "policy": p,
                    "text": f"{claim_type}: within {p.value} days of the invoice, but the invoice "
                            "date is not known."}
        d = invoice_date + timedelta(days=p.value)
        return {"deadline": d, "earliest": invoice_date, "policy": p,
                "text": f"{claim_type}: goods must reach the C&F by {_d(d)} ({p.value} days "
                        f"after invoice {_d(invoice_date)})."}
    if expiry_date is None:
        return {"deadline": None, "earliest": None, "policy": cfg.NEAR_EXPIRY_DAYS_BEFORE,
                "text": "The batch expiry date is not known."}
    start = expiry_date - timedelta(days=cfg.NEAR_EXPIRY_DAYS_BEFORE.value)
    if claim_type == "Near expiry":
        return {"deadline": expiry_date, "earliest": start, "policy": cfg.NEAR_EXPIRY_DAYS_BEFORE,
                "text": f"Near expiry: goods must reach the C&F between {_d(start)} and "
                        f"{_d(expiry_date)} (expiry)."}
    p = cfg.EXPIRED_DAYS_AFTER if claim_type == "Expired" else cfg.CLAIM_HARD_LIMIT_DAYS_AFTER_EXPIRY
    end = expiry_date + timedelta(days=p.value)
    if claim_type == "Expired":
        return {"deadline": end, "earliest": expiry_date + timedelta(days=1), "policy": p,
                "text": f"Expired: goods must reach the C&F by {_d(end)} ({p.value} days after "
                        f"expiry {_d(expiry_date)})."}
    return {"deadline": end, "earliest": start, "policy": p,
            "text": f"Claim type not stated, so both windows apply: as near expiry, between "
                    f"{_d(start)} and {_d(expiry_date)}; as expired, by {_d(end)}. Goods must "
                    f"reach the C&F by {_d(end)} at the latest."}


def check_window_not_logged(claim_type: str | None, expiry_date: date | None,
                            invoice_date: date | None = None) -> CheckResult:
    """§5.2 for a claim not yet in the register: always UNKNOWN, with the deadline."""
    dl = claim_deadline(claim_type, expiry_date, invoice_date)
    return _result("window", UNKNOWN,
                   "Claim not yet logged; the window is measured from the date the goods reach "
                   f"the C&F. {dl['text']}", dl["policy"])


SWAPS = {"O": "0", "0": "O", "I": "1", "1": "I"}
BATCH_SHAPE = re.compile(r"[A-HJ-M]\d{7}")  # same shape as agent/data.py PATTERNS["batch"]


def batch_swap_candidates(batch_no: str) -> list[str]:
    """Batch numbers one O<->0 or I<->1 swap away, of the right shape. Hints only: the graph
    keeps those that exist and never uses one in place of what was written."""
    b = (batch_no or "").strip().upper()
    out = []
    for i, ch in enumerate(b):
        if ch in SWAPS:
            cand = b[:i] + SWAPS[ch] + b[i + 1:]
            if BATCH_SHAPE.fullmatch(cand) and cand not in out:
                out.append(cand)
    return out


def compare_with_register(qty: int, row: dict, as_of: date) -> dict:
    """A message gives a quantity for a claim already in the register. Same goods are never
    credited twice (Sch. 2 §2.6; §5.6 for days pending). Returns {status, code, reason}."""
    no, n = row["claim_no"], row["qty_claimed"]
    if qty != n:
        return {"status": NEEDS_PERSON, "code": "quantity_differs",
                "reason": f"Earlier claim {no} for {fmt_int(n)} packs ({row['status']}); this "
                          f"message says {fmt_int(qty)}. A person decides."}
    if row["status"] == "Credited":
        cn = row.get("credit_note_no") or "a credit note"
        when = f" dated {_d(row['credit_note_date'])}" if row.get("credit_note_date") else ""
        return {"status": NOT_ELIGIBLE, "code": "already_credited",
                "reason": f"Already credited on {cn}{when} (claim {no}, {fmt_int(n)} packs); "
                          "the same goods cannot be credited twice."}
    if row["status"] == "Pending":
        age = credit_note_age(row["claim_date"], None, as_of)
        limit = cfg.CREDIT_NOTE_DAYS
        return {"status": ALREADY_SUBMITTED, "code": "already_submitted",
                "reason": f"Already submitted as {no}, pending since {_d(row['claim_date'])}; "
                          f"{age['days']} days at {_d(as_of)}, "
                          f"{'over' if age['late'] else 'within'} the {limit.value}-day limit "
                          f"({limit.cite()}). Do not log it again."}
    return {"status": NEEDS_PERSON, "code": "rejected_before",
            "reason": f"Earlier claim {no} for the same {fmt_int(n)} packs was {row['status']}; "
                      "a person decides."}
