from pathlib import Path
import csv
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re
from typing import Dict

import pandas as pd


DATA_DIR = Path(__file__).resolve().parent.parent / "data"


@dataclass(frozen=True)
class DatasetSpec:
    required_ids: tuple[str, ...]
    date_fields: tuple[str, ...] = ()
    integer_fields: tuple[str, ...] = ()
    decimal_fields: tuple[str, ...] = ()


DATASET_SPECS = {
    "batch_master.csv": DatasetSpec(
        required_ids=("batch_no", "sku_code"),
        date_fields=("mfg_date", "expiry_date"),
        integer_fields=("batch_qty_packs",),
    ),
    "claim_emails.csv": DatasetSpec(
        required_ids=("email_id",),
        date_fields=("received_date",),
    ),
    "cnf_stock_snapshot.csv": DatasetSpec(
        required_ids=("snapshot_date", "cnf_code", "sku_code"),
        date_fields=("snapshot_date", "expiry_date"),
        integer_fields=("qty_on_hand_packs",),
        decimal_fields=("avg_monthly_outward_packs",),
    ),
    "expiry_claims.csv": DatasetSpec(
        required_ids=("claim_no",),
        date_fields=("claim_date", "expiry_date_as_claimed", "credit_note_date"),
        integer_fields=("qty_claimed",),
        decimal_fields=("claim_value_inr", "credit_value_inr"),
    ),
    "primary_sales.csv": DatasetSpec(
        required_ids=("invoice_no", "invoice_date", "stockist_code", "sku_code"),
        date_fields=("invoice_date",),
        integer_fields=("ordered_qty", "invoiced_qty", "free_qty"),
        decimal_fields=("pts_inr", "net_value_inr"),
    ),
    "sku_master.csv": DatasetSpec(
        required_ids=("sku_code",),
        integer_fields=("shelf_life_months",),
        decimal_fields=("pts_inr", "mrp_inr"),
    ),
    "stockist_master.csv": DatasetSpec(
        required_ids=("stockist_code",),
        date_fields=("appointed_on",),
    ),
}


def _normalise_numeric_field(
    values: pd.Series, field_name: str, *, integer: bool
) -> pd.Series:
    normalised: list[str] = []
    for row_index, value in values.items():
        text = str(value).strip()
        if not text:
            normalised.append("")
            continue
        if not re.fullmatch(r"-?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?", text):
            raise ValueError(
                f"Invalid number in {field_name} at row {row_index + 2}: {text!r}"
            )
        try:
            number = Decimal(text.replace(",", ""))
        except InvalidOperation as error:
            raise ValueError(
                f"Invalid number in {field_name} at row {row_index + 2}: {text!r}"
            ) from error
        if not number.is_finite():
            raise ValueError(
                f"Non-finite number in {field_name} at row {row_index + 2}"
            )
        if integer:
            if number != number.to_integral_value():
                raise ValueError(
                    f"Expected an integer in {field_name} at row {row_index + 2}: "
                    f"{text!r}"
                )
            normalised.append(str(int(number)))
        else:
            normalised.append(format(number.normalize(), "f"))
    return pd.Series(normalised, index=values.index, dtype="string")


def _clean_dataset(
    filename: str, frame: pd.DataFrame
) -> tuple[pd.DataFrame, int, int]:
    spec = DATASET_SPECS[filename]
    missing_columns = set(spec.required_ids) - set(frame.columns)
    if missing_columns:
        raise ValueError(
            f"{filename} is missing required columns: {', '.join(sorted(missing_columns))}"
        )

    frame = frame.copy()
    frame.columns = [str(column).strip() for column in frame.columns]
    for column in frame.columns:
        frame[column] = frame[column].astype("string").str.strip().fillna("")

    for column in spec.date_fields:
        if column not in frame.columns:
            continue
        values = frame[column]
        present = values.ne("")
        parsed = pd.to_datetime(
            values.where(present),
            format="mixed",
            dayfirst=True,
            errors="coerce",
        )
        invalid = present & parsed.isna()
        if invalid.any():
            row_index = invalid[invalid].index[0]
            raise ValueError(
                f"Invalid date in {filename}:{column} at row {row_index + 2}: "
                f"{values.loc[row_index]!r}"
            )
        frame[column] = parsed.dt.strftime("%Y-%m-%d").fillna("")

    for column in spec.integer_fields:
        if column in frame.columns:
            frame[column] = _normalise_numeric_field(
                frame[column], column, integer=True
            )
    for column in spec.decimal_fields:
        if column in frame.columns:
            frame[column] = _normalise_numeric_field(
                frame[column], column, integer=False
            )

    missing_required = frame[list(spec.required_ids)].eq("").any(axis=1)
    removed_missing_ids = int(missing_required.sum())
    frame = frame.loc[~missing_required]
    before_deduplication = len(frame)
    frame = frame.drop_duplicates(keep="first").reset_index(drop=True)
    removed_duplicates = before_deduplication - len(frame)
    return frame, removed_duplicates, removed_missing_ids


def clean_source_data(directory: Path = DATA_DIR) -> dict[str, dict[str, int]]:
    """Clean supported CSV datasets in place and return row-removal counts."""
    cleaned: dict[str, pd.DataFrame] = {}
    summary: dict[str, dict[str, int]] = {}

    for filename in DATASET_SPECS:
        path = directory / filename
        if not path.is_file():
            raise FileNotFoundError(f"Required data file not found: {path}")
        frame = pd.read_csv(path, dtype="string", keep_default_na=False)
        frame, duplicates, missing_ids = _clean_dataset(filename, frame)
        cleaned[filename] = frame
        summary[filename] = {
            "duplicate_rows_removed": duplicates,
            "rows_missing_required_ids_removed": missing_ids,
            "rows_remaining": len(frame),
        }

    for filename, frame in cleaned.items():
        path = directory / filename
        temporary_path = path.with_suffix(".cleaning.tmp")
        try:
            frame.to_csv(temporary_path, index=False, encoding="utf-8")
            temporary_path.replace(path)
        finally:
            temporary_path.unlink(missing_ok=True)
    return summary


class PolicyData:
    def __init__(self, directory: Path = DATA_DIR) -> None:
        self.directory = directory
        self.policies: Dict[str, dict] = self._load("policies.csv")
        self.checks: Dict[str, dict] = self._load("checks.csv")

    def _load(self, filename: str) -> Dict[str, dict]:
        path = self.directory / filename
        if not path.exists():
            return {}
        with path.open("r", encoding="utf-8", newline="") as handle:
            return {
                str(row.get("id", index)): row
                for index, row in enumerate(csv.DictReader(handle))
            }

    def get_policy(self, policy_id: str) -> dict | None:
        return self.policies.get(policy_id)

    def get_check(self, check_id: str) -> dict | None:
        return self.checks.get(check_id)


policy_data = PolicyData()


if __name__ == "__main__":
    for filename, counts in clean_source_data().items():
        print(
            f"{filename}: removed {counts['duplicate_rows_removed']} duplicate "
            f"rows and {counts['rows_missing_required_ids_removed']} rows missing "
            f"required IDs; {counts['rows_remaining']} rows remain"
        )
