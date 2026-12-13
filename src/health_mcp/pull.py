"""Pull one person's wearable data into the local DuckDB file.

    python -m health_mcp.pull --person NAME [--provider oura|google] [--days 7]
                              [--db PATH] [--csv PATH] [--spo2-dir DIR] [--sandbox]

Raw records, minute samples and nightly summaries are upserted; nothing is
deleted. --csv writes that person's full nightly history for the provider.
--spo2-dir (Google only) writes each synced night's minute SpO2 as
spo2_YYYY-MM-DD.csv. --sandbox uses Oura's fake data.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import analysis
from .providers import google_health as gh
from .providers.oura import OuraClient, OuraError
from .store import Store

DEFAULT_DB = Path.home() / ".health-mcp" / "health.duckdb"

COLLECTIONS = ["sleep", "daily_sleep", "daily_spo2", "daily_readiness", "daily_stress",
               "daily_resilience", "daily_cardiovascular_age", "daily_activity", "workout"]


def summary_row(data: dict) -> dict | None:
    main = analysis.main_sleep(data.get("sleep", []))
    if not main:
        return None
    row = analysis.night(main, data.get("daily_spo2"))
    row.pop("observations")
    readiness = data.get("daily_readiness") or {}
    stress = data.get("daily_stress") or {}
    row.update({
        "sleep_score": (data.get("daily_sleep") or {}).get("score"),
        "readiness_score": readiness.get("score"),
        "temperature_deviation": readiness.get("temperature_deviation"),
        "stress_high_min": None if stress.get("stress_high") is None else round(stress["stress_high"] / 60),
        "resilience_level": (data.get("daily_resilience") or {}).get("level"),
        "vascular_age": (data.get("daily_cardiovascular_age") or {}).get("vascular_age"),
    })
    return row


def sync(store: Store, client: OuraClient, person: str, start: date, end: date) -> list[str]:
    """Fetch every collection for the range, store it, recompute those nights."""
    for name in COLLECTIONS:
        try:
            rows = client.daily(name, start, end)
        except OuraError as e:
            if "scope" not in str(e):
                raise
            # token lacks this scope (e.g. signed in before it was requested): skip, don't fail the pull
            # stderr: stdout is the MCP channel when this runs inside the server
            print(f"  skipped {name}: not authorised; run auth login again to grant it", file=sys.stderr)
            continue
        store.put_raw(person, "oura", name, rows)
    days = store.raw_days(person, "oura", start.isoformat(), end.isoformat())
    for day, data in days.items():
        row = summary_row(data)
        if row:
            store.put_night(person, "oura", row)
    return sorted(days)


def _naive_utc(d: datetime) -> datetime:
    return d.astimezone(timezone.utc).replace(tzinfo=None)


def sync_google(store: Store, client: gh.GoogleHealthClient, person: str, start: date, end: date) -> list[str]:
    """Sleep sessions, daily records and minute samples for the range; then one
    nightly summary per local wake date."""
    sessions = client.sleep(start, end)
    windows = [(s, gh.sleep_window(s)) for s in sessions]
    store.put_raw(person, "google", gh.SLEEP, [{**s, "id": s["name"], "day": w["day"]} for s, w in windows])
    for dt in gh.DAILY:
        # daily records carry no name; one per date, so the date is the id
        store.put_raw(person, "google", dt, [{**d, "id": d.get("name") or gh.daily_date(d, dt),
                                              "day": gh.daily_date(d, dt)} for d in client.daily(dt, start, end)])
    try:
        ex = client.exercise(start, end)
        store.put_raw(person, "google", gh.EXERCISE,
                      [{**e, "id": e["name"], "day": gh.exercise_window(e)["day"]} for e in ex])
    except gh.GoogleHealthError as e:
        if " 403 " not in str(e):
            raise
        print("  skipped exercise: not authorised; run auth login again to grant activity access", file=sys.stderr)
    if not windows:
        return []
    lo = min(w["start"] for _, w in windows) - timedelta(hours=1)
    hi = max(w["end"] for _, w in windows) + timedelta(hours=1)
    resp = client.samples(gh.RESP, lo, hi)
    for metric, value in ((gh.SPO2, lambda p: p.get("percentage")),
                          (gh.HRV, lambda p: p.get("rootMeanSquareOfSuccessiveDifferencesMilliseconds"))):
        rows = []
        for dp in client.samples(metric, lo, hi):
            v = value(gh.payload(dp, metric))
            if v is not None:
                utc, local = gh.sample_time(dp, metric)
                rows.append((utc.replace(tzinfo=None), local, float(v)))
        store.put_samples(person, "google", metric, rows)

    days = []
    for day in sorted({w["day"] for _, w in windows if start.isoformat() <= w["day"] <= end.isoformat()}):
        main = gh.main_sleep([s for s, w in windows if w["day"] == day])
        w = gh.sleep_window(main)
        spo2 = store.samples(person, "google", gh.SPO2, _naive_utc(w["start"]), _naive_utc(w["end"]))
        breaths = None
        for dp in resp:
            t_utc, _ = gh.sample_time(dp, gh.RESP)
            if w["start"] - timedelta(hours=2) <= t_utc <= w["end"] + timedelta(hours=2):
                breaths = ((gh.payload(dp, gh.RESP).get("fullSleepStats") or {}).get("breathsPerMinute"))
        dailies = {dt: r for dt in gh.DAILY
                   for r in [store.raw_days(person, "google", day, day).get(day, {}).get(dt)] if r}
        row = analysis.google_night(main, spo2, dailies, round(breaths, 1) if breaths else None)
        row.pop("observations")
        store.put_night(person, "google", row)
        days.append(day)
    return days


def spo2_window(store: Store, person: str, day: str) -> tuple[datetime, datetime] | None:
    """UTC bounds of the stored main Google sleep that ended on ``day``."""
    import json
    docs = [json.loads(d) for (d,) in store.db.execute(
        "SELECT doc FROM raw WHERE person = ? AND provider = 'google' AND collection = 'sleep' AND day = ?",
        [person, day]).fetchall()]
    main = gh.main_sleep(docs)
    if not main:
        return None
    w = gh.sleep_window(main)
    return _naive_utc(w["start"]), _naive_utc(w["end"])


def client_for(person: str, sandbox: bool = False, provider: str = "oura"):
    if provider == "google":
        from .auth import access_token
        return gh.GoogleHealthClient(access_token(person, "google"))
    if sandbox:
        return OuraClient("sandbox", sandbox=True)
    from .auth import access_token
    return OuraClient(access_token(person))


def sync_any(store: Store, person: str, provider: str, start: date, end: date, sandbox: bool = False) -> list[str]:
    client = client_for(person, sandbox, provider)
    return (sync_google if provider == "google" else sync)(store, client, person, start, end)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--person", default="me")
    ap.add_argument("--provider", choices=["oura", "google"], default="oura")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--csv", type=Path)
    ap.add_argument("--spo2-dir", type=Path)
    ap.add_argument("--sandbox", action="store_true")
    a = ap.parse_args()
    if a.sandbox and a.provider != "oura":
        ap.error("--sandbox is Oura only; Google Health has no sandbox")

    store = Store(a.db)
    end = date.today()
    days = sync_any(store, a.person, a.provider, end - timedelta(days=a.days - 1), end, a.sandbox)
    if a.csv:
        a.csv.parent.mkdir(parents=True, exist_ok=True)
        store.export_csv(a.person, a.csv, a.provider)
    if a.spo2_dir and a.provider == "google":
        for day in days:
            win = spo2_window(store, a.person, day)
            if win:
                n = store.export_samples_csv(a.person, "google", gh.SPO2, *win, a.spo2_dir / f"spo2_{day}.csv")
                print(f"  {day}: {n} SpO2 minutes")
    print(f"{a.person} ({a.provider}): {len(days)} days "
          f"({days[0] if days else '-'} .. {days[-1] if days else '-'}) -> {a.db}")
    store.close()


if __name__ == "__main__":
    main()
