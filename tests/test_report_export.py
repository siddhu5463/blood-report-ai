import io

import pdfplumber

from medicine_db import get_medicine_suggestions
from prescription_checker import check_prescription
from report_export import build_analysis_pdf

ANALYSIS = {
    "summary": "Glucose is <slightly> high & lipids too.",
    "flagged_values": [
        {"test": "Glucose", "value": "112 mg/dL", "issue": "High", "explanation": "Above 100 mg/dL",
         "within_hrt_scope": True, "action": "Monitor"},
        {"test": "Estradiol", "value": "42 pg/mL", "issue": "High", "explanation": "e",
         "within_hrt_scope": True, "action": "Adjust Treatment"},
    ],
    "refer_to_specialist": False,
    "referral_reason": "",
    "overall_status": "Needs Attention",
}


def pdf_text(pdf_bytes):
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        return "\n".join(page.extract_text() for page in pdf.pages)


def test_full_report(sample_pdf, medicines):
    from pdf_extractor import process_blood_report

    extracted = process_blood_report(sample_pdf)
    suggestions = get_medicine_suggestions(ANALYSIS["flagged_values"], medicines)
    rx = check_prescription(["Anastrozole", "Aspirin"], suggestions)

    pdf = build_analysis_pdf(extracted, ANALYSIS, suggestions, rx)
    assert pdf.startswith(b"%PDF")
    text = pdf_text(pdf)

    assert "Name: John Doe" in text
    assert "Patient ID: PT-00123" in text
    assert "AST 42 U/L 10 - 40 High" in text
    assert "Glucose is <slightly> high & lipids too." in text   # escaped, not treated as markup
    assert "Metformin" in text
    assert "match score 50/100" in text
    assert "Extra (not in AI suggestions): Aspirin" in text
    assert "Matched: Anastrozole for Estradiol (High)" in text


def test_report_without_ai():
    extracted = {"patient_info": {}, "blood_values": {
        "Glucose": {"value": 95.0, "unit": "mg/dL", "status": "Normal", "ref_range": "70 - 100"}}}
    text = pdf_text(build_analysis_pdf(extracted, {"error": "GEMINI_API_KEY not found"}))
    assert "Glucose 95 mg/dL 70 - 100 Normal" in text
    assert "AI analysis unavailable: GEMINI_API_KEY not found" in text
    assert "Patient" not in text.split("Blood Values")[0].replace("Blood Report", "")
