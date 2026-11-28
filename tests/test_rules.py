"""Claim-check rules: at, one inside and one outside every limit."""

from datetime import date, timedelta

import pytest

import config as cfg
from agent.rules import (
    FAIL, NEEDS_PERSON, PASS, UNKNOWN,
    check_earlier, check_invoice, check_quantity, check_window,
    credit_note_age, fmt_int, is_earlier, no_invoice_rule, possible_duplicates,
)

EXP = date(2026, 1, 31)
INV = date(2026, 3, 11)
D = lambda n: timedelta(days=n)  # noqa: E731


def test_config_values_and_sources():
    assert cfg.NEAR_EXPIRY_DAYS_BEFORE.value == 90 and cfg.NEAR_EXPIRY_DAYS_BEFORE.cite() == "CO-POL-014 v4.2 §5.2, p.3"
    assert cfg.EXPIRED_DAYS_AFTER.value == 90 and cfg.EXPIRED_DAYS_AFTER.page == 3
    assert cfg.TRANSIT_CLAIM_DAYS.value == 7 and cfg.TRANSIT_CLAIM_DAYS.section == "§5.2"
    assert cfg.CREDIT_NOTE_DAYS.value == 30 and cfg.CREDIT_NOTE_DAYS.cite() == "CO-POL-014 v4.2 §5.6, p.4"
    assert cfg.DUPLICATE_CLAIM_CHECK.cite() == "CO-POL-014 v4.2 §5.6, p.4"
    assert cfg.NO_CREDIT_TO_OTHER_PARTY.cite() == "CO-POL-014 v4.2 §8.3, p.4"
    assert "other than the stockist to whom the goods are invoiced" in cfg.NO_CREDIT_TO_OTHER_PARTY.text


# --- 1 window -------------------------------------------------------------- #

@pytest.mark.parametrize("ref, outcome", [
    (EXP - D(91), FAIL),   # one outside
    (EXP - D(90), PASS),   # at the start
    (EXP - D(89), PASS),
    (EXP, PASS),           # at expiry
    (EXP + D(1), FAIL),    # one outside
])
def test_window_near_expiry(ref, outcome):
    r = check_window("Near expiry", ref, EXP, None)
    assert r.outcome == outcome and r.clause == "§5.2" and r.page == 3


@pytest.mark.parametrize("ref, outcome", [
    (EXP, FAIL),           # expiry day itself is not "expired"
    (EXP + D(1), PASS),
    (EXP + D(89), PASS),
    (EXP + D(90), PASS),   # at the limit
    (EXP + D(91), FAIL),   # one outside
])
def test_window_expired(ref, outcome):
    assert check_window("Expired", ref, EXP, None).outcome == outcome


@pytest.mark.parametrize("ctype", ["Expired", "Near expiry"])
def test_window_hard_limit_sentence_only_beyond_90_days(ctype):
    # §5.2: more than 90 days after expiry is not accepted under any circumstances
    assert "under any circumstances" not in check_window(ctype, EXP + D(90), EXP, None).reason
    r = check_window(ctype, EXP + D(91), EXP, None)
    assert r.outcome == FAIL and "not accepted under any circumstances" in r.reason


@pytest.mark.parametrize("ctype", ["Breakage in transit", "Short supply"])
@pytest.mark.parametrize("ref, outcome", [
    (INV - D(1), FAIL),    # before the invoice
    (INV, PASS),
    (INV + D(6), PASS),
    (INV + D(7), PASS),    # at the limit
    (INV + D(8), FAIL),    # one outside
])
def test_window_transit(ctype, ref, outcome):
    assert check_window(ctype, ref, EXP, INV).outcome == outcome


def test_window_transit_no_invoice_date():
    r = check_window("Breakage in transit", INV, EXP, None)
    assert r.outcome == UNKNOWN and "no invoice date to measure the 7 days" in r.reason.lower()


def test_window_unknown_type_and_missing_dates():
    assert check_window("Damaged", INV, EXP, INV).outcome == UNKNOWN
    assert check_window(None, INV, EXP, INV).outcome == UNKNOWN
    assert check_window("Expired", None, EXP, None).outcome == UNKNOWN
    assert check_window("Expired", INV, None, None).outcome == UNKNOWN


def test_window_c2_reason():
    r = check_window("Breakage in transit", date(2026, 4, 1), None, INV)
    assert r.outcome == FAIL and "21 days after invoice 2026-03-11" in r.reason and "limit 7" in r.reason


# --- 2 invoice ------------------------------------------------------------- #

INVOICE = {
    "invoice_no": "INV/W01/2603/067626", "stockist_code": "STK0086",
    "rows": [{"batch_no": "G2560373", "evidence": ["primary_sales.csv:70889"]}],
    "evidence": ["primary_sales.csv:70889"],
}


def test_invoice_missing_ref_is_unknown():
    r = check_invoice(None, None, "STK0086", "G2560373")
    assert r.outcome == UNKNOWN and "no invoice reference" in r.reason.lower()
    assert check_invoice("", None, "STK0086", "G2560373").outcome == UNKNOWN


def test_invoice_not_found():
    assert check_invoice("INV/X", None, "STK0086", "G2560373").outcome == FAIL


def test_invoice_other_stockist():
    r = check_invoice("INV/W01/2603/067626", INVOICE, "STK0001", "G2560373")
    assert r.outcome == FAIL and "STK0086" in r.reason


def test_invoice_batch_not_on_it():
    assert check_invoice("INV/W01/2603/067626", INVOICE, "STK0086", "X999").outcome == FAIL


def test_invoice_pass_with_evidence():
    r = check_invoice("INV/W01/2603/067626", INVOICE, "STK0086", "G2560373")
    assert r.outcome == PASS and r.evidence == ["primary_sales.csv:70889"]
    assert r.clause == "§5.3" and r.page == 3


# --- 3 quantity ------------------------------------------------------------ #

def test_quantity_equal_passes():
    assert check_quantity(783, 783).outcome == PASS


def test_quantity_one_over_fails():
    r = check_quantity(784, 783)
    assert r.outcome == FAIL and "over by 1" in r.reason


def test_quantity_is_this_claim_only():
    # §5.5: this claim's quantity vs packs invoiced; earlier claims are not added
    r = check_quantity(242, 4516)
    assert r.outcome == PASS and r.reason == "Claimed 242 vs invoiced 4,516 incl. free."
    assert r.clause == "§5.5" and r.page == 3


def test_quantity_c4_over_by_two():
    r = check_quantity(6594, 6592)
    assert r.outcome == FAIL and "6,594" in r.reason and "6,592" in r.reason and "over by 2" in r.reason


def test_quantity_unknown_packs():
    assert check_quantity(10, None).outcome == UNKNOWN


def test_quantity_zero_invoiced_fails():
    assert check_quantity(1, 0).outcome == FAIL


# --- 4 earlier claim ------------------------------------------------------- #

C1120 = {"claim_no": "CLM-2603-01120", "claim_date": date(2026, 3, 31), "qty_claimed": 299,
         "claim_type": "Near expiry", "status": "Credited", "evidence": ["expiry_claims.csv:1"]}
C1463 = {"claim_no": "CLM-2604-01463", "claim_date": date(2026, 4, 7), "qty_claimed": 242,
         "claim_type": "Expired", "status": "Credited", "evidence": ["expiry_claims.csv:2"]}


def test_earlier_none_passes():
    r = check_earlier([], 242)
    assert r.outcome == PASS and r.clause == "§5.6" and r.page == 4 and r.doc == "CO-POL-014 v4.2"


def test_earlier_one_claim_needs_person():
    r = check_earlier([C1120], 242)
    assert r.outcome == NEEDS_PERSON and r.link == "CLM-2603-01120"
    assert r.reason.startswith("Earlier claims on this stockist and batch: "
                               "CLM-2603-01120 (2026-03-31, 299 packs, Credited).")
    assert "policy does not cover this; a person decides" in r.reason
    assert "same quantity" not in r.reason and "repeat" not in r.reason.lower()


def test_earlier_lists_every_claim_and_states_same_quantity():
    r = check_earlier([C1463, C1120], 242)  # order given does not matter
    assert r.outcome == NEEDS_PERSON and r.link == "CLM-2604-01463"  # the same-quantity claim
    assert ("CLM-2603-01120 (2026-03-31, 299 packs, Credited); CLM-2604-01463 (2026-04-07, "
            "242 packs, Credited; same quantity as this claim)") in r.reason
    assert r.evidence == ["expiry_claims.csv:1", "expiry_claims.csv:2"]


# --- possible duplicate claims (shown for NEEDS_PERSON) ------------------------ #

C4451 = {"claim_no": "CLM-2605-04451", "claim_date": date(2026, 5, 20), "qty_claimed": 242,
         "status": "Rejected", "evidence": ["expiry_claims.csv:3"]}


def test_possible_duplicates_none_when_this_is_the_only_claim():
    assert possible_duplicates("STK0103", "D2400104", [C4451], "CLM-2605-04451", 242) is None
    assert possible_duplicates("STK0103", "D2400104", [], None, 242) is None  # new, none logged


def test_possible_duplicates_lists_earlier_and_later_claims():
    # this claim is the middle one: the claim after it is listed too, not only earlier ones
    d = possible_duplicates("STK0103", "D2400104", [C4451, C1120, {**C1463, "credit_note_no": "CN/1"}],
                            "CLM-2604-01463", 242)
    assert d["count"] == 3 and d["label"] == "Possible duplicate: 3 claims on STK0103 / D2400104"
    assert d["heading"] == "Possible duplicate claims: STK0103 has 3 claims on batch D2400104."
    assert [c["claim_no"] for c in d["claims"]] == ["CLM-2603-01120", "CLM-2604-01463",
                                                    "CLM-2605-04451"]  # oldest first
    assert [c["this_claim"] for c in d["claims"]] == [False, True, False]
    assert [c["same_qty"] for c in d["claims"]] == [False, False, True]
    assert ("CLM-2603-01120 (2026-03-31, 299 packs, Credited); CLM-2604-01463 (this claim); "
            "CLM-2605-04451 (2026-05-20, 242 packs, Rejected; same quantity as this claim)") in d["text"]


def test_possible_duplicates_cite_section_5_6_and_decide_nothing():
    d = possible_duplicates("STK0103", "D2400104", [C1120, C1463], "CLM-2604-01463", 242)
    assert d["source"] == "CO-POL-014 v4.2 §5.6, p.4"
    assert d["text"].endswith("does not say when two claims are the same goods: policy does not "
                              "cover this; a person decides.")
    assert "reject" not in d["text"].lower()


def test_possible_duplicates_credit_note_shown():
    d = possible_duplicates("STK0129", "H2400224",
                            [{**C1120, "credit_note_no": "CN/S02/2603/36600"}, C1463], "CLM-2604-01463", 242)
    assert "CLM-2603-01120 (2026-03-31, 299 packs, Credited on CN/S02/2603/36600)" in d["text"]


def test_possible_duplicates_for_a_claim_not_yet_logged():
    d = possible_duplicates("STK0103", "D2400104", [C1120], None, 299)
    assert d["count"] == 2 and d["claims"][0]["same_qty"] and not d["claims"][0]["this_claim"]
    assert d["heading"] == ("Possible duplicate claims: STK0103 already has 1 claim on batch "
                            "D2400104; this message would be one more.")


def test_is_earlier_date_then_claim_no():
    a = {"claim_no": "CLM-2604-00001", "claim_date": date(2026, 4, 1)}
    b = {"claim_no": "CLM-2604-00002", "claim_date": date(2026, 4, 1)}
    c = {"claim_no": "CLM-2604-00000", "claim_date": date(2026, 4, 2)}
    assert is_earlier(a, b) and not is_earlier(b, a)
    assert is_earlier(b, c) and not is_earlier(c, a)
    assert not is_earlier(a, a)


# --- 5 no-invoice rule ----------------------------------------------------- #

def test_no_invoice_c3_reason():
    r = no_invoice_rule(4209)
    assert r.outcome == NEEDS_PERSON
    assert r.reason.startswith("Batch was invoiced to this stockist: 4,209 packs incl. free.")
    assert "written approval from the Area Manager; the data holds no approvals" in r.reason
    assert "naming the claim" not in r.reason and "Approved." not in r.reason
    assert r.clause.startswith("§5.4") and r.page == 3


def test_no_invoice_not_invoiced():
    for packs in (0, None):
        r = no_invoice_rule(packs)
        assert r.outcome == NEEDS_PERSON and "not invoiced to this stockist" in r.reason


def test_no_invoice_is_always_needs_person():
    # §5.4 needs a written Area Manager approval; the data holds none
    assert {no_invoice_rule(n).outcome for n in (None, 0, 1, 10_000)} == {NEEDS_PERSON}


# --- 6 credit-note age ----------------------------------------------------- #

CLAIM = date(2026, 7, 29)


@pytest.mark.parametrize("days, late", [(29, False), (30, False), (31, True)])
def test_credit_note_age_limit(days, late):
    r = credit_note_age(CLAIM, CLAIM + D(days))
    assert r["days"] == days and r["late"] is late and not r["pending"]


def test_credit_note_age_c8_pending_overdue():
    r = credit_note_age(CLAIM, None, date(2026, 9, 30))
    assert r["days"] == 63 and r["late"] and r["pending"]
    assert r["due_date"] == date(2026, 8, 28) and r["days_late"] == 33
    assert "overdue: 63 days" in r["reason"] and r["clause"] == "§5.6" and r["page"] == 4
    # justified with the data: dates, limit, due date, days over
    for text in ("Claim received 2026-07-29", "no credit note by 2026-09-30",
                 "30 days from receipt of the claim", "due by 2026-08-28", "33 days overdue"):
        assert text in r["reason"]


def test_credit_note_late_justified():
    # C1: claim 2026-04-01, CN/E01/2607/86533 on 2026-07-30
    r = credit_note_age(date(2026, 4, 1), date(2026, 7, 30), credit_note_no="CN/E01/2607/86533")
    assert r["days"] == 120 and r["late"] and r["days_late"] == 90 and not r["pending"]
    for text in ("late by 90 days", "Claim received 2026-04-01",
                 "credit note CN/E01/2607/86533 dated 2026-07-30 = 120 days", "due by 2026-05-01"):
        assert text in r["reason"]


def test_credit_note_on_time_and_pending_not_late():
    r = credit_note_age(CLAIM, CLAIM + D(30))
    assert not r["late"] and r["days_late"] == 0 and r["reason"].startswith("Credit note on time")
    r = credit_note_age(CLAIM, None, CLAIM + D(30))
    assert not r["late"] and r["reason"].startswith("Pending 30 days")


def test_credit_note_age_unmeasurable():
    assert credit_note_age(CLAIM, None, None)["days"] is None


def test_fmt_int_indian_grouping():
    assert fmt_int(4516) == "4,516"
    assert fmt_int(1039214) == "10,39,214"
    assert fmt_int(242) == "242"


# --- intake: claims named in a message (not yet logged) --------------------- #

from agent.rules import (ALREADY_SUBMITTED, NOT_ELIGIBLE, batch_swap_candidates,  # noqa: E402
                         check_window_not_logged, claim_deadline, claim_type_from_words,
                         compare_with_register, fmt_inr)

EXP2 = date(2026, 9, 30)  # D2500228


@pytest.mark.parametrize("words, label", [
    (["expired"], "Expired"), (["Old stock expired"], "Expired"),
    (["near expiry"], "Near expiry"), (["expiring Oct-26"], "Near expiry"),
    (["broken in transit"], "Breakage in transit"), (["damaged"], "Breakage in transit"),
    (["short supplied"], "Short supply"), (["short received"], "Short supply"),
    (["Expiry claim"], None), (["expiry return"], None), ([], None), (None, None),
    (["expired", "near expiry"], None),  # words conflict: no type
])
def test_claim_type_from_words_only(words, label):
    assert claim_type_from_words(words) == label


def test_deadline_type_unknown_is_expiry_plus_90():
    d = claim_deadline(None, EXP2)
    assert d["deadline"] == date(2026, 12, 29) and d["earliest"] == date(2026, 7, 2)
    assert "both windows apply" in d["text"] and d["policy"].section == "§5.2"


def test_deadline_by_type():
    near = claim_deadline("Near expiry", EXP2)
    assert (near["earliest"], near["deadline"]) == (EXP2 - D(90), EXP2)
    exp = claim_deadline("Expired", EXP2)
    assert (exp["earliest"], exp["deadline"]) == (EXP2 + D(1), EXP2 + D(90))
    tr = claim_deadline("Short supply", EXP2, INV)
    assert tr["deadline"] == INV + D(7) and "7 days after invoice" in tr["text"]
    assert claim_deadline("Breakage in transit", EXP2, None)["deadline"] is None
    assert claim_deadline(None, None)["deadline"] is None


def test_window_not_logged_is_always_unknown():
    r = check_window_not_logged(None, EXP2)
    assert r.outcome == UNKNOWN and r.clause == "§5.2" and r.page == 3
    assert r.reason.startswith("Claim not yet logged; the window is measured from the date the "
                               "goods reach the C&F.")
    assert "2026-12-29" in r.reason


def test_batch_swap_candidates_are_hints_of_the_right_shape():
    assert batch_swap_candidates("K23O0830") == ["K2300830"]
    assert batch_swap_candidates("K2I00830") == ["K2100830"]
    assert batch_swap_candidates("ZZZ") == []
    assert batch_swap_candidates("k23o0830") == ["K2300830"]  # upper-cased first


REG = {"claim_no": "CLM-2607-02943", "qty_claimed": 206, "status": "Credited",
       "credit_note_no": "CN/S02/2609/84578", "credit_note_date": date(2026, 9, 5),
       "claim_date": date(2026, 7, 20)}
AS_OF = date(2026, 9, 30)


def test_compare_same_qty_credited_not_eligible():
    r = compare_with_register(206, REG, AS_OF)
    assert r["status"] == NOT_ELIGIBLE and r["code"] == "already_credited"
    assert r["reason"] == ("Already credited on CN/S02/2609/84578 dated 2026-09-05 "
                           "(claim CLM-2607-02943, 206 packs).")


@pytest.mark.parametrize("claimed, days, word", [
    (date(2026, 9, 22), 8, "within"), (date(2026, 8, 31), 30, "within"),
    (date(2026, 8, 30), 31, "over"),
])
def test_compare_same_qty_pending_already_submitted(claimed, days, word):
    r = compare_with_register(226, {**REG, "qty_claimed": 226, "status": "Pending",
                                    "credit_note_no": None, "credit_note_date": None,
                                    "claim_date": claimed}, AS_OF)
    assert r["status"] == ALREADY_SUBMITTED
    assert f"{days} days at 2026-09-30, {word} the 30-day limit" in r["reason"]


def test_compare_different_qty_needs_person():
    r = compare_with_register(79, {**REG, "qty_claimed": 76}, AS_OF)
    assert r["status"] == NEEDS_PERSON and r["code"] == "quantity_differs"
    assert "for 76 packs (Credited); this message says 79" in r["reason"]
    assert "policy does not cover this" in r["reason"]


def test_compare_same_qty_rejected_needs_person():
    r = compare_with_register(206, {**REG, "status": "Rejected"}, AS_OF)
    assert r["status"] == NEEDS_PERSON and r["code"] == "rejected_before"
    assert "policy does not cover this" in r["reason"]


def test_fmt_inr():
    assert fmt_inr(16216) == "16,216.00" and fmt_inr(1039214.4) == "10,39,214.40"
    assert fmt_inr(3141.6) == "3,141.60" and fmt_inr(0) == "0.00"
