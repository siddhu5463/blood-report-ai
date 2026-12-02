from datetime import date

import pytest

import history_db


@pytest.fixture
def conn(tmp_path):
    return history_db.connect(str(tmp_path / "history.db"))


def report(**values):
    """Blood values like report(Testosterone=(280, "Low"))."""
    return {
        marker: {"value": value, "unit": "ng/dL", "status": status, "ref_range": "300 - 1000"}
        for marker, (value, status) in values.items()
    }


JOHN = {"patient_id": "pt-00123", "name": "John Doe", "report_date": "03/15/2024"}


@pytest.mark.parametrize("text, expected", [
    ("03/15/2024", date(2024, 3, 15)),
    ("2024-03-15", date(2024, 3, 15)),
    ("15/03/2024", date(2024, 3, 15)),   # can't be month-first, so day-first
    ("03/04/24",   date(2024, 3, 4)),    # ambiguous: read US-style
    ("not a date", None),
    (None,         None),
])
def test_parse_report_date(text, expected):
    assert history_db.parse_report_date(text) == expected


def test_patient_key_prefers_id_then_name():
    assert history_db.patient_key(JOHN) == "id:PT-00123"
    assert history_db.patient_key({"name": "  John   DOE "}) == "name:john doe"
    assert history_db.patient_key({"age": 40}) is None


def test_save_and_read_back(conn):
    report_id, created = history_db.save_report(conn, JOHN, report(Testosterone=(280, "Low")), file_hash="a")
    assert created
    [patient] = history_db.list_patients(conn)
    assert patient["name"] == "John Doe"
    assert patient["report_count"] == 1
    [saved] = history_db.get_reports(conn, patient["id"])
    assert saved["id"] == report_id
    assert saved["date"] == "2024-03-15"
    assert saved["blood_values"]["Testosterone"]["value"] == 280


def test_same_file_is_saved_once(conn):
    history_db.save_report(conn, JOHN, report(Testosterone=(280, "Low")), file_hash="a")
    _, created = history_db.save_report(conn, JOHN, report(Testosterone=(280, "Low")), file_hash="a")
    assert not created
    assert history_db.list_patients(conn)[0]["report_count"] == 1


def test_report_without_patient_needs_a_key(conn):
    with pytest.raises(ValueError):
        history_db.save_report(conn, {"age": 40}, report(Testosterone=(280, "Low")))
    _, created = history_db.save_report(conn, {"age": 40}, report(Testosterone=(280, "Low")), key="name:jo")
    assert created


def test_failed_analysis_is_not_stored(conn):
    history_db.save_report(conn, JOHN, report(Testosterone=(280, "Low")), analysis={"error": "quota"})
    patient = history_db.list_patients(conn)[0]
    assert history_db.get_reports(conn, patient["id"])[0]["analysis"] is None


def test_reports_are_ordered_by_report_date_not_save_order(conn):
    history_db.save_report(conn, {**JOHN, "report_date": "06/01/2024"}, report(Testosterone=(450, "Normal")), file_hash="b")
    history_db.save_report(conn, {**JOHN, "report_date": "01/10/2024"}, report(Testosterone=(250, "Low")), file_hash="a")
    patient = history_db.list_patients(conn)[0]
    reports = history_db.get_reports(conn, patient["id"])
    assert [r["date"] for r in reports] == ["2024-01-10", "2024-06-01"]


def test_patients_are_kept_apart(conn):
    history_db.save_report(conn, JOHN, report(Testosterone=(280, "Low")))
    history_db.save_report(conn, {"name": "Jane Roe"}, report(Testosterone=(40, "Normal")))
    assert sorted(p["patient_key"] for p in history_db.list_patients(conn)) == ["id:PT-00123", "name:jane roe"]


def test_compare_latest(conn):
    history_db.save_report(conn, {**JOHN, "report_date": "01/10/2024"},
                           report(Testosterone=(250, "Low"), Estradiol=(42, "High")), file_hash="a")
    history_db.save_report(conn, {**JOHN, "report_date": "04/10/2024"},
                           report(Testosterone=(500, "Normal"), DHEA=(90, "Low")), file_hash="b")
    reports = history_db.get_reports(conn, history_db.list_patients(conn)[0]["id"])
    rows = {r["marker"]: r for r in history_db.compare_latest(reports)}

    assert rows["Testosterone"]["change"] == 250
    assert rows["Testosterone"]["change_pct"] == 100.0
    assert rows["Testosterone"]["previous_status"] == "Low"
    assert rows["DHEA"]["change"] is None       # new test, nothing to compare with
    assert "Estradiol" not in rows              # only tests in the latest report
    assert history_db.days_between(reports[0]["date"], reports[-1]["date"]) == 91


def test_different_units_are_not_compared_or_mixed():
    older = {"date": "2024-01-01", "blood_values": {"Glucose": {"value": 110, "unit": "mg/dL", "status": "High"}}}
    newer = {"date": "2024-06-01", "blood_values": {"Glucose": {"value": 5.2, "unit": "mmol/L", "status": "Normal"}}}
    assert history_db.compare_latest([older, newer])[0]["change"] is None
    assert [p["value"] for p in history_db.marker_history([older, newer])["Glucose"]] == [5.2]


def test_marker_history(conn):
    for i, (value, status) in enumerate([(250, "Low"), (400, "Normal"), (600, "Normal")]):
        history_db.save_report(conn, {**JOHN, "report_date": f"0{i + 1}/01/2024"},
                               report(Testosterone=(value, status)), file_hash=str(i))
    reports = history_db.get_reports(conn, history_db.list_patients(conn)[0]["id"])
    series = history_db.marker_history(reports)["Testosterone"]
    assert [p["value"] for p in series] == [250, 400, 600]
    assert [p["date"] for p in series] == ["2024-01-01", "2024-02-01", "2024-03-01"]


def test_delete_patient_removes_reports(conn):
    history_db.save_report(conn, JOHN, report(Testosterone=(280, "Low")))
    patient_id = history_db.list_patients(conn)[0]["id"]
    history_db.delete_patient(conn, patient_id)
    assert history_db.list_patients(conn) == []
    assert conn.execute("SELECT COUNT(*) FROM reports").fetchone()[0] == 0
