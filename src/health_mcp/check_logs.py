"""Check the logging tools against copies of real-format CSVs in a temp folder.

    python -m health_mcp.check_logs [CSV_DIR_TO_COPY PERSON]

With a folder and person, copies <dir>/<person>/cpap.csv and weight.csv into a
temp folder and checks that logging keeps every existing row and value.
"""

from __future__ import annotations

import csv
import shutil
import sys
import tempfile
from pathlib import Path

import duckdb

from .logs import LogError, Logs, parse_bp, parse_clock, parse_hours


def rows(p):
    with open(p, newline="") as f:
        r = csv.DictReader(f)
        return r.fieldnames, list(r)


P = "alex"  # the copy is stored under this name; nothing is written to the source folder


def main() -> None:
    assert parse_hours("6:54") == 6.9 and parse_hours("6h 32m") == 6.53 and parse_hours(4.22) == 4.22
    assert parse_clock("3 AM") == "03:00" and parse_clock("12:30am") == "00:30" and parse_clock("15:05") == "15:05"
    _, (s, d, _), how = parse_bp("131/88, 122/92, 122/88")
    assert (s, d) == (122, 90) and "first dropped" in how, (s, d, how)
    _, (s, d, p), _ = parse_bp("120/80/70, 124/84/74")
    assert (s, d, p) == (122, 82, 72)

    src = Path(sys.argv[1]).expanduser() if len(sys.argv) > 1 else None
    real = sys.argv[2] if len(sys.argv) > 2 else None
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        if src:
            shutil.copytree(src / real, tmp / P,
                            ignore=lambda d, names: [n for n in names if n not in ("cpap.csv", "weight.csv")])
        logs = Logs(duckdb.connect(str(tmp / "t.duckdb")), tmp)
        before = {n: rows(tmp / P / n) for n in ("cpap.csv", "weight.csv")
                  if (tmp / P / n).exists()}

        r = logs.log_cpap(P, "2026-12-20", "6:54", 0.7, "Good", 4, "AirFit P10")
        assert r["saved"]["usage_h"] == 6.9 and r["saved"]["mask_seal"] == "good", r
        r = logs.log_cpap(P, "2026-12-20", mask_off_at="3 AM", notes="woke for bathroom")
        assert r["saved"]["usage_h"] == 6.9 and r["saved"]["mask_off_at"] == "03:00", r  # merged, not blanked
        assert "updated_existing_entry" in r
        r = logs.log_vitals(P, "2026-12-20", weight=227.0, weight_unit="lb",
                            bp_readings="131/88, 122/92, 122/88", waist=46, waist_unit="in")
        assert r["saved"]["weight_kg"] == 102.97 and r["bp"]["used"] == "122/90", r
        assert r["saved"]["waist_cm"] == 116.8
        for bad in (dict(weight=1029), dict(bp_readings="12/85"), dict(bp_readings="85/120")):
            try:
                logs.log_vitals(P, "2026-12-21", **bad)
                raise AssertionError(f"accepted {bad}")
            except LogError:
                pass
        try:
            logs.log_cpap(P, "2026-12-21", usage="26:00")
            raise AssertionError("accepted 26 h")
        except LogError:
            pass

        # existing day: notes appended, other columns kept
        if "cpap.csv" in before:
            old_day = before["cpap.csv"][1][-1]
            logs.log_cpap(P, old_day["date"], mask_off_at="04:10")
            _, after = rows(tmp / P / "cpap.csv")
            hit = next(x for x in after if x["date"] == old_day["date"])
            assert hit["notes"].startswith(old_day["notes"]) and "mask off ~04:10" in hit["notes"], hit
            assert hit["usage_h"] == old_day["usage_h"]

        for name, (cols, old) in before.items():
            cols2, new = rows(tmp / P / name)
            assert cols2[:len(cols)] == cols, f"{name}: columns changed"
            keep = {x["date"]: x for x in new}
            for x in old:
                assert x["date"] in keep, f"{name}: lost row {x['date']}"
                for k, v in x.items():
                    if k != "notes" and v:
                        assert keep[x["date"]][k] == v, f"{name} {x['date']} {k}: {v} -> {keep[x['date']][k]}"
            print(f"{name}: {len(old)} rows before, {len(new)} after, no values lost")

        rec = logs.recent(P, "2026-12-14", "2026-12-20")
        print("recent:", rec["cpap"][-1], rec["vitals"][-1], rec["averages"]["weight_kg"])
    print("OK")


if __name__ == "__main__":
    main()
