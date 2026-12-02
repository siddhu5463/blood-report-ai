# report_export.py
# WHAT THIS FILE DOES:
# Builds a downloadable PDF of everything the app found for one blood report:
# patient details, every value with its status, the AI analysis, medicine
# suggestions and (if run) the prescription check.

import io
from datetime import datetime
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

STATUS_COLORS = {
    "High":    colors.HexColor("#dc3545"),
    "Low":     colors.HexColor("#fd7e14"),
    "Normal":  colors.HexColor("#28a745"),
    "Unknown": colors.HexColor("#6c757d"),
}

_HEADER_STYLE = [
    ("BACKGROUND",     (0, 0), (-1, 0), colors.HexColor("#2C3E50")),
    ("TEXTCOLOR",      (0, 0), (-1, 0), colors.white),
    ("FONTNAME",       (0, 0), (-1, 0), "Helvetica-Bold"),
    ("FONTSIZE",       (0, 0), (-1, -1), 9),
    ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8F9FA")]),
    ("GRID",           (0, 0), (-1, -1), 0.5, colors.HexColor("#DEE2E6")),
    ("VALIGN",         (0, 0), (-1, -1), "TOP"),
]


def _text(value):
    """Escapes text for reportlab Paragraphs (AI text can contain <, > or &)."""
    return escape(str(value if value is not None else ""))


def build_analysis_pdf(extracted, analysis=None, suggestions=None, prescription_report=None):
    """
    Returns the PDF as bytes.

    extracted           = output of pdf_extractor.process_blood_report()
    analysis            = output of ai_analyzer.analyze_blood_report() (None or an error dict is fine)
    suggestions         = output of medicine_db.get_medicine_suggestions()
    prescription_report = output of prescription_checker.check_prescription()
    """
    styles = getSampleStyleSheet()
    body, small = styles["BodyText"], styles["Italic"]
    story = []

    def heading(text):
        story.append(Spacer(1, 0.15 * inch))
        story.append(Paragraph(_text(text), styles["Heading2"]))

    def table(rows, widths, extra_style=()):
        story.append(Spacer(1, 0.06 * inch))
        t = Table(rows, colWidths=widths, repeatRows=1)
        t.setStyle(TableStyle(list(_HEADER_STYLE) + list(extra_style)))
        story.append(t)

    story.append(Paragraph("Blood Report Analysis", styles["Title"]))
    story.append(Paragraph(
        _text(f"Generated {datetime.now():%Y-%m-%d %H:%M} — educational/demo use only, not for medical decisions."),
        small,
    ))

    # ── Patient
    info = extracted.get("patient_info", {})
    fields = [("Name", info.get("name")), ("Patient ID", info.get("patient_id")),
              ("Age", info.get("age")), ("Sex", info.get("sex")), ("Report date", info.get("report_date"))]
    rows = [[Paragraph(f"<b>{label}:</b> {_text(value)}", body)] for label, value in fields if value]
    if rows:
        heading("Patient")
        story.append(Table(rows, colWidths=[6.5 * inch]))

    # ── Blood values
    blood_values = extracted.get("blood_values", {})
    heading(f"Blood Values ({len(blood_values)} tests)")
    rows = [["Test", "Value", "Unit", "Reference", "Status"]]
    status_style = []
    for i, (marker, data) in enumerate(blood_values.items(), start=1):
        status = data.get("status", "Unknown")
        rows.append([marker, f"{data['value']:g}", data.get("unit", ""), data.get("ref_range", "N/A"), status])
        status_style.append(("TEXTCOLOR", (4, i), (4, i), STATUS_COLORS.get(status, colors.black)))
        if status in ("High", "Low"):
            status_style.append(("FONTNAME", (4, i), (4, i), "Helvetica-Bold"))
    table(rows, [2.0 * inch, 0.9 * inch, 0.9 * inch, 1.6 * inch, 0.9 * inch], status_style)

    # ── AI analysis
    heading("AI Analysis")
    if not analysis or "error" in analysis:
        reason = analysis.get("error") if analysis else "not run"
        story.append(Paragraph(_text(f"AI analysis unavailable: {reason}"), body))
    else:
        story.append(Paragraph(f"<b>Overall status:</b> {_text(analysis.get('overall_status'))}", body))
        story.append(Paragraph(f"<b>Summary:</b> {_text(analysis.get('summary'))}", body))
        if analysis.get("refer_to_specialist"):
            story.append(Paragraph(f"<b>Refer to specialist:</b> {_text(analysis.get('referral_reason'))}", body))
        flagged = analysis.get("flagged_values", [])
        if flagged:
            rows = [["Test", "Value", "Issue", "Scope", "Action / explanation"]]
            for item in flagged:
                rows.append([
                    Paragraph(_text(item.get("test")), body),
                    Paragraph(_text(item.get("value")), body),
                    item.get("issue", ""),
                    "HRT" if item.get("within_hrt_scope") else "Outside",
                    Paragraph(f"<b>{_text(item.get('action'))}</b> — {_text(item.get('explanation'))}", body),
                ])
            table(rows, [1.3 * inch, 1.0 * inch, 0.6 * inch, 0.7 * inch, 2.9 * inch])

    # ── Medicine suggestions
    if suggestions:
        heading("Medicine Suggestions (internal database only)")
        rows = [["Test", "Suggestion"]]
        for item in suggestions:
            if item["medicines"]:
                text = "<br/>".join(
                    f"<b>{_text(m['name'])}</b> ({_text(m['type'])}) — {_text(m['dosage'])}" for m in item["medicines"]
                )
            else:
                text = f"{_text(item['action'])}: {_text(item['note'])}"
            rows.append([Paragraph(_text(f"{item['test']} ({item['issue']})"), body), Paragraph(text, body)])
        table(rows, [1.8 * inch, 4.7 * inch])

    # ── Prescription check
    if prescription_report:
        r = prescription_report
        heading(f"Prescription Check — match score {r['match_score']}/100")
        story.append(Paragraph(
            _text(f"{r['covered_issues']} of {r['total_issues']} issues with suggestions are covered "
                  f"by the prescription ({r['total_prescribed']} medicine(s) prescribed)."),
            body,
        ))
        for title, lines in (
            # Plain words, not arrows: the built-in PDF fonts have no arrow character
            ("Matched", [f"{m['medicine']} for {m['test']} ({m['issue']})" for m in r["matched"]]),
            ("Not covered", [f"{m['name']} for {m['test']} ({m['issue']})" for m in r["missed_suggestions"]]),
            ("Extra (not in AI suggestions)", r["extra_prescriptions"]),
        ):
            if lines:
                story.append(Paragraph(f"<b>{title}:</b> " + _text("; ".join(lines)), body))

    story.append(Spacer(1, 0.25 * inch))
    story.append(Paragraph(
        "The doctor has final authority. This report is advisory only and is not a medical device.", small,
    ))

    buffer = io.BytesIO()
    SimpleDocTemplate(buffer, pagesize=letter, title="Blood Report Analysis",
                      leftMargin=0.75 * inch, rightMargin=0.75 * inch).build(story)
    return buffer.getvalue()
