"""Check the lab importer against the synthetic reports in tests/fixtures.
Run from the repo root: .venv/bin/python tests/check_labs.py"""
import sys
import tempfile
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
from health_mcp.labs import Labs, canonical, parse_range, parse_value  # noqa: E402

FIX = Path(__file__).parent / "fixtures"

assert parse_value("212 H") == (212.0, "212", "high")
assert parse_value("5.8 High") == (5.8, "5.8", "high")
assert parse_value("<10") == (10.0, "<10", None)
assert parse_range("> OR = 40") == (40.0, None) and parse_range("<200") == (None, 200.0)
assert parse_range("0.70-1.30") == (0.7, 1.3) and parse_range(">39") == (39.0, None)
for name, code in [("HEMOGLOBIN A1c", "hba1c"), ("Hemoglobin", "hemoglobin"), ("NON HDL CHOLESTEROL", "non_hdl"),
                   ("LDL Chol Calc (NIH)", "ldl"), ("Cholesterol, Total", "total_cholesterol"),
                   ("C-REACTIVE PROTEIN, HIGH SENSITIVITY", "hs_crp"), ("EGFR", "egfr")]:
    assert canonical(name) == code, (name, canonical(name))

with tempfile.TemporaryDirectory() as tmp:
    labs = Labs(duckdb.connect(str(Path(tmp) / "t.duckdb")))
    p = labs.import_file("alex", FIX / "lab_layout_a.pdf")
    assert p["status"].startswith("preview") and p["collection_dates"] == ["2026-11-20"], p
    got = {r["test"]: r for r in p["results"]}
    assert len(got) == 15, sorted(got)
    assert got["HEMOGLOBIN A1c"]["value_text"] == "5.9" and got["HEMOGLOBIN A1c"]["flag"] == "high"
    assert got["GLUCOSE"]["value_text"] == "98" and got["GLUCOSE"]["flag"] == "normal"
    assert got["HDL CHOLESTEROL"]["flag"] == "low" and got["EGFR"]["flag"] == "normal"
    assert not p["no_standard_name"], p["no_standard_name"]
    assert labs.db.execute("SELECT count(*) FROM lab_results").fetchone()[0] == 0, "preview wrote rows"

    assert labs.import_file("alex", FIX / "lab_layout_a.pdf", confirm=True)["results"] == 15
    assert labs.import_file("alex", FIX / "lab_layout_a.pdf", confirm=True)["status"] == "already imported"
    b = labs.import_file("alex", FIX / "lab_layout_b.pdf", confirm=True)
    assert b["collection_dates"] == ["2026-12-02"] and b["results"] == 9, b

    r = labs.results("alex", "a1c")
    a1c = r["tests"][0]
    print("HbA1c:", a1c["latest"]["value"], a1c["latest"]["flag"], "earlier:", a1c["earlier"])
    assert a1c["latest"]["value"] == "5.8" and a1c["earlier"][0]["value"] == "5.9"
    t = [x for x in labs.results("alex")["tests"] if x["test"] == "testosterone"][0]["latest"]
    assert t["value"] == "<10" and t["flag"] == "low", t  # censored below range
    ldl = [x for x in labs.results("alex", "ldl")["tests"]]
    print("LDL groups (by unit):", [(x["latest"]["unit"], x["latest"]["value"], len(x["earlier"])) for x in ldl])
# C-CDA XML
with tempfile.TemporaryDirectory() as tmp:
    labs = Labs(duckdb.connect(str(Path(tmp) / "c.duckdb")))
    p = labs.import_file("alex", FIX / "ccda_sample.xml")
    assert p["kind"] == "ccda" and p["collection_dates"] == ["2026-11-10"], p
    got = {r["test"]: r for r in p["results"]}
    assert set(got) == {"Glucose", "CHOLESTEROL, TOTAL", "LDL-CHOLESTEROL", "HDL CHOLESTEROL", "HEMOGLOBIN A1c"}, got
    assert got["Glucose"]["canonical"] == "urine_glucose"                      # urinalysis panel
    assert got["LDL-CHOLESTEROL"]["value_text"] == "141" and got["LDL-CHOLESTEROL"]["unit"] == "mg/dL"  # <translation>
    assert got["HEMOGLOBIN A1c"]["value_text"] == "5.9" and got["HEMOGLOBIN A1c"]["flag"] == "high"
    assert got["HDL CHOLESTEROL"]["ref_text"] == "40-200" and got["HDL CHOLESTEROL"]["flag"] == "normal"  # IVL_PQ
    assert any("Cologuard" in s for s in p["skipped_rows"]), p["skipped_rows"]   # pending result reported
    assert {(v["name"], v["value"]) for v in p["clinic_vitals"]} == {("bp_systolic", 131.0), ("weight_kg", 88.2)}
    labs.import_file("alex", FIX / "ccda_sample.xml", confirm=True)
    # the same results arriving in another file (overlapping exports) are not stored twice
    other = Path(tmp) / "copy.xml"
    other.write_text((FIX / "ccda_sample.xml").read_text() + "<!-- different bytes -->")
    again = labs.import_file("alex", other)
    assert again["status"] == "nothing new" and "already" in again["already_stored"], again
print("OK")
