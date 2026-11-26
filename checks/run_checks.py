"""Run the hand-checked cases in checks/check_set.csv through /api/ask's handler.

    python checks/run_checks.py          # placeholder model (offline, recorded outputs)
    python checks/run_checks.py --live   # the configured model (OPENROUTER_API_KEY)

Each row names its flow and its input (JSON; {"message": "x", "repeat": 6000} builds a
6,000-character message). claim_check and intake rows go to /api/ask as request_type
"claim_check" (intake is a label for the report); stockist_sales rows as "stockist_sales".
What must hold:
  expect_status     exact status
  expect_lines      claims: exact {check name: outcome}; {} means no checks ran.
                    stockist_sales: {"<scheme_code> <check>": outcome} for the rows listed only
                    ("* <check>" = every scheme row); {} means no scheme rows
  expect_fields     these response fields equal these values
  expect_value_inr  claim value, to the paisa (blank: not checked)
  expect_codes      exact set of reason codes
  expect_text       " || "-separated phrases that must all appear in the response
  expected_by_hand  the expected result as agreed by hand (for people; not parsed)
Audit lines from a check run go to a temporary file, not the real log. Exit 1 on any miss.
"""

from __future__ import annotations

import csv
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHECK_SET = Path(__file__).resolve().parent / "check_set.csv"


def _setup(live: bool) -> None:
    if not live:
        os.environ["MODEL_PROVIDER"] = "placeholder"
    os.environ.setdefault("AUDIT_LOG_PATH",
                          str(Path(tempfile.gettempdir()) / "sankalp_check_audit.jsonl"))
    sys.path.insert(0, str(ROOT))


def _input(cell: str) -> dict:
    """The row's input; {"message": "x", "repeat": N} becomes "x" repeated N times."""
    inp = json.loads(cell)
    if "repeat" in inp:
        inp["message"] = inp["message"] * int(inp.pop("repeat"))
    return inp


REQUEST_TYPE = {"stockist_sales": "stockist_sales"}  # every other flow: claim_check


def _sales_lines(want: dict, resp: dict) -> list[str]:
    """A sales report has one line per scheme check, keyed "<scheme_code> <check>". Only the
    keys listed are checked; "* <check>" means every scheme row; {} means no scheme rows."""
    got = {f"{l['scheme_code']} {l['name']}": l["outcome"] for l in resp.get("lines", [])}
    if not want:
        return [f"lines: {len(got)} scheme checks, expected none"] if got else []
    misses = []
    for key, outcome in want.items():
        scheme, _, name = key.partition(" ")
        if scheme == "*":
            outs = sorted({v for k, v in got.items() if k.partition(" ")[2] == name})
            if outs != [outcome]:
                misses.append(f"lines {key}: {outs} != [{outcome!r}]")
        elif got.get(key) != outcome:
            misses.append(f"lines {key}: {got.get(key)} != {outcome}")
    return misses


def check_row(row: dict, resp: dict) -> list[str]:
    """Every expectation that does not hold, as a short message."""
    misses = []
    if resp.get("status") != row["expect_status"]:
        misses.append(f"status {resp.get('status')} != {row['expect_status']}")
    want_lines = json.loads(row["expect_lines"] or "{}")
    if row["flow"] == "stockist_sales":
        misses += _sales_lines(want_lines, resp)
    else:
        got_lines = {l["name"]: l["outcome"] for l in resp.get("lines", [])}
        if got_lines != want_lines:
            misses.append(f"lines {got_lines} != {want_lines}")
    for k, v in json.loads(row["expect_fields"] or "{}").items():
        if resp.get("fields", {}).get(k) != v:
            misses.append(f"fields.{k} {resp.get('fields', {}).get(k)!r} != {v!r}")
    if row["expect_value_inr"]:
        got = resp.get("value_inr")
        if got is None or abs(got - float(row["expect_value_inr"])) > 0.005:
            misses.append(f"value_inr {got} != {row['expect_value_inr']}")
    want_codes = set(json.loads(row["expect_codes"] or "[]"))
    if set(resp.get("reason_codes", [])) != want_codes:
        misses.append(f"reason_codes {resp.get('reason_codes')} != {sorted(want_codes)}")
    text = json.dumps(resp, ensure_ascii=False, default=str)
    for phrase in filter(None, (p.strip() for p in row["expect_text"].split("||"))):
        if phrase not in text:
            misses.append(f"missing text: {phrase!r}")
    return misses


def main(argv: list[str]) -> int:
    live = "--live" in argv
    _setup(live)
    from agent.graph import handle_ask  # after the environment is set

    rows = list(csv.DictReader(CHECK_SET.open(encoding="utf-8", newline="")))
    failed = 0
    print(f"{'id':5}{'flow':16}{'status':25}result")
    for row in rows:
        rtype = REQUEST_TYPE.get(row["flow"], "claim_check")
        resp = handle_ask({"request_type": rtype, "input": _input(row["input"])})
        misses = check_row(row, resp)
        failed += bool(misses)
        print(f"{row['id']:5}{row['flow']:16}{resp.get('status', '?'):25}"
              f"{'ok' if not misses else 'FAIL'}")
        for m in misses:
            print(f"       - {m}")
    passed = len(rows) - failed
    model = "live model" if live else "placeholder model"
    print(f"\n{passed} / {len(rows)} cases pass ({model})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
