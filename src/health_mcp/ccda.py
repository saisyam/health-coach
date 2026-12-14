"""Parser for C-CDA (Consolidated Clinical Document Architecture) XML, the
standard US patient-portal export ("download my health record", CCD/CCDA).

Much more reliable than the PDF rendering of the same record: each result is an
<observation> with a LOINC code, a typed value (PQ = number + unit, ST = text),
the lab's interpretation code (N/H/L...), a reference range and a date. Panel
names live in the section's narrative table and are linked to observations by
ID (#result3_attr2 -> result3). Vital signs have their own section.

Needs no Docling: plain XML. The parser reads only; it never follows external
references in the file.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path

from .labs import FLAG_WORDS, canonical, computed_flag, parse_range, parse_value, split_range_unit

H = "{urn:hl7-org:v3}"
XSI_TYPE = "{http://www.w3.org/2001/XMLSchema-instance}type"
RESULTS, VITALS = "30954-2", "8716-3"

# LOINC -> canonical code, for the tests that matter most; others fall back to name matching
LOINC = {
    "4548-4": "hba1c", "17856-6": "hba1c", "4549-2": "hba1c",
    "2345-7": "glucose", "1558-6": "glucose", "2339-0": "glucose",
    "2093-3": "total_cholesterol", "2085-9": "hdl", "2571-8": "triglycerides",
    "13457-7": "ldl", "18262-6": "ldl", "2089-1": "ldl", "69419-0": "ldl", "96259-7": "ldl",
    "43396-1": "non_hdl", "9830-1": "chol_hdl_ratio",
    "2160-0": "creatinine", "33914-3": "egfr", "48642-3": "egfr", "48643-1": "egfr", "62238-1": "egfr",
    "98979-8": "egfr", "77147-7": "egfr", "3094-0": "bun", "2951-2": "sodium", "2823-3": "potassium",
    "2075-0": "chloride", "2028-9": "co2", "17861-6": "calcium", "2885-2": "total_protein",
    "1751-7": "albumin", "10834-0": "globulin", "2336-0": "globulin", "1759-0": "ag_ratio",
    "1975-2": "bilirubin_total", "6768-6": "alk_phos", "1742-6": "alt", "1920-8": "ast",
    "3016-3": "tsh", "1989-3": "vitamin_d", "62292-8": "vitamin_d", "30522-7": "hs_crp",
    "718-7": "hemoglobin", "6690-2": "wbc", "789-8": "rbc", "4544-3": "hematocrit", "777-3": "platelets",
    "787-2": "mcv", "785-6": "mch", "786-4": "mchc", "788-0": "rdw", "32623-1": "mpv",
    "2276-4": "ferritin", "2986-8": "testosterone", "3084-1": "uric_acid", "20448-7": "insulin",
    "1884-6": "apob", "10835-7": "lp_a", "2132-9": "vitamin_b12",
}
VITAL_LOINC = {"8480-6": "bp_systolic", "8462-4": "bp_diastolic", "29463-7": "weight", "3141-9": "weight",
               "8867-4": "pulse", "59408-5": "spo2", "2708-6": "spo2", "39156-5": "bmi", "8302-2": "height",
               "8310-5": "temperature", "9279-1": "respiratory_rate", "8280-0": "waist", "56086-2": "waist"}


def is_ccda(path: Path) -> bool:
    if Path(path).suffix.lower() != ".xml":
        return False
    with open(path, "rb") as f:
        head = f.read(4096)
    return b"ClinicalDocument" in head and b"urn:hl7-org:v3" in head


def _date(ts: str | None) -> str | None:
    """HL7 timestamp '20250825084900-0500' -> '2025-08-25' (the local date as written)."""
    if not ts or len(ts) < 8 or not ts[:8].isdigit():
        return None
    return f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}"


def _when(el) -> str | None:
    """effectiveTime value, else its low."""
    if el is None:
        return None
    et = el.find(H + "effectiveTime")
    if et is None:
        return None
    if et.get("value"):
        return _date(et.get("value"))
    low = et.find(H + "low")
    return _date(low.get("value")) if low is not None else None


def _sections(root):
    for s in root.iter(H + "section"):
        c = s.find(H + "code")
        yield (c.get("code") if c is not None else None), s


def _text(el) -> str:
    return re.sub(r"\s+", " ", "".join(el.itertext())).strip() if el is not None else ""


def _panel_names(section) -> dict[str, str]:
    """Narrative <content ID="result3">LIPID PANEL...</content> -> {'result3': 'LIPID PANEL...'}."""
    return {c.get("ID"): _text(c) for c in section.iter(H + "content") if c.get("ID")}


def parse(path: Path) -> dict:
    root = ET.parse(path).getroot()  # expat: no external entities, bounded expansion
    results: list[dict] = []
    vitals: list[dict] = []
    skipped: list[str] = []
    for code, sec in _sections(root):
        if code == RESULTS:
            panels = _panel_names(sec)
            for org in sec.iter(H + "organizer"):
                org_date = _when(org)
                for obs in org.iter(H + "observation"):
                    row = _result(obs, panels, org_date, skipped)
                    if row:
                        results.append(row)
        elif code == VITALS:
            for org in sec.iter(H + "organizer"):
                org_date = _when(org)
                for obs in org.iter(H + "observation"):
                    v = _vital(obs, org_date)
                    if v:
                        vitals.append(v)
    return {"results": results, "vitals": vitals, "skipped": skipped}


def _result(obs, panels: dict, org_date: str | None, skipped: list) -> dict | None:
    c = obs.find(H + "code")
    if c is None:
        return None
    loinc = c.get("code") if (c.get("codeSystem") == "2.16.840.1.113883.6.1") else None
    name = c.get("displayName") or _text(c.find(H + "originalText")) or loinc or ""
    ref_el = obs.find(f"{H}text/{H}reference")  # not `or`: a childless Element is falsy
    ref_id = ref_el.get("value", "") if ref_el is not None else ""
    panel = panels.get(re.sub(r"_attr\d+$", "", ref_id.lstrip("#")))
    name = name or (f"({panel})" if panel else "(unnamed)")
    v = obs.find(H + "value")
    if v is None:
        skipped.append(f"{name}: no value element")
        return None
    tr = v.find(H + "translation")
    if v.get(XSI_TYPE, "").endswith("PQ") and v.get("value") is not None:
        raw, unit = v.get("value"), v.get("unit")
        unit = None if unit in (None, "", "1") else unit
    elif tr is not None and tr.get("value") is not None:
        # a unit that isn't valid UCUM ("mg/dL (calc)", "% of total Hgb") is sent as nullFlavor="OTH"
        # with the number in <translation> and the printed unit in its <originalText>
        raw = tr.get("value")
        _, unit = split_range_unit(_text(tr.find(H + "originalText")))
    else:
        raw, unit = _text(v), None
    if raw and raw.lower().startswith("see note"):
        return None  # the lab chose not to report a number (e.g. a ratio when both parts are normal)
    if not raw:
        skipped.append(f"{name}: no result value (pending or not reported)")
        return None
    value, value_text, flag_in_value = parse_value(raw)
    ref = _text(obs.find(f"{H}referenceRange/{H}observationRange/{H}text")) or \
        _text(obs.find(f"{H}referenceRange/{H}observationRange/{H}value"))
    rng, ref_unit = split_range_unit(ref)
    if rng == "" and obs.find(f"{H}referenceRange/{H}observationRange/{H}value/{H}low") is not None:
        lo_el = obs.find(f"{H}referenceRange/{H}observationRange/{H}value/{H}low")
        hi_el = obs.find(f"{H}referenceRange/{H}observationRange/{H}value/{H}high")
        rng = f"{lo_el.get('value')}-{hi_el.get('value')}" if hi_el is not None else f">={lo_el.get('value')}"
    lo, hi = parse_range(rng)
    ic = obs.find(H + "interpretationCode")
    lab_flag = FLAG_WORDS.get((ic.get("code") or "").lower()) if ic is not None else None
    lab_flag = lab_flag or flag_in_value
    comp = computed_flag(value, value_text, lo, hi)
    row = {"test": name, "loinc": loinc, "canonical": LOINC.get(loinc or "") or canonical(name),
           "value": value, "value_text": value_text or raw, "unit": unit or ref_unit, "ref_low": lo, "ref_high": hi,
           "ref_text": rng or None, "flag": lab_flag or comp,
           "flag_source": "lab" if lab_flag else ("computed" if comp else None),
           "collected": _when(obs) or org_date, "panel": panel}
    if panel and re.search(r"urinalysis|urine", panel, re.I):
        from .labs import mark_urine
        mark_urine(row)
    if not row["collected"]:
        skipped.append(f"{name}: no date")
        return None
    return row


def _vital(obs, org_date: str | None) -> dict | None:
    c = obs.find(H + "code")
    v = obs.find(H + "value")
    if c is None or v is None or v.get("value") is None:
        return None
    name = VITAL_LOINC.get(c.get("code") or "")
    if not name:
        return None
    try:
        value = float(v.get("value"))
    except ValueError:
        return None
    unit = v.get("unit") or ""
    if name == "weight":
        name = "weight_kg" if unit.lower() in ("kg", "kilogram") else "weight_lb"
    return {"day": _when(obs) or org_date, "name": name, "value": value, "unit": unit}
