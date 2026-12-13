"""End-to-end check against Oura's sandbox (fake data, any token), using a
throwaway DuckDB file.

    python -m health_mcp.check
"""

from __future__ import annotations

import json
import tempfile
from datetime import date, timedelta
from pathlib import Path

from . import analysis
from .pull import client_for, sync
from .store import Store


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "check.duckdb")
        end = date.today()
        start = end - timedelta(days=14)
        for person in ("alice", "bob"):
            days = sync(store, client_for(person, sandbox=True), person, start, end)
            print(f"{person}: {len(days)} days synced")
        sync(store, client_for("alice", sandbox=True), "alice", start, end)  # re-sync must not duplicate

        nights = store.nights("alice", start.isoformat(), end.isoformat())
        raw = store.db.execute("SELECT count(*), count(DISTINCT id) FROM raw WHERE person = 'alice'").fetchone()
        assert raw[0] == raw[1], "duplicate raw rows after re-sync"
        assert len(nights) == len({n["day"] for n in nights}), "duplicate nights"
        print(f"alice: {len(nights)} nights, {raw[0]} raw records, no duplicates after re-sync")
        print(json.dumps(nights[-1], indent=1, default=str))
        print(json.dumps(analysis.trend(nights)["metrics"]["avg_hrv"]))
        b = analysis.breathing(nights)
        print("breathing:", {k: b[k] for k in ("nights", "median_bdi")})
        store.export_csv("alice", Path(tmp) / "alice.csv")
        print("csv lines:", sum(1 for _ in open(Path(tmp) / "alice.csv")))
        store.close()


if __name__ == "__main__":
    main()
