"""Turn raw provider rows into small, plain summaries a local model can explain.

The arithmetic lives here, not in the model: small models are unreliable at
counting and averaging over hundreds of samples, and a deterministic answer is
the same whichever model reads it.

Nothing here diagnoses anything. Summaries describe patterns against the
person's own baseline and say when something is worth raising with a doctor.
"""

from __future__ import annotations

from datetime import timedelta
from statistics import mean, median

WELLNESS_NOTE = (
    "Wearable data shows patterns, not diagnoses. Oura's breathing disturbance "
    "index is its own measure and is not the AHI from a sleep study. If breathing "
    "disturbances are often high, or there is loud snoring, gasping or daytime "
    "sleepiness, ask a doctor about a sleep test."
)

AWAKE = "4"
PHASE_MIN = 5


def _minutes(seconds):
    return None if seconds is None else round(seconds / 60)


def _hours(seconds):
    return None if seconds is None else round(seconds / 3600, 2)


def _clock(iso):
    # "2026-12-03T23:41:00-06:00" -> "23:41", in the ring's local time
    return iso[11:16] if iso else None


def main_sleep(periods: list[dict]) -> dict | None:
    """The night's main sleep: the longest long_sleep, else the longest period.
    Naps and rest periods are left out."""
    periods = [p for p in periods if p.get("type") != "deleted"]
    if not periods:
        return None
    long = [p for p in periods if p.get("type") == "long_sleep"] or periods
    return max(long, key=lambda p: p.get("time_in_bed") or 0)


def awake_stretches(phases: str | None) -> list[int]:
    """Lengths in minutes of each run of awake epochs after sleep onset."""
    if not phases:
        return []
    body = phases.lstrip(AWAKE)  # the run before onset is latency, not waking
    runs, cur = [], 0
    for ch in body:
        if ch == AWAKE:
            cur += 1
        elif cur:
            runs.append(cur * PHASE_MIN)
            cur = 0
    return runs  # a trailing run is getting up, not waking in the night


def night(period: dict, spo2: dict | None = None) -> dict:
    stretches = awake_stretches(period.get("sleep_phase_5_min"))
    latency = _minutes(period.get("latency"))
    awake = _minutes(period.get("awake_time"))
    out = {
        "day": period.get("day"),
        "bed": _clock(period.get("bedtime_start")),
        "up": _clock(period.get("bedtime_end")),
        "time_in_bed_h": _hours(period.get("time_in_bed")),
        "asleep_h": _hours(period.get("total_sleep_duration")),
        "minutes_to_fall_asleep": latency,
        "minutes_awake": awake,
        "longest_awake_stretch_min": max(stretches, default=0),
        "wakeups_10min_plus": sum(s >= 10 for s in stretches),
        "efficiency_pct": period.get("efficiency"),
        "deep_min": _minutes(period.get("deep_sleep_duration")),
        "rem_min": _minutes(period.get("rem_sleep_duration")),
        "light_min": _minutes(period.get("light_sleep_duration")),
        "lowest_hr": period.get("lowest_heart_rate"),
        "avg_hr": period.get("average_heart_rate"),
        "avg_hrv": period.get("average_hrv"),
        "breaths_per_min": period.get("average_breath"),
        "restless_periods": period.get("restless_periods"),
        "breathing_disturbance_index": (spo2 or {}).get("breathing_disturbance_index"),
        "spo2_avg": ((spo2 or {}).get("spo2_percentage") or {}).get("average"),
    }
    out["observations"] = _observations(out)
    return out


def _observations(n: dict) -> list[str]:
    obs = []
    if (n["minutes_to_fall_asleep"] or 0) >= 30:
        obs.append(f"Took {n['minutes_to_fall_asleep']} min to fall asleep.")
    if n["longest_awake_stretch_min"] >= 20:
        obs.append(f"Longest stretch awake after falling asleep: {n['longest_awake_stretch_min']} min.")
    return obs


def _avg(values):
    vals = [v for v in values if v is not None]
    return round(mean(vals), 1) if vals else None


def trend(nights: list[dict], recent_days: int = 7) -> dict:
    """Recent nights against the person's own earlier baseline.
    ``nights`` must be oldest first."""
    recent, base = nights[-recent_days:], nights[:-recent_days]
    keys = ["asleep_h", "minutes_awake", "avg_hrv", "lowest_hr", "resting_hr", "breaths_per_min",
            "breathing_disturbance_index", "spo2_minutes_below_90", "deep_min", "rem_min"]
    out = {"recent_nights": len(recent), "baseline_nights": len(base), "metrics": {}}
    for k in keys:
        r, b = _avg(n.get(k) for n in recent), _avg(n.get(k) for n in base)
        if r is None and b is None:
            continue  # this provider doesn't measure it
        out["metrics"][k] = {"recent": r, "baseline": b,
                             "change": None if r is None or b is None else round(r - b, 1)}
    if len(base) < 14:
        out["caution"] = "Under two weeks of baseline; treat changes as provisional."
    return out


def breathing(nights: list[dict]) -> dict:
    """Breathing disturbance index night by night, against the person's own median."""
    rows = [{"day": n["day"], "bdi": n["breathing_disturbance_index"], "spo2_avg": n["spo2_avg"],
             "breaths_per_min": n["breaths_per_min"]}
            for n in nights if n["breathing_disturbance_index"] is not None]
    if not rows:
        return {"nights": 0, "note": "No breathing disturbance data. SpO2 sensing may be off in the Oura app."}
    vals = [r["bdi"] for r in rows]
    med = median(vals)
    return {
        "nights": len(rows),
        "median_bdi": med,
        "highest": max(rows, key=lambda r: r["bdi"]),
        "nights_well_above_usual": [r["day"] for r in rows if med and r["bdi"] >= 1.5 * med],
        "by_night": rows,
        "note": WELLNESS_NOTE,
    }


# --- minute-level SpO2 (Google Health / Fitbit) ------------------------------

SPO2_NOTE = (
    "Minute-level wrist SpO2 with invalid minutes removed, so there are gaps. "
    "Wrist readings smooth over short dips and miss their depth, so a sleep test "
    "usually finds lower lows and more drops than this. The drop rate is not the "
    "ODI or AHI from a sleep study. Use it to compare nights with each other."
)

GAP_S = 90  # samples further apart than this break a run


def oxygen(samples: list[tuple], window_min: int | None = None) -> dict:
    """Summarise one night of (local_time, percent) samples, oldest first.

    A dip is a run of consecutive minutes below 90%. A 3-point drop is a fall of
    at least 3 points below the median of the previous 5 minutes, counted once
    per fall, per hour of valid readings.
    """
    if not samples:
        return {"valid_minutes": 0, "note": "No valid SpO2 minutes for this night."}
    samples = sorted(samples)
    vals = [v for _, v in samples]
    dips, run, drops, in_drop = [], [], 0, False
    for i, (t, v) in enumerate(samples):
        joined = bool(run) and (t - run[-1][0]).total_seconds() <= GAP_S
        if v < 90:
            if run and not joined:
                dips.append(run)
                run = []
            run.append((t, v))
        elif run:
            dips.append(run)
            run = []
        prev = [w for s, w in samples[max(0, i - 5):i] if (t - s).total_seconds() <= 600]
        if len(prev) >= 3 and v <= median(prev) - 3:
            if not in_drop:
                drops += 1
            in_drop = True
        else:
            in_drop = False
    if run:
        dips.append(run)
    hours = len(samples) / 60
    by_hour: dict[str, int] = {}
    for t, v in samples:
        if v < 90:
            h = t.strftime("%H:00")
            by_hour[h] = by_hour.get(h, 0) + 1
    worst = sorted(dips, key=lambda d: (-len(d), min(v for _, v in d)))[:10]
    low_t, low_v = min(samples, key=lambda s: (s[1], s[0]))
    hourly: dict[str, list] = {}
    for t, v in samples:
        hourly.setdefault(t.strftime("%H:00"), []).append(v)
    coverage = min(100, round(100 * len(samples) / window_min)) if window_min else None
    out = {
        "valid_minutes": len(samples),
        "coverage_pct": coverage,
        "avg": round(mean(vals), 1),
        "lowest": low_v,
        "lowest_at": low_t.strftime("%H:%M"),
        "minutes_below_90": sum(v < 90 for v in vals),
        "minutes_below_88": sum(v < 88 for v in vals),
        "minutes_below_85": sum(v < 85 for v in vals),
        "dips_below_90": len(dips),
        "longest_dip_min": max((len(d) for d in dips), default=0),
        "drops_3pt_per_hour": round(drops / hours, 1) if hours else None,
        "minutes_below_90_by_hour": by_hour,
        "longest_dips": [{"start": d[0][0].strftime("%H:%M"), "minutes": len(d),
                          "lowest": min(v for _, v in d)} for d in worst],
        "by_hour": [{"hour": h, "valid_minutes": len(v), "avg": round(mean(v), 1), "lowest": min(v)}
                    for h, v in sorted(hourly.items(), key=lambda kv: (kv[0] < "12", kv[0]))],
        "note": SPO2_NOTE,
    }
    # every clock hour the night spans, including ones with no valid minutes at all
    counts = {h["hour"]: h["valid_minutes"] for h in out["by_hour"]}
    span, t = [], samples[0][0].replace(minute=0, second=0, microsecond=0)
    while t <= samples[-1][0]:
        span.append(t.strftime("%H:00"))
        t += timedelta(hours=1)
    gaps = [h for h in span if counts.get(h, 0) < 15]
    if coverage is not None and coverage < 60:
        out["coverage_warning"] = (
            f"Only {coverage}% of the night has valid readings"
            + (f"; hours with few or none: {', '.join(gaps)}" if gaps else "")
            + ". Say that dips may have happened in the gaps; do not say oxygen stayed above any level all night.")
    return out


def split_at(samples: list[tuple], clock: str) -> dict:
    """Before/after a local clock time (e.g. when the CPAP mask came off).
    Times before noon count as after midnight."""
    h, m = map(int, clock.split(":"))
    def after(t):
        mins = t.hour * 60 + t.minute
        cut = h * 60 + m
        # shift the clock so the night runs 12:00 -> 11:59 next day
        return (mins - 720) % 1440 >= (cut - 720) % 1440
    out = {}
    for label, part in (("before", [s for s in samples if not after(s[0])]),
                        ("after", [s for s in samples if after(s[0])])):
        vals = [v for _, v in part]
        out[label] = {"valid_minutes": len(vals)} if not vals else {
            "valid_minutes": len(vals), "avg": round(mean(vals), 1), "median": median(vals), "lowest": min(vals),
            "minutes_below_92": sum(v < 92 for v in vals), "minutes_below_90": sum(v < 90 for v in vals)}
    return {"split_at": clock, **out}


def _num(v):
    """Google sends NaN as the string "NaN" (e.g. no baseline yet)."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f else f


def _delta(a, b):
    a, b = _num(a), _num(b)
    return None if a is None or b is None else round(a - b, 2)


def google_night(session: dict, spo2: list[tuple], dailies: dict, breaths: float | None) -> dict:
    """One night from a Google Health sleep session plus its SpO2 minutes and the
    day's daily records (keyed by data type)."""
    from .providers import google_health as gh
    w = gh.sleep_window(session)
    sm = session["sleep"].get("summary") or {}
    stages = gh.stage_minutes(session)
    stretches = gh.awake_stretches(session)
    in_bed = int(sm.get("minutesInSleepPeriod") or 0)
    asleep = int(sm.get("minutesAsleep") or 0)
    ox = oxygen(spo2, in_bed)  # the sensor runs for the whole session, awake minutes included
    d_spo2 = (dailies.get("daily-oxygen-saturation") or {}).get("dailyOxygenSaturation") or {}
    d_hrv = (dailies.get("daily-heart-rate-variability") or {}).get("dailyHeartRateVariability") or {}
    d_rhr = (dailies.get("daily-resting-heart-rate") or {}).get("dailyRestingHeartRate") or {}
    d_temp = (dailies.get("daily-sleep-temperature-derivations") or {}).get("dailySleepTemperatureDerivations") or {}
    hrv = d_hrv.get("averageHeartRateVariabilityMilliseconds")
    rhr = d_rhr.get("beatsPerMinute")
    out = {
        "day": w["day"],
        "bed": w["local_start"].strftime("%H:%M"),
        "up": w["local_end"].strftime("%H:%M"),
        "time_in_bed_h": round(in_bed / 60, 2) if in_bed else None,
        "asleep_h": round(asleep / 60, 2) if asleep else None,
        # Fitbit starts the session at detected sleep onset, so this is almost always 0: not a measurement
        "minutes_to_fall_asleep": int(sm["minutesToFallAsleep"]) if int(sm.get("minutesToFallAsleep") or 0) > 0 else None,
        "minutes_awake": int(sm["minutesAwake"]) if sm.get("minutesAwake") is not None else None,
        "longest_awake_stretch_min": max(stretches, default=0),
        "wakeups_10min_plus": sum(s >= 10 for s in stretches),
        "efficiency_pct": round(100 * asleep / in_bed) if in_bed else None,
        "deep_min": stages.get("DEEP"),
        "rem_min": stages.get("REM"),
        "light_min": stages.get("LIGHT"),
        "resting_hr": int(rhr) if rhr else None,
        "avg_hrv": round(hrv) if hrv is not None else None,
        "breaths_per_min": breaths,
        "spo2_avg": d_spo2.get("averagePercentage") if d_spo2 else ox.get("avg"),
        "spo2_min": ox.get("lowest"),
        "spo2_valid_minutes": ox["valid_minutes"],
        "spo2_coverage_pct": ox.get("coverage_pct"),
        "spo2_minutes_below_90": ox.get("minutes_below_90"),
        "spo2_minutes_below_85": ox.get("minutes_below_85"),
        "spo2_dips_below_90": ox.get("dips_below_90"),
        "spo2_longest_dip_min": ox.get("longest_dip_min"),
        "spo2_drops_3pt_per_hour": ox.get("drops_3pt_per_hour"),
        "temperature_deviation": _delta(d_temp.get("nightlyTemperatureCelsius"),
                                        d_temp.get("baselineTemperatureCelsius")),
    }
    out["observations"] = _observations(out)
    return out


# --- making tool output hard to misread ---------------------------------------

BDI_SCALE = "0-100; lower means fewer breathing disturbances"


def bdi_context(value: int | None, history: list[int]) -> dict | None:
    """Place one night's breathing disturbance index among the person's own nights."""
    if value is None:
        return None
    hist = sorted(v for v in history if v is not None)
    out = {"tonight": value, "scale": BDI_SCALE}
    if len(hist) < 3:
        out["note"] = "Too few nights yet to say what is usual for this person."
        return out
    lower = sum(v < value for v in hist)
    higher = sum(v > value for v in hist)
    out.update({"your_usual_median": median(hist), "your_range": [hist[0], hist[-1]], "nights_compared": len(hist)})
    if value <= hist[0]:
        joint = "joint " if value == hist[0] else ""
        out["compared_with_you"] = f"{joint}lowest of your last {len(hist)} nights"
    elif value >= hist[-1]:
        joint = "joint " if value == hist[-1] else ""
        out["compared_with_you"] = f"{joint}highest of your last {len(hist)} nights"
    else:
        out["compared_with_you"] = f"{lower} of your last {len(hist)} nights were lower, {higher} higher"
    return out
