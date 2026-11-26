"""Plain Python rules. No I/O, no lookups, no model: values in, CheckResult out.

Every threshold comes from config.py with its clause and page. Rules come only from the
written documents (CO-POL-014, SC-AGR-CF-003 and its SOP, the Doc 1 data dictionary). Where
they are silent, the outcome is NEEDS_PERSON with the reason POLICY_SILENT.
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
POLICY_SILENT = "policy does not cover this"


@dataclass
class CheckResult:
    name: str
    outcome: str  # PASS | FAIL | UNKNOWN | NEEDS_PERSON (earlier, no_invoice_rule)
    reason: str   # one sentence
    clause: str
    page: int
    doc: str
    evidence: list = field(default_factory=list)
    link: str | None = None  # claim_no an earlier claim points to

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


def _hard_limit(days_after_expiry: int) -> str:
    """§5.2: more than 90 days after expiry is not accepted under any circumstances."""
    p = cfg.CLAIM_HARD_LIMIT_DAYS_AFTER_EXPIRY
    if days_after_expiry <= p.value:
        return ""
    return (f" More than {p.value} days after expiry: not accepted under any circumstances "
            f"({p.cite()}).")


def check_window(claim_type: str | None, ref_date: date | None, expiry_date: date | None,
                 invoice_date: date | None, evidence: Iterable | None = None) -> CheckResult:
    """§5.2 p3. ref_date = this claim's own claim_date from the register."""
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
                  f"{_d(expiry_date)}; allowed from -{p.value} to 0 days.{_hard_limit(gap)}")
        return _result(name, PASS if ok else FAIL, reason, p, evidence)

    if claim_type == "Expired":
        p = cfg.EXPIRED_DAYS_AFTER
        if expiry_date is None:
            return _result(name, UNKNOWN, "No expiry date to measure the window.", p, evidence)
        gap = (ref_date - expiry_date).days
        ok = 0 < gap <= p.value
        reason = (f"Expired claimed {_d(ref_date)}, {gap:+d} days from expiry "
                  f"{_d(expiry_date)}; allowed from +1 to +{p.value} days.{_hard_limit(gap)}")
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


def check_quantity(qty_this: int, packs_invoiced_incl_free: int | None,
                   evidence: Iterable | None = None) -> CheckResult:
    """§5.5 p3: this claim's quantity must not exceed the packs of that batch invoiced to that
    stockist (all invoices), including free packs."""
    name, p = "quantity", cfg.CLAIM_QTY_LIMIT
    if packs_invoiced_incl_free is None:
        return _result(name, UNKNOWN, "Packs invoiced for this batch and stockist are not "
                       "known.", p, evidence)
    claimed, inv = fmt_int(qty_this), fmt_int(packs_invoiced_incl_free)
    if qty_this <= packs_invoiced_incl_free:
        return _result(name, PASS, f"Claimed {claimed} vs invoiced {inv} incl. free.", p,
                       evidence)
    over = fmt_int(qty_this - packs_invoiced_incl_free)
    return _result(name, FAIL, f"Claimed {claimed} vs invoiced {inv} incl. free; over by "
                   f"{over}.", p, evidence)


def is_earlier(a: dict, b: dict) -> bool:
    """True if claim a comes before claim b: earlier claim_date, or same date, lower claim_no."""
    return (a["claim_date"], a["claim_no"]) < (b["claim_date"], b["claim_no"])


def check_earlier(earlier_claims: list[dict], qty_this: int) -> CheckResult:
    """§5.6 p4: "Check for an earlier claim on the same stockist and batch". The policy does
    not say what follows, so any earlier claim -> NEEDS_PERSON, listing each one.
    earlier_claims: same stockist + batch, already filtered by is_earlier. Each dict needs
    claim_no, claim_date, qty_claimed; optional status, evidence."""
    name, p = "earlier", cfg.DUPLICATE_CLAIM_CHECK
    if not earlier_claims:
        return _result(name, PASS, "No earlier claim on this stockist and batch.", p)
    ordered = sorted(earlier_claims, key=lambda c: (c["claim_date"], c["claim_no"]))
    ev = [e for c in ordered for e in c.get("evidence", [])]
    listed = []
    for c in ordered:
        same = "; same quantity as this claim" if c.get("qty_claimed") == qty_this else ""
        listed.append(f"{c['claim_no']} ({_d(c['claim_date'])}, {fmt_int(c['qty_claimed'])} "
                      f"packs, {c.get('status') or 'status not known'}{same})")
    link = next((c for c in ordered if c.get("qty_claimed") == qty_this), ordered[0])
    return _result(name, NEEDS_PERSON, "Earlier claims on this stockist and batch: "
                   + "; ".join(listed) + f". {p.section} requires this check but does not say "
                   f"what follows: {POLICY_SILENT}; a person decides.",
                   p, ev, link=link["claim_no"])


def no_invoice_rule(packs_invoiced_to_stockist: int | None,
                    evidence: Iterable | None = None) -> CheckResult:
    """§5.4 p3: without the invoice, the C&F may verify the claim against the stockist's
    purchase ledger for that batch, with written approval from the Area Manager. The data
    holds no approvals and no ledgers, so this is always NEEDS_PERSON; the hint says whether
    the batch was invoiced to this stockist and how many packs."""
    name, p = "no_invoice_rule", cfg.NO_INVOICE_LEDGER_ROUTE_FROM
    if packs_invoiced_to_stockist:
        hint = (f"Batch was invoiced to this stockist: {fmt_int(packs_invoiced_to_stockist)} "
                "packs incl. free")
    else:
        hint = "Batch was not invoiced to this stockist in the data"
    return _result(name, NEEDS_PERSON, hint + ". §5.4: without the invoice the C&F may verify "
                   "against the stockist's purchase ledger, with written approval from the "
                   "Area Manager; the data holds no approvals.", p, evidence)


def credit_note_age(claim_date: date, credit_note_date: date | None = None,
                    as_of: date | None = None, credit_note_no: str | None = None) -> dict:
    """§5.6 p4: credit note due within 30 days of receipt of the claim (receipt = the
    register claim_date). Credited: age = credit_note_date - claim_date. Pending: age =
    as_of - claim_date.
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
# "receipt of the claim"; the claim_date in the register). Only a register claim has one. An email's received date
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
    """A message gives a quantity for a claim already in the register: say what the register
    shows for that claim (§5.6 for days pending). Returns {status, code, reason}."""
    no, n = row["claim_no"], row["qty_claimed"]
    if qty != n:
        return {"status": NEEDS_PERSON, "code": "quantity_differs",
                "reason": f"Earlier claim {no} for {fmt_int(n)} packs ({row['status']}); this "
                          f"message says {fmt_int(qty)}; {POLICY_SILENT}, a person decides."}
    if row["status"] == "Credited":
        cn = row.get("credit_note_no") or "a credit note"
        when = f" dated {_d(row['credit_note_date'])}" if row.get("credit_note_date") else ""
        return {"status": NOT_ELIGIBLE, "code": "already_credited",
                "reason": f"Already credited on {cn}{when} (claim {no}, {fmt_int(n)} packs)."}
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
                      f"{POLICY_SILENT}, a person decides."}


# --------------------------------------------------------------------------- #
# Stockist sales (CO-POL-014 §4 and Annexure B; Doc 1 §5.4 primary_sales, §5.6 claims)
# --------------------------------------------------------------------------- #
# Plain values in, plain dicts out; the lookups are in agent/tools.py.
# A "line" is one order line, invoice_no + sku_code (Doc 1 §5.4), as
# tools.stockist_order_lines gives it: {invoice_no, invoice_date, sku_code, ordered, paid, free,
# scheme_code, evidence}. ordered = max(ordered_qty), once per line; paid = invoiced_qty;
# free = free_qty.
# A "finding" is one check on a scheme order: {name, outcome: PASS | FAIL | UNKNOWN, reason,
# clause, page, doc, ...the numbers behind it}.

NOT_FOUND, REJECTED = "NOT_FOUND", "REJECTED"


def _finding(name: str, outcome: str, reason: str, clause: str, page: int, **values) -> dict:
    return {"name": name, "outcome": outcome, "reason": reason, "clause": clause, "page": page,
            "doc": cfg.POLICY_REF, **values}


def fmt_dec(x: float, places: int = 1) -> str:
    """Indian grouping with decimals: 1037 -> 1,037.0; 691.333 -> 691.33 (places=2)."""
    scaled = int(round(abs(x) * 10 ** places))
    whole, frac = divmod(scaled, 10 ** places)
    return ("-" if x < 0 else "") + fmt_int(whole) + (f".{frac:0{places}d}" if places else "")


def month_key(d: date) -> str:
    """date(2026, 9, 27) -> "2026-09"."""
    return f"{d.year:04d}-{d.month:02d}"


def _month_name(d: date) -> str:
    return d.strftime("%b %Y")  # Mar 2024


def months_before(month: date, n: int) -> list[date]:
    """The n calendar months before `month`, oldest first, as first-of-month dates."""
    y, m = month.year, month.month
    out = []
    for _ in range(n):
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
        out.insert(0, date(y, m, 1))
    return out


def _in_period(d: date, start: date | None, end: date | None) -> bool:
    return (start is None or d >= start) and (end is None or d <= end)


# --- inputs ------------------------------------------------------------------ #

def check_sales_inputs(stockist_code: str | None, stockist_row: dict | None,
                       batch_no: str | None = None, batch_row: dict | None = None,
                       sku_code: str | None = None, sku_row: dict | None = None) -> dict:
    """Validate the stockist_sales inputs; each row comes from a lookup (None = unknown code).
    Returns {status, reason, sku_code}: status None means go on; sku_code None means no batch
    or SKU was given, so every SKU the stockist bought is listed."""
    def stop(status: str, reason: str) -> dict:
        return {"status": status, "reason": reason, "sku_code": None}

    if not stockist_code:
        return stop(REJECTED, "A stockist code is required.")
    if stockist_row is None:
        return stop(NOT_FOUND, f"Stockist {stockist_code} is not in stockist_master.")
    if batch_no and batch_row is None:
        return stop(NOT_FOUND, f"Batch {batch_no} is not in batch_master.")
    if sku_code and sku_row is None:
        return stop(NOT_FOUND, f"SKU {sku_code} is not in sku_master.")
    if batch_row and sku_row and batch_row["sku_code"] != sku_row["sku_code"]:
        return stop(REJECTED, f"Batch {batch_row['batch_no']} belongs to {batch_row['sku_code']}, "
                              f"not {sku_row['sku_code']}.")
    return {"status": None, "reason": None,
            "sku_code": (batch_row or sku_row or {}).get("sku_code")}


def batch_not_invoiced_note(batch_no: str, stockist_code: str, batch_rows: list) -> str | None:
    """A batch never invoiced to this stockist is said so; the SKU's history is still shown."""
    return None if batch_rows else f"Batch {batch_no} was never invoiced to {stockist_code}."


# --- A order history --------------------------------------------------------- #

def _sum_lines(lines: list[dict], pts_inr: float | None) -> dict:
    """Totals of some order lines. Each line counts once; cut = ordered - supplied."""
    paid = sum(ln["paid"] for ln in lines)
    free = sum(ln["free"] for ln in lines)
    known = all(ln["ordered"] is not None for ln in lines)
    ordered = sum(ln["ordered"] for ln in lines) if known else None
    return {
        "order_lines": len(lines), "ordered": ordered, "paid": paid, "free": free,
        "supplied": paid + free, "cut": ordered - paid - free if known else None,
        "value_inr": round(paid * pts_inr, 2) if pts_inr is not None else None,
        "scheme_codes": sorted({ln["scheme_code"] for ln in lines if ln["scheme_code"]}),
        "invoices": [ln["invoice_no"] for ln in lines],
    }


def order_history(lines: list[dict], pts_inr: float | None, start: date | None = None,
                  end: date | None = None) -> dict:
    """A. Order history of one stockist + SKU, by month and in total, for the period
    (default: all data). value = paid x PTS; scheme lines carry their scheme code."""
    kept = [ln for ln in lines if _in_period(ln["invoice_date"], start, end)]
    by_month: dict[str, list] = {}
    for ln in kept:
        by_month.setdefault(month_key(ln["invoice_date"]), []).append(ln)
    return {
        "months": [{"month": k, **_sum_lines(v, pts_inr)} for k, v in sorted(by_month.items())],
        "total": _sum_lines(kept, pts_inr),
        "basis": ("One order line = invoice + SKU, ordered quantity counted once (Doc 1 §5.4); "
                  "cut quantities are cancelled, not back-ordered "
                  f"({cfg.CNF_SHORT_SUPPLY_NO_BACKORDER.cite()}); value = paid packs x PTS "
                  f"({cfg.STOCKIST_MARGIN.cite()})."),
    }


def purchases_by_month(lines: list[dict]) -> dict[str, int]:
    """Packs bought (paid + free) per calendar month, from every line: the MOQ base."""
    out: dict[str, int] = {}
    for ln in lines:
        k = month_key(ln["invoice_date"])
        out[k] = out.get(k, 0) + ln["paid"] + ln["free"]
    return out


# --- B scheme orders ----------------------------------------------------------- #

def scheme_terms_free(paid: int, free_per_offer: int,
                      paid_per_offer: int = cfg.SCHEME_PAID_PACKS) -> int:
    """Free packs the terms give on one invoice line: floor(paid / 10) x n.
    19 paid on "10 + 2 free" -> 2 free (not 3.8)."""
    return (paid // paid_per_offer) * free_per_offer


def _not_in_annexure(name: str, code: str) -> dict:
    return _finding(name, UNKNOWN, f"Scheme code {code} is not in Annexure B; it cannot be "
                                   "checked.", "Annexure B", 5)


def check_scheme_moq(ordered: int | None, scheme_month: date, purchases: dict[str, int],
                     data_start: date = cfg.DATA_START) -> dict:
    """Annex B p5: the minimum order is 1.5 x the stockist's average monthly purchase (paid +
    free) of that SKU over the three calendar months before the scheme month. Met if the
    scheme order's ordered quantity >= MOQ."""
    p, n = cfg.SCHEME_MOQ_MULTIPLIER, cfg.SCHEME_MOQ_MONTHS.value
    months = months_before(scheme_month, n)
    figures = [{"month": month_key(m), "packs": purchases.get(month_key(m), 0)} for m in months]
    first = date(data_start.year, data_start.month, 1)
    missing = [_month_name(m) for m in months if m < first]
    if missing:
        return _finding("moq", UNKNOWN, f"MOQ cannot be checked: purchase history starts "
                        f"{_month_name(first)} ({', '.join(missing)} missing).", p.section,
                        p.page, months=figures, average=None, moq=None, ordered=ordered)
    if ordered is None:
        return _finding("moq", UNKNOWN, "MOQ cannot be checked: the ordered quantity is not "
                        "known.", p.section, p.page, months=figures, average=None, moq=None,
                        ordered=None)
    total = sum(f["packs"] for f in figures)
    average = total / n
    moq = p.value * total / n  # multiply first: 1.5 x 2,074 / 3 = 1,037.0 exactly
    met = ordered >= moq
    shown = ", ".join(f"{_month_name(m)} {fmt_int(f['packs'])}" for m, f in zip(months, figures))
    reason = (f"Ordered {fmt_int(ordered)} vs MOQ {fmt_dec(moq, 1)} ({p.value} x average "
              f"{fmt_dec(average, 2)} of {shown}): {'met' if met else 'not met'}.")
    return _finding("moq", PASS if met else FAIL, reason, p.section, p.page, months=figures,
                    average=round(average, 2), moq=round(moq, 1), ordered=ordered)


def check_scheme_terms(code: str, lines: list[dict]) -> dict:
    """Annex B "10 + n free": per invoice line, free by terms = floor(paid / 10) x n.
    Shows free given vs free by terms, and any excess."""
    s = cfg.SCHEME_REGISTER.get(code)
    if s is None:
        return _not_in_annexure("terms", code)
    paid_per, free_per = cfg.SCHEME_TERMS[code]
    per_line = [{"invoice_no": ln["invoice_no"], "paid": ln["paid"], "free": ln["free"],
                 "terms_free": scheme_terms_free(ln["paid"], free_per, paid_per)} for ln in lines]
    given = sum(x["free"] for x in per_line)
    by_terms = sum(x["terms_free"] for x in per_line)
    terms = f"{paid_per} + {free_per} free"
    how = (f"floor({fmt_int(per_line[0]['paid'])} / {paid_per}) x {free_per}"
           if len(per_line) == 1 else f"per invoice line, floor(paid / {paid_per}) x {free_per}")
    if given > by_terms:
        n = given - by_terms
        outcome, tail = FAIL, f"{fmt_int(n)} free pack{'s' if n != 1 else ''} above terms"
    elif given < by_terms:
        outcome, tail = PASS, f"{fmt_int(by_terms - given)} fewer than the terms give"
    else:
        outcome, tail = PASS, "as the terms give"
    return _finding("terms", outcome, f"Free given {fmt_int(given)} vs {fmt_int(by_terms)} by "
                    f"terms ({terms}: {how}); {tail}.", "Annexure B", s.page, terms=terms,
                    free_given=given, free_by_terms=by_terms,
                    excess=max(0, given - by_terms), lines=per_line)


def check_scheme_window(code: str, lines: list[dict]) -> dict:
    """Annex B p5: each circular is valid from the 22nd of the quarter's last month to the
    month-end, for the SKUs it lists. Reports any line outside."""
    s = cfg.SCHEME_REGISTER.get(code)
    if s is None:
        return _not_in_annexure("window", code)
    p = cfg.SCHEME_VALID_FROM_DAY
    span = f"{_d(s.valid_from)} to {_d(s.valid_to)}"
    outside = []
    for ln in lines:
        if not (s.valid_from <= ln["invoice_date"] <= s.valid_to):
            outside.append(f"invoice {ln['invoice_no']} dated {_d(ln['invoice_date'])} is outside "
                           f"{span}")
        if ln["sku_code"] not in s.skus:
            outside.append(f"{ln['sku_code']} on invoice {ln['invoice_no']} is not on circular "
                           f"{s.circular}'s SKU list")
    if outside:
        return _finding("window", FAIL, "Outside the circular: " + "; ".join(outside) + ".",
                        p.section, p.page, valid_from=s.valid_from, valid_to=s.valid_to)
    skus = ", ".join(sorted({ln["sku_code"] for ln in lines}))
    return _finding("window", PASS, f"Every line dated within {span} (circular {s.circular}); "
                    f"{skus} is on its SKU list.", p.section, p.page,
                    valid_from=s.valid_from, valid_to=s.valid_to)


def scheme_stock_norm() -> dict:
    """§4.5 p3 is never checked: it needs secondary sales, which are not received."""
    p = cfg.SCHEME_STOCK_NORM_MONTHS
    return _finding("stock_norm", UNKNOWN, f"Cannot be verified from the data. {p.section} "
                    "compares closing stock with average secondary sales; the policy notes that "
                    "secondary sales (SSS) are not received for this portfolio.",
                    p.section, p.page)


def scheme_order(code: str, scheme_lines: list[dict], purchases: dict[str, int],
                 pts_inr: float | None) -> dict:
    """B. One scheme order (this stockist's order lines with this scheme code) and its checks:
    minimum order, free-pack terms, window and SKU list, and the §4.5 stock norm."""
    s = cfg.SCHEME_REGISTER.get(code)
    t = _sum_lines(scheme_lines, pts_inr)
    month = date(s.valid_from.year, s.valid_from.month, 1) if s else None
    notes = []
    if t["supplied"] == 0:
        notes.append("Nothing was supplied (all cut); no free packs were earned.")
    dates = sorted({_d(ln["invoice_date"]) for ln in scheme_lines})
    free_value = round(t["free"] * pts_inr, 2) if pts_inr is not None else None
    ordered = fmt_int(t["ordered"]) if t["ordered"] is not None else "not known"
    text = (f"{code} ({', '.join(dates)}): ordered {ordered}, paid {fmt_int(t['paid'])}, free "
            f"{fmt_int(t['free'])}"
            + (f"; free value INR {fmt_inr(free_value)} at PTS." if free_value is not None else "."))
    return {
        "scheme_code": code, "circular": s.circular if s else None,
        "tier": s.tier if s else None, "scheme_month": month_key(month) if month else None,
        "dates": dates,
        "invoices": t["invoices"], "ordered": t["ordered"], "paid": t["paid"], "free": t["free"],
        "supplied": t["supplied"], "free_value_inr": free_value,
        "free_value_basis": f"free packs x PTS ({cfg.FOC_VALUED_AT.cite()})",
        "text": text, "notes": notes,
        "checks": [
            check_scheme_moq(t["ordered"], month, purchases) if s else _not_in_annexure("moq", code),
            check_scheme_terms(code, scheme_lines),
            check_scheme_window(code, scheme_lines),
            scheme_stock_norm(),
        ],
    }


def scheme_orders(lines: list[dict], pts_inr: float | None, start: date | None = None,
                  end: date | None = None) -> list[dict]:
    """B. One row per scheme code in one stockist + SKU's order lines, oldest first. The MOQ
    base uses every line (the whole purchase history), whatever the period shown."""
    purchases = purchases_by_month(lines)
    by_code: dict[str, list] = {}
    for ln in lines:
        if ln["scheme_code"] and _in_period(ln["invoice_date"], start, end):
            by_code.setdefault(ln["scheme_code"], []).append(ln)
    rows = [scheme_order(code, group, purchases, pts_inr) for code, group in by_code.items()]
    return sorted(rows, key=lambda r: r["dates"][0])


# --- C returns ------------------------------------------------------------------ #

def share_on_scheme(batch_rows: list[dict]) -> dict:
    """Packs of one batch invoiced to one stockist (paid / free) and how many came on scheme
    invoices. A fact only: it never says the scheme caused a return."""
    paid = sum(r["paid"] for r in batch_rows)
    free = sum(r["free"] for r in batch_rows)
    total = paid + free
    on = [r for r in batch_rows if r["scheme_code"]]
    on_packs = sum(r["paid"] + r["free"] for r in on)
    pct = round(100 * on_packs / total, 1) if total else None
    if not total:
        text = "Batch was not invoiced to this stockist in the data."
    elif not on:
        text = f"Share of this batch received on scheme: none of {fmt_int(total)} packs."
    else:
        text = (f"Share of this batch received on scheme: {fmt_int(on_packs)} of "
                f"{fmt_int(total)} packs ({pct:.1f}%), "
                + ", ".join(f"{r['scheme_code']} on {r['invoice_no']}" for r in on) + ".")
    parts = []
    for r in batch_rows:
        qty = fmt_int(r["paid"]) + (f" + {fmt_int(r['free'])} free" if r["free"] else "")
        when = _d(r["invoice_date"]) if r["invoice_date"] else "date not known"
        parts.append(f"{qty} on {r['invoice_no']} ({when}"
                     + (f", {r['scheme_code']})" if r["scheme_code"] else ")"))
    invoices_text = (f"Invoiced to this stockist: {'; '.join(parts)} = {fmt_int(total)} packs."
                     if batch_rows else text)
    return {"paid": paid, "free": free, "packs_invoiced": total, "packs_on_scheme": on_packs,
            "share_on_scheme_pct": pct, "text": text, "invoices_text": invoices_text,
            "invoices": [{"invoice_no": r["invoice_no"], "invoice_date": r["invoice_date"],
                          "paid": r["paid"], "free": r["free"], "scheme_code": r["scheme_code"]}
                         for r in batch_rows],
            "scheme_invoices": [{"scheme_code": r["scheme_code"], "invoice_no": r["invoice_no"],
                                 "invoice_date": r["invoice_date"], "paid": r["paid"],
                                 "free": r["free"]} for r in on]}


def _total(values) -> float:
    return round(sum(v for v in values if v is not None), 2)


def returns_summary(claims: list[dict], shares: dict[str, dict]) -> dict:
    """C. What the stockist returned: every claim, then per returned batch the packs invoiced
    and the share received on scheme (shares = {batch_no: share_on_scheme(...)}), and totals,
    including how much is on batches that came partly on scheme."""
    batches = []
    for b in dict.fromkeys(c["batch_no"] for c in claims):
        cs = [c for c in claims if c["batch_no"] == b]
        batches.append({
            "batch_no": b, "claims": [c["claim_no"] for c in cs],
            "packs_returned": sum(c["qty_claimed"] or 0 for c in cs),
            "value_inr": _total(c["claim_value_inr"] for c in cs),
            "credited_inr": _total(c["credit_value_inr"] for c in cs),
            **(shares.get(b) or {"text": "No batch number on the claim."}),
        })
    partly = [x for x in batches if x.get("packs_on_scheme")]
    totals = {
        "claims": len(claims),
        "packs_returned": sum(x["packs_returned"] for x in batches),
        "value_inr": _total(x["value_inr"] for x in batches),
        "credited_inr": _total(x["credited_inr"] for x in batches),
        "packs_on_batches_partly_on_scheme": sum(x["packs_returned"] for x in partly),
        "value_on_batches_partly_on_scheme_inr": _total(x["value_inr"] for x in partly),
    }
    if not claims:
        return {"claims": [], "batches": [], "totals": totals,
                "text": "No claims by this stockist in the register for this selection."}
    text = (f"Returned {fmt_int(totals['packs_returned'])} packs on {totals['claims']} claims: "
            f"INR {fmt_inr(totals['value_inr'])} claimed, INR {fmt_inr(totals['credited_inr'])} "
            f"credited; {fmt_int(totals['packs_on_batches_partly_on_scheme'])} of the packs "
            f"(INR {fmt_inr(totals['value_on_batches_partly_on_scheme_inr'])}) are on batches "
            "that came partly on scheme.")
    return {"claims": claims, "batches": batches, "totals": totals, "text": text}


# --- no batch or SKU given -------------------------------------------------------- #

def sku_summary(lines: list[dict], claims: list[dict]) -> list[dict]:
    """One row per SKU the stockist bought: orders, scheme orders, free packs, returns."""
    rows: dict[str, dict] = {}
    for ln in lines:
        r = rows.setdefault(ln["sku_code"], {"sku_code": ln["sku_code"], "order_lines": 0,
                                             "supplied": 0, "free": 0, "scheme_codes": set(),
                                             "claims": 0, "packs_returned": 0})
        r["order_lines"] += 1
        r["supplied"] += ln["paid"] + ln["free"]
        r["free"] += ln["free"]
        if ln["scheme_code"]:
            r["scheme_codes"].add(ln["scheme_code"])
    for c in claims:
        if c["sku_code"] in rows:
            rows[c["sku_code"]]["claims"] += 1
            rows[c["sku_code"]]["packs_returned"] += c["qty_claimed"] or 0
    return [{**{k: v for k, v in r.items() if k != "scheme_codes"},
             "scheme_orders": len(r["scheme_codes"])} for _, r in sorted(rows.items())]
