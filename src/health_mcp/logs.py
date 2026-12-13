"""Things the person types in: CPAP results and vitals (weight, BP, waist).

Every entry is appended to DuckDB with the time it was logged, so corrections
never erase what was there; the latest entry for a day wins, merged field by
field (logging the mask-off time later doesn't blank the usage hours).

If HEALTH_MCP_CSV_DIR is set, the same entry also updates
<dir>/<person>/cpap.csv and <dir>/<person>/weight.csv, keeping whatever
columns those files already have. Other rows are never touched.

Values are range-checked before anything is written: a small model can misread
"6:54" or put a diastolic where a systolic belongs, and a rejected entry is
better than a wrong one.
"""

from __future__ import annotations

import csv
import json
import os
import re
from datetime import date, datetime, timezone
from pathlib import Path
from statistics import mean

LB_PER_KG = 2.20462
IN_PER_CM = 1 / 2.54

LOG_SCHEMA = """
CREATE TABLE IF NOT EXISTS cpap_log (
    person VARCHAR, day DATE, usage_h DOUBLE, events_per_hour DOUBLE, mask_seal VARCHAR,
    mask_offs INTEGER, mask VARCHAR, mask_off_at VARCHAR, notes VARCHAR, logged_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS vitals_log (
    person VARCHAR, day DATE, weight_kg DOUBLE, body_fat_pct DOUBLE, waist_cm DOUBLE,
    bp_systolic INTEGER, bp_diastolic INTEGER, bp_pulse INTEGER, bp_evening BOOLEAN,
    bp_readings VARCHAR, notes VARCHAR, logged_at TIMESTAMPTZ
);
"""

CPAP_FIELDS = ["usage_h", "events_per_hour", "mask_seal", "mask_offs", "mask", "mask_off_at", "notes"]
VITAL_FIELDS = ["weight_kg", "body_fat_pct", "waist_cm", "bp_systolic", "bp_diastolic", "bp_pulse",
                "bp_evening", "bp_readings", "notes"]


class LogError(ValueError):
    """Input that fails a range check. Nothing was written."""


# --- parsing ----------------------------------------------------------------

def parse_day(day: str | None) -> str:
    if not day:
        return date.today().isoformat()
    try:
        return date.fromisoformat(day.strip()).isoformat()
    except ValueError:
        raise LogError(f"Date must be YYYY-MM-DD, got {day!r}.") from None


def parse_hours(v) -> float | None:
    """6.9, "6.9", "6:54", "6h54m", "6 hrs 54 min" -> hours."""
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return round(float(v), 2)
    s = str(v).strip().lower()
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", s) or re.fullmatch(r"(\d{1,2})\s*h\w*\s*(\d{1,2})\s*m\w*", s)
    if m:
        h, mi = int(m.group(1)), int(m.group(2))
        if mi >= 60:
            raise LogError(f"{v!r}: minutes must be under 60.")
        return round(h + mi / 60, 2)
    try:
        return round(float(re.sub(r"\s*h\w*$", "", s)), 2)
    except ValueError:
        raise LogError(f"Couldn't read hours from {v!r}; use 6.9 or 6:54.") from None


def parse_clock(v: str | None) -> str | None:
    """'3 AM', '3:15am', '03:00', '15:30' -> 'HH:MM'."""
    if not v:
        return None
    s = str(v).strip().lower().replace(".", "")
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", s)
    if not m:
        raise LogError(f"Couldn't read a clock time from {v!r}; use 03:00 or 3 AM.")
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if ap == "pm" and h != 12:
        h += 12
    if ap == "am" and h == 12:
        h = 0
    if not (0 <= h < 24 and 0 <= mi < 60):
        raise LogError(f"{v!r} isn't a valid time.")
    return f"{h:02d}:{mi:02d}"


def parse_bp(readings) -> tuple[list[tuple[int, int, int | None]], tuple[int, int, int | None], str]:
    """'131/88, 122/92, 122/88' (optionally '131/88/72' with pulse) ->
    (readings, (sys, dia, pulse) to log, how it was computed).

    Three or more readings: drop the first and average the rest (the first is
    usually high). Two: average both. One: use it, with a note."""
    if isinstance(readings, str):
        parts = [p for p in re.split(r"[,;\s]+(?=\d)", readings.strip()) if p]
    else:
        parts = [str(p) for p in readings or []]
    out = []
    for p in parts:
        nums = [int(float(x)) for x in re.findall(r"\d+(?:\.\d+)?", p)]
        if len(nums) not in (2, 3):
            raise LogError(f"Couldn't read a blood pressure from {p!r}; use 131/88.")
        s, d = nums[0], nums[1]
        pulse = nums[2] if len(nums) == 3 else None
        if not (60 < s < 260 and 30 < d < 160) or d >= s:
            raise LogError(f"{s}/{d} doesn't look like a blood pressure. Nothing written.")
        if pulse is not None and not 30 <= pulse <= 220:
            raise LogError(f"Pulse {pulse} looks wrong. Nothing written.")
        out.append((s, d, pulse))
    if not out:
        raise LogError("No blood pressure readings given.")
    use, how = (out[1:], f"average of readings 2-{len(out)} (first dropped)") if len(out) >= 3 else \
        (out, "average of both readings") if len(out) == 2 else (out, "single reading; 2-3 are better")
    pulses = [p for _, _, p in use if p is not None]
    return out, (round(mean(s for s, _, _ in use)), round(mean(d for _, d, _ in use)),
                 round(mean(pulses)) if pulses else None), how


def bp_category(s: int, d: int) -> str:
    """AHA/ACC 2017 categories, for orientation only."""
    if s >= 180 or d >= 120:
        return "very high (180/120 or above): recheck after 5 minutes' rest; if it stays there, seek care today"
    if s >= 140 or d >= 90:
        return "stage 2 range"
    if s >= 130 or d >= 80:
        return "stage 1 range"
    if s >= 120:
        return "elevated"
    return "normal"


def _check(name, v, lo, hi):
    if v is not None and not lo <= v <= hi:
        raise LogError(f"{name} {v} is outside {lo}-{hi}, so it looks misread. Nothing written.")


# --- storage ----------------------------------------------------------------

class Logs:
    def __init__(self, db, csv_dir: Path | str | None = None):
        self.db = db
        self.db.execute(LOG_SCHEMA)
        d = csv_dir if csv_dir is not None else os.environ.get("HEALTH_MCP_CSV_DIR")
        self.csv_dir = Path(d).expanduser() if d else None

    def _latest(self, table: str, fields: list[str], person: str, day: str) -> dict:
        """Field-by-field latest non-null value for one day."""
        rows = self.db.execute(f"SELECT {', '.join(fields)} FROM {table} WHERE person = ? AND day = ? "
                               "ORDER BY logged_at", [person, day]).fetchall()
        merged: dict = {}
        for r in rows:
            merged.update({k: v for k, v in zip(fields, r) if v is not None})
        return merged

    def _append(self, table: str, fields: list[str], person: str, day: str, entry: dict) -> None:
        cols = ["person", "day", *fields, "logged_at"]
        self.db.execute(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                        [person, day, *(entry.get(f) for f in fields), datetime.now(timezone.utc)])

    # CPAP ---------------------------------------------------------------------

    def log_cpap(self, person: str, day: str = "", usage=None, events_per_hour=None, mask_seal: str = "",
                 mask_offs=None, mask: str = "", mask_off_at: str = "", notes: str = "") -> dict:
        day = parse_day(day)
        entry = {
            "usage_h": parse_hours(usage),
            "events_per_hour": None if events_per_hour in (None, "") else float(events_per_hour),
            "mask_seal": (mask_seal or "").strip().lower() or None,
            "mask_offs": None if mask_offs in (None, "") else int(mask_offs),
            "mask": (mask or "").strip() or None,
            "mask_off_at": parse_clock(mask_off_at),
            "notes": (notes or "").strip() or None,
        }
        _check("Usage hours", entry["usage_h"], 0, 16)
        _check("Events per hour", entry["events_per_hour"], 0, 150)
        _check("Mask-offs", entry["mask_offs"], 0, 60)
        if not any(v is not None for v in entry.values()):
            raise LogError("Nothing to log: give at least usage, events per hour or mask-offs.")
        before = self._latest("cpap_log", CPAP_FIELDS, person, day)
        self._append("cpap_log", CPAP_FIELDS, person, day, entry)
        saved = {**before, **{k: v for k, v in entry.items() if v is not None}}
        out = {"logged": "cpap", "person": person, "day": day, "saved": saved}
        if before:
            out["updated_existing_entry"] = before
        if self.csv_dir:
            out["csv"] = self._cpap_csv(person, day, saved)
        if (saved.get("events_per_hour") or 0) >= 5:
            out["note"] = "5 or more events an hour; worth mentioning to the sleep doctor if it keeps up."
        return out

    def _cpap_csv(self, person: str, day: str, s: dict) -> str:
        notes = "; ".join(x for x in (
            f"mask {s['mask']}" if s.get("mask") else "",
            f"mask off ~{s['mask_off_at']}" if s.get("mask_off_at") else "",
            s.get("notes") or "") if x)
        row = {"date": day, "usage_h": s.get("usage_h"), "ahi": s.get("events_per_hour"),
               "mask_seal": s.get("mask_seal"), "mask_on_off": s.get("mask_offs"), "notes": notes}
        return _upsert_csv(self.csv_dir / person / "cpap.csv", day, row,
                           ["date", "usage_h", "ahi", "mask_seal", "mask_on_off", "myair_score", "notes"])

    # vitals -------------------------------------------------------------------

    def log_vitals(self, person: str, day: str = "", weight=None, weight_unit: str = "kg", bp_readings="",
                   evening: bool = False, waist=None, waist_unit: str = "cm", body_fat_pct=None,
                   notes: str = "") -> dict:
        day = parse_day(day)
        entry: dict = {"notes": (notes or "").strip() or None}
        if weight not in (None, ""):
            w = float(weight)
            entry["weight_kg"] = round(w / LB_PER_KG if weight_unit.lower().startswith("lb") else w, 2)
            _check("Weight (kg)", entry["weight_kg"], 20, 300)
        if waist not in (None, ""):
            c = float(waist)
            entry["waist_cm"] = round(c * 2.54 if waist_unit.lower().startswith("in") else c, 1)
            _check("Waist (cm)", entry["waist_cm"], 40, 250)
        if body_fat_pct not in (None, ""):
            entry["body_fat_pct"] = float(body_fat_pct)
            _check("Body fat %", entry["body_fat_pct"], 3, 70)
        how = None
        if bp_readings:
            readings, (s, d, p), how = parse_bp(bp_readings)
            entry.update({"bp_systolic": s, "bp_diastolic": d, "bp_pulse": p, "bp_evening": bool(evening),
                          "bp_readings": json.dumps(readings)})
        if not any(entry.get(k) is not None for k in ("weight_kg", "waist_cm", "body_fat_pct", "bp_systolic")):
            raise LogError("Nothing to log: give a weight, BP readings, waist or body fat.")
        before = self._latest("vitals_log", VITAL_FIELDS, person, day)
        self._append("vitals_log", VITAL_FIELDS, person, day, entry)
        saved = {k: v for k, v in entry.items() if v is not None and k != "bp_readings"}
        out: dict = {"logged": "vitals", "person": person, "day": day, "saved": saved}
        if "weight_kg" in saved:
            saved["weight_lb"] = round(saved["weight_kg"] * LB_PER_KG, 1)
        if "waist_cm" in saved:
            saved["waist_in"] = round(saved["waist_cm"] * IN_PER_CM, 1)
        if how:
            out["bp"] = {"used": f"{entry['bp_systolic']}/{entry['bp_diastolic']}", "how": how,
                         "category": bp_category(entry["bp_systolic"], entry["bp_diastolic"]),
                         "time": "evening" if evening else "morning"}
        if before:
            out["day_already_had"] = {k: v for k, v in before.items() if k != "bp_readings"}
        if self.csv_dir:
            out["csv"] = self._weight_csv(person, day, entry)
        return out

    def _weight_csv(self, person: str, day: str, e: dict) -> str:
        pre = "bp_pm_" if e.get("bp_evening") else "bp_"
        row = {"date": day, "source": "manual"}
        if e.get("weight_kg") is not None:
            row.update(weight_kg=e["weight_kg"], weight_lb=round(e["weight_kg"] * LB_PER_KG, 1))
        for k in ("body_fat_pct", "waist_cm"):
            if e.get(k) is not None:
                row[k] = e[k]
        if e.get("bp_systolic") is not None:
            row.update({f"{pre}systolic": e["bp_systolic"], f"{pre}diastolic": e["bp_diastolic"],
                        f"{pre}pulse": e.get("bp_pulse")})
        return _upsert_csv(self.csv_dir / person / "weight.csv", day, row,
                           ["date", "weight_kg", "weight_lb", "body_fat_pct", "waist_cm", "bp_systolic",
                            "bp_diastolic", "bp_pulse", "bp_pm_systolic", "bp_pm_diastolic", "bp_pm_pulse",
                            "source"], keep_source=True)

    # importing history ----------------------------------------------------------

    def import_csv(self, person: str) -> dict:
        """Copy the person's existing cpap.csv and weight.csv rows into the log
        tables (days not already there). Reads only; the CSVs are not changed."""
        if not self.csv_dir:
            raise LogError("Set HEALTH_MCP_CSV_DIR (or pass csv_dir) to import.")
        num = lambda v: float(v) if v not in (None, "") else None
        counts = {"cpap": 0, "vitals": 0}
        have = lambda table: {d for (d,) in self.db.execute(
            f"SELECT DISTINCT day::VARCHAR FROM {table} WHERE person = ?", [person]).fetchall()}
        p = self.csv_dir / person / "cpap.csv"
        if p.exists():
            done = have("cpap_log")
            with p.open(newline="", encoding="utf-8") as f:
                r = csv.DictReader(f)
                for ln in (_rejoin(x, list(r.fieldnames)) for x in r):
                    if ln.get("date") and ln["date"] not in done:
                        self._append("cpap_log", CPAP_FIELDS, person, ln["date"], {
                            "usage_h": num(ln.get("usage_h")), "events_per_hour": num(ln.get("ahi")),
                            "mask_seal": (ln.get("mask_seal") or "").split(" ")[0].lower() or None,
                            "mask_offs": int(float(ln["mask_on_off"])) if ln.get("mask_on_off") else None,
                            "notes": ln.get("notes") or None})
                        counts["cpap"] += 1
        p = self.csv_dir / person / "weight.csv"
        if p.exists():
            done = have("vitals_log")
            with p.open(newline="", encoding="utf-8") as f:
                for ln in csv.DictReader(f):
                    if not ln.get("date") or ln["date"] in done:
                        continue
                    for pre, evening in (("bp_", False), ("bp_pm_", True)):
                        e = {"weight_kg": num(ln.get("weight_kg")) if not evening else None,
                             "body_fat_pct": num(ln.get("body_fat_pct")) if not evening else None,
                             "waist_cm": num(ln.get("waist_cm")) if not evening else None,
                             "bp_systolic": int(float(ln[pre + "systolic"])) if ln.get(pre + "systolic") else None,
                             "bp_diastolic": int(float(ln[pre + "diastolic"])) if ln.get(pre + "diastolic") else None,
                             "bp_pulse": int(float(ln[pre + "pulse"])) if ln.get(pre + "pulse") else None,
                             "bp_evening": evening if ln.get(pre + "systolic") else None,
                             "notes": f"imported from weight.csv ({ln.get('source') or 'manual'})"}
                        if any(e[k] is not None for k in ("weight_kg", "body_fat_pct", "waist_cm", "bp_systolic")):
                            self._append("vitals_log", VITAL_FIELDS, person, ln["date"], e)
                            counts["vitals"] += 1
        return counts

    # reading back ---------------------------------------------------------------

    def recent(self, person: str, start: str, end: str) -> dict:
        def days(table, fields):
            ds = [d for (d,) in self.db.execute(
                f"SELECT DISTINCT day::VARCHAR FROM {table} WHERE person = ? AND day BETWEEN ? AND ? ORDER BY 1",
                [person, start, end]).fetchall()]
            return [{"day": d, **{k: v for k, v in self._latest(table, fields, person, d).items()
                                  if k != "bp_readings"}} for d in ds]
        cpap, vitals = days("cpap_log", CPAP_FIELDS), days("vitals_log", VITAL_FIELDS)

        def avg(rows, k):
            v = [r[k] for r in rows if r.get(k) is not None]
            return {"avg": round(mean(v), 1), "n": len(v)} if v else None
        return {
            "cpap": cpap, "vitals": vitals,
            "averages": {"usage_h": avg(cpap, "usage_h"), "events_per_hour": avg(cpap, "events_per_hour"),
                         "weight_kg": avg(vitals, "weight_kg"),
                         "bp_systolic": avg([v for v in vitals if not v.get("bp_evening")], "bp_systolic"),
                         "bp_diastolic": avg([v for v in vitals if not v.get("bp_evening")], "bp_diastolic")},
            "note": "Averages count only days that were logged; n says how many.",
        }


def _rejoin(line: dict, cols: list[str]) -> dict:
    """An unquoted comma in the last column (notes) spills into extra fields,
    which DictReader files under None. Put the text back together."""
    extra = line.pop(None, None)
    if extra:
        last = cols[-1]
        line[last] = ",".join([line.get(last) or "", *extra])
    return line


def _upsert_csv(path: Path, day: str, row: dict, default_cols: list[str], keep_source: bool = False,
                append_cols: tuple[str, ...] = ("notes",)) -> str:
    """Set ``row``'s non-empty fields on the line for ``day`` (adding it if new),
    keeping the file's own columns and every other line as it was. Text in
    ``append_cols`` is added to what's there, never replacing it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    cols, lines = list(default_cols), []
    if path.exists():
        with path.open(newline="", encoding="utf-8") as f:
            r = csv.DictReader(f)
            cols = list(r.fieldnames or default_cols)
            lines = [_rejoin(ln, cols) for ln in r]
    for k in row:
        if k not in cols:
            cols.append(k)
    hit = next((ln for ln in lines if ln.get("date") == day), None)
    new = {k: ("" if v is None else v) for k, v in row.items() if v not in (None, "")}
    if hit is None:
        lines.append({c: new.get(c, "") for c in cols})
        lines.sort(key=lambda ln: ln.get("date") or "")
        action = "added"
    else:
        if keep_source and hit.get("source"):
            new.pop("source", None)  # keep e.g. "fitdays-image" on a day that already had a scale reading
        for c in append_cols:
            old, add = (hit.get(c) or "").strip(), str(new.get(c, "")).strip()
            if add and old:
                new[c] = old if add in old else f"{old}; {add}"
        hit.update(new)
        action = "updated"
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(lines)
    tmp.replace(path)
    return f"{action} {day} in {path}"
