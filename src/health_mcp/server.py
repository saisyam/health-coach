"""MCP server: sleep, breathing, recovery and heart-health tools over stdio.

Runs entirely on the user's machine. Tools read the local DuckDB file and top
it up from the vendor's API (the only network traffic) at most once per hour
per person.

    health-mcp                         people from HEALTH_MCP_PEOPLE (default "me")
    HEALTH_MCP_SANDBOX=1 health-mcp    Oura's fake sandbox data

Each person is synced from every provider they've signed in to (Oura, Google
Health). Nights are kept per provider: different sensors, different baselines.
"""

from __future__ import annotations

import functools
import os
import time
from datetime import date, timedelta
from pathlib import Path

import duckdb

try:  # mcp 2.x
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP

from . import analysis
from .auth import connected
from .logs import LogError, Logs
from .labs import LabError, Labs
from .providers import google_health as gh
from .pull import DEFAULT_DB, spo2_window, sync_any
from .store import Store

PEOPLE = [p.strip() for p in os.environ.get("HEALTH_MCP_PEOPLE", "me").split(",") if p.strip()]
SANDBOX = os.environ.get("HEALTH_MCP_SANDBOX") == "1"
SYNC_EVERY_S = 3600

mcp = FastMCP("health", instructions=(
    "Tools return computed summaries of the user's own wearable data. Explain them "
    "plainly, compare against the person's own baseline, never state a diagnosis, and "
    f"suggest a doctor when a tool's note says so. People: {', '.join(PEOPLE)}."
))

DB_PATH = Path(os.environ.get("HEALTH_MCP_DB", DEFAULT_DB))
_store: Store = None  # type: ignore[assignment]  # open only during a tool call (see _with_db)
_logs: Logs = None  # type: ignore[assignment]


def _with_db(fn):
    """Open the DuckDB file for one tool call and close it after, so the pull
    command and other tools can write to it while the server is running.
    DuckDB allows one writer at a time; wait briefly if someone else has it."""
    @functools.wraps(fn)
    def run(*args, **kwargs):
        global _store, _logs
        for attempt in range(10):
            try:
                _store = Store(DB_PATH)
                break
            except duckdb.IOException:
                if attempt == 9:
                    raise RuntimeError("The health database is busy (a pull is probably running). Try again shortly.")
                time.sleep(1)
        _logs = Logs(_store.db)
        try:
            return fn(*args, **kwargs)
        finally:
            _store.close()
            _store = _logs = None
    return run


_last_sync: dict[str, float] = {}


def _providers(person: str) -> list[str]:
    if person not in PEOPLE:
        raise ValueError(f"Unknown person {person!r}; known: {', '.join(PEOPLE)}")
    return ["oura"] if SANDBOX else connected(person)


def _sync(person: str) -> None:
    if time.time() - _last_sync.get(person, 0) <= SYNC_EVERY_S:
        return
    # a few recent days are enough: older nights don't change and are already stored
    for p in _providers(person):
        sync_any(_store, person, p, date.today() - timedelta(days=3), date.today(), SANDBOX)
    _last_sync[person] = time.time()


def _pick(person: str, provider: str) -> str:
    have = _providers(person)
    if provider:
        if provider not in have:
            raise ValueError(f"{person} is not connected to {provider!r}; connected: {', '.join(have) or 'none'}")
        return provider
    if not have:
        raise ValueError(f"{person} has no wearable connected. Run python -m health_mcp.auth login.")
    return have[0]


def _nights(person: str, days: int, end: date | None = None, provider: str | None = None) -> list[dict]:
    _providers(person)
    end = end or date.today()
    start = end - timedelta(days=days - 1)
    _sync(person)
    return _store.nights(person, start.isoformat(), end.isoformat(), provider)


def _clean(row: dict) -> dict:
    return {k: v for k, v in row.items() if v is not None}


# Plain names for fields a model would otherwise guess at ("avg_hr" read as resting heart rate).
RENAME = {
    "avg_hr": "average_heart_rate_while_asleep",
    "lowest_hr": "lowest_heart_rate_while_asleep",
    "resting_hr": "daily_resting_heart_rate",
    "avg_hrv": "average_hrv_ms",
    "spo2_avg": "spo2_average_overnight",
    "breathing_disturbance_index": "breathing_disturbance_index",
}

DEVICE_LIMITS = {
    "oura": {
        "spo2": "Oura reports only a nightly SpO2 average. It has no minute readings, so it cannot show dips "
                "below 90%; say nothing about dips from Oura.",
    },
    "google": {
        "spo2": "Minute-level SpO2 (Fitbit/Pixel Watch); the spo2_* fields summarise it and oxygen_night gives times.",
        "minutes_to_fall_asleep": "Not measured: Fitbit starts the night once you are already asleep.",
        "daily_resting_heart_rate": "A Fitbit daily estimate, not the lowest overnight heart rate. Don't compare "
                                    "it with Oura's lowest_heart_rate_while_asleep; they measure different things.",
    },
}

TWO_DEVICES = ("These rows come from different devices that detect sleep and wakefulness differently, so their "
               "times awake and asleep often disagree. Report each device separately and compare each with its "
               "own history; never average them. Don't explain why they differ: the reasons aren't in the data.")


def _explain(row: dict, bdi_history: list[int] | None = None) -> dict:
    """A night row with plain field names, what the device can't measure, and context for the BDI."""
    provider = row.get("provider")
    out = {RENAME.get(k, k): (round(v, 1) if isinstance(v, float) else v) for k, v in _clean(row).items()}
    if provider == "oura" and row.get("breathing_disturbance_index") is not None:
        out["breathing_disturbance_index"] = analysis.bdi_context(row["breathing_disturbance_index"],
                                                                  bdi_history or [])
    if provider in DEVICE_LIMITS:
        out["what_this_device_cannot_tell"] = DEVICE_LIMITS[provider]
    return out


def _bdi_history(person: str, day: str, nights: int = 28) -> list[int]:
    end = date.fromisoformat(day)
    rows = _store.nights(person, (end - timedelta(days=nights)).isoformat(),
                         (end - timedelta(days=1)).isoformat(), "oura")
    return [r["breathing_disturbance_index"] for r in rows if r.get("breathing_disturbance_index") is not None]


@mcp.tool()
@_with_db
def sleep_night(person: str = PEOPLE[0], day: str = "") -> dict:
    """One night's sleep from every connected wearable: bed and wake times, time
    to fall asleep, time awake and longest stretch, stages, heart rate, HRV,
    breathing rate, and breathing or SpO2 measures. ``day`` is the morning date
    (YYYY-MM-DD); empty means last night."""
    end = date.fromisoformat(day) if day else date.today()
    nights = _nights(person, 1, end)
    if not nights:
        return {"day": end.isoformat(), "note": "No sleep recorded."}
    history = _bdi_history(person, end.isoformat())
    out = {"day": end.isoformat(), "by_device": [_explain(n, history) for n in nights]}
    if len(nights) > 1:
        out["devices_note"] = TWO_DEVICES
    return out


@mcp.tool()
@_with_db
def sleep_trend(person: str = PEOPLE[0], days: int = 28, provider: str = "") -> dict:
    """The last 7 nights against the person's own earlier baseline, from one
    wearable (``provider`` oura or google; empty picks the first connected)."""
    p = _pick(person, provider)
    tr = analysis.trend(_nights(person, max(days, 8), provider=p))
    tr["metrics"] = {RENAME.get(k, k): v for k, v in tr["metrics"].items()}
    out = {"provider": p, **tr}
    if p in DEVICE_LIMITS:
        out["what_this_device_cannot_tell"] = DEVICE_LIMITS[p]
    return out


@mcp.tool()
@_with_db
def breathing_disturbances(person: str = PEOPLE[0], days: int = 28) -> dict:
    """Oura's breathing disturbance index night by night, the person's usual
    level and the nights well above it."""
    return analysis.breathing(_nights(person, days, provider="oura"))


@mcp.tool()
@_with_db
def oxygen_night(person: str = PEOPLE[0], day: str = "", split_at: str = "") -> dict:
    """Minute-by-minute blood oxygen for one night from a Fitbit or Pixel Watch
    (Google Health): valid minutes and coverage, average, lowest and when, minutes
    below 90/88/85%, dips with clock times, and each hour's readings. ``day`` is
    the morning date; empty means last night. ``split_at`` (HH:MM, optional)
    compares before and after a clock time, e.g. when a CPAP mask came off."""
    _pick(person, "google")
    end = date.fromisoformat(day) if day else date.today()
    _nights(person, 1, end, "google")
    win = spo2_window(_store, person, end.isoformat())
    if not win:
        return {"day": end.isoformat(), "note": "No Google Health sleep recorded for this night."}
    samples = _store.samples(person, "google", gh.SPO2, *win)
    out = {"day": end.isoformat(), **analysis.oxygen(samples, round((win[1] - win[0]).total_seconds() / 60))}
    if split_at and samples:
        out["before_after"] = analysis.split_at(samples, split_at)
    return out


@mcp.tool()
@_with_db
def oxygen_trend(person: str = PEOPLE[0], days: int = 28) -> dict:
    """Night-by-night SpO2 summary from Google Health: minutes below 90%, dips,
    longest dip, lowest reading and coverage, oldest first."""
    _pick(person, "google")
    keys = ["day", "spo2_avg", "spo2_min", "spo2_minutes_below_90", "spo2_minutes_below_85",
            "spo2_dips_below_90", "spo2_longest_dip_min", "spo2_drops_3pt_per_hour", "spo2_coverage_pct"]
    rows = [{k: n.get(k) for k in keys} for n in _nights(person, days, provider="google")]
    return {"nights": rows, "note": analysis.SPO2_NOTE}


@mcp.tool()
@_with_db
def heart_health(person: str = PEOPLE[0], days: int = 28, provider: str = "") -> dict:
    """Sleeping or resting heart rate and HRV by night, and Oura's vascular age."""
    p = _pick(person, provider)
    nights = _nights(person, days, provider=p)
    return {
        "provider": p,
        "lowest_hr_by_night": [(n["day"], n.get("lowest_hr")) for n in nights if n.get("lowest_hr")],
        "resting_hr_by_night": [(n["day"], n.get("resting_hr")) for n in nights if n.get("resting_hr")],
        "hrv_by_night": [(n["day"], n.get("avg_hrv")) for n in nights],
        "vascular_age_latest": next((n["vascular_age"] for n in reversed(nights) if n.get("vascular_age")), None),
        "note": analysis.WELLNESS_NOTE,
    }


@mcp.tool()
def today() -> dict:
    """Today's date and weekday on this computer. Call it before answering about
    'last night', 'yesterday' or 'this week'. Nights are named by the morning date."""
    d = date.today()
    return {"today": d.isoformat(), "weekday": d.strftime("%A"), "last_night": d.isoformat(),
            "people": PEOPLE}


def _logged(fn, *args, **kwargs) -> dict:
    try:
        return fn(*args, **kwargs)
    except LogError as e:
        return {"error": str(e), "written": False}


@mcp.tool()
@_with_db
def log_cpap(person: str = PEOPLE[0], day: str = "", usage: str = "", events_per_hour: float | None = None,
             mask_seal: str = "", mask_offs: int | None = None, mask: str = "", mask_off_at: str = "",
             notes: str = "") -> dict:
    """Save one night's CPAP results from the myAir app. ``day`` is the morning
    date (YYYY-MM-DD; empty = today). ``usage`` as hours:minutes ("6:54") or
    decimal hours ("6.9"). ``events_per_hour`` is myAir's events/hr. ``mask_seal``
    as shown (good, adjust...). ``mask`` only when it changed (e.g. "AirFit P10").
    ``mask_off_at`` is when the mask came off for good ("03:00" or "3 AM").
    Only pass what the person said; leave the rest empty. Logging the same day
    again adds to it. Read back what was saved."""
    _providers(person)
    return _logged(_logs.log_cpap, person, day, usage, events_per_hour, mask_seal, mask_offs, mask,
                   mask_off_at, notes)


@mcp.tool()
@_with_db
def log_vitals(person: str = PEOPLE[0], day: str = "", weight: float | None = None, weight_unit: str = "kg",
               bp_readings: str = "", evening: bool = False, waist: float | None = None,
               waist_unit: str = "cm", body_fat_pct: float | None = None, notes: str = "") -> dict:
    """Save weight, blood pressure, waist or body fat. ``day`` empty = today.
    ``bp_readings``: every reading the person gave, in order, e.g.
    "131/88, 122/92, 122/88" (pulse optional: "131/88/72"); the tool drops the
    first of three and averages the rest; never average them yourself.
    ``evening`` true for a bedtime BP. Units: weight kg or lb, waist cm or in.
    Only pass what the person said. Read back what was saved, including the BP
    category, without adding medical advice."""
    _providers(person)
    return _logged(_logs.log_vitals, person, day, weight, weight_unit, bp_readings, evening, waist,
                   waist_unit, body_fat_pct, notes)


def _labs_dir(person: str) -> Path:
    """Each person's lab reports folder. The tools read only files directly inside it."""
    base = os.environ.get("HEALTH_MCP_LABS_DIR")
    if base:
        return Path(base).expanduser() / person
    csv_dir = os.environ.get("HEALTH_MCP_CSV_DIR")
    return (Path(csv_dir).expanduser() / person / "labs") if csv_dir else DB_PATH.parent / "labs" / person


@mcp.tool()
@_with_db
def list_lab_files(person: str = PEOPLE[0]) -> dict:
    """Lab report files in the person's labs folder, and whether each is imported yet."""
    _providers(person)
    folder = _labs_dir(person)
    labs = Labs(_store.db)
    files = []
    for f in sorted(folder.glob("*")) if folder.is_dir() else []:
        if f.is_file() and f.suffix.lower() in (".xml", ".pdf", ".docx", ".html", ".htm", ".png", ".jpg", ".jpeg", ".tiff"):
            from .labs import sha256
            done = labs.imported(person, sha256(f))
            files.append({"file": f.name, "imported": bool(done), **({"collected": done["collected"]} if done else {})})
    return {"folder": str(folder), "files": files,
            "note": "Put report PDFs in this folder to import them." if not files else ""}


@mcp.tool()
@_with_db
def import_lab_report(person: str = PEOPLE[0], file: str = "", collected: str = "", confirm: bool = False) -> dict:
    """Read a lab report from the person's labs folder (see list_lab_files) and
    extract each test, result, unit, reference range and flag. ``file`` is the
    file name only. First call without confirm: it returns a preview and saves
    nothing. Show the preview to the person in a table and ask them to check it
    against the report; only after they agree, call again with confirm=True.
    ``collected`` (YYYY-MM-DD) is needed only if the preview has no date.
    Takes up to a minute per report."""
    _providers(person)
    folder = _labs_dir(person).resolve()
    path = (folder / file).resolve()
    if not file or path.parent != folder:
        return {"error": "Give just the file name of a report in the labs folder.", "folder": str(folder)}
    try:
        return Labs(_store.db).import_file(person, path, collected, confirm)
    except LabError as e:
        return {"error": str(e)}


@mcp.tool()
@_with_db
def lab_results(person: str = PEOPLE[0], test: str = "") -> dict:
    """Imported lab results: the latest value of each test with earlier values for
    the same test and unit. ``test`` filters, e.g. "hba1c", "ldl", "vitamin d".
    Report the lab's flags and ranges as printed; never interpret them as a diagnosis."""
    _providers(person)
    return Labs(_store.db).results(person, test)


@mcp.tool()
@_with_db
def recent_logs(person: str = PEOPLE[0], days: int = 14) -> dict:
    """CPAP results and vitals the person has logged, day by day, with averages."""
    _providers(person)
    end = date.today()
    return _logs.recent(person, (end - timedelta(days=days - 1)).isoformat(), end.isoformat())


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
