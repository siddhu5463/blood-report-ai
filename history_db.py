# history_db.py
# WHAT THIS FILE DOES:
# Saves analysed blood reports per patient in a local SQLite database,
# so a patient's results can be compared over time (trends, before/after treatment).
#
# PRIVACY: the database holds patient names and lab results. It stays on the machine
# running the app (set BLOOD_REPORT_DB to choose where) and is never sent anywhere.
# On Streamlit Cloud the disk is wiped on every redeploy, so history there is temporary.

import json
import logging
import os
import sqlite3
from datetime import date, datetime

logger = logging.getLogger(__name__)

DEFAULT_DB_PATH = os.getenv(
    "BLOOD_REPORT_DB",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "patient_history.db"),
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS patients (
    id          INTEGER PRIMARY KEY,
    patient_key TEXT NOT NULL UNIQUE,   -- patient ID from the report, or the name
    name        TEXT,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reports (
    id            INTEGER PRIMARY KEY,
    patient_id    INTEGER NOT NULL REFERENCES patients(id) ON DELETE CASCADE,
    report_date   TEXT,                 -- ISO date (YYYY-MM-DD) when the report has one
    saved_at      TEXT NOT NULL,
    file_hash     TEXT,                 -- the same PDF is only saved once per patient
    patient_info  TEXT NOT NULL,        -- JSON
    blood_values  TEXT NOT NULL,        -- JSON
    analysis      TEXT,                 -- JSON, or NULL if the AI step didn't run
    UNIQUE (patient_id, file_hash)
);
"""


def connect(path=None):
    """Opens (and if needed creates) the history database."""
    conn = sqlite3.connect(path or DEFAULT_DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(_SCHEMA)
    return conn


def parse_report_date(text):
    """
    Turns a report date like "03/15/2024" or "2024-03-15" into a date.
    Slashed dates are read US-style (month first) unless that's impossible (e.g. 15/03/2024).
    Returns None if the text isn't a recognisable date.
    """
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m-%d-%Y", "%m/%d/%y", "%m-%d-%y",
                "%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y", "%d-%m-%y"):
        try:
            return datetime.strptime(text.strip(), fmt).date()
        except ValueError:
            continue
    return None


def patient_key(patient_info):
    """
    The key a report is filed under: the patient ID if the report has one, otherwise
    the name (case and spacing ignored). None if the report names nobody.
    """
    if patient_info.get("patient_id"):
        return "id:" + patient_info["patient_id"].strip().upper()
    if patient_info.get("name"):
        return "name:" + " ".join(patient_info["name"].lower().split())
    return None


def save_report(conn, patient_info, blood_values, analysis=None, file_hash=None, key=None):
    """
    Saves one report under its patient (creating the patient if new).
    key = the patient key to use instead of patient_key(patient_info), e.g. typed in by staff
    Returns (report_id, created): created is False when this exact file was already saved.
    """
    key = key or patient_key(patient_info)
    if not key:
        raise ValueError("The report has no patient ID or name — enter one to save it.")

    now = datetime.now().isoformat(timespec="seconds")
    with conn:
        conn.execute(
            "INSERT INTO patients (patient_key, name, created_at) VALUES (?, ?, ?) "
            "ON CONFLICT(patient_key) DO UPDATE SET name = COALESCE(excluded.name, patients.name)",
            (key, patient_info.get("name"), now),
        )
        patient_id = conn.execute("SELECT id FROM patients WHERE patient_key = ?", (key,)).fetchone()["id"]

        if file_hash:
            existing = conn.execute(
                "SELECT id FROM reports WHERE patient_id = ? AND file_hash = ?", (patient_id, file_hash)
            ).fetchone()
            if existing:
                return existing["id"], False

        report_date = parse_report_date(patient_info.get("report_date"))
        cursor = conn.execute(
            "INSERT INTO reports (patient_id, report_date, saved_at, file_hash, patient_info, blood_values, analysis) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                patient_id,
                report_date.isoformat() if report_date else None,
                now,
                file_hash,
                json.dumps(patient_info),
                json.dumps(blood_values),
                json.dumps(analysis) if analysis and "error" not in analysis else None,
            ),
        )
    logger.info("💾 Saved report %s for patient %s", cursor.lastrowid, key)
    return cursor.lastrowid, True


def list_patients(conn):
    """All patients, most recently saved first, with how many reports each has."""
    rows = conn.execute(
        """
        SELECT p.id, p.patient_key, p.name, COUNT(r.id) AS report_count,
               MAX(COALESCE(r.report_date, substr(r.saved_at, 1, 10))) AS last_report
        FROM patients p LEFT JOIN reports r ON r.patient_id = p.id
        GROUP BY p.id
        ORDER BY MAX(r.saved_at) DESC
        """
    ).fetchall()
    return [dict(row) for row in rows]


def find_patient(conn, key):
    row = conn.execute("SELECT id, patient_key, name FROM patients WHERE patient_key = ?", (key,)).fetchone()
    return dict(row) if row else None


def get_reports(conn, patient_id):
    """A patient's reports, oldest first (by report date, or by when they were saved)."""
    rows = conn.execute(
        """
        SELECT id, report_date, saved_at, patient_info, blood_values, analysis FROM reports
        WHERE patient_id = ?
        ORDER BY COALESCE(report_date, substr(saved_at, 1, 10)), saved_at
        """,
        (patient_id,),
    ).fetchall()
    return [
        {
            "id":           row["id"],
            "date":         row["report_date"] or row["saved_at"][:10],
            "date_known":   row["report_date"] is not None,
            "patient_info": json.loads(row["patient_info"]),
            "blood_values": json.loads(row["blood_values"]),
            "analysis":     json.loads(row["analysis"]) if row["analysis"] else None,
        }
        for row in rows
    ]


def delete_patient(conn, patient_id):
    """Removes a patient and all their reports."""
    with conn:
        conn.execute("DELETE FROM patients WHERE id = ?", (patient_id,))


def _same_unit(a, b):
    return (a or "").strip().lower() == (b or "").strip().lower()


def marker_history(reports):
    """
    Regroups reports into one time series per marker:
    {"Testosterone": [{"date", "value", "unit", "status", "ref_range"}, ...], ...}
    Only points in the same unit as the latest result are kept, so a line never mixes units.
    """
    series = {}
    for report in reports:
        for marker, data in report["blood_values"].items():
            series.setdefault(marker, []).append({
                "date":      report["date"],
                "value":     data["value"],
                "unit":      data.get("unit", ""),
                "status":    data.get("status", "Unknown"),
                "ref_range": data.get("ref_range", "N/A"),
            })
    for marker, points in series.items():
        latest_unit = points[-1]["unit"]
        series[marker] = [p for p in points if _same_unit(p["unit"], latest_unit)]
    return series


def compare_latest(reports):
    """
    Compares the two most recent reports, marker by marker.
    Returns rows of {marker, previous, latest, unit, change, change_pct, previous_status, status}.
    change is None when there's no earlier value in the same unit.
    """
    if not reports:
        return []
    latest = reports[-1]["blood_values"]
    previous = reports[-2]["blood_values"] if len(reports) > 1 else {}

    rows = []
    for marker, data in latest.items():
        before = previous.get(marker)
        comparable = before is not None and _same_unit(before.get("unit"), data.get("unit"))
        change = round(data["value"] - before["value"], 4) if comparable else None
        rows.append({
            "marker":          marker,
            "previous":        before["value"] if comparable else None,
            "latest":          data["value"],
            "unit":            data.get("unit", ""),
            "change":          change,
            "change_pct":      round(change / before["value"] * 100, 1) if comparable and before["value"] else None,
            "previous_status": before.get("status") if comparable else None,
            "status":          data.get("status", "Unknown"),
        })
    return rows


def days_between(first, last):
    """Days between two ISO dates, e.g. to say "over 90 days"."""
    return (date.fromisoformat(last) - date.fromisoformat(first)).days
