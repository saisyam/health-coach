"""Offline check of the Google Health path with synthetic data points shaped
like the documented API responses (Google has no sandbox).

    python -m health_mcp.check_google
"""

from __future__ import annotations

import json
import random
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import analysis
from .providers import google_health as gh
from .pull import spo2_window, sync_google
from .store import Store

OFF = "-21600s"  # CST


def _z(d):
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


def _date(d):
    return {"year": d.year, "month": d.month, "day": d.day}


class FakeClient:
    """One night per wake date: bed 23:30, up 07:00 local; dips 02:00-02:20 local."""

    def __init__(self, days):
        self.days = days
        random.seed(1)

    def _session(self, day):
        s = datetime(day.year, day.month, day.day, 5, 30, tzinfo=timezone.utc) - timedelta(days=0)  # 23:30 CST prev day
        e = s + timedelta(hours=7, minutes=30)
        stages, t = [], s
        for typ, mins in [("AWAKE", 25), ("LIGHT", 60), ("DEEP", 50), ("AWAKE", 22), ("REM", 40),
                          ("LIGHT", 120), ("AWAKE", 12), ("REM", 60), ("LIGHT", 51), ("AWAKE", 10)]:
            stages.append({"type": typ, "startTime": _z(t), "endTime": _z(t + timedelta(minutes=mins)),
                           "startUtcOffset": OFF, "endUtcOffset": OFF})
            t += timedelta(minutes=mins)
        return {"name": f"users/me/dataTypes/sleep/dataPoints/s{day:%m%d}", "sleep": {
            "interval": {"startTime": _z(s), "endTime": _z(e), "startUtcOffset": OFF, "endUtcOffset": OFF},
            "type": "STAGES", "stages": stages, "metadata": {"mainSleep": True, "nap": False},
            "summary": {"minutesInSleepPeriod": "450", "minutesAsleep": "381", "minutesAwake": "69",
                        "minutesToFallAsleep": "25", "stagesSummary": [
                            {"type": "DEEP", "minutes": "50"}, {"type": "REM", "minutes": "100"},
                            {"type": "LIGHT", "minutes": "231"}, {"type": "AWAKE", "minutes": "69"}]}}}

    def sleep(self, start, end):
        nap = self._session(self.days[0])
        nap["name"] += "nap"
        nap["sleep"]["metadata"] = {"mainSleep": False, "nap": True}
        return [self._session(d) for d in self.days] + [nap]

    def exercise(self, start, end):
        d = self.days[-1]
        s = datetime(d.year, d.month, d.day, 0, 30, tzinfo=timezone.utc)  # 18:30 CST the evening before
        return [{"name": "users/me/dataTypes/exercise/dataPoints/e1", "exercise": {
            "exerciseType": "WEIGHTLIFTING", "displayName": "Weights",
            "interval": {"startTime": _z(s), "endTime": _z(s + timedelta(minutes=50)),
                         "startUtcOffset": OFF, "endUtcOffset": OFF},
            "metricsSummary": {"averageHeartRateBeatsPerMinute": "112", "caloriesKcal": 310.0}}}]

    def daily(self, dt, start, end):
        body = {"daily-oxygen-saturation": {"averagePercentage": 94.1},
                "daily-heart-rate-variability": {"averageHeartRateVariabilityMilliseconds": 27.4},
                "daily-resting-heart-rate": {"beatsPerMinute": "61"},
                "daily-respiratory-rate": {"breathsPerMinute": 15.2},
                "daily-sleep-temperature-derivations": {"nightlyTemperatureCelsius": 34.9,
                                                        "baselineTemperatureCelsius": 34.6}}[dt]
        return [{"name": f"users/me/dataTypes/{dt}/dataPoints/{d:%m%d}",
                 gh.camel(dt): {**body, "date": _date(d)}} for d in self.days]

    def samples(self, dt, lo, hi):
        out = []
        for day in self.days:
            s = datetime(day.year, day.month, day.day, 5, 30, tzinfo=timezone.utc)
            if dt == gh.RESP:
                out.append({gh.camel(dt): {"sampleTime": {"physicalTime": _z(s + timedelta(hours=7, minutes=30)),
                                                          "utcOffset": OFF},
                                           "fullSleepStats": {"breathsPerMinute": 15.43}}})
                continue
            for m in range(450):
                if dt == gh.SPO2 and m % 37 == 0:
                    continue  # Google drops invalid minutes
                t = s + timedelta(minutes=m)
                local = t - timedelta(hours=6)
                if dt == gh.SPO2:
                    v = 95.0 + random.choice([-1, 0, 0, 1])
                    if local.hour == 2 and local.minute < 20:
                        v = 87.0 if local.minute % 10 < 6 else 95.0  # two 6-min dips
                    if local.hour == 4 and local.minute == 30:
                        v = 84.0
                    out.append({gh.camel(dt): {"sampleTime": {"physicalTime": _z(t), "utcOffset": OFF},
                                               "percentage": v}})
                elif m % 5 == 0:
                    out.append({gh.camel(dt): {"sampleTime": {"physicalTime": _z(t), "utcOffset": OFF},
                                               "rootMeanSquareOfSuccessiveDifferencesMilliseconds": 25 + m % 7}})
        return [d for d in out if lo <= gh.sample_time(d, dt)[0] < hi]


def main() -> None:
    end = date(2026, 12, 6)
    days = [end - timedelta(days=i) for i in range(2, -1, -1)]
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "g.duckdb")
        got = sync_google(store, FakeClient(days), "alex", days[0], end)
        sync_google(store, FakeClient(days), "alex", days[0], end)  # re-sync must not duplicate
        assert got == [d.isoformat() for d in days], got
        n = store.db.execute("SELECT count(*), count(DISTINCT (metric, ts)) FROM samples").fetchone()
        assert n[0] == n[1], "duplicate samples"
        nights = store.nights("alex", days[0].isoformat(), end.isoformat(), "google")
        assert len(nights) == 3
        last = nights[-1]
        print(json.dumps(last, indent=1, default=str))
        assert last["bed"] == "23:30" and last["up"] == "07:00", (last["bed"], last["up"])
        assert last["longest_awake_stretch_min"] == 22 and last["wakeups_10min_plus"] == 2
        assert last["spo2_dips_below_90"] == 3 and last["spo2_longest_dip_min"] == 6, last
        assert last["spo2_min"] == 84 and last["breaths_per_min"] == 15.4
        assert abs(last["temperature_deviation"] - 0.3) < 1e-9
        win = spo2_window(store, "alex", end.isoformat())
        ox = analysis.oxygen(store.samples("alex", "google", gh.SPO2, *win), 450)
        print({k: ox[k] for k in ("valid_minutes", "coverage_pct", "minutes_below_90",
                                  "minutes_below_90_by_hour", "longest_dips")})
        rows = store.export_samples_csv("alex", "google", gh.SPO2, *win, Path(tmp) / "s.csv")
        print("spo2 csv rows:", rows, "| first line:", open(Path(tmp) / "s.csv").readlines()[1].strip())
        ex = store.db.execute("SELECT day::VARCHAR FROM raw WHERE collection = 'exercise'").fetchall()
        assert ex == [((end - timedelta(days=1)).isoformat(),)], ex  # 18:30 local on the 5th
        print("trend keys:", list(analysis.trend(nights)["metrics"]))
        store.close()
    print("OK")


if __name__ == "__main__":
    main()
