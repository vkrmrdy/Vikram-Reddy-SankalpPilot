"""Every policy number the app uses, with its source.

Sources:
- CO-POL-014 v4.2 "Trade Terms, Schemes and Returns Policy", domestic trade
  channel, General Medicines portfolio. Effective 01 Apr 2025.
  (02_trade_terms_and_returns_policy.pdf, 6 pages.)
- SC-AGR-CF-003, 2024 edition rev. 1, "Carrying and Forwarding Agency
  Agreement": standard terms, Schedule 2 (Operating Procedure), Schedule 4
  (Service Levels) and the Q1 FY27 agent self-assessment. Effective 01 Jul 2024.
  (03_cnf_agreement_and_sop.pdf, 4 pages.)

Each value is a Policy: the number, its unit, the section and PDF page it comes
from, and the policy wording. Rules use `.value`; the UI and notes use `.cite()`
so every check can show where its threshold came from.

Rules here are numbers and dates only. Logic lives in agent/rules.py.
Do not change a value without changing its reference.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

POLICY_DOC = "CO-POL-014"
POLICY_VERSION = "4.2"
POLICY_EFFECTIVE = date(2025, 4, 1)
POLICY_TITLE = "Trade Terms, Schemes and Returns Policy"
POLICY_REF = f"{POLICY_DOC} v{POLICY_VERSION}"

AGREEMENT_DOC = "SC-AGR-CF-003"
AGREEMENT_VERSION = "2024 edition, rev. 1"
AGREEMENT_EFFECTIVE = date(2024, 7, 1)
AGREEMENT_TITLE = "Carrying and Forwarding Agency Agreement"
AGREEMENT_REF = AGREEMENT_DOC


@dataclass(frozen=True)
class Policy:
    value: Any
    unit: str
    section: str
    page: int
    text: str
    doc: str = POLICY_REF

    def cite(self) -> str:
        return f"{self.doc} {self.section}, p.{self.page}"


# --------------------------------------------------------------------------- #
# 2. Prices and trade margins
# --------------------------------------------------------------------------- #

RETAILER_MARGIN = Policy(
    0.20, "fraction of PTR", "§2.2", 1,
    "PTR allows the retail chemist a margin of 20%, worked back from MRP ex-GST.",
)
STOCKIST_MARGIN = Policy(
    0.10, "fraction of PTS", "§2.3", 2,
    "PTS allows the stockist a margin of 10% on PTS, worked back from PTR. PTS is the "
    "basis on which FOC goods, returns, CN and PD claims are valued.",
)
NO_PRICE_OVERRIDE = Policy(
    True, "rule", "§2.4", 2,
    "No manual price override on a billing document. No net-rate deals or off-invoice discounts.",
)

# Annexure A worked example (illustration only: GST rate is per SKU, not policy).
MARGIN_EXAMPLE = Policy(
    {"mrp": 100.00, "gst_rate": 0.12, "mrp_ex_gst": 89.29, "ptr": 74.40, "pts": 67.64},
    "INR", "Annexure A", 5,
    "MRP 100.00 / 1.12 = 89.29; PTR 89.29 / 1.20 = 74.40; PTS 74.40 / 1.10 = 67.64.",
)

# --------------------------------------------------------------------------- #
# 3. Credit terms
# --------------------------------------------------------------------------- #

CREDIT_DAYS = Policy(30, "days from invoice date", "§3.1", 2,
                     "Standard credit is 30 days from invoice date.")
CASH_DISCOUNT_RATE = Policy(0.01, "fraction of taxable value", "§3.1", 2,
                            "CD of 1% on taxable value for payment within 7 days, passed by CN.")
CASH_DISCOUNT_DAYS = Policy(7, "days from invoice date", "§3.1", 2,
                            "CD of 1% ... for payment within 7 days.")
CREDIT_LIMIT_LOOKBACK_MONTHS = Policy(6, "months", "§3.2", 2,
                                      "Credit limit set on the last six months of purchases and DSO.")
CREDIT_BLOCK_RELEASE_MAX = Policy(0.20, "fraction of credit limit", "§3.2", 2,
                                  "The RSM approves a one-time release of up to 20%.")

# --------------------------------------------------------------------------- #
# 4. Trade schemes
# --------------------------------------------------------------------------- #

SCHEME_DEFINITION = Policy(
    "quantity-linked FOC on an MOQ, by circular", "rule", "§4.1", 2,
    "Trade schemes are quantity-linked bonus offers (FOC on an MOQ), issued by Sales Ops circular "
    "with a scheme code, validity, SKU list and terms. Value schemes, net-rate schemes and "
    "turnover discounts are not permitted. Register at Annexure B.",
)
SCHEME_APPROVAL = Policy(
    "NSM; also the CFO above the §4.4 cap", "rule", "§4.3", 2,
    "Schemes are proposed by Sales, checked by Commercial Finance for the cost accrual, and "
    "approved by the National Sales Manager. Schemes above the cap in Section 4.4 also need the "
    "CFO's approval.",
)
SCHEME_MOQ_MULTIPLE = Policy(
    1.5, "x average monthly purchase", "§4.2 / Annexure B", 2,
    "Free packs on orders of at least 1.5 times the stockist's average monthly purchase "
    "(of that SKU over the previous three months, Annexure B p.5).",
)
SCHEME_MOQ_LOOKBACK_MONTHS = Policy(
    3, "months", "Annexure B", 5,
    "Average monthly purchase of that SKU over the previous three months.",
)
SCHEME_WINDOW = Policy(
    {"min_days": 7, "max_days": 10}, "days before quarter end", "§4.2", 2,
    "Quarter-end schemes run in the last 7 to 10 days of the quarter.",
)
SCHEME_VALID_FROM_DAY = Policy(
    22, "day of last month of quarter", "Annexure B", 5,
    "Each circular is valid from the 22nd of the last month of the quarter until the last "
    "day of that month.",
)
QUARTER_END_ONLY_SINCE = Policy(
    date(2024, 11, 15), "date", "§4.2", 2,
    "Since 15 November 2024 the quarter-end schemes are the only schemes issued for this portfolio.",
)
SCHEME_CAP_PCT_OF_SALES = Policy(
    0.03, "fraction of quarter's primary sales value", "§4.4", 2,
    "Free goods under all schemes in a quarter, at PTS, must not exceed 3% of the quarter's "
    "primary sales value of the portfolio.",
)
SCHEME_STOCK_NORM_MONTHS = Policy(
    2.5, "months of average secondary sales", "§4.5", 3,
    "No scheme to a stockist whose closing stock exceeds 2.5 months of average secondary "
    "for that SKU. Note: SSS is not received; confirmed by RSM on discussion with the stockist.",
)
SCHEME_STOCK_NORM_VERIFIABLE = Policy(
    False, "rule", "§4.5 note", 3,
    "SSS is not received for this portfolio after the DMS pilot was discontinued.",
)
FOC_VALUED_AT = Policy("PTS", "price basis", "§4.6", 3,
                       "FOC lines billed at zero taxable value; cost accrued at PTS.")

# Annexure B, scheme circular register FY25 to FY27 (pp.5-6). Terms are "10 + n free".
TIER_A_SKUS = ("PFL1001", "PFL1002", "PFL1003", "PFL1101", "PFL1102",
               "PFL1103", "PFL1105", "PFL1202", "PFL1301", "PFL1303")
TIER_B_SKUS = ("PFL1004", "PFL1104", "PFL1201", "PFL1302", "PFL1401")
SCHEME_PAID_PACKS = 10


@dataclass(frozen=True)
class Scheme:
    circular: str
    code: str
    tier: str
    skus: tuple[str, ...]
    free_per_10: int
    valid_from: date
    valid_to: date
    page: int


def _scheme(circular: str, fy: int, q: int, tier: str, free: int, page: int) -> Scheme:
    # Indian FY: FY25 = Apr 2024 - Mar 2025. Q1 ends Jun, Q2 Sep, Q3 Dec, Q4 Mar.
    end_month = {1: 6, 2: 9, 3: 12, 4: 3}[q]
    year = 2000 + fy - (0 if q == 4 else 1)
    last_day = 31 if end_month in (12, 3) else 30
    return Scheme(
        circular=circular,
        code=f"QS-FY{fy}Q{q}-{tier}",
        tier=tier,
        skus=TIER_A_SKUS if tier == "A" else TIER_B_SKUS,
        free_per_10=free,
        valid_from=date(year, end_month, SCHEME_VALID_FROM_DAY.value),
        valid_to=date(year, end_month, last_day),
        page=page,
    )


SCHEME_REGISTER: dict[str, Scheme] = {
    s.code: s
    for s in (
        _scheme("SC/24/06", 25, 1, "A", 1, 5),
        _scheme("SC/24/09", 25, 2, "A", 1, 5),
        _scheme("SC/24/12", 25, 3, "A", 2, 5),
        _scheme("SC/24/12", 25, 3, "B", 1, 5),
        _scheme("SC/25/03", 25, 4, "A", 2, 5),
        _scheme("SC/25/03", 25, 4, "B", 1, 5),
        _scheme("SC/25/06", 26, 1, "A", 2, 5),
        _scheme("SC/25/06", 26, 1, "B", 1, 5),
        _scheme("SC/25/09", 26, 2, "A", 2, 5),
        _scheme("SC/25/09", 26, 2, "B", 1, 5),
        _scheme("SC/25/12", 26, 3, "A", 2, 5),
        _scheme("SC/25/12", 26, 3, "B", 1, 5),
        _scheme("SC/26/03", 26, 4, "A", 2, 5),
        _scheme("SC/26/03", 26, 4, "B", 1, 6),
        _scheme("SC/26/06", 27, 1, "A", 2, 6),
        _scheme("SC/26/06", 27, 1, "B", 1, 6),
        _scheme("SC/26/09", 27, 2, "A", 2, 6),
        _scheme("SC/26/09", 27, 2, "B", 1, 6),
    )
}

# stockist_sales names (SCHEME_SALES_BUILD_PLAN step 2). Aliases of the values above, so each
# number is defined once and keeps its clause and page.
SCHEME_MOQ_MULTIPLIER = SCHEME_MOQ_MULTIPLE      # 1.5 x average monthly purchase, Annex B p5
SCHEME_MOQ_MONTHS = SCHEME_MOQ_LOOKBACK_MONTHS   # the previous 3 months, Annex B p5
# SCHEME_VALID_FROM_DAY (the 22nd of the quarter's last month to month-end, Annex B p5) is above.
# Annexure B terms "10 + n free" per scheme code: QS-FY25Q1-A and QS-FY25Q2-A (10, 1); every
# other -A (10, 2); every -B (10, 1). And the SKU list of each circular.
SCHEME_TERMS = {code: (SCHEME_PAID_PACKS, s.free_per_10) for code, s in SCHEME_REGISTER.items()}
SCHEME_SKUS = {code: s.skus for code, s in SCHEME_REGISTER.items()}
SCHEME_CIRCULARS = Policy(  # the register itself: cited when a scheme code is or is not in it
    tuple(SCHEME_REGISTER), "scheme codes", "Annexure B", 5,
    "Scheme circular register FY25 to FY27 (pp.5-6): circular, scheme code, SKU list, validity "
    "and terms.",
)
SCHEME_CAP_PCT = Policy(  # 3.0 %, §4.4 p2: portfolio level, shown in the quarter view only
    SCHEME_CAP_PCT_OF_SALES.value * 100, "% of the quarter's primary sales value", "§4.4", 2,
    SCHEME_CAP_PCT_OF_SALES.text,
)

# --------------------------------------------------------------------------- #
# 5. Returns and claims
# --------------------------------------------------------------------------- #

NEAR_EXPIRY_WINDOW_DAYS = Policy(
    90, "days before expiry", "§5.2", 3,
    "Near expiry: from 90 days before expiry to the expiry date.",
)
EXPIRED_WINDOW_DAYS = Policy(
    90, "days after expiry", "§5.2", 3,
    "Expired: from the expiry date to 90 days after expiry.",
)
TRANSIT_CLAIM_WINDOW_DAYS = Policy(
    7, "days from invoice", "§5.2", 3,
    "Breakage in transit and short supply: within 7 days of the invoice.",
)
CLAIM_HARD_LIMIT_DAYS_AFTER_EXPIRY = Policy(
    90, "days after expiry", "§5.2", 3,
    "Claims dated more than 90 days after the expiry date are not accepted under any circumstances.",
)
# Version history: before v4.0 (01 Apr 2024) the window was 180 days after expiry.
CLAIM_WINDOW_HISTORY = Policy(
    ({"until": date(2024, 3, 31), "days_after_expiry": 180},
     {"from": date(2024, 4, 1), "days_after_expiry": 90}),
    "days after expiry", "Revision history v4.0", 1,
    "v4.0, 01 Apr 2024: claims window narrowed from 180 to 90 days after expiry.",
)
CLAIM_TYPE_WINDOWS = {
    "Near expiry": NEAR_EXPIRY_WINDOW_DAYS,
    "Expired": EXPIRED_WINDOW_DAYS,
    "Breakage in transit": TRANSIT_CLAIM_WINDOW_DAYS,
    "Short supply": TRANSIT_CLAIM_WINDOW_DAYS,
}
CLAIM_AT_BILLING_CNF_ONLY = Policy(
    True, "rule", "§5.1", 3,
    "Non-saleable returns are received only at the CFA that billed the stock.",
)
CLAIM_FORM_FIELDS = Policy(
    ("sku", "batch", "expiry", "quantity"), "fields", "§5.3 (1)", 3,
    "The claim form signed by the stockist, listing SKU, batch number, expiry date and quantity "
    "for each line.",
)
CLAIM_NEEDS_INVOICE_REF = Policy(
    True, "rule", "§5.3", 3,
    "A valid claim contains the original Pfizer invoice number on which the stock was supplied.",
)
NO_INVOICE_LEDGER_ROUTE_FROM = Policy(
    date(2025, 4, 1), "date", "§5.4 (added v4.2)", 3,
    "Without an invoice, the C&F may verify against the stockist's purchase ledger for that "
    "batch, with written approval from the Area Manager. Added in v4.2, effective 01 Apr 2025.",
)
CLAIM_QTY_LIMIT = Policy(
    "invoiced + free packs of that batch to that stockist", "rule", "§5.5", 3,
    "The quantity claimed for a batch must not exceed the packs of that batch that Pfizer "
    "invoiced to that stockist, including free packs.",
)
PHYSICAL_VERIFICATION_WORKING_DAYS = Policy(
    10, "working days from receipt", "§5.6", 4,
    "Physical verification of stock against the claim form: 10 working days from receipt.",
)
CREDIT_NOTE_DAYS = Policy(
    30, "days from receipt of claim", "§5.6", 4,
    "Approve and raise the credit note: 30 days from receipt of the claim. "
    "Receipt = the claim_date in the register (the claim logged at the C&F).",
)
DUPLICATE_CLAIM_CHECK = Policy(
    True, "rule", "§5.6", 4,
    "Check for an earlier claim on the same stockist and batch during verification.",
)
CLAIM_VALUED_AT = Policy(
    "PTS on claim date", "price basis", "§5.7", 4,
    "Claims are valued at the PTS in force on the date of the claim.",
)

# claim_check names (CLAIMS_BUILD_PLAN step 2). Aliases of the Policy objects above,
# so each number is defined once and keeps its clause and page.
NEAR_EXPIRY_DAYS_BEFORE = NEAR_EXPIRY_WINDOW_DAYS      # 90, §5.2 p3
EXPIRED_DAYS_AFTER = EXPIRED_WINDOW_DAYS               # 90, §5.2 p3
TRANSIT_CLAIM_DAYS = TRANSIT_CLAIM_WINDOW_DAYS         # 7, §5.2 p3 (breakage, short supply)
# CREDIT_NOTE_DAYS (30, §5.6 p4) is defined above.

# --------------------------------------------------------------------------- #
# 6. Price revisions
# --------------------------------------------------------------------------- #

PRICE_REVISION_EFFECTIVE = Policy(
    {"month": 4, "day": 1}, "annual date", "§6.1", 4,
    "NPPA revises ceiling prices on 1 April each year; revisions effective from the first "
    "billing day of April.",
)
PD_CLAIM_DAYS = Policy(
    30, "days from revision effective date", "§6.2", 4,
    "Where a revision lowers the MRP, the stockist must claim PD within 30 days with a "
    "batch-wise stock statement.",
)

# --------------------------------------------------------------------------- #
# 7. Minimum shelf life at dispatch
# --------------------------------------------------------------------------- #

MIN_RSL_AT_INVOICE = Policy(
    0.60, "fraction of total shelf life", "§7.1", 4,
    "Stock billed to a stockist must have RSL of at least 60% of total shelf life on the "
    "invoice date. A stockist may refuse short-expiry stock below this level.",
)
MIN_DAYS_TO_EXPIRY_AT_DISPATCH = Policy(
    60, "days to expiry", "§7.1", 4,
    "CFAs must not dispatch stock with less than 60 days to expiry.",
)
BLOCKED_STOCK_DAYS_TO_EXPIRY = Policy(
    60, "days to expiry", "§7.2", 4,
    "Stock at the CFA below 60 days to expiry moves to restricted (blocked) stock.",
)

# --------------------------------------------------------------------------- #
# 8. Compliance
# --------------------------------------------------------------------------- #

NO_CREDIT_TO_OTHER_PARTY = Policy(
    True, "rule", "§8.3", 4,
    "No scheme, discount or credit note may be offered to any person other than the stockist "
    "to whom the goods are invoiced.",
)

# =========================================================================== #
# SC-AGR-CF-003  Carrying and Forwarding Agency Agreement (all six C&F agents)
# =========================================================================== #

def _agr(value, unit, section, page, text) -> Policy:
    return Policy(value, unit, section, page, text, doc=AGREEMENT_REF)


# --- Part A. Standard terms ------------------------------------------------- #

CNF_TITLE_UNTIL_INVOICED = _agr(
    True, "rule", "Cl. 1.2", 1,
    "The Agent acts as a service provider. Title remains with the Company until invoiced to a stockist.",
)
CNF_TERM_YEARS = _agr(3, "years", "Cl. 2.1", 1,
                      "Runs for three years from the effective date, renewing for one year at a time.")
CNF_RENEWAL_YEARS = _agr(1, "years", "Cl. 2.1", 1, "Renews for further periods of one year.")
CNF_NON_RENEWAL_NOTICE_DAYS = _agr(90, "days", "Cl. 2.1", 1,
                                   "Renews unless either party gives 90 days' notice.")
CNF_BREACH_TERMINATION_NOTICE_DAYS = _agr(
    30, "days", "Cl. 2.2", 1,
    "Company may terminate on 30 days' notice for a material breach not remedied in that period, "
    "including a breach of Clause 6.3 (FEFO).",
)
CNF_SLA_BREACH_QUARTERS_FOR_TERMINATION = _agr(
    2, "consecutive quarters", "Cl. 2.2", 1,
    "A breach of the Schedule 4 service levels for two consecutive quarters is a material breach.",
)
CNF_STORAGE_TEMP_MAX_C = _agr(
    (25, 30), "degrees C, as labelled", "Cl. 3.2", 1,
    "Controlled ambient storage below 25 or below 30 degrees Celsius, as labelled.",
)
CNF_TEMP_MAPPING_FREQUENCY = _agr(
    "annually and after any layout change", "frequency", "Cl. 3.2", 1,
    "Temperature mapping repeated annually and after any layout change.",
)
CNF_PREMISES_RECORDS_YEARS = _agr(5, "years", "Cl. 3.2", 1,
                                  "Data-logger records kept for five years.")
CNF_WMS_CHANGE_NOTICE_DAYS = _agr(
    30, "days' written notice", "Cl. 4.3", 2,
    "At least 30 days' written notice before any WMS change, upgrade, migration or change to "
    "picking rules.",
)
CNF_WMS_CHANGE_NEEDS_BATCH_RULE_SIGNOFF = _agr(
    True, "rule", "Cl. 4.3", 2,
    "Company's Distribution team confirms in writing that batch picking rules are correctly "
    "configured before the change goes live.",
)
CNF_FEE_PER_CLAIM_LINE_INR = _agr(
    45, "INR per claim line", "Cl. 5.1", 2,
    "A fee of INR 45 for each claim line processed.",
)
CNF_STOCK_DIFF_REPORT_WORKING_DAYS = _agr(
    1, "working days", "Cl. 6.2", 2,
    "Physical, WMS and ERP stock kept in agreement at batch level; any difference reported "
    "within one working day.",
)
CNF_FEFO_REQUIRED = _agr(
    True, "rule", "Cl. 6.3", 2,
    "The Agent shall pick every order on a first-expiry, first-out (FEFO) basis at batch level, "
    "unless the Company instructs otherwise in writing for a specific batch.",
)
CNF_NO_TRANSFER_EXCEPT_RETURN_TO_CDC = _agr(
    True, "rule", "Cl. 6.4", 2,
    "No transfer to another agent or location except under Schedule 2, Section 2.5.",
)
CNF_INSURANCE_VALUED_AT = _agr("PTS", "price basis", "Cl. 7.1", 2,
                               "Products insured for their full value at PTS.")
CNF_AUDIT_NOTICE_HOURS = _agr(48, "hours", "Cl. 8.1", 2,
                              "Company may inspect at any time on 48 hours' notice.")
CNF_STOCK_COUNTS_PER_QUARTER_MIN = _agr(1, "counts per quarter", "Cl. 8.1", 2,
                                        "A stock count is carried out at least once a quarter.")
CNF_SELF_ASSESSMENT_FREQUENCY = _agr("quarterly", "frequency", "Cl. 8.2", 2,
                                     "Quarterly self-assessment against Schedule 4.")

# --- Part B. Schedule 2, Operating Procedure -------------------------------- #

CNF_GRN_POSTING_HOURS = _agr(
    24, "hours from arrival", "Sch. 2 §2.1", 3,
    "Post the GRN in the WMS and the goods receipt in SAP within 24 hours of arrival.",
)
CNF_ONE_BATCH_PER_PALLET = _agr(True, "rule", "Sch. 2 §2.1", 3,
                                "One batch per pallet; no mixed-batch pallets in reserve locations.")
CNF_REPLENISHMENT_FREQUENCY = _agr("monthly", "frequency", "Sch. 2 §2.2", 3,
                                   "The Company replenishes each Agent once a month from the CDC.")
CNF_TOP_UP_TARGET_MONTHS = _agr(
    2.0, "months of allocated volume", "Sch. 2 §2.2", 3,
    "The Agent's stock is topped up to two months of its allocated volume.",
)
CNF_MAX_SHIPMENT_MONTHS = _agr(
    1.2, "months of allocated volume", "Sch. 2 §2.2", 3,
    "One shipment does not exceed 1.2 months of allocated volume.",
)
CNF_ALLOCATION_REVIEW = _agr(
    "annual planning review", "frequency", "Sch. 2 §2.2", 3,
    "Allocation shares are set by Demand Planning in the annual planning review; mid-year change "
    "may be requested through the RDM.",
)
CNF_DISPATCH_WAVES_PER_DAY = _agr(2, "waves per day", "Sch. 2 §2.3", 3,
                                  "Outbound deliveries released in two waves a day.")
CNF_PICK_OVERRIDE_LOGGED = _agr(
    True, "rule", "Sch. 2 §2.3", 3,
    "A batch other than the one proposed (FEFO) may only be picked with a logged supervisor override.",
)
CNF_BLOCK_DAYS_TO_EXPIRY = _agr(
    60, "days to expiry", "Sch. 2 §2.3", 3,
    "Stock with less than 60 days to expiry is blocked and must not be picked.",
)
CNF_DISPATCH_HOURS = _agr(24, "hours from delivery document", "Sch. 2 §2.3", 3,
                          "Dispatch within 24 hours of the delivery document.")
CNF_POD_UPLOAD_DAYS = _agr(7, "days", "Sch. 2 §2.3", 3, "POD to be uploaded within 7 days.")
CNF_SHORT_SUPPLY_NO_BACKORDER = _agr(
    True, "rule", "Sch. 2 §2.4", 3,
    "If stock cannot fill a line, invoice what is available and cancel the balance. The stockist "
    "reorders. Back orders are not kept.",
)
CNF_NO_AGENT_TO_AGENT_TRANSFER = _agr(
    True, "rule", "Sch. 2 §2.5", 3,
    "Stock may not be sent directly from one Agent to another; excess goes back to the CDC on RDM "
    "request with Head of Supply Chain approval, Company bears freight.",
)
CNF_RETURN_TO_CDC_DAYS = _agr(
    {"min_days": 10, "max_days": 14}, "days to be available at CDC", "Sch. 2 §2.5", 3,
    "A typical return takes 10 to 14 days to be received and made available at the CDC.",
)
CNF_CLAIM_NO_FORMAT = _agr(
    r"CLM-\d{4}-\d{5}", "pattern (CLM-yymm-nnnnn)", "Sch. 2 §2.6", 3,
    "Log every claim with a claim number in the format CLM-yymm-nnnnn.",
)
CNF_CLAIM_CHECKS = _agr(
    ("window", "invoice reference", "quantity limit", "earlier claim on same stockist and batch"),
    "checks", "Sch. 2 §2.6", 3,
    "Check against CO-POL-014 Section 5 (window, invoice reference, quantity limit) and search the "
    "register for an earlier claim on the same stockist and batch.",
)
CNF_CLAIM_VERIFICATION_WORKING_DAYS = _agr(
    10, "working days from receipt", "Sch. 2 §2.6", 3,
    "Physical verification within 10 working days, result recorded in the remarks column.",
)
CNF_DESTRUCTION_FREQUENCY = _agr(
    "monthly", "frequency", "Sch. 2 §2.7", 4,
    "Expired and claimed stock destroyed once a month through an SPCB-authorised vendor, with a "
    "destruction certificate listing every batch and quantity.",
)
CNF_RECORDS_RETENTION = _agr(
    {"years": 5, "or_years_after_last_expiry": 1}, "retention", "Sch. 2 §2.8", 4,
    "Records kept for five years, or one year after the expiry of the last batch if later.",
)

# --- Part C. Schedule 4, Service levels (target, remedy) -------------------- #

SLA_DISPATCH_ON_TIME = _agr(
    {"target": 0.98, "within_hours": 24, "remedy": "2% of the month's handling fee"},
    "share of delivery documents", "Sch. 4", 4,
    "Delivery documents dispatched within 24 hours: target 98%.",
)
SLA_STOCK_ACCURACY = _agr(
    {"target": 0.995, "remedy": "stock difference charged at PTS"},
    "share of packs matching ERP at batch level", "Sch. 4", 4,
    "Packs matching ERP at batch level in the quarterly count: target 99.5%.",
)
SLA_FEFO_COMPLIANCE = _agr(
    {"target": 1.00, "remedy": "root cause report within 7 days"},
    "share of picks matching WMS proposal", "Sch. 4", 4,
    "Picks matching the WMS proposal, no unlogged overrides: target 100%.",
)
SLA_CLAIM_VERIFICATION = _agr(
    {"target": 0.95, "within_working_days": 10, "remedy": "1% of the handling fee"},
    "share of claims", "Sch. 4", 4,
    "Claims verified within 10 working days of receipt: target 95%.",
)
SLA_TEMPERATURE_EXCURSIONS = _agr(
    {"target_unreported": 0, "remedy": "investigation report"},
    "hours outside storage condition", "Sch. 4", 4,
    "Hours outside the storage condition: 0 unreported.",
)

# Annexure: Agent quarterly self-assessment, Q1 FY27 (Apr-Jun 2026), as declared by
# each agent. Self-declared, not verified: FEFO "Yes" at CF-E01 is contradicted by
# dispatch data and voice note 6. Kept as reported for comparison with the data.
CNF_SELF_ASSESSMENT_Q1FY27 = _agr(
    {
        "CF-N01": {"dispatch_on_time": 0.986, "stock_accuracy": 0.997, "fefo_self_declared": True,
                   "claim_verification_on_time": 0.91,
                   "note": "Claim volumes high after the March scheme"},
        "CF-N02": {"dispatch_on_time": 0.979, "stock_accuracy": 0.996, "fefo_self_declared": True,
                   "claim_verification_on_time": 0.94,
                   "note": "Frequent short supply against orders; requested higher allocation in May"},
        "CF-E01": {"dispatch_on_time": 0.989, "stock_accuracy": 0.998, "fefo_self_declared": True,
                   "claim_verification_on_time": 0.82,
                   "note": "New WMS stabilised; storage near capacity, three extra pallet positions taken in June"},
        "CF-W01": {"dispatch_on_time": 0.991, "stock_accuracy": 0.997, "fefo_self_declared": True,
                   "claim_verification_on_time": 0.93, "note": "None"},
        "CF-S01": {"dispatch_on_time": 0.982, "stock_accuracy": 0.995, "fefo_self_declared": True,
                   "claim_verification_on_time": 0.89, "note": "Monsoon disruption to two dispatches"},
        "CF-S02": {"dispatch_on_time": 0.984, "stock_accuracy": 0.996, "fefo_self_declared": True,
                   "claim_verification_on_time": 0.90, "note": "None"},
    },
    "self-declared metrics", "Annexure, Q1 FY27 self-assessment", 4,
    "Agent quarterly self-assessment, Q1 FY27 (April to June 2026).",
)

# =========================================================================== #
# Data period (Doc 1, Company and channel overview, §5 p.3: the extracts cover
# "period 01-Apr-2024 to 30-Sep-2026")
# =========================================================================== #

DATA_START = date(2024, 4, 1)  # the first invoice in primary_sales

# =========================================================================== #
# Pilot settings (ours, not client policy; no page reference)
# =========================================================================== #

# Intake: whatever is typed or pasted must be 7 to 5,000 characters after trimming. Every
# input goes to the model, so the minimum is the shortest ID a user types on its own
# (STK0007, EML-017: 7 characters). The 30 sample emails are 55 to 395 characters with the
# subject line. Shorter: "message too short to process". Longer: "message too long; paste
# one email at a time".
INPUT_MIN_CHARS = 7
INPUT_MAX_CHARS = 5000

# Audit log: one JSON line per claim_check run. Never under data/. On Vercel only /tmp
# is writable and it is not kept between runs, so the record is also returned in the
# response. Override with the AUDIT_LOG_PATH environment variable.
AUDIT_LOG_PATH = os.getenv("AUDIT_LOG_PATH") or (
    "/tmp/claim_audit.jsonl" if os.getenv("VERCEL")
    else str(Path(__file__).resolve().parent / "logs" / "claim_audit.jsonl")
)
