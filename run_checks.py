import csv
from pathlib import Path


def run():
    root = Path(__file__).resolve().parent
    checks = root / "check_set.csv"
    if not checks.exists():
        raise SystemExit("check_set.csv not found")
    with checks.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    print(f"Loaded {len(rows)} checks")


if __name__ == "__main__":
    run()
