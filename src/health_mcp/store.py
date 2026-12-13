"""Local storage in one DuckDB file.

    raw     every record exactly as the vendor returned it, keyed by its id
    nights  one computed summary per person per night

Records are upserted, never deleted, so history only grows. Oura sometimes
re-scores a night (and marks the old period type 'deleted'); the newer copy of
the same id replaces the older one.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

import duckdb

NIGHT_COLS = {
    "day": "DATE", "bed": "VARCHAR", "up": "VARCHAR", "time_in_bed_h": "DOUBLE", "asleep_h": "DOUBLE",
    "minutes_to_fall_asleep": "INTEGER", "minutes_awake": "INTEGER", "longest_awake_stretch_min": "INTEGER",
    "wakeups_10min_plus": "INTEGER", "efficiency_pct": "INTEGER", "deep_min": "INTEGER", "rem_min": "INTEGER",
    "light_min": "INTEGER", "lowest_hr": "INTEGER", "avg_hr": "DOUBLE", "avg_hrv": "INTEGER",
    "breaths_per_min": "DOUBLE", "restless_periods": "INTEGER", "breathing_disturbance_index": "INTEGER",
    "spo2_avg": "DOUBLE", "sleep_score": "INTEGER", "readiness_score": "INTEGER",
    "temperature_deviation": "DOUBLE", "stress_high_min": "INTEGER", "resilience_level": "VARCHAR",
    "vascular_age": "INTEGER", "resting_hr": "INTEGER", "spo2_min": "DOUBLE",
    "spo2_valid_minutes": "INTEGER", "spo2_coverage_pct": "INTEGER", "spo2_minutes_below_90": "INTEGER",
    "spo2_minutes_below_85": "INTEGER", "spo2_dips_below_90": "INTEGER", "spo2_longest_dip_min": "INTEGER",
    "spo2_drops_3pt_per_hour": "DOUBLE",
}

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS raw (
    person VARCHAR, provider VARCHAR, collection VARCHAR, id VARCHAR,
    day DATE, doc JSON, fetched_at TIMESTAMPTZ,
    PRIMARY KEY (person, provider, collection, id)
);
CREATE TABLE IF NOT EXISTS nights (
    person VARCHAR, provider VARCHAR,
    {", ".join(f"{k} {t}" for k, t in NIGHT_COLS.items())},
    PRIMARY KEY (person, provider, day)
);
CREATE TABLE IF NOT EXISTS samples (
    person VARCHAR, provider VARCHAR, metric VARCHAR,
    ts TIMESTAMP,          -- UTC
    local_ts TIMESTAMP,    -- wall clock where the person was
    value DOUBLE,
    PRIMARY KEY (person, provider, metric, ts)
);
"""


class Store:
    def __init__(self, path: Path | str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = duckdb.connect(str(path))
        self.db.execute(SCHEMA)

    def close(self) -> None:
        self.db.close()

    def put_raw(self, person: str, provider: str, collection: str, rows: list[dict]) -> None:
        if not rows:
            return
        now = datetime.now(timezone.utc)
        self.db.executemany(
            "INSERT OR REPLACE INTO raw VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(person, provider, collection, r["id"], r.get("day"), json.dumps(r), now) for r in rows])

    def raw_days(self, person: str, provider: str, start: str, end: str) -> dict[str, dict]:
        """{day: {collection: row, 'sleep': [periods]}} for a date range."""
        out: dict[str, dict] = {}
        for day, coll, doc in self.db.execute(
                "SELECT day::VARCHAR, collection, doc FROM raw "
                "WHERE person = ? AND provider = ? AND day BETWEEN ? AND ? ORDER BY day",
                [person, provider, start, end]).fetchall():
            d = out.setdefault(day, {})
            rec = json.loads(doc)
            if coll == "sleep":
                d.setdefault("sleep", []).append(rec)
            else:
                d[coll] = rec
        return out

    def put_night(self, person: str, provider: str, row: dict) -> None:
        cols = ["person", "provider", *NIGHT_COLS]
        self.db.execute(
            f"INSERT OR REPLACE INTO nights ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            [person, provider, *(row.get(k) for k in NIGHT_COLS)])

    def nights(self, person: str, start: str, end: str, provider: str | None = None) -> list[dict]:
        """Nightly rows, oldest first. Without ``provider``, every provider's rows,
        each tagged with its provider."""
        sql = "SELECT * EXCLUDE (person) FROM nights WHERE person = ? AND day BETWEEN ? AND ?"
        args = [person, start, end]
        if provider:
            sql += " AND provider = ?"
            args.append(provider)
        cur = self.db.execute(sql + " ORDER BY day, provider", args)
        names = [c[0] for c in cur.description]
        return [{k: (v.isoformat() if k == "day" else v) for k, v in zip(names, r)} for r in cur.fetchall()]

    def put_samples(self, person: str, provider: str, metric: str, rows: list[tuple]) -> None:
        """rows: (utc_ts, local_ts, value), both naive datetimes."""
        if rows:
            self.db.executemany("INSERT OR REPLACE INTO samples VALUES (?, ?, ?, ?, ?, ?)",
                                [(person, provider, metric, *r) for r in rows])

    def samples(self, person: str, provider: str, metric: str, lo, hi) -> list[tuple]:
        """(local_ts, value) for UTC times lo <= ts < hi, oldest first."""
        return self.db.execute(
            "SELECT local_ts, value FROM samples WHERE person = ? AND provider = ? AND metric = ? "
            "AND ts >= ? AND ts < ? ORDER BY ts", [person, provider, metric, lo, hi]).fetchall()

    def export_csv(self, person: str, path: Path | str, provider: str = "oura") -> None:
        _safe(person, provider, str(path))
        self.db.execute(f"COPY (SELECT * EXCLUDE (person, provider) FROM nights WHERE person = '{person}' "
                        f"AND provider = '{provider}' ORDER BY day) TO '{path}' (HEADER)")

    def export_samples_csv(self, person: str, provider: str, metric: str, lo, hi, path: Path | str) -> int:
        """One night's samples as local_time,value. Returns the row count."""
        rows = self.samples(person, provider, metric, lo, hi)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w") as f:
            f.write(f"local_time,{metric.replace('-', '_')}\n")
            for t, v in rows:
                f.write(f"{t:%Y-%m-%d %H:%M},{v:g}\n")
        return len(rows)


def _safe(*values: str) -> None:
    # COPY can't take bound parameters, so refuse anything that could break out of a quoted literal
    for v in values:
        if "'" in v or not re.fullmatch(r"[^\x00-\x1f]+", v):
            raise ValueError(f"unsafe name or path: {v!r}")
