"""Google Health API (v4) client, for Fitbit and Pixel Watch devices.

The Fitbit Web API was switched off on 2026-11-02; this is its replacement.
What it adds over Oura is minute-level SpO2 during sleep (``oxygen-saturation``).
Google filters out invalid minutes (movement, loose fit, confidence under 50%),
so gaps are expected and the minutes that remain are the trustworthy ones.

Every list call takes an AIP-160 filter. Field names are the data type in
snake_case; payload keys in the response are camelCase:

    oxygen_saturation.sample_time.physical_time >= "2026-12-05T00:00:00Z"
    daily_oxygen_saturation.date >= "2026-12-05"
    sleep.interval.end_time >= "2026-12-05T00:00:00Z"

64-bit integers come back as strings ("beatsPerMinute": "72").
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

BASE = "https://health.googleapis.com/v4/users/me/dataTypes"
USER_AGENT = "health-mcp/0.1"

SLEEP = "sleep"
SPO2 = "oxygen-saturation"
HRV = "heart-rate-variability"
RESP = "respiratory-rate-sleep-summary"
DAILY = ["daily-oxygen-saturation", "daily-heart-rate-variability", "daily-resting-heart-rate",
         "daily-respiratory-rate", "daily-sleep-temperature-derivations"]
SAMPLES = [SPO2, HRV, RESP]
EXERCISE = "exercise"


class GoogleHealthError(RuntimeError):
    pass


def snake(data_type: str) -> str:
    return data_type.replace("-", "_")


def camel(data_type: str) -> str:
    head, *rest = data_type.split("-")
    return head + "".join(w.title() for w in rest)


def parse_time(s: str) -> datetime:
    """RFC 3339 -> aware UTC datetime. Python 3.9 can't read 'Z' or 9-digit fractions."""
    s = s.replace("Z", "+00:00")
    s = re.sub(r"(\.\d{6})\d+", r"\1", s)
    return datetime.fromisoformat(s).astimezone(timezone.utc)


def parse_offset(s: str | None) -> timedelta:
    """'-21600s' -> timedelta(hours=-6)."""
    return timedelta(seconds=float((s or "0s").rstrip("s")))


def _z(d: datetime) -> str:
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class GoogleHealthClient:
    def __init__(self, token: str, timeout: int = 60):
        self.token = token
        self.timeout = timeout

    def _get(self, url: str) -> dict:
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.token}",
                                                   "User-Agent": USER_AGENT, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            body = e.read()[:300].decode(errors="replace")
            hint = {401: "token expired or revoked; run auth login again",
                    403: "scope not granted, or the Google Health API is not enabled in the Cloud project",
                    429: "rate limited; try again later"}.get(e.code, "")
            raise GoogleHealthError(f"Google Health {e.code} {hint}: {body}") from None

    def list(self, data_type: str, flt: str, page_size: int = 10000) -> list[dict]:
        out, token = [], None
        while True:
            q = {"filter": flt, "pageSize": page_size}
            if token:
                q["pageToken"] = token
            page = self._get(f"{BASE}/{data_type}/dataPoints?{urllib.parse.urlencode(q)}")
            out.extend(page.get("dataPoints", []))
            token = page.get("nextPageToken")
            if not token:
                return out

    def sleep(self, start: date, end: date) -> list[dict]:
        """Sleep sessions ending between the day before ``start`` and the day after
        ``end`` (UTC bounds; callers pick nights by local wake date)."""
        lo = datetime.combine(start - timedelta(days=1), datetime.min.time(), timezone.utc)
        hi = datetime.combine(end + timedelta(days=2), datetime.min.time(), timezone.utc)
        return self.list(SLEEP, f'sleep.interval.end_time >= "{_z(lo)}" AND '
                                f'sleep.interval.end_time < "{_z(hi)}"', page_size=25)

    def exercise(self, start: date, end: date) -> list[dict]:
        """Workouts (recorded or auto-detected) starting on local dates start..end."""
        return self.list(EXERCISE, f'exercise.interval.civil_start_time >= "{start.isoformat()}" AND '
                                   f'exercise.interval.civil_start_time < "{(end + timedelta(days=1)).isoformat()}"',
                         page_size=25)

    def daily(self, data_type: str, start: date, end: date) -> list[dict]:
        f = snake(data_type)
        return self.list(data_type, f'{f}.date >= "{start.isoformat()}" AND '
                                    f'{f}.date < "{(end + timedelta(days=1)).isoformat()}"')

    def samples(self, data_type: str, lo: datetime, hi: datetime) -> list[dict]:
        f = snake(data_type)
        return self.list(data_type, f'{f}.sample_time.physical_time >= "{_z(lo)}" AND '
                                    f'{f}.sample_time.physical_time < "{_z(hi)}"')


# --- turning data points into plain rows ------------------------------------

def payload(dp: dict, data_type: str) -> dict:
    return dp.get(camel(data_type)) or {}


def sample_time(dp: dict, data_type: str) -> tuple[datetime, datetime]:
    """(UTC time, local wall-clock time as a naive datetime) of a sample."""
    st = payload(dp, data_type)["sampleTime"]
    utc = parse_time(st["physicalTime"])
    return utc, (utc + parse_offset(st.get("utcOffset"))).replace(tzinfo=None)


def daily_date(dp: dict, data_type: str) -> str:
    d = payload(dp, data_type)["date"]
    return date(d["year"], d["month"], d["day"]).isoformat()


def sleep_window(dp: dict) -> dict:
    """UTC and local bounds of a sleep session; ``day`` is the local wake date."""
    iv = dp["sleep"]["interval"]
    s, e = parse_time(iv["startTime"]), parse_time(iv["endTime"])
    ls = (s + parse_offset(iv.get("startUtcOffset"))).replace(tzinfo=None)
    le = (e + parse_offset(iv.get("endUtcOffset"))).replace(tzinfo=None)
    return {"start": s, "end": e, "local_start": ls, "local_end": le, "day": le.date().isoformat()}


def main_sleep(sessions: list[dict]) -> dict | None:
    """Google flags the main sleep; fall back to the longest non-nap session."""
    if not sessions:
        return None
    flagged = [s for s in sessions if (s["sleep"].get("metadata") or {}).get("mainSleep")]
    pool = flagged or [s for s in sessions if not (s["sleep"].get("metadata") or {}).get("nap")] or sessions
    return max(pool, key=lambda s: int((s["sleep"].get("summary") or {}).get("minutesInSleepPeriod") or 0))


def stage_minutes(dp: dict) -> dict[str, int]:
    out: dict[str, int] = {}
    for st in (dp["sleep"].get("summary") or {}).get("stagesSummary") or []:
        out[st.get("type", "")] = int(st.get("minutes") or 0)
    return out


def awake_stretches(dp: dict) -> list[int]:
    """Minutes of each AWAKE stage after the first sleep stage, ignoring a final
    awake stage (that's getting up, not waking)."""
    stages = sorted(dp["sleep"].get("stages") or [], key=lambda s: s["startTime"])
    first = next((i for i, s in enumerate(stages) if s.get("type") != "AWAKE"), None)
    if first is None:
        return []
    body = stages[first:]
    while body and body[-1].get("type") == "AWAKE":
        body.pop()
    return [round((parse_time(s["endTime"]) - parse_time(s["startTime"])).total_seconds() / 60)
            for s in body if s.get("type") == "AWAKE"]


def exercise_window(dp: dict) -> dict:
    """Local start/end of a workout; ``day`` is the local start date."""
    iv = dp["exercise"]["interval"]
    s = (parse_time(iv["startTime"]) + parse_offset(iv.get("startUtcOffset"))).replace(tzinfo=None)
    e = (parse_time(iv["endTime"]) + parse_offset(iv.get("endUtcOffset"))).replace(tzinfo=None)
    return {"local_start": s, "local_end": e, "day": s.date().isoformat()}
