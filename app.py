# app.py
# WHAT THIS FILE DOES:
# Builds a web dashboard using Streamlit
# User uploads a blood report PDF
# Shows AI analysis, medicine suggestions, prescription checker
# All in a clean visual interface - no HTML/CSS needed!

import streamlit as st
import plotly.graph_objects as go
import pandas as pd
import hashlib
import io
import os
import re

import history_db
from pdf_extractor        import process_blood_report
from ai_analyzer          import analyze_blood_report
from medicine_db          import load_medicines, get_medicine_suggestions
from prescription_checker import check_prescription
from report_export        import build_analysis_pdf

# ── Page config (must be first Streamlit command)
st.set_page_config(
    page_title="HRT Blood Report AI",
    page_icon="🩺",
    layout="wide"
)

# ── On Streamlit Cloud the API key lives in st.secrets — pass it on to ai_analyzer
try:
    if "GEMINI_API_KEY" in st.secrets and not os.getenv("GEMINI_API_KEY"):
        os.environ["GEMINI_API_KEY"] = st.secrets["GEMINI_API_KEY"]
except Exception:
    pass  # no secrets.toml — fall back to .env / environment variable

# ── Custom CSS for cleaner look
st.markdown("""
<style>
    .main-header { font-size: 2rem; font-weight: bold; color: #1f77b4; }
    .status-good    { background-color: #d4edda; padding: 10px; border-radius: 8px; }
    .status-warning { background-color: #fff3cd; padding: 10px; border-radius: 8px; }
    .status-urgent  { background-color: #f8d7da; padding: 10px; border-radius: 8px; }
</style>
""", unsafe_allow_html=True)


def render_match_score_gauge(score):
    """Creates a gauge chart for prescription match score using Plotly"""
    color = "#28a745" if score >= 80 else "#ffc107" if score >= 50 else "#dc3545"
    fig = go.Figure(go.Indicator(
        mode  = "gauge+number",
        value = score,
        title = {"text": "Prescription Match Score"},
        gauge = {
            "axis": {"range": [0, 100]},
            "bar":  {"color": color},
            "steps": [
                {"range": [0,  50],  "color": "#f8d7da"},
                {"range": [50, 80],  "color": "#fff3cd"},
                {"range": [80, 100], "color": "#d4edda"},
            ]
        }
    ))
    fig.update_layout(height=300)
    return fig


def render_blood_values_chart(blood_values):
    """Creates a bar chart showing blood values vs reference ranges"""
    names, values, colors_list, refs = [], [], [], []

    for test, data in blood_values.items():
        names.append(test)
        values.append(data["value"])
        refs.append(data.get("ref_range", "N/A"))

        # Color bars by status
        status = data.get("status", "unknown").lower()
        if status == "high":
            colors_list.append("#dc3545")   # red
        elif status == "low":
            colors_list.append("#fd7e14")   # orange
        elif status == "normal":
            colors_list.append("#28a745")   # green
        else:
            colors_list.append("#6c757d")   # grey - no reference range to compare with

    fig = go.Figure(go.Bar(
        x=names, y=values,
        marker_color=colors_list,
        text=[f"{v} ({s})" for v, s in zip(values, [d.get("status","?") for d in blood_values.values()])],
        textposition="outside",
        hovertemplate="<b>%{x}</b><br>Value: %{y}<br><extra></extra>"
    ))
    fig.update_layout(
        title="Blood Test Results Overview",
        xaxis_tickangle=-45,
        height=450,
        showlegend=False
    )
    return fig


def parse_ref_range(ref_range):
    """Reads "70 - 100", "< 5.7" or "> 40" back into (low, high); None if there's no range."""
    numbers = [float(n) for n in re.findall(r"\d+(?:\.\d+)?", ref_range or "")]
    if ref_range and ref_range.strip().startswith("<") and numbers:
        return None, numbers[0]
    if ref_range and ref_range.strip().startswith(">") and numbers:
        return numbers[0], None
    if len(numbers) == 2:
        return numbers[0], numbers[1]
    return None


def render_trend_chart(marker, points):
    """Line chart of one marker over time, with the latest reference range shaded green."""
    unit = points[-1]["unit"]
    fig = go.Figure(go.Scatter(
        x=[p["date"] for p in points],
        y=[p["value"] for p in points],
        mode="lines+markers+text",
        text=[f"{p['value']:g}" for p in points],
        textposition="top center",
        marker=dict(size=10, color=[
            {"High": "#dc3545", "Low": "#fd7e14", "Normal": "#28a745"}.get(p["status"], "#6c757d")
            for p in points
        ]),
        line=dict(color="#1f77b4"),
        hovertemplate="%{x}<br>%{y} " + unit + "<extra></extra>",
    ))
    values = [p["value"] for p in points]
    bottom, top = min(values), max(values)
    ref = parse_ref_range(points[-1]["ref_range"])
    if ref:
        low  = ref[0] if ref[0] is not None else min(values + [ref[1]]) * 0.8
        high = ref[1] if ref[1] is not None else max(values + [ref[0]]) * 1.2
        fig.add_hrect(y0=low, y1=high, fillcolor="#28a745", opacity=0.08, line_width=0)
        bottom, top = min(bottom, low), max(top, high)
    # Leave room above the highest point for its value label
    pad = (top - bottom) * 0.15 or abs(top) * 0.1 or 1
    fig.update_yaxes(range=[bottom - pad, top + pad])
    fig.update_layout(title=f"{marker} ({unit})" if unit else marker, height=280,
                      margin=dict(l=10, r=10, t=40, b=10), showlegend=False)
    fig.update_xaxes(type="category")
    return fig


def patient_label(patient):
    """How a stored patient is shown in lists, e.g. "John Doe (PT-00123) — 3 reports"."""
    key = patient["patient_key"]
    ident = key[3:] if key.startswith("id:") else None
    name = patient.get("name") or (key[5:].title() if key.startswith("name:") else key)
    count = patient.get("report_count")
    return f"{name}{f' ({ident})' if ident else ''}" + (f" — {count} report(s)" if count is not None else "")


# ════════════════════════════════════════════
# CACHED STEPS
# Streamlit re-runs this whole script on every click, so the slow steps are
# cached: the same PDF is only parsed once and only sent to Gemini once.
# ════════════════════════════════════════════

class AnalysisFailed(Exception):
    """Raised inside the cached call so that failed AI results are NOT cached (retry works)."""


@st.cache_data(show_spinner=False)
def cached_extract(file_bytes, sex):
    # pdfplumber can read straight from memory — no temp file needed
    return process_blood_report(io.BytesIO(file_bytes), sex=sex)


@st.cache_data(show_spinner=False, ttl=3600)
def _cached_analysis(blood_values, patient_info):
    result = analyze_blood_report(blood_values, patient_info)
    if "error" in result:
        raise AnalysisFailed(result)
    return result


def get_analysis(blood_values, patient_info):
    try:
        return _cached_analysis(blood_values, patient_info)
    except AnalysisFailed as failed:
        return failed.args[0]


@st.cache_resource
def get_history_db():
    return history_db.connect()


# ════════════════════════════════════════════
# PATIENT HISTORY PAGE
# ════════════════════════════════════════════

def render_history_page(conn):
    st.subheader("📈 Patient History")
    st.caption("Reports you save from the analysis page appear here, so results can be compared over time. "
               "Stored only on the machine running this app.")

    patients = history_db.list_patients(conn)
    if not patients:
        st.info("No saved reports yet. Analyse a report and click **💾 Save to patient history**.")
        return

    # Pre-select the patient whose report was analysed last
    keys = [p["patient_key"] for p in patients]
    last_key = st.session_state.get("last_patient_key")
    choice = st.selectbox(
        f"Patient ({len(patients)} stored)",
        patients,
        index=keys.index(last_key) if last_key in keys else 0,
        format_func=patient_label,
    )
    reports = history_db.get_reports(conn, choice["id"])
    if not reports:
        st.info("This patient has no saved reports.")
    else:
        first, last = reports[0]["date"], reports[-1]["date"]
        span = history_db.days_between(first, last)
        st.markdown(f"**{len(reports)} report(s)** from {first} to {last}" + (f" ({span} days)" if span else ""))
        if not all(r["date_known"] for r in reports):
            st.caption("Some reports had no readable report date, so the day they were saved is used instead.")

        if len(reports) < 2:
            st.info("Save another report for this patient to see changes and trends.")
        else:
            # ── Latest vs previous
            st.markdown("#### Latest vs previous report")
            arrows = {True: "▲", False: "▼"}
            table = []
            for row in history_db.compare_latest(reports):
                change = row["change"]
                status_change = (f"{row['previous_status']} → {row['status']}"
                                 if row["previous_status"] and row["previous_status"] != row["status"]
                                 else row["status"])
                table.append({
                    "Test":     row["marker"],
                    "Previous": row["previous"],
                    "Latest":   row["latest"],
                    "Unit":     row["unit"],
                    "Change":   "" if change is None else
                                ("=" if change == 0 else f"{arrows[change > 0]} {abs(change):g}"
                                 + (f" ({row['change_pct']:+g}%)" if row["change_pct"] is not None else "")),
                    "Status":   status_change,
                })
            st.dataframe(pd.DataFrame(table), use_container_width=True, hide_index=True)

            # ── Trend charts
            st.markdown("#### Trends")
            series = history_db.marker_history(reports)
            with_trend = [m for m, points in series.items() if len(points) > 1]
            flagged = [m for m in with_trend if series[m][-1]["status"] in ("High", "Low")]
            markers = st.multiselect("Tests to chart", with_trend, default=(flagged or with_trend)[:6])
            cols = st.columns(2)
            for i, marker in enumerate(markers):
                cols[i % 2].plotly_chart(render_trend_chart(marker, series[marker]), use_container_width=True)

    with st.expander("🗑️ Delete this patient"):
        st.warning(f"Permanently deletes **{patient_label(choice)}** and all their saved reports.")
        confirm = st.checkbox("I understand this can't be undone", key=f"confirm_delete_{choice['id']}")
        if st.button("Delete patient", disabled=not confirm):
            history_db.delete_patient(conn, choice["id"])
            st.session_state.pop("last_patient_key", None)
            st.rerun()


# ════════════════════════════════════════════
# MAIN APP
# ════════════════════════════════════════════

st.markdown('<div class="main-header">🩺 HRT Blood Report AI System</div>', unsafe_allow_html=True)
st.markdown("Upload a blood report PDF to get AI-powered analysis, medicine suggestions, and prescription review.")
st.divider()

# ── Sidebar
with st.sidebar:
    page = st.radio("View", ["🔬 Analyse a report", "📈 Patient history"], label_visibility="collapsed")
    st.divider()
    st.header("⚙️ Settings")
    st.info("This tool is for **educational/demo purposes** only. Not for medical use.")
    st.divider()
    st.markdown("**How to use:**")
    st.markdown("1. Upload a blood report PDF")
    st.markdown("2. View AI analysis")
    st.markdown("3. Check medicine suggestions")
    st.markdown("4. Enter doctor's prescription")
    st.markdown("5. See match score")
    st.divider()
    sex_choice = st.selectbox(
        "Patient sex (for reference ranges)",
        ["Auto-detect from report", "Male", "Female"],
        help="Some normal ranges differ by sex. Ranges printed on the report always take priority."
    )
    sex_override = None if sex_choice.startswith("Auto") else sex_choice

if page == "📈 Patient history":
    render_history_page(get_history_db())
    st.stop()

# ── File Upload
uploaded_file = st.file_uploader(
    "📂 Upload Blood Report PDF",
    type=["pdf"],
    help="Upload a patient blood report in PDF format"
)

if uploaded_file:

    # ── Run Phase 1
    file_bytes = uploaded_file.getvalue()
    file_hash  = hashlib.sha256(file_bytes).hexdigest()
    with st.spinner("📄 Extracting blood values from PDF..."):
        extracted = cached_extract(file_bytes, sex_override)

    if not extracted or not extracted["blood_values"]:
        st.error("❌ Could not extract blood values. Please check your PDF format.")
        st.stop()

    blood_values = extracted["blood_values"]
    patient_info = extracted["patient_info"]

    # Results for THIS report only — recomputed (from cache) on every run,
    # so nothing from a previously uploaded report can leak into the tabs
    analysis    = None
    suggestions = None
    rx_report   = None

    detected = [f"{patient_info['age']} years" if "age" in patient_info else "age unknown",
                patient_info.get("sex", "sex unknown")]
    from_report = sum(1 for d in blood_values.values() if d.get("ref_source") == "report")
    st.caption(f"👤 Patient: {', '.join(detected)} · "
               f"reference ranges from the report for {from_report}/{len(blood_values)} tests")
    if "sex" not in patient_info:
        st.warning("Patient sex not found on the report — using general (male) default ranges. "
                   "Set it in the sidebar if needed.")

    # Download / save buttons go here, but are filled in after the tabs have run
    # (they need the AI analysis and prescription check from the tabs below)
    actions = st.container()

    # ════════════════════════
    # TAB LAYOUT
    # ════════════════════════
    tab1, tab2, tab3, tab4 = st.tabs([
        "📊 Blood Values",
        "🧠 AI Analysis",
        "💊 Medicine Suggestions",
        "📋 Prescription Checker"
    ])

    # ── TAB 1: Blood Values
    with tab1:
        st.subheader("📊 Extracted Blood Values")

        # Summary metrics
        total   = len(blood_values)
        high    = sum(1 for d in blood_values.values() if d["status"] == "High")
        low     = sum(1 for d in blood_values.values() if d["status"] == "Low")
        normal  = sum(1 for d in blood_values.values() if d["status"] == "Normal")
        unknown = total - high - low - normal

        col1, col2, col3, col4 = st.columns(4)
        col1.metric("Total Tests",    total)
        col2.metric("🔴 High",        high)
        col3.metric("🟠 Low",         low)
        col4.metric("🟢 Normal",      normal)
        if unknown:
            st.caption(f"⚪ {unknown} test(s) have no reference range for this patient or unit, "
                       "so they are not marked High or Low.")

        # Chart
        st.plotly_chart(render_blood_values_chart(blood_values), use_container_width=True)

        # Data table
        st.subheader("Raw Values Table")
        df = pd.DataFrame([
            {
                "Test":       name,
                "Value":      data["value"],
                "Unit":       data["unit"],
                "Status":     data["status"],
                "Ref Range":  data.get("ref_range", "N/A")
            }
            for name, data in blood_values.items()
        ])
        st.dataframe(df, use_container_width=True)

    # ── TAB 2: AI Analysis
    with tab2:
        st.subheader("🧠 AI Analysis")

        with st.spinner("🤖 Asking Gemini AI to analyze blood values..."):
            result = get_analysis(blood_values, patient_info)

        if "error" in result:
            st.error(f"AI Error: {result['error']}")
            st.button("🔁 Retry AI Analysis")  # clicking re-runs the app, and failed results are not cached
        else:
            analysis = result

            # Overall status banner
            status = analysis.get("overall_status", "Unknown")
            if status == "Good":
                st.success(f"✅ Overall Status: {status}")
            elif status == "Needs Attention":
                st.warning(f"⚠️ Overall Status: {status}")
            else:
                st.error(f"🚨 Overall Status: {status}")

            st.info(f"📋 **Summary:** {analysis.get('summary', 'N/A')}")

            # Referral alert
            if analysis.get("refer_to_specialist"):
                st.error(f"🏥 **REFER TO SPECIALIST:** {analysis.get('referral_reason')}")

            # Flagged values
            flagged = analysis.get("flagged_values", [])
            if flagged:
                st.subheader(f"🚩 Flagged Values ({len(flagged)} issues)")
                for item in flagged:
                    scope_label = "✅ Within HRT Scope" if item.get("within_hrt_scope") else "⛔ Outside Scope"
                    with st.expander(f"{item.get('test')} — {item.get('issue')} | {scope_label}"):
                        col1, col2 = st.columns(2)
                        col1.markdown(f"**Value:** {item.get('value')}")
                        col1.markdown(f"**Issue:** {item.get('issue')}")
                        col2.markdown(f"**Scope:** {scope_label}")
                        col2.markdown(f"**Action:** {item.get('action')}")
                        st.markdown(f"**Explanation:** {item.get('explanation')}")
            else:
                st.success("✅ No flagged values — all results are normal!")

    # ── TAB 3: Medicine Suggestions
    with tab3:
        st.subheader("💊 Medicine Suggestions")

        if analysis is None:
            st.info("👈 Suggestions need the AI analysis — see the 🧠 AI Analysis tab.")
        else:
            medicines   = load_medicines()
            flagged     = analysis.get("flagged_values", [])
            suggestions = get_medicine_suggestions(flagged, medicines)

            for item in suggestions:
                if item["action"] == "REFER TO SPECIALIST":
                    st.error(f"⛔ **{item['test']}** — {item['note']}")
                elif item["medicines"]:
                    with st.expander(f"✅ {item['test']} ({item['issue']}) — {len(item['medicines'])} medicine(s) found"):
                        for med in item["medicines"]:
                            st.markdown(f"**💊 {med['name']}** ({med['type']})")
                            st.markdown(f"- Dosage: `{med['dosage']}`")
                            st.markdown(f"- Notes: {med['notes']}")
                            st.divider()
                else:
                    st.warning(f"⚠️ **{item['test']}** — {item['note']}")

            st.caption("⚕️ All suggestions are from the internal product database only.")

    # ── TAB 4: Prescription Checker
    with tab4:
        st.subheader("📋 Prescription Match Checker")

        if suggestions is None:
            st.info("👈 The prescription check needs the AI analysis — see the 🧠 AI Analysis tab.")
        else:
            st.markdown("Enter the doctor's prescribed medicines below (one per line):")

            prescription_input = st.text_area(
                "Doctor's Prescription",
                placeholder="Anastrozole\nMetformin\nOmega-3 Fish Oil",
                height=150
            )

            if st.button("🔍 Check Prescription Match", type="primary"):
                if not prescription_input.strip():
                    st.warning("Please enter at least one medicine.")
                    st.session_state.pop("rx", None)
                else:
                    # Parse input into list
                    prescribed = [
                        line.strip()
                        for line in prescription_input.strip().split("\n")
                        if line.strip()
                    ]
                    # Kept for this file only, so the result survives other clicks (and goes in the PDF)
                    st.session_state["rx"] = {"file_hash": file_hash, "prescribed": prescribed}

            rx = st.session_state.get("rx")
            if rx and rx["file_hash"] == file_hash:
                report = check_prescription(rx["prescribed"], suggestions)
                rx_report = report

                # Gauge chart
                st.plotly_chart(
                    render_match_score_gauge(report["match_score"]),
                    use_container_width=True
                )

                col1, col2, col3 = st.columns(3)
                col1.metric("Issues with Suggestions", report["total_issues"])
                col2.metric("Doctor Prescribed",       report["total_prescribed"])
                col3.metric("Issues Covered",          report["covered_issues"])

                # Matched
                if report["matched"]:
                    st.success(f"✅ **Matched ({len(report['matched'])})** — AI agrees with doctor")
                    for m in report["matched"]:
                        st.markdown(f"- **{m['medicine']}** → for {m['test']} ({m['issue']})")

                # Extra
                if report["extra_prescriptions"]:
                    st.info(f"➕ **Extra ({len(report['extra_prescriptions'])})** — doctor added, not in AI list")
                    for m in report["extra_prescriptions"]:
                        st.markdown(f"- {m}")

                # Missed
                if report["missed_suggestions"]:
                    st.warning(f"⚠️ **Not Covered ({len(report['missed_suggestions'])})** — none of the suggested options were prescribed")
                    for m in report["missed_suggestions"]:
                        st.markdown(f"- **{m['name']}** → for {m['test']} ({m['issue']})")

                st.caption("⚕️ Doctor has final authority. This tool is advisory only.")

    # ── Download / save (shown above the tabs)
    with actions:
        col_pdf, col_save = st.columns(2)

        stem = os.path.splitext(uploaded_file.name)[0]
        col_pdf.download_button(
            "📄 Download PDF report",
            data=build_analysis_pdf(extracted, analysis, suggestions, rx_report),
            file_name=f"{stem}_analysis.pdf",
            mime="application/pdf",
            help="Values, AI analysis, suggestions and the prescription check (if run).",
        )

        save_info = patient_info
        key = history_db.patient_key(patient_info)
        with col_save:
            if key is None:
                typed = st.text_input("Patient name or ID (not found on the report)", key=f"patient_{file_hash}")
                if typed.strip():
                    save_info = {**patient_info, "name": typed.strip()}
                    key = history_db.patient_key(save_info)
            if st.button("💾 Save to patient history", disabled=key is None,
                         help="Stores this report locally so it can be compared with later ones."):
                _, created = history_db.save_report(get_history_db(), save_info, blood_values,
                                                    analysis, file_hash, key=key)
                st.session_state["last_patient_key"] = key
                if created:
                    st.success("Saved. See **📈 Patient history** in the sidebar.")
                else:
                    st.info("This report was already saved for this patient.")
        st.divider()

else:
    # Show instructions when no file uploaded
    st.info("👆 Upload a blood report PDF above to get started!")
    col1, col2, col3, col4 = st.columns(4)
    col1.markdown("### 📄\n**Phase 1**\nPDF Extraction")
    col2.markdown("### 🧠\n**Phase 2**\nAI Analysis")
    col3.markdown("### 💊\n**Phase 3**\nMedicine Match")
    col4.markdown("### 📋\n**Phase 4**\nRx Checker")