"""Oura API v2 client. Standard library only, so it runs anywhere Python does.

Data travels only between this machine and api.ouraring.com. Nothing is
logged or cached here; that is the caller's decision.

The sandbox (``sandbox=True``) serves fake data and accepts any token, which is
how the code is tested without a real account.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta

BASE = "https://api.ouraring.com/v2"
# Oura rejects requests without a User-Agent (403).
USER_AGENT = "health-mcp/0.1"


class OuraError(RuntimeError):
    pass


class OuraClient:
    def __init__(self, token: str, sandbox: bool = False, timeout: float = 30):
        self.token = token
        self.root = f"{BASE}/sandbox/usercollection" if sandbox else f"{BASE}/usercollection"
        self.timeout = timeout

    def _get(self, url: str) -> dict:
        req = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {self.token}",
            "User-Agent": USER_AGENT,
        })
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            body = e.read()[:200].decode(errors="replace")
            hint = {401: "token missing or expired", 403: "missing scope or no Oura membership",
                    429: "rate limited; try again later"}.get(e.code, "")
            raise OuraError(f"Oura {e.code} on {url.split('?')[0]} {hint}: {body}") from None

    def _paged(self, name: str, params: dict) -> list[dict]:
        out = []
        while True:
            data = self._get(f"{self.root}/{name}?{urllib.parse.urlencode(params)}")
            out += data.get("data", [])
            token = data.get("next_token")
            if not token:
                return out
            params = {**params, "next_token": token}

    def daily(self, name: str, start: date, end: date) -> list[dict]:
        """A day-keyed collection (sleep, daily_spo2, daily_readiness, ...),
        start and end inclusive. Oura's end_date has behaved as exclusive, so
        ask for one extra day and trim by ``day``."""
        rows = self._paged(name, {"start_date": start.isoformat(),
                                  "end_date": (end + timedelta(days=1)).isoformat()})
        return [r for r in rows if start.isoformat() <= r.get("day", "") <= end.isoformat()]

    def heartrate(self, start: str, end: str) -> list[dict]:
        """Heart-rate samples between two ISO datetimes."""
        return self._paged("heartrate", {"start_datetime": start, "end_datetime": end})
