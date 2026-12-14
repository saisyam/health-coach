"""Import lab results into DuckDB: C-CDA XML portal exports (preferred, see
ccda.py) or single reports as PDF, DOCX, HTML or images, read with Docling.

    python -m health_mcp.labs import FILE --person NAME [--collected YYYY-MM-DD] [--yes]
    python -m health_mcp.labs show --person NAME [--test hba1c]

Docling turns the report into tables on this computer (scanned pages are
OCR'd); this module finds the test, result, flag, units and reference range
columns, normalises common test names and stores one row per result.

Imports are a two-step affair on purpose: without --yes (or confirm=True in
the MCP tool) you get a preview to check against the paper. Table extraction
is good but not perfect, and a wrong lab value is worse than a missing one.

Docling downloads its layout models from Hugging Face once; after that it runs
offline. The report itself never leaves the computer.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path

LAB_NOTE = (
    "Values, units and reference ranges are as printed by the lab; ranges differ between labs, "
    "so compare a test with itself only when the unit matches. Flags are the lab's (or computed "
    "from its range when the lab printed none). This is not a diagnosis: discuss results with a doctor."
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS lab_reports (
    person VARCHAR, sha256 VARCHAR, file_name VARCHAR, collected DATE, results INTEGER,
    markdown VARCHAR, imported_at TIMESTAMPTZ, PRIMARY KEY (person, sha256)
);
CREATE TABLE IF NOT EXISTS lab_results (
    person VARCHAR, collected DATE, test VARCHAR, canonical VARCHAR, value DOUBLE, value_text VARCHAR,
    unit VARCHAR, ref_low DOUBLE, ref_high DOUBLE, ref_text VARCHAR, flag VARCHAR, flag_source VARCHAR,
    report_sha256 VARCHAR, imported_at TIMESTAMPTZ
);
ALTER TABLE lab_results ADD COLUMN IF NOT EXISTS loinc VARCHAR;
CREATE TABLE IF NOT EXISTS clinic_vitals (
    person VARCHAR, day DATE, name VARCHAR, value DOUBLE, unit VARCHAR, report_sha256 VARCHAR,
    imported_at TIMESTAMPTZ
);
"""

# canonical code -> patterns for the names labs print (matched case-insensitively, whole name)
ALIASES = {
    "hba1c": [r"(hemoglobin|hgb|hb)\s*a1c.*", r"a1c", r"glycated hemoglobin.*", r"glycohemoglobin.*"],
    "glucose": [r"glucose(,?\s*(fasting|serum|plasma))?", r"fasting glucose"],
    "total_cholesterol": [r"cholesterol,?\s*total", r"total cholesterol", r"cholesterol"],
    "hdl": [r"hdl(\s*-?\s*cholesterol| chol\.?)?(\s*\(.*\))?", r"hdl-c"],
    "ldl": [r"ldl(\s*-?\s*cholesterol| chol(esterol)?\.?)?(\s*calc.*|\s*\(.*\))*", r"ldl-c.*", r"ldl chol calc.*"],
    "non_hdl": [r"non[\s-]?hdl(\s*cholesterol)?.*"],
    "triglycerides": [r"triglycerides?"],
    "creatinine": [r"creatinine(,?\s*serum)?"],
    "egfr": [r"e?gfr.*", r"estimated gfr.*"],
    "alt": [r"alt(\s*\(sgpt\))?", r"alanine aminotransferase.*", r"sgpt"],
    "ast": [r"ast(\s*\(sgot\))?", r"aspartate aminotransferase.*", r"sgot"],
    "potassium": [r"potassium(,?\s*serum)?"],
    "sodium": [r"sodium(,?\s*serum)?"],
    "tsh": [r"tsh", r"thyroid stimulating hormone.*"],
    "vitamin_d": [r"vitamin d.*", r"25-?oh.*vitamin d.*"],
    "hs_crp": [r"(c-?reactive protein,?\s*(high sensitivity|cardiac)|hs-?crp|crp,?\s*high sensitivity).*"],
    "hemoglobin": [r"hemoglobin", r"hgb"],
    "ferritin": [r"ferritin"],
    "testosterone": [r"testosterone,?\s*total.*", r"testosterone"],
    "uric_acid": [r"uric acid"],
    "insulin": [r"insulin(,?\s*fasting)?"],
    "bun": [r"(blood )?urea nitrogen.*", r"bun"],
    "chloride": [r"chloride(,?\s*serum)?"],
    "co2": [r"carbon dioxide.*", r"co2.*", r"bicarbonate"],
    "calcium": [r"calcium(,?\s*serum)?"],
    "total_protein": [r"protein,?\s*total(,?\s*serum)?", r"total protein"],
    "albumin": [r"albumin(,?\s*serum)?"],
    "globulin": [r"globulin(,?\s*total)?"],
    "ag_ratio": [r"(albumin/globulin|a/g) ratio"],
    "bilirubin_total": [r"bilirubin,?\s*total", r"total bilirubin"],
    "alk_phos": [r"alkaline phosphatase.*", r"alk\.? phos.*"],
    "chol_hdl_ratio": [r"chol(esterol)?/hdl-?c? ratio", r"t\. chol/hdl ratio"],
    "wbc": [r"white blood cell count", r"wbc"],
    "rbc": [r"red blood cell count", r"rbc"],
    "hematocrit": [r"hematocrit", r"hct"],
    "platelets": [r"platelet count", r"platelets"],
    "mcv": [r"mcv"], "mch": [r"mch"], "mchc": [r"mchc"], "rdw": [r"rdw"], "mpv": [r"mpv"],
    "vitamin_b12": [r"vitamin b-?12.*", r"cobalamin.*"],
    "apob": [r"apolipoprotein b", r"apo\s*b"],
    "lp_a": [r"lipoprotein\s*\(a\)", r"lp\s*\(a\)"],
}

FLAG_WORDS = {"n": "normal", "h": "high", "high": "high", "hh": "critical high", "l": "low", "low": "low", "ll": "critical low",
              "a": "abnormal", "abnormal": "abnormal", "abn": "abnormal", "critical": "critical",
              "*": "abnormal", "!": "abnormal"}


class LabError(ValueError):
    pass


def canonical(name: str) -> str | None:
    n = re.sub(r"\s+", " ", name.strip().lower())
    for code, pats in ALIASES.items():
        if any(re.fullmatch(p, n) for p in pats):
            return code
    return None


def unit_key(unit: str | None) -> str:
    """Spellings of the same unit, for grouping: 'mg/dL (calc)' -> 'mg/dl', '% of total Hgb' -> '%'."""
    u = re.sub(r"\(.*?\)", "", (unit or "").lower()).strip()
    u = re.sub(r"^%.*", "%", u)
    return re.sub(r"\s+", "", u).replace("µ", "u").replace("mcg", "ug")


def parse_value(text: str) -> tuple[float | None, str, str | None]:
    """'212 H' -> (212.0, '212', 'high'); '<10' -> (10.0, '<10', None); '5.8 High' -> (5.8, '5.8', 'high')."""
    t = (text or "").strip()
    if not t:
        return None, "", None
    m = re.match(r"^([<>]=?|≤|≥)?\s*(-?\d+(?:[.,]\d+)?)\s*(.*)$", t)
    if not m:
        return None, t, None
    num = float(m.group(2).replace(",", "."))
    rest = m.group(3).strip().lower().strip("()")
    flag = FLAG_WORDS.get(rest) if rest else None
    return num, (m.group(1) or "") + m.group(2), flag


def parse_range(text: str) -> tuple[float | None, float | None]:
    """'65-99' -> (65, 99); '<200' -> (None, 200); '> OR = 40' -> (40, None); '>39' -> (39, None)."""
    t = (text or "").strip().lower().replace("–", "-").replace("or =", "=").replace(" ", "")
    m = re.fullmatch(r"(-?\d+(?:\.\d+)?)-(-?\d+(?:\.\d+)?)", t)
    if m:
        return float(m.group(1)), float(m.group(2))
    m = re.fullmatch(r"(<|<=|≤)=?(-?\d+(?:\.\d+)?)", t)
    if m:
        return None, float(m.group(2))
    m = re.fullmatch(r"(>|>=|≥)=?(-?\d+(?:\.\d+)?)", t)
    if m:
        return float(m.group(2)), None
    return None, None


def split_range_unit(text: str) -> tuple[str, str | None]:
    """'65-99 mg/dL' -> ('65-99', 'mg/dL'); '<200 (mg/dL)' -> ('<200', 'mg/dL');
    '(mg/dL (calc))' -> ('', 'mg/dL'); '<5.7 % of total Hgb' -> ('<5.7', '% of total Hgb')."""
    t = (text or "").strip()
    m = re.match(r"^((?:[<>]=?|≤|≥)\s*(?:or\s*=\s*)?-?\d+(?:\.\d+)?|-?\d+(?:\.\d+)?\s*[-–]\s*-?\d+(?:\.\d+)?)\s*(.*)$",
                 t, re.I)
    rng, unit = (m.group(1), m.group(2)) if m else ("", t)
    unit = unit.strip()
    while unit.startswith("(") and unit.endswith(")"):
        unit = unit[1:-1].strip()
    unit = re.sub(r"\s*\(calc\)$", "", unit).strip()
    return rng.strip(), (unit if unit and unit.lower() != "calc" else None)


NOISE = re.compile(r"notes/report:|reviewed date:.*|interpretation:.*|performing lab:.*|(non-)?fasting\s*[:;]?\s*(yes|no)?;?",
                   re.I)


def clean_name(name: str) -> str | None:
    """Drop status letters and merged boilerplate; None if what's left is prose, not a test name."""
    n = NOISE.sub(" ", name or "")
    n = re.sub(r"^\s*[FCP]\s+(?=[A-Z])", "", n)          # 'F CHOLESTEROL' (final/corrected/preliminary)
    n = re.sub(r"\s+", " ", n).strip(" :;,")
    if not n or len(n) > 50 or re.search(r"\.\s|\bthe\b|\bwhich\b|\bfor\b \w+ \w+", n, re.I) or \
            (n[0].islower() and len(n) > 4):  # 'pH' is a test; 'considerations ...' is prose
        return None
    return n


def clean_value(value: str) -> str:
    v = NOISE.sub(" ", value or "")
    v = re.sub(r"\b\d{1,2}:\d{2}(:\d{2})?\b", " ", v)    # times glued on from a 'Reviewed' line
    return re.sub(r"\s+", " ", v).strip(" ;")


def computed_flag(value: float | None, value_text: str, lo: float | None, hi: float | None) -> str | None:
    if value is None or (lo is None and hi is None):
        return None
    if value_text.startswith("<") and lo is not None and value <= lo:
        return "low"
    if value_text.startswith(">") and hi is not None and value >= hi:
        return "high"
    if value_text[:1] in "<>":
        return None  # a censored value inside the range says nothing definite
    if hi is not None and value > hi:
        return "high"
    if lo is not None and value < lo:
        return "low"
    return "normal"


DATE_LABELS = r"(?:date\s*(?:of\s*)?collect(?:ed|ion)|collect(?:ed|ion)\s*(?:date|on)?|specimen\s*collected|drawn)"
DATE_FORMS = [(r"\d{4}-\d{2}-\d{2}", "%Y-%m-%d"), (r"\d{1,2}/\d{1,2}/\d{4}", "%m/%d/%Y"),
              (r"\d{1,2}/\d{1,2}/\d{2}", "%m/%d/%y"), (r"[A-Z][a-z]{2,8}\.? \d{1,2},? \d{4}", None)]


def find_collected(text: str) -> str | None:
    """The collection date printed near a 'Collected' label, else an order date."""
    return _date_after(DATE_LABELS, text) or _date_after(r"order(?:ed)?\s*date", text)


def _date_after(labels: str, text: str) -> str | None:
    for m in re.finditer(labels + r"\s*:?\s*", text, re.I):
        tail = text[m.end():m.end() + 40]
        for pat, fmt in DATE_FORMS:
            d = re.match(pat, tail)
            if d:
                s = d.group(0)
                if fmt:
                    return datetime.strptime(s, fmt).date().isoformat()
                for f in ("%B %d, %Y", "%B %d %Y", "%b %d, %Y", "%b %d %Y", "%b. %d, %Y"):
                    try:
                        return datetime.strptime(s, f).date().isoformat()
                    except ValueError:
                        pass
    return None


def _role(header: str) -> str | None:
    h = header.strip().lower()
    if "previous" in h or "prior" in h or "last" in h:
        return None
    if re.search(r"refer|range|interval|normal|expected", h) and "out of" not in h and "in range" not in h:
        return "ref"
    if re.search(r"\bunits?\b", h):
        return "unit"
    if re.search(r"result|value|in range|out of range|observed|current", h):
        return "value"
    if re.fullmatch(r"flags?|abn(ormal)?|h/l", h):
        return "flag"
    if re.search(r"test|analyte|component|name|description|procedure", h):
        return "test"
    return None


def rows_from_table(headers: list[str], rows: list[list[str]]) -> list[dict]:
    roles = [_role(h) for h in headers]
    if "value" not in roles:
        # the real header row is sometimes a few rows down (accession and physician lines first)
        for i, r in enumerate(rows[:8]):
            cand = [_role(str(c)) for c in r]
            if "value" in cand:
                roles, rows = cand, rows[i + 1:]
                break
        else:
            return []
    test_i = roles.index("test") if "test" in roles else 0
    out: list[dict] = []
    for r in rows:
        cells = [str(c).strip() for c in r]
        if len(set(cells)) == 1:  # a merged row: notes spread across every column
            m = re.match(r"reference range:\s*(.+)", cells[0], re.I)
            if m and out and not out[-1]["ref_text"]:
                rng, _ = split_range_unit(m.group(1))
                out[-1]["ref_text"] = rng
                out[-1]["ref_low"], out[-1]["ref_high"] = parse_range(rng)
                out[-1]["flag"] = out[-1]["flag"] or computed_flag(out[-1]["value"], out[-1]["value_text"],
                                                                   out[-1]["ref_low"], out[-1]["ref_high"])
            continue
        cell = lambda role: next((cells[i] for i, x in enumerate(roles) if x == role and i < len(cells) and cells[i]), "")
        row = make_result(cells[test_i] if test_i < len(cells) else "", cell("value"), cell("ref"),
                          cell("unit"), cell("flag"))
        if row:
            out.append(row)
    return out


def make_result(name: str, raw_value: str, ref: str, unit: str = "", flag_cell: str = "",
                notes: str = "") -> dict | None:
    name = clean_name(name)
    raw = clean_value(raw_value)
    if not name or not raw or raw.lower().startswith("see note"):
        return None
    value, value_text, flag = parse_value(raw)
    if value is None and not value_text:
        return None
    rng, ref_unit = split_range_unit(ref)
    if not rng:
        m = re.search(r"reference range:\s*([<>]=?\s*\d+(?:\.\d+)?|\d+(?:\.\d+)?\s*-\s*\d+(?:\.\d+)?)", notes or "", re.I)
        rng = m.group(1) if m else ""
    if not unit and not ref_unit:
        m = re.search(r"\d\s*(mg/dL|mmol/L|g/dL|U/L|ng/mL|ng/dL|mIU/L|pg/mL|ug/dL|%)", notes or "", re.I)
        ref_unit = m.group(1) if m else None
    lo, hi = parse_range(rng)
    lab_flag = FLAG_WORDS.get(flag_cell.strip().lower()) or ("normal" if flag_cell.strip().upper() == "N" else None) \
        or flag
    comp = computed_flag(value, value_text, lo, hi)
    return {"test": name, "canonical": canonical(name), "value": value, "value_text": value_text or raw,
            "unit": (unit or "").strip() or ref_unit, "ref_low": lo, "ref_high": hi, "ref_text": rng or None,
            "flag": lab_flag or comp, "flag_source": "lab" if lab_flag else ("computed" if comp else None)}


def mark_urine(r: dict) -> None:
    """Urinalysis results get their own codes, so urine glucose never joins blood glucose."""
    r["canonical"] = "urine_" + re.sub(r"[^a-z0-9]+", "_", re.sub(r"^urine[-\s,]*", "", r["test"].lower())).strip("_")


def convert(path: Path):
    """Docling document for a file, offline once the models are cached."""
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    from docling.document_converter import DocumentConverter
    try:
        return DocumentConverter().convert(str(path)).document
    except Exception as e:  # models not downloaded yet
        if os.environ.get("HF_HUB_OFFLINE") != "1" or "offline" not in str(e).lower() and "not found" not in str(e).lower():
            raise
        print("Downloading Docling's layout models once (model files only; the report stays here)...",
              file=sys.stderr)
        os.environ["HF_HUB_OFFLINE"] = "0"
        return DocumentConverter().convert(str(path)).document


def extract(path: Path) -> dict:
    from . import ccda
    if ccda.is_ccda(path):
        x = ccda.parse(path)
        return {"collected": None, "results": x["results"], "vitals": x["vitals"], "markdown": None,
                "kind": "ccda", "skipped": x["skipped"]}
    doc = convert(path)
    md = doc.export_to_markdown()
    results = []
    for t in doc.tables:
        df = t.export_to_dataframe(doc=doc)
        results += rows_from_table([str(c) for c in df.columns], df.astype(str).values.tolist())
    if re.search(r"urinalysis|urine\s*analysis", md, re.I) and not re.search(r"lipid|metabolic|cbc|a1c", md, re.I):
        for r in results:
            mark_urine(r)
    return {"collected": find_collected(md), "results": results, "vitals": [], "markdown": md, "kind": "report",
            "skipped": []}


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class Labs:
    def __init__(self, db):
        self.db = db
        self.db.execute(SCHEMA)

    def imported(self, person: str, digest: str) -> dict | None:
        r = self.db.execute("SELECT file_name, collected::VARCHAR, results, imported_at FROM lab_reports "
                            "WHERE person = ? AND sha256 = ?", [person, digest]).fetchone()
        return None if not r else {"file": r[0], "collected": r[1], "results": r[2], "imported_at": str(r[3])}

    def import_file(self, person: str, path: Path, collected: str = "", confirm: bool = False) -> dict:
        path = Path(path).expanduser()
        if not path.is_file():
            raise LabError(f"No such file: {path.name}")
        digest = sha256(path)
        done = self.imported(person, digest)
        if done:
            return {"status": "already imported", **done}
        x = extract(path)
        given = None
        if collected:
            try:
                given = date.fromisoformat(collected).isoformat()
            except ValueError:
                raise LabError(f"Collection date must be YYYY-MM-DD, got {collected!r}.") from None
        for r in x["results"]:
            r["collected"] = r.get("collected") or given or x["collected"]
        seen = {(d, k, v) for d, k, v in self.db.execute(
            "SELECT collected::VARCHAR, coalesce(canonical, lower(test)), value_text FROM lab_results WHERE person = ?",
            [person]).fetchall()}
        fresh, dupes = [], 0
        for r in x["results"]:
            key = (r["collected"], r["canonical"] or r["test"].lower(), r["value_text"])
            if key in seen:
                dupes += 1
                continue
            seen.add(key)
            fresh.append(r)
        x["results"] = fresh
        vseen = {(d, n, v) for d, n, v in self.db.execute(
            "SELECT day::VARCHAR, name, value FROM clinic_vitals WHERE person = ?", [person]).fetchall()}
        x["vitals"] = [v for v in x["vitals"] if (v["day"], v["name"], v["value"]) not in vseen
                       and not vseen.add((v["day"], v["name"], v["value"]))]
        dates = sorted({r["collected"] for r in x["results"] if r["collected"]})
        undated = [r["test"] for r in x["results"] if not r["collected"]]
        preview = {"file": path.name, "kind": x["kind"], "collection_dates": dates,
                   "results": [{k: r.get(k) for k in ("collected", "test", "canonical", "value_text", "unit",
                                                      "ref_text", "flag")} for r in x["results"]],
                   "no_standard_name": sorted({r["test"] for r in x["results"] if not r["canonical"]})}
        if dupes:
            preview["already_stored"] = f"{dupes} results already in the database (same date, test and value); skipped."
        if x["vitals"]:
            preview["clinic_vitals"] = x["vitals"]
        if x["skipped"]:
            preview["skipped_rows"] = x["skipped"]
            preview["skipped_note"] = "Values whose test name couldn't be read reliably; not imported."
        if not x["results"] and not x["vitals"]:
            if dupes:
                return {"status": "nothing new", **preview}
            return {"status": "nothing found", **preview,
                    "note": "No result tables were recognised. The report may be an unusual layout, or have no results yet."}
        if not confirm:
            return {"status": "preview: nothing saved yet", **preview,
                    "next": "Check these against the report, then import again with confirm=True."}
        if undated:
            raise LabError(f"No collection date for {len(undated)} results; pass collected=YYYY-MM-DD.")
        now = datetime.now(timezone.utc)
        if x["results"]:
            self.db.executemany(
                "INSERT INTO lab_results (person, collected, test, canonical, value, value_text, unit, ref_low, "
                "ref_high, ref_text, flag, flag_source, report_sha256, imported_at, loinc) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(person, r["collected"], r["test"], r["canonical"], r["value"], r["value_text"], r["unit"],
                  r["ref_low"], r["ref_high"], r["ref_text"], r["flag"], r["flag_source"], digest, now,
                  r.get("loinc")) for r in x["results"]])
        if x["vitals"]:
            self.db.executemany("INSERT INTO clinic_vitals VALUES (?, ?, ?, ?, ?, ?, ?)",
                                [(person, v["day"], v["name"], v["value"], v["unit"], digest, now)
                                 for v in x["vitals"]])
        self.db.execute("INSERT INTO lab_reports VALUES (?, ?, ?, ?, ?, ?, ?)",
                        [person, digest, path.name, dates[-1] if dates else None, len(x["results"]),
                         x["markdown"], now])
        return {"status": "imported", "file": path.name, "collection_dates": dates, "results": len(x["results"]),
                "clinic_vitals": len(x["vitals"])}

    def results(self, person: str, test: str = "") -> dict:
        """Latest value per test with earlier values for the same test and unit."""
        q = ("SELECT collected::VARCHAR, test, canonical, value, value_text, unit, ref_text, flag, flag_source "
             "FROM lab_results WHERE person = ?")
        args = [person]
        if test:
            code = canonical(test) or test.lower()
            q += " AND (canonical = ? OR lower(test) LIKE ?)"
            args += [code, f"%{test.lower()}%"]
        rows = self.db.execute(q + " ORDER BY collected", args).fetchall()
        by: dict[tuple, list] = {}
        for c, t, code, v, vt, u, ref, fl, fs in rows:
            by.setdefault((code or t.lower(), unit_key(u)), []).append(
                {"collected": c, "test": t, "value": vt, "unit": u, "ref": ref, "flag": fl, "flag_source": fs})
        tests = []
        for (code, _), hist in sorted(by.items()):
            latest = hist[-1]
            tests.append({"test": code, "latest": latest,
                          "earlier": [{k: h[k] for k in ("collected", "value", "flag")} for h in hist[:-1]]})
        reports = self.db.execute("SELECT collected::VARCHAR, file_name, results FROM lab_reports "
                                  "WHERE person = ? ORDER BY collected", [person]).fetchall()
        vit = self.db.execute("SELECT day::VARCHAR, name, value, unit FROM clinic_vitals WHERE person = ? "
                              "ORDER BY day, name", [person]).fetchall()
        return {"reports": [{"collected": c, "file": f, "results": n} for c, f, n in reports],
                "tests": tests,
                "clinic_vitals": [{"day": d, "name": n, "value": v, "unit": u} for d, n, v, u in vit] if not test else [],
                "note": LAB_NOTE + " Clinic vitals are single office readings, kept apart from home readings."}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["import", "show"])
    ap.add_argument("file", nargs="?")
    ap.add_argument("--person", default="me")
    ap.add_argument("--collected", default="")
    ap.add_argument("--test", default="")
    ap.add_argument("--yes", action="store_true", help="save (without it, only a preview)")
    ap.add_argument("--db", type=Path)
    a = ap.parse_args()
    import duckdb

    from .pull import DEFAULT_DB
    db = duckdb.connect(str(a.db or Path(os.environ.get("HEALTH_MCP_DB", DEFAULT_DB))))
    labs = Labs(db)
    try:
        if a.cmd == "import":
            if not a.file:
                ap.error("import needs a file")
            print(json.dumps(labs.import_file(a.person, Path(a.file), a.collected, a.yes), indent=1))
        else:
            print(json.dumps(labs.results(a.person, a.test), indent=1))
    except LabError as e:
        sys.exit(str(e))
    finally:
        db.close()


if __name__ == "__main__":
    main()
