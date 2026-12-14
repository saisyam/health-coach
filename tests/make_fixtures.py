"""Generate two synthetic lab reports (made-up person and values) in the two
common US layouts, for testing the importer. Run: python tests/make_fixtures.py"""
from pathlib import Path
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

OUT = Path(__file__).parent / "fixtures"
ss = getSampleStyleSheet()
grid = TableStyle([("GRID", (0, 0), (-1, -1), 0.4, colors.grey), ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
                   ("FONTSIZE", (0, 0), (-1, -1), 9)])


def doc(name, story):
    SimpleDocTemplate(str(OUT / name), pagesize=letter).build(story)


# Layout A: Test Name | In Range | Out Of Range | Reference Range | Lab
a = [Paragraph("Example Diagnostics - Patient Report", ss["Title"]),
     Paragraph("Patient: Alex Sample &nbsp; DOB: 01/01/1980 &nbsp; Sex: M", ss["Normal"]),
     Paragraph("Collected: 11/20/2026 07:45 AM &nbsp; Received: 11/20/2026 &nbsp; Reported: 11/21/2026", ss["Normal"]),
     Spacer(1, 10), Paragraph("LIPID PANEL", ss["Heading3"]),
     Table([["Test Name", "In Range", "Out Of Range", "Reference Range", "Units"],
            ["CHOLESTEROL, TOTAL", "", "212 H", "<200", "mg/dL"],
            ["HDL CHOLESTEROL", "", "38 L", "> OR = 40", "mg/dL"],
            ["TRIGLYCERIDES", "", "186 H", "<150", "mg/dL"],
            ["LDL-CHOLESTEROL", "", "139 H", "<100", "mg/dL (calc)"],
            ["NON HDL CHOLESTEROL", "", "174 H", "<130", "mg/dL (calc)"]], style=grid),
     Spacer(1, 10), Paragraph("HEMOGLOBIN A1c", ss["Heading3"]),
     Table([["Test Name", "In Range", "Out Of Range", "Reference Range", "Units"],
            ["HEMOGLOBIN A1c", "", "5.9 H", "<5.7", "% of total Hgb"],
            ["GLUCOSE", "98", "", "65-99", "mg/dL"]], style=grid),
     Spacer(1, 10), Paragraph("COMPREHENSIVE METABOLIC PANEL", ss["Heading3"]),
     Table([["Test Name", "In Range", "Out Of Range", "Reference Range", "Units"],
            ["CREATININE", "1.02", "", "0.70-1.30", "mg/dL"],
            ["EGFR", "91", "", "> OR = 60", "mL/min/1.73m2"],
            ["ALT", "", "52 H", "9-46", "U/L"],
            ["AST", "31", "", "10-40", "U/L"],
            ["POTASSIUM", "4.3", "", "3.5-5.3", "mmol/L"]], style=grid),
     Spacer(1, 10), Paragraph("OTHER", ss["Heading3"]),
     Table([["Test Name", "In Range", "Out Of Range", "Reference Range", "Units"],
            ["TSH", "2.10", "", "0.40-4.50", "mIU/L"],
            ["VITAMIN D, 25-OH, TOTAL", "", "22 L", "30-100", "ng/mL"],
            ["C-REACTIVE PROTEIN, HIGH SENSITIVITY", "", "3.4 H", "<1.0", "mg/L"]], style=grid)]
doc("lab_layout_a.pdf", a)

# Layout B: Test | Current Result and Flag | Previous Result and Date | Units | Reference Interval
b = [Paragraph("Sample Laboratories", ss["Title"]),
     Paragraph("Patient Name: Sample, Alex &nbsp; Date Collected: 2026-12-02 &nbsp; Date Reported: 2026-12-03",
               ss["Normal"]), Spacer(1, 10),
     Table([["Test", "Current Result and Flag", "Previous Result and Date", "Units", "Reference Interval"],
            ["Hemoglobin A1c", "5.8 High", "5.9 11/20/2026", "%", "4.8-5.6"],
            ["Glucose", "101 High", "98 11/20/2026", "mg/dL", "70-99"],
            ["Cholesterol, Total", "205 High", "212 11/20/2026", "mg/dL", "100-199"],
            ["Triglycerides", "171 High", "186 11/20/2026", "mg/dL", "0-149"],
            ["HDL Cholesterol", "41", "38 11/20/2026", "mg/dL", ">39"],
            ["LDL Chol Calc (NIH)", "131 High", "139 11/20/2026", "mg/dL", "0-99"],
            ["Hemoglobin", "15.1", "", "g/dL", "13.0-17.7"],
            ["Ferritin", "212", "", "ng/mL", "30-400"],
            ["Testosterone, Total", "<10", "", "ng/dL", "264-916"]], style=grid)]
doc("lab_layout_b.pdf", b)
print("wrote", sorted(p.name for p in OUT.glob("*.pdf")))
