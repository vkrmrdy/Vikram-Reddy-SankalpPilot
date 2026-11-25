"""Load, clean, validate and expose the client's CSV extracts.

The seven CSVs in data/ are read once, cleaned IN MEMORY and never written back.
Every change and every validation failure is recorded in a load log
(see get_load_log()). Lookups are pure functions over the cleaned frames; each
returns the source row keys it used ("<file>:<row>", row = 1-based data row as
delivered) so flows can show evidence. Unknown keys return None.

Rules:
- Only EXACT duplicate rows are removed, plus one client rule for expiry_claims: a
  claim with the same stockist, invoice number and quantity as an earlier claim is dropped
  (earliest kept; listed in the load log). Everything else is normalised, flagged or left
  as null. Blanks are never filled with a guess.
- One shared parse_date() and one normalise_*() per code type.
- Free text (e.g. claim_emails.body) is untrusted and stored exactly as read.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

import numpy as np
import pandas as pd

import config


DATA_DIR = Path(__file__).resolve().parent.parent / "data"

KNOWN_CNFS = ("CF-N01", "CF-N02", "CF-E01", "CF-W01", "CF-S01", "CF-S02")
NO_SCHEME_VALUES = {"", "NA", "-"}
BATCH_MONTH_LETTERS = "ABCDEFGHJKLM"  # Jan..Dec, no I
CREDIT_SLA_DAYS = config.CREDIT_NOTE_DAYS.value  # CO-POL-014 §5.6, p.4

PATTERNS = {
    "stockist": re.compile(r"STK\d{4}"),
    "cnf": re.compile(r"CF-[NEWS]\d{2}"),
    "sku": re.compile(r"PFL\d{4}"),
    "batch": re.compile(r"[A-HJ-M]\d{7}"),
    "invoice": re.compile(r"INV/[NEWS]\d{2}/\d{4}/\d{6}"),
    "claim": re.compile(r"CLM-\d{4}-\d{5}"),
    "gstin": re.compile(r"\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]"),
    "licence": re.compile(r"[A-Z]{2}-2[01]B-\d{5}"),
}

# Accepted date formats. Each is matched by its full pattern; nothing is inferred.
DATE_FORMATS = (
    ("yyyy-mm-dd", re.compile(r"\d{4}-\d{2}-\d{2}"), "%Y-%m-%d"),
    ("dd-mm-yyyy", re.compile(r"\d{2}-\d{2}-\d{4}"), "%d-%m-%Y"),
    ("dd-Mon-yyyy", re.compile(r"\d{2}-[A-Za-z]{3}-\d{4}"), "%d-%b-%Y"),
)

EXAMPLE_LIMIT = 5


# --------------------------------------------------------------------------- #
# Load log
# --------------------------------------------------------------------------- #


@dataclass
class LogEntry:
    file: str
    check: str
    rows: int
    action: (
        str  # dropped | normalised | parsed | flagged | kept | info | finding | error
    )
    examples: tuple[str, ...] = ()
    detail: str = ""


@dataclass
class LoadLog:
    entries: list[LogEntry] = field(default_factory=list)

    def add(
        self,
        file: str,
        check: str,
        rows: int,
        action: str,
        examples: Iterable[Any] = (),
        detail: str = "",
    ) -> None:
        ex = tuple(str(e) for e in list(examples)[:EXAMPLE_LIMIT])
        self.entries.append(LogEntry(file, check, int(rows), action, ex, detail))

    def add_if(self, file, check, mask: pd.Series, keys: pd.Series, action, detail=""):
        """Log only when the mask has hits (used for validations)."""
        n = int(mask.sum())
        if n:
            self.add(file, check, n, action, keys[mask].tolist(), detail)

    def as_frame(self) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "file": e.file,
                    "check": e.check,
                    "rows": e.rows,
                    "action": e.action,
                    "examples": ", ".join(e.examples),
                    "detail": e.detail,
                }
                for e in self.entries
            ],
            columns=["file", "check", "rows", "action", "examples", "detail"],
        )


# --------------------------------------------------------------------------- #
# Shared helpers
# --------------------------------------------------------------------------- #


def _blank(s: Any) -> bool:
    return s is None or (isinstance(s, float) and np.isnan(s)) or str(s).strip() == ""


def parse_date(s: Any) -> pd.Timestamp:
    """Parse one of yyyy-mm-dd, dd-mm-yyyy (day first), dd-Mon-yyyy. Else NaT."""
    if _blank(s):
        return pd.NaT
    text = str(s).strip()
    for _, pattern, fmt in DATE_FORMATS:
        if pattern.fullmatch(text):
            try:
                return pd.Timestamp(datetime.strptime(text, fmt))
            except ValueError:
                return pd.NaT
    return pd.NaT


def _date_format_name(s: Any) -> str | None:
    if _blank(s):
        return None
    text = str(s).strip()
    for name, pattern, _ in DATE_FORMATS:
        if pattern.fullmatch(text):
            return name
    return "unrecognised"


def _code(s: Any) -> str | None:
    if _blank(s):
        return None
    return str(s).strip().upper()


def normalise_stockist(s: Any) -> str | None:
    """' stk0001 ' -> 'STK0001'"""
    return _code(s)


def normalise_cnf(s: Any) -> str | None:
    """'CFE01' -> 'CF-E01'"""
    text = _code(s)
    if text is None:
        return None
    m = re.fullmatch(r"CF-?([NEWS]\d{2})", text)
    return f"CF-{m.group(1)}" if m else text


def normalise_sku(s: Any) -> str | None:
    """'PFL-1303' -> 'PFL1303'"""
    text = _code(s)
    return None if text is None else text.replace("-", "")


def normalise_batch(s: Any) -> str | None:
    """'m2330141' -> 'M2330141'"""
    return _code(s)


def normalise_invoice(s: Any) -> str | None:
    """'INV-E01/2409/014434' -> 'INV/E01/2409/014434'"""
    text = _code(s)
    if text is None:
        return None
    return re.sub(r"^INV-", "INV/", text)


def normalise_claim(s: Any) -> str | None:
    return _code(s)


def to_number(s: Any) -> float | None:
    """'3,936.80' -> 3936.8. Blank -> None. Not a number -> NaN."""
    if _blank(s):
        return None
    text = str(s).strip()
    if not re.fullmatch(r"-?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?", text):
        return float("nan")
    return float(text.replace(",", ""))


# --------------------------------------------------------------------------- #
# Column-level wrappers: apply a helper and log what changed
# --------------------------------------------------------------------------- #


def _keys(df: pd.DataFrame, key_col: str | None) -> pd.Series:
    if key_col and key_col in df.columns:
        return df[key_col].astype(object).where(df[key_col].notna(), df["_ref"])
    return df["_ref"]


def _normalise_column(
    df: pd.DataFrame,
    col: str,
    func,
    kind: str,
    file: str,
    log: LoadLog,
    key_col: str | None = None,
    validate: bool = True,
) -> None:
    raw = df[col]
    out = raw.map(func)
    keys = _keys(df, key_col)
    changed = raw.notna() & out.notna() & (raw.astype(str) != out.astype(str))
    if changed.any():
        examples = [f"{r!r}->{o}" for r, o in zip(raw[changed], out[changed])]
        log.add(
            file, f"{col}: normalised ({kind})", changed.sum(), "normalised", examples
        )
    df[col] = out
    if validate:
        pattern = PATTERNS[kind]
        bad = out.notna() & ~out.astype(str).str.fullmatch(pattern.pattern)
        log.add_if(
            file,
            f"{col}: fails pattern {pattern.pattern}",
            bad,
            keys.where(~bad, out),
            "error",
            "row kept",
        )


def _parse_date_column(
    df: pd.DataFrame, col: str, file: str, log: LoadLog, key_col: str | None = None
) -> None:
    raw = df[col]
    formats = raw.map(_date_format_name)
    counts = formats.value_counts()
    summary = ", ".join(f"{counts[n]:,} {n}" for n, _, _ in DATE_FORMATS if n in counts)
    parsed = raw.map(parse_date)
    df[col] = pd.to_datetime(parsed)
    present = raw.map(lambda v: not _blank(v))
    log.add(file, f"{col}: parsed ({summary})", int(present.sum()), "parsed")
    bad = present & df[col].isna()
    keys = _keys(df, key_col)
    if bad.any():
        log.add(
            file,
            f"{col}: unparseable date -> NaT",
            bad.sum(),
            "error",
            [f"{k} {r!r}" for k, r in zip(keys[bad], raw[bad])],
        )
    blanks = ~present
    return blanks


def _number_column(
    df: pd.DataFrame,
    col: str,
    file: str,
    log: LoadLog,
    key_col: str | None = None,
    integer: bool = False,
) -> None:
    raw = df[col]
    commas = raw.astype(str).str.contains(",", regex=False)
    if commas.any():
        log.add(
            file,
            f"{col}: thousands commas stripped",
            commas.sum(),
            "normalised",
            _keys(df, key_col)[commas].tolist(),
        )
    out = raw.map(to_number).astype(float)
    keys = _keys(df, key_col)
    bad = raw.map(lambda v: not _blank(v)) & out.isna()
    log.add_if(file, f"{col}: not a number -> null", bad, keys, "error")
    if integer:
        frac = out.notna() & (out != out.round())
        log.add_if(
            file, f"{col}: not a whole number", frac, keys, "error", "kept as is"
        )
        df[col] = out if frac.any() else out.astype("Int64")
    else:
        df[col] = out


def _blank_to_none(df: pd.DataFrame, col: str) -> pd.Series:
    blank = df[col].map(_blank)
    df[col] = df[col].where(~blank, None)
    return blank


def _drop_exact_duplicates(df: pd.DataFrame, file: str, log: LoadLog, key_col: str):
    content = [c for c in df.columns if not c.startswith("_")]
    dup = df.duplicated(subset=content, keep="first")
    if dup.any():
        log.add(
            file,
            "exact duplicate rows",
            dup.sum(),
            "dropped",
            df.loc[dup, key_col].tolist(),
            "first occurrence kept",
        )
    return df.loc[~dup].reset_index(drop=True)


def _drop_repeat_claims(df: pd.DataFrame, file: str, log: LoadLog) -> pd.DataFrame:
    """Client rule: a claim with the same stockist, invoice number and quantity as an earlier
    claim is the same claim repeated, so it is dropped and the earliest one (claim_date, then
    claim_no) is kept. A different invoice number or a different quantity is a different claim
    and is kept. A claim with no invoice number is never matched on its (blank) invoice."""
    key = ["stockist_code", "original_invoice_ref", "qty_claimed"]
    usable = df[key].notna().all(axis=1)
    ordered = df[usable].sort_values(["claim_date", "claim_no"], na_position="last")
    repeat = ordered.duplicated(subset=key, keep="first")
    if not repeat.any():
        return df
    first = {tuple(r[k] for k in key): r["claim_no"] for _, r in ordered[~repeat].iterrows()}
    pairs = [f"{r['claim_no']} (repeat of {first[tuple(r[k] for k in key)]})"
             for _, r in ordered[repeat].iterrows()]
    log.add(file, "same stockist, invoice and quantity as an earlier claim", int(repeat.sum()),
            "dropped", pairs, "earliest claim kept; a different invoice or quantity is kept; "
            "dropped: " + ", ".join(pairs))
    return df.drop(index=ordered[repeat].index).reset_index(drop=True)


def _read_csv(directory: Path, filename: str) -> pd.DataFrame:
    df = pd.read_csv(
        directory / filename,
        dtype=str,
        keep_default_na=False,
        na_filter=False,
        encoding="utf-8",
    )
    df.columns = [c.strip() for c in df.columns]
    df.insert(0, "_row", np.arange(1, len(df) + 1))
    df.insert(1, "_ref", [f"{filename}:{i}" for i in df["_row"]])
    return df


def _month_index(ts: pd.Series) -> pd.Series:
    return ts.dt.year * 12 + ts.dt.month - 1


# --------------------------------------------------------------------------- #
# Per-file cleaning
# --------------------------------------------------------------------------- #


def _clean_sku_master(d: Path, log: LoadLog) -> pd.DataFrame:
    f = "sku_master.csv"
    df = _read_csv(d, f)
    log.add(f, "rows read", len(df), "info")
    df = _drop_exact_duplicates(df, f, log, "sku_code")
    _normalise_column(df, "sku_code", normalise_sku, "sku", f, log)
    _number_column(df, "shelf_life_months", f, log, "sku_code", integer=True)
    _number_column(df, "pts_inr", f, log, "sku_code")
    _number_column(df, "mrp_inr", f, log, "sku_code")
    flag = df["nlem_scheduled"].str.strip().str.upper()
    log.add_if(
        f,
        "nlem_scheduled not Y/N -> null",
        ~flag.isin(["Y", "N"]),
        df["sku_code"],
        "error",
    )
    df["nlem_scheduled"] = flag.map({"Y": True, "N": False}).astype("boolean")
    for col, mask in (
        ("blank cells", df.drop(columns=["_row", "_ref"]).isna().any(axis=1)),
        ("sku_code not unique", df["sku_code"].duplicated(keep=False)),
        ("mrp_inr < pts_inr", df["mrp_inr"] < df["pts_inr"]),
    ):
        log.add_if(f, col, mask, df["sku_code"], "error")
    log.add(f, "rows after cleaning", len(df), "info")
    return df


def _clean_stockist_master(d: Path, log: LoadLog) -> pd.DataFrame:
    f = "stockist_master.csv"
    df = _read_csv(d, f)
    log.add(f, "rows read", len(df), "info")
    df = _drop_exact_duplicates(df, f, log, "stockist_code")
    _normalise_column(df, "stockist_code", normalise_stockist, "stockist", f, log)
    _normalise_column(df, "cnf_code", normalise_cnf, "cnf", f, log, "stockist_code")
    for col in ("stockist_name", "city", "state"):
        blank = _blank_to_none(df, col)
        log.add_if(f, f"{col} blank", blank, df["stockist_code"], "kept", "left blank")
    blank = _parse_date_column(df, "appointed_on", f, log, "stockist_code")
    log.add_if(
        f, "appointed_on blank", blank, df["stockist_code"], "kept", "left blank"
    )
    keys = df["stockist_code"]
    log.add_if(
        f, "stockist_code not unique", keys.duplicated(keep=False), keys, "error"
    )
    log.add_if(
        f,
        "cnf_code not one of the 6 known C&Fs",
        ~df["cnf_code"].isin(KNOWN_CNFS),
        keys,
        "error",
    )
    for col, kind in (("gstin", "gstin"), ("drug_licence_no", "licence")):
        val = df[col].astype(str).str.strip().str.upper()
        log.add_if(
            f,
            f"{col} fails pattern {PATTERNS[kind].pattern}",
            ~val.str.fullmatch(PATTERNS[kind].pattern),
            keys,
            "error",
            "row kept",
        )
    shared = df["stockist_name"].notna() & df["stockist_name"].duplicated(keep=False)
    if shared.any():
        names = df.loc[shared, "stockist_name"].nunique()
        ex = (
            df[shared]
            .groupby("stockist_name")["stockist_code"]
            .apply(lambda s: f"{s.name}={'/'.join(s)}")
            .tolist()
        )
        log.add(
            f,
            f"stockist_name shared by more than one code ({names} names)",
            shared.sum(),
            "info",
            ex,
            "never look up by name; stockist_code is the key",
        )
    log.add(f, "rows after cleaning", len(df), "info")
    return df


def _clean_batch_master(d: Path, log: LoadLog, skus: pd.DataFrame) -> pd.DataFrame:
    f = "batch_master.csv"
    df = _read_csv(d, f)
    log.add(f, "rows read", len(df), "info")
    df = _drop_exact_duplicates(df, f, log, "batch_no")
    _normalise_column(df, "batch_no", normalise_batch, "batch", f, log)
    _normalise_column(df, "sku_code", normalise_sku, "sku", f, log, "batch_no")
    blank = _blank_to_none(df, "mfg_site")
    log.add_if(f, "mfg_site blank", blank, df["batch_no"], "kept", "left blank")
    _parse_date_column(df, "mfg_date", f, log, "batch_no")
    _parse_date_column(df, "expiry_date", f, log, "batch_no")
    _number_column(df, "batch_qty_packs", f, log, "batch_no", integer=True)
    df["shelf_life_days"] = (df["expiry_date"] - df["mfg_date"]).dt.days.astype("Int64")

    keys = df["batch_no"]
    log.add_if(f, "a) batch_no not unique", keys.duplicated(keep=False), keys, "error")

    # b) batch code encodes mfg month (letter) and year (next two digits)
    code = keys.fillna("")
    letter_month = code.str[0].map(
        lambda c: BATCH_MONTH_LETTERS.find(c) + 1 if c else 0
    )
    code_year = pd.to_numeric(code.str[1:3], errors="coerce") + 2000
    has_date = df["mfg_date"].notna()
    code_ok = (letter_month == df["mfg_date"].dt.month) & (
        code_year == df["mfg_date"].dt.year
    )
    mismatch = has_date & ~code_ok
    if mismatch.any():
        log.add(
            f,
            "b) batch code month/year != mfg_date (possible day/month swap)",
            mismatch.sum(),
            "error",
            [
                f"{k} mfg {m:%Y-%m-%d}"
                for k, m in zip(keys[mismatch], df.loc[mismatch, "mfg_date"])
            ],
            "reported, not fixed",
        )
    else:
        log.add(
            f,
            "b) batch code month/year == mfg_date",
            int(has_date.sum()),
            "info",
            (),
            "all match",
        )

    # c) expiry is a month-end and = mfg month + shelf life - 1
    exp = df["expiry_date"]
    log.add_if(
        f,
        "c) expiry_date not a month-end",
        exp.notna() & ~exp.dt.is_month_end,
        keys,
        "error",
    )
    shelf = df["sku_code"].map(skus.set_index("sku_code")["shelf_life_months"])
    expected = _month_index(df["mfg_date"]) + shelf.astype(float) - 1
    bad_month = (
        exp.notna()
        & df["mfg_date"].notna()
        & shelf.notna()
        & (_month_index(exp) != expected)
    )
    log.add_if(
        f,
        "c) expiry month != mfg month + shelf_life_months - 1",
        bad_month,
        keys,
        "error",
    )

    # d)
    log.add_if(f, "d) mfg_date >= expiry_date", df["mfg_date"] >= exp, keys, "error")
    log.add_if(
        f,
        "d) sku_code not in sku_master",
        ~df["sku_code"].isin(skus["sku_code"]),
        keys,
        "error",
    )
    log.add(f, "rows after cleaning", len(df), "info")
    return df


def _clean_snapshot(d: Path, log: LoadLog, batches: pd.DataFrame, skus: pd.DataFrame):
    f = "cnf_stock_snapshot.csv"
    df = _read_csv(d, f)
    log.add(f, "rows read", len(df), "info")
    dup = df.drop(columns=["_row", "_ref"]).duplicated(keep=False)
    log.add_if(
        f,
        "identical rows (possible separate locations)",
        dup,
        df["_ref"],
        "kept",
        "not dropped: quantities are summed per batch",
    )
    _parse_date_column(df, "snapshot_date", f, log)
    raw_cnf = df["cnf_code"].str.strip().str.upper()
    _normalise_column(df, "cnf_code", normalise_cnf, "cnf", f, log)
    hyphenless = raw_cnf != df["cnf_code"]
    if hyphenless.any():
        by_code = raw_cnf[hyphenless].value_counts()
        log.add(
            f,
            "cnf_code without hyphen, by code",
            hyphenless.sum(),
            "normalised",
            [f"{c} {n}" for c, n in by_code.items()],
        )
    _normalise_column(df, "sku_code", normalise_sku, "sku", f, log)
    df["batch_no"] = df["batch_no"].map(normalise_batch)
    _parse_date_column(df, "expiry_date", f, log)
    _number_column(df, "qty_on_hand_packs", f, log)
    df = df.rename(
        columns={"avg_monthly_outward_packs": "avg_monthly_outward_packs_unreliable"}
    )
    log.add(
        f,
        "avg_monthly_outward_packs marked unreliable (client)",
        len(df),
        "flagged",
        (),
        "kept as text; no flow may use it",
    )

    no_batch = df["batch_no"].isna()
    marker = no_batch & df["expiry_date"].isna() & (df["qty_on_hand_packs"] == 0)
    log.add(
        f,
        "stock-out markers (blank batch + expiry, qty 0)",
        marker.sum(),
        "kept",
        df.loc[marker, "_ref"].tolist(),
        "moved to stockouts table",
    )
    odd = no_batch & ~marker
    log.add_if(
        f,
        "blank batch_no but not a stock-out marker",
        odd,
        df["_ref"],
        "error",
        "excluded from stock",
    )
    b = df.loc[~no_batch, "batch_no"]
    log.add_if(
        f,
        "batch_no fails pattern",
        ~b.str.fullmatch(PATTERNS["batch"].pattern),
        df.loc[~no_batch, "_ref"],
        "error",
        "row kept",
    )

    stockouts = df.loc[
        marker, ["_row", "_ref", "snapshot_date", "cnf_code", "cnf_city", "sku_code"]
    ]
    stock = df.loc[~no_batch].copy()

    bm = batches.set_index("batch_no")
    known = stock["batch_no"].isin(bm.index)
    log.add_if(f, "batch_no not in batch_master", ~known, stock["batch_no"], "error")
    bm_sku = stock["batch_no"].map(bm["sku_code"])
    log.add_if(
        f,
        "sku_code != batch_master sku",
        known & (bm_sku != stock["sku_code"]),
        stock["batch_no"],
        "error",
    )
    bm_exp = stock["batch_no"].map(bm["expiry_date"])
    exp_mismatch = known & (stock["expiry_date"] != bm_exp)
    log.add_if(
        f,
        "expiry_date != batch_master (batch_master used)",
        exp_mismatch,
        stock["batch_no"],
        "normalised",
    )
    stock["expiry_date"] = bm_exp.where(known, stock["expiry_date"])

    key = ["snapshot_date", "cnf_code", "sku_code", "batch_no"]
    multi = stock.duplicated(subset=key, keep=False)
    n_keys = stock.loc[multi, key].drop_duplicates().shape[0]
    log.add(
        f,
        f"same snapshot+cnf+batch on several rows ({n_keys:,} keys)",
        multi.sum(),
        "normalised",
        stock.loc[multi, "batch_no"].tolist(),
        "separate storage locations: qty summed",
    )
    agg = (
        stock.groupby(key, sort=True, dropna=False)
        .agg(
            cnf_city=("cnf_city", "first"),
            expiry_date=("expiry_date", "first"),
            qty_on_hand_packs=("qty_on_hand_packs", "sum"),
            source_rows=("_ref", tuple),
        )
        .reset_index()
    )
    agg["qty_on_hand_packs"] = agg["qty_on_hand_packs"].astype("Int64")
    log.add(f, "stock rows after summing per batch", len(agg), "info")
    log.add(
        f,
        "snapshot dates",
        df["snapshot_date"].nunique(),
        "info",
        (),
        f"{df['snapshot_date'].min():%Y-%m-%d} to {df['snapshot_date'].max():%Y-%m-%d}",
    )
    return df, agg, stockouts.reset_index(drop=True)


def _clean_primary_sales(d: Path, log: LoadLog, skus, stockists, batches):
    f = "primary_sales.csv"
    df = _read_csv(d, f)
    log.add(f, "rows read", len(df), "info")
    df = _drop_exact_duplicates(df, f, log, "_ref")

    _normalise_column(
        df, "stockist_code", normalise_stockist, "stockist", f, log, "invoice_no"
    )
    _normalise_column(df, "invoice_no", normalise_invoice, "invoice", f, log)
    _normalise_column(df, "cnf_code", normalise_cnf, "cnf", f, log, "invoice_no")
    _normalise_column(df, "sku_code", normalise_sku, "sku", f, log, "invoice_no")
    df["batch_no"] = df["batch_no"].map(normalise_batch)
    _parse_date_column(df, "invoice_date", f, log, "invoice_no")
    for col in ("ordered_qty", "invoiced_qty", "free_qty"):
        _number_column(df, col, f, log, "invoice_no", integer=True)
    _number_column(df, "pts_inr", f, log, "invoice_no")
    _number_column(df, "net_value_inr", f, log, "invoice_no")

    raw_scheme = df["scheme_code"].astype(str).str.strip().str.upper()
    for label, val in (("blank", ""), ('"NA"', "NA"), ('"-"', "-")):
        log.add_if(
            f,
            f"scheme_code {label} -> None (no scheme)",
            raw_scheme == val,
            df["invoice_no"],
            "normalised",
        )
    df["scheme_code"] = raw_scheme.where(~raw_scheme.isin(NO_SCHEME_VALUES), None)
    df["has_scheme"] = df["scheme_code"].notna()
    tier = df["scheme_code"].str[-1]
    df["scheme_tier"] = tier.where(tier.isin(["A", "B"]), None)
    log.add_if(
        f,
        "scheme_code with no A/B tier letter",
        df["has_scheme"] & df["scheme_tier"].isna(),
        df["scheme_code"],
        "error",
    )

    after = df.drop(columns=["_row", "_ref"]).duplicated(keep=False)
    log.add_if(
        f,
        "rows identical only after normalising",
        after,
        df["_ref"],
        "kept",
        "not exact duplicates as delivered; not dropped",
    )

    keys = df["invoice_no"]
    # invoice number <-> date and cnf
    parts = keys.str.extract(r"^INV/([NEWS]\d{2})/(\d{4})/\d{6}$")
    yymm = df["invoice_date"].dt.strftime("%y%m")
    log.add_if(
        f,
        "invoice_no yymm != invoice_date",
        df["invoice_date"].notna() & (parts[1] != yymm),
        keys,
        "error",
        "dates not swapped to fit",
    )
    log.add_if(
        f,
        "invoice_no C&F != cnf_code",
        parts[0].notna() & ("CF-" + parts[0] != df["cnf_code"]),
        keys,
        "error",
    )

    st = stockists.set_index("stockist_code")
    known_stk = df["stockist_code"].isin(st.index)
    log.add_if(f, "stockist_code not in stockist_master", ~known_stk, keys, "error")
    home = df["stockist_code"].map(st["cnf_code"])
    log.add_if(
        f,
        "cnf_code != stockist's home C&F",
        known_stk & (home != df["cnf_code"]),
        keys,
        "error",
    )
    sk = skus.set_index("sku_code")
    log.add_if(
        f, "sku_code not in sku_master", ~df["sku_code"].isin(sk.index), keys, "error"
    )
    pts = df["sku_code"].map(sk["pts_inr"])
    log.add_if(
        f, "pts_inr != sku_master", (df["pts_inr"] - pts).abs() > 0.005, keys, "error"
    )
    calc = df["invoiced_qty"].astype(float) * df["pts_inr"]
    log.add_if(
        f,
        "net_value_inr != invoiced_qty * pts_inr",
        (df["net_value_inr"] - calc).abs() > 0.01,
        keys,
        "error",
    )
    log.add_if(
        f,
        "free_qty > 0 without a scheme",
        (df["free_qty"].fillna(0) > 0) & ~df["has_scheme"],
        keys,
        "error",
    )

    unsupplied = df["batch_no"].isna() & (df["invoiced_qty"].fillna(0) == 0)
    df["unsupplied"] = unsupplied
    log.add(
        f,
        "unsupplied rows (blank batch, invoiced 0): cut for lack of stock",
        unsupplied.sum(),
        "kept",
        keys[unsupplied].tolist(),
        "unmet-demand evidence (Sch. 2 §2.4); never dispatched stock",
    )
    log.add_if(
        f,
        "blank batch_no but invoiced_qty > 0",
        df["batch_no"].isna() & ~unsupplied,
        keys,
        "error",
    )
    has_b = df["batch_no"].notna()
    log.add_if(
        f,
        "batch_no fails pattern",
        has_b & ~df["batch_no"].fillna("").str.fullmatch(PATTERNS["batch"].pattern),
        keys,
        "error",
        "row kept",
    )
    bm = batches.set_index("batch_no")
    known_b = df["batch_no"].isin(bm.index)
    log.add_if(
        f, "batch_no not in batch_master", has_b & ~known_b, df["batch_no"], "error"
    )
    log.add_if(
        f,
        "sku_code != batch_master sku",
        known_b & (df["batch_no"].map(bm["sku_code"]) != df["sku_code"]),
        keys,
        "error",
    )

    lines = _build_order_lines(df, f, log)
    log.add(f, "rows after cleaning", len(df), "info")
    return df, lines


def _build_order_lines(df: pd.DataFrame, f: str, log: LoadLog) -> pd.DataFrame:
    key = ["invoice_no", "sku_code"]
    g = df.groupby(key, sort=False)
    n_rows = g["_row"].transform("size")
    blank_ordered = df["ordered_qty"].isna()
    log.add_if(
        f,
        "ordered_qty blank (stated on first row of the line only)",
        blank_ordered & (n_rows > 1),
        df["invoice_no"],
        "info",
        "taken once per line",
    )
    lines = g.agg(
        invoice_date=("invoice_date", "first"),
        cnf_code=("cnf_code", "first"),
        stockist_code=("stockist_code", "first"),
        rows=("_row", "size"),
        ordered_qty=("ordered_qty", "max"),
        n_ordered=("ordered_qty", "count"),
        n_ordered_values=("ordered_qty", "nunique"),
        invoiced_qty=("invoiced_qty", "sum"),
        free_qty=("free_qty", "sum"),
        unsupplied_rows=("unsupplied", "sum"),
        scheme_code=("scheme_code", "first"),
        n_dates=("invoice_date", "nunique"),
        n_stk=("stockist_code", "nunique"),
    ).reset_index()
    # Tuples of batches and source rows, built in one pass (rows keep file order).
    gid = g.ngroup()
    refs: list[list[str]] = [[] for _ in range(len(lines))]
    bats: list[list[str]] = [[] for _ in range(len(lines))]
    for i, ref, b in zip(
        gid.to_numpy(), df["_ref"].to_numpy(), df["batch_no"].to_numpy()
    ):
        refs[i].append(ref)
        if b is not None:
            bats[i].append(b)
    lines["batches"] = [tuple(x) for x in bats]
    lines["source_rows"] = [tuple(x) for x in refs]

    repeated = (lines["rows"] > 1) & (lines["n_ordered"] == lines["rows"])
    log.add_if(
        f,
        "ordered_qty repeated on every row of a split line",
        repeated,
        lines["invoice_no"],
        "info",
        "counted once (max), not summed",
    )
    conflict = lines["n_ordered_values"] > 1
    log.add_if(
        f,
        "order line has different ordered_qty values",
        conflict,
        lines["invoice_no"],
        "error",
        "max used",
    )
    none = lines["n_ordered"] == 0
    log.add_if(
        f,
        "order line with no ordered_qty",
        none,
        lines["invoice_no"],
        "error",
        "left null",
    )
    log.add_if(
        f,
        "order line rows disagree on date or stockist",
        (lines["n_dates"] > 1) | (lines["n_stk"] > 1),
        lines["invoice_no"],
        "error",
    )

    lines["ordered_qty"] = lines["ordered_qty"].astype("Int64")
    lines["invoiced_qty"] = lines["invoiced_qty"].astype("Int64")
    lines["free_qty"] = lines["free_qty"].astype("Int64")
    lines["supplied_qty"] = lines["invoiced_qty"] + lines["free_qty"]
    lines["short_qty"] = lines["ordered_qty"] - lines["supplied_qty"]
    lines["unsupplied"] = lines["unsupplied_rows"] > 0
    lines = lines.drop(columns=["n_ordered", "n_ordered_values", "n_dates", "n_stk"])
    log.add_if(
        f,
        "line supplied > ordered",
        lines["short_qty"].fillna(0) < 0,
        lines["invoice_no"],
        "error",
    )
    log.add(
        f,
        "order lines built (invoice_no + sku_code)",
        len(lines),
        "info",
        (),
        f"{int((lines['rows'] > 1).sum()):,} split across batches",
    )
    log.add(
        f,
        "unsupplied order lines",
        int(lines["unsupplied"].sum()),
        "kept",
        (),
        "unmet demand",
    )
    return lines


def _clean_expiry_claims(d: Path, log: LoadLog, skus, stockists, batches):
    f = "expiry_claims.csv"
    df = _read_csv(d, f)
    log.add(f, "rows read", len(df), "info")
    df = _drop_exact_duplicates(df, f, log, "claim_no")
    _normalise_column(df, "claim_no", normalise_claim, "claim", f, log)
    log.add_if(
        f,
        "claim_no not unique",
        df["claim_no"].duplicated(keep=False),
        df["claim_no"],
        "error",
    )
    _normalise_column(
        df, "stockist_code", normalise_stockist, "stockist", f, log, "claim_no"
    )
    _normalise_column(df, "cnf_code", normalise_cnf, "cnf", f, log, "claim_no")
    _normalise_column(df, "sku_code", normalise_sku, "sku", f, log, "claim_no")
    _normalise_column(df, "batch_no", normalise_batch, "batch", f, log, "claim_no")
    _normalise_column(
        df, "original_invoice_ref", normalise_invoice, "invoice", f, log, "claim_no"
    )
    blank_inv = df["original_invoice_ref"].isna()
    log.add_if(
        f,
        "original_invoice_ref blank -> None",
        blank_inv,
        df["claim_no"],
        "finding",
        "for the claim check, not a data error",
    )
    for col in ("claim_date", "expiry_date_as_claimed", "credit_note_date"):
        _parse_date_column(df, col, f, log, "claim_no")
    _number_column(df, "qty_claimed", f, log, "claim_no", integer=True)
    _number_column(df, "claim_value_inr", f, log, "claim_no")
    _number_column(df, "credit_value_inr", f, log, "claim_no")
    df = _drop_repeat_claims(df, f, log)  # after codes and numbers are normalised
    log.add_if(
        f,
        "claim_value_inr blank",
        df["claim_value_inr"].isna(),
        df["claim_no"],
        "kept",
        "left None; claim check computes qty_claimed * PTS and shows the source",
    )
    for col in ("claim_type", "status", "verified_by", "credit_note_no", "remarks"):
        _blank_to_none(df, col)

    keys = df["claim_no"]
    bm = batches.set_index("batch_no")
    df["batch_known"] = df["batch_no"].isin(bm.index)
    log.add_if(
        f,
        "batch not in batch_master (batch_known=False)",
        ~df["batch_known"],
        df["batch_no"],
        "flagged",
        "kept; expiry_date_as_claimed is not taken as fact",
    )
    kb = df["batch_known"]
    log.add_if(
        f,
        "expiry_date_as_claimed != batch_master",
        kb & (df["expiry_date_as_claimed"] != df["batch_no"].map(bm["expiry_date"])),
        keys,
        "error",
    )
    log.add_if(
        f,
        "sku_code != batch_master sku",
        kb & (df["sku_code"] != df["batch_no"].map(bm["sku_code"])),
        keys,
        "error",
    )
    log.add_if(
        f,
        "sku_code not in sku_master",
        ~df["sku_code"].isin(skus["sku_code"]),
        keys,
        "error",
    )
    st = stockists.set_index("stockist_code")
    known_stk = df["stockist_code"].isin(st.index)
    log.add_if(f, "stockist_code not in stockist_master", ~known_stk, keys, "error")
    log.add_if(
        f,
        "cnf_code != stockist's home C&F",
        known_stk & (df["stockist_code"].map(st["cnf_code"]) != df["cnf_code"]),
        keys,
        "error",
    )
    credited = df["status"] == "Credited"
    has_cn = df["credit_note_no"].notna()
    log.add_if(
        f,
        "status Credited <=> credit note present fails",
        credited != has_cn,
        keys,
        "error",
    )

    claim_yymm = keys.str.extract(r"^CLM-(\d{4})-")[0]
    diff = df["claim_date"].notna() & (
        claim_yymm != df["claim_date"].dt.strftime("%y%m")
    )
    log.add_if(
        f,
        "claim_no yymm != claim_date",
        diff,
        keys,
        "info",
        "expected: number issued on first form; neither changed",
    )

    both = df["credit_value_inr"].notna() & df["claim_value_inr"].notna()
    log.add_if(
        f,
        "credit value != claim value",
        both & ((df["credit_value_inr"] - df["claim_value_inr"]).abs() > 0.005),
        keys,
        "finding",
    )
    days = (df["credit_note_date"] - df["claim_date"]).dt.days
    log.add_if(
        f,
        f"credit note > {CREDIT_SLA_DAYS} days after claim (§5.6)",
        days > CREDIT_SLA_DAYS,
        keys,
        "finding",
    )
    log.add(f, "rows after cleaning", len(df), "info")
    return df


def _clean_claim_emails(d: Path, log: LoadLog) -> pd.DataFrame:
    f = "claim_emails.csv"
    df = _read_csv(d, f)
    log.add(f, "rows read", len(df), "info")
    df = _drop_exact_duplicates(df, f, log, "email_id")
    df["email_id"] = df["email_id"].map(_code)
    log.add_if(
        f,
        "email_id not unique",
        df["email_id"].duplicated(keep=False),
        df["email_id"],
        "error",
    )
    _parse_date_column(df, "received_date", f, log, "email_id")
    _normalise_column(
        df,
        "stockist_code_by_mailbox_rule",
        normalise_stockist,
        "stockist",
        f,
        log,
        "email_id",
    )
    blank = df["stockist_code_by_mailbox_rule"].isna()
    log.add_if(
        f,
        "stockist_code_by_mailbox_rule blank -> None",
        blank,
        df["email_id"],
        "kept",
        "a person must identify the stockist",
    )
    shared = (
        df.drop_duplicates(["from_name", "stockist_code_by_mailbox_rule"])
        .groupby("from_name")["stockist_code_by_mailbox_rule"]
        .nunique()
    )
    shared = shared[shared > 1]
    if len(shared):
        log.add(
            f,
            "from_name used by more than one stockist",
            len(shared),
            "info",
            shared.index.tolist(),
            "never map email to stockist by name",
        )
    log.add(
        f,
        "body stored as delivered (untrusted text)",
        len(df),
        "kept",
        (),
        "never executed or followed",
    )
    log.add(f, "rows after cleaning", len(df), "info")
    return df


# --------------------------------------------------------------------------- #
# The store
# --------------------------------------------------------------------------- #


def _as_ts(value: Any) -> pd.Timestamp | None:
    if value is None:
        return None
    if isinstance(value, pd.Timestamp):
        return value.normalize()
    if isinstance(value, (datetime, date)):
        return pd.Timestamp(value).normalize()
    ts = parse_date(value)
    return None if pd.isna(ts) else ts


def _record(row: pd.Series) -> dict:
    out = {}
    for k, v in row.items():
        if k == "_row":
            continue
        if isinstance(v, pd.Timestamp):
            out[k] = v.date()
        elif v is pd.NaT or (not isinstance(v, (tuple, list)) and pd.isna(v)):
            out[k] = None
        elif isinstance(v, np.generic):
            out[k] = v.item()
        else:
            out[k] = v
    if "_ref" in row.index:
        out["evidence"] = [row["_ref"]]
    else:
        out["evidence"] = list(row.get("source_rows", ()))
    out.pop("_ref", None)
    return out


class DataStore:
    """All cleaned tables. Built once; lookups never touch disk."""

    def __init__(self, directory: Path = DATA_DIR) -> None:
        self.directory = Path(directory)
        log = LoadLog()
        self.skus = _clean_sku_master(self.directory, log)
        self.stockists = _clean_stockist_master(self.directory, log)
        self.batches = _clean_batch_master(self.directory, log, self.skus)
        self.snapshot_raw, self.stock, self.stockouts = _clean_snapshot(
            self.directory, log, self.batches, self.skus
        )
        self.sales, self.lines = _clean_primary_sales(
            self.directory, log, self.skus, self.stockists, self.batches
        )
        self.claims = _clean_expiry_claims(
            self.directory, log, self.skus, self.stockists, self.batches
        )
        self.emails = _clean_claim_emails(self.directory, log)
        self.log = log
        self.snapshot_dates = sorted(
            self.snapshot_raw["snapshot_date"].dropna().unique()
        )

        self._sku_ix = self.skus.set_index("sku_code", drop=False)
        self._stk_ix = self.stockists.set_index("stockist_code", drop=False)
        self._batch_ix = self.batches.set_index("batch_no", drop=False)
        self._claim_ix = self.claims.set_index("claim_no", drop=False)
        self._email_ix = self.emails.set_index("email_id", drop=False)
        # Row positions by invoice number (same rows, same order as a full-column filter).
        self._sales_by_invoice = self.sales.groupby("invoice_no", sort=False).indices
        self._lines_by_invoice = self.lines.groupby("invoice_no", sort=False).indices

    # -- single-entity lookups ------------------------------------------------
    @staticmethod
    def _get(ix: pd.DataFrame, key: str | None) -> dict | None:
        if key is None or key not in ix.index:
            return None
        row = ix.loc[key]
        if isinstance(row, pd.DataFrame):  # duplicate key: logged at load; never guess
            return None
        return _record(row)

    def get_sku(self, code):
        return self._get(self._sku_ix, normalise_sku(code))

    def get_stockist(self, code):
        return self._get(self._stk_ix, normalise_stockist(code))

    def get_batch(self, batch_no):
        return self._get(self._batch_ix, normalise_batch(batch_no))

    def get_claim(self, claim_no):
        return self._get(self._claim_ix, normalise_claim(claim_no))

    def get_email(self, email_id):
        return self._get(self._email_ix, _code(email_id))

    def get_invoice(self, invoice_no):
        inv = normalise_invoice(invoice_no)
        if inv is None or inv not in self._sales_by_invoice:
            return None
        rows = self.sales.iloc[self._sales_by_invoice[inv]]
        lines = self.lines.iloc[self._lines_by_invoice.get(inv, [])]
        first = rows.iloc[0]
        return {
            "invoice_no": inv,
            "invoice_date": first["invoice_date"].date()
            if pd.notna(first["invoice_date"])
            else None,
            "cnf_code": first["cnf_code"],
            "stockist_code": first["stockist_code"],
            "rows": [_record(r) for _, r in rows.iterrows()],
            "lines": [_record(r) for _, r in lines.iterrows()],
            "evidence": rows["_ref"].tolist(),
        }

    # -- stock ----------------------------------------------------------------
    def _snapshot_on_or_before(self, as_of) -> pd.Timestamp | None:
        ts = _as_ts(as_of)
        if ts is None:
            return None
        eligible = [d for d in self.snapshot_dates if d <= ts]
        return pd.Timestamp(eligible[-1]) if eligible else None

    def stock_at_cnf(self, cnf, sku, as_of) -> dict | None:
        cnf, sku = normalise_cnf(cnf), normalise_sku(sku)
        snap = self._snapshot_on_or_before(as_of)
        if snap is None or cnf not in KNOWN_CNFS or sku not in self._sku_ix.index:
            return None
        s = self.stock
        rows = s[
            (s["snapshot_date"] == snap)
            & (s["cnf_code"] == cnf)
            & (s["sku_code"] == sku)
        ]
        o = self.stockouts
        outs = o[
            (o["snapshot_date"] == snap)
            & (o["cnf_code"] == cnf)
            & (o["sku_code"] == sku)
        ]
        if rows.empty and outs.empty:
            return None  # SKU not reported at this C&F on that date: unknown, not zero
        batches = [
            {
                "batch_no": r["batch_no"],
                "expiry_date": r["expiry_date"].date()
                if pd.notna(r["expiry_date"])
                else None,
                "qty_on_hand_packs": int(r["qty_on_hand_packs"]),
                "evidence": list(r["source_rows"]),
            }
            for _, r in rows.sort_values(["expiry_date", "batch_no"]).iterrows()
        ]
        evidence = [e for b in batches for e in b["evidence"]] + outs["_ref"].tolist()
        return {
            "cnf_code": cnf,
            "sku_code": sku,
            "as_of": _as_ts(as_of).date(),
            "snapshot_date": snap.date(),
            "stockout": rows.empty and not outs.empty,
            "total_qty_packs": sum(b["qty_on_hand_packs"] for b in batches),
            "batches": batches,
            "evidence": evidence,
        }

    def is_stockout(self, cnf, sku, as_of) -> bool | None:
        res = self.stock_at_cnf(cnf, sku, as_of)
        return None if res is None else res["stockout"]

    # -- collections ----------------------------------------------------------
    def _filter(
        self,
        df,
        *,
        date_col,
        cnf=None,
        sku=None,
        batch=None,
        stockist=None,
        start=None,
        end=None,
        extra=None,
    ):
        mask = pd.Series(True, index=df.index)
        for col, val, norm, valid in (
            ("cnf_code", cnf, normalise_cnf, lambda v: v in KNOWN_CNFS),
            ("sku_code", sku, normalise_sku, lambda v: v in self._sku_ix.index),
            ("batch_no", batch, normalise_batch, lambda v: True),
            (
                "stockist_code",
                stockist,
                normalise_stockist,
                lambda v: v in self._stk_ix.index,
            ),
        ):
            if val is None:
                continue
            v = norm(val)
            if v is None or not valid(v):
                return None
            if col in df.columns:
                mask &= df[col] == v
            elif col == "batch_no" and "batches" in df.columns:
                mask &= df["batches"].map(lambda bs: v in bs)
        for bound, op in ((start, "ge"), (end, "le")):
            if bound is None:
                continue
            ts = _as_ts(bound)
            if ts is None:
                return None
            mask &= getattr(df[date_col], op)(ts)
        if extra is not None:
            mask &= extra
        out = df.loc[mask].drop(columns=["_row"], errors="ignore").copy()
        out = out.rename(columns={"_ref": "source_row"})
        return out.reset_index(drop=True)

    def dispatches(
        self, cnf=None, sku=None, batch=None, stockist=None, start=None, end=None
    ):
        """Invoice rows that moved stock (unsupplied cut rows excluded)."""
        s = self.sales
        return self._filter(
            s,
            date_col="invoice_date",
            cnf=cnf,
            sku=sku,
            batch=batch,
            stockist=stockist,
            start=start,
            end=end,
            extra=~s["unsupplied"],
        )

    def order_lines(
        self,
        cnf=None,
        sku=None,
        batch=None,
        stockist=None,
        start=None,
        end=None,
        unsupplied=None,
    ):
        ln = self.lines
        extra = None if unsupplied is None else (ln["unsupplied"] == bool(unsupplied))
        return self._filter(
            ln,
            date_col="invoice_date",
            cnf=cnf,
            sku=sku,
            batch=batch,
            stockist=stockist,
            start=start,
            end=end,
            extra=extra,
        )

    def claims_query(
        self,
        cnf=None,
        sku=None,
        batch=None,
        stockist=None,
        start=None,
        end=None,
        status=None,
        batch_known=None,
    ):
        c = self.claims
        extra = pd.Series(True, index=c.index)
        if status is not None:
            extra &= c["status"] == status
        if batch_known is not None:
            extra &= c["batch_known"] == bool(batch_known)
        return self._filter(
            c,
            date_col="claim_date",
            cnf=cnf,
            sku=sku,
            batch=batch,
            stockist=stockist,
            start=start,
            end=end,
            extra=extra,
        )

    def get_load_log(self) -> pd.DataFrame:
        return self.log.as_frame()


# --------------------------------------------------------------------------- #
# Module-level API: load once, reuse everywhere
# --------------------------------------------------------------------------- #


@lru_cache(maxsize=None)
def get_store(directory: str | None = None) -> DataStore:
    return DataStore(Path(directory) if directory else DATA_DIR)


def get_sku(code):
    return get_store().get_sku(code)


def get_stockist(code):
    return get_store().get_stockist(code)


def get_batch(batch_no):
    return get_store().get_batch(batch_no)


def get_claim(claim_no):
    return get_store().get_claim(claim_no)


def get_email(email_id):
    return get_store().get_email(email_id)


def get_invoice(invoice_no):
    return get_store().get_invoice(invoice_no)


def stock_at_cnf(cnf, sku, as_of):
    return get_store().stock_at_cnf(cnf, sku, as_of)


def is_stockout(cnf, sku, as_of):
    return get_store().is_stockout(cnf, sku, as_of)


def dispatches(**kw):
    return get_store().dispatches(**kw)


def order_lines(**kw):
    return get_store().order_lines(**kw)


def claims(**kw):
    return get_store().claims_query(**kw)


def get_load_log():
    return get_store().get_load_log()


if __name__ == "__main__":
    pd.set_option(
        "display.width", 250, "display.max_colwidth", 70, "display.max_rows", 500
    )
    print(
        get_load_log()[["file", "check", "rows", "action", "examples"]].to_string(
            index=False
        )
    )
