"""End-to-end adversarial pipeline tests ('Break your own pipeline')."""

from __future__ import annotations

import csv
import sqlite3
from pathlib import Path

import pytest

from clinical_platform.config import PipelineConfig
from clinical_platform.pipeline import run_pipeline
from clinical_platform.query_engine import ClinicalQueryEngine

PATIENT_HDR = [
    "Id", "BIRTHDATE", "DEATHDATE", "SSN", "DRIVERS", "PASSPORT", "PREFIX", "FIRST", "LAST",
    "SUFFIX", "MAIDEN", "MARITAL", "RACE", "ETHNICITY", "GENDER", "BIRTHPLACE", "ADDRESS",
    "CITY", "STATE", "COUNTY", "ZIP", "LAT", "LON", "HEALTHCARE_EXPENSES", "HEALTHCARE_COVERAGE",
]
COND_HDR = ["START", "STOP", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION"]
MED_HDR = [
    "START", "STOP", "PATIENT", "PAYER", "ENCOUNTER", "CODE", "DESCRIPTION",
    "BASE_COST", "PAYER_COVERAGE", "DISPENSES", "TOTALCOST", "REASONCODE", "REASONDESCRIPTION",
]
OBS_HDR = ["DATE", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION", "VALUE", "UNITS", "TYPE"]


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def _build_adversarial_folder(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    p_rows, c_rows, m_rows, o_rows = [], [], [], []
    # 12 valid diabetic metformin adult patients + 1 underage patient (17 yrs at first metformin)
    for i in range(1, 14):
        pid = f"10000000-0000-0000-0000-{i:012d}"
        eid = f"20000000-0000-0000-0000-{i:012d}"
        birth = "1999-01-11" if i == 13 else "1970-05-01"  # Patient 13 is 16 on 2016-01-10
        p_rows.append([
            pid, birth, "", f"999-10-{i:04d}", f"S99910{i:02d}", f"X100{i:02d}X",
            "Mr.", f"Alice{i}", f"Bobson{i}", "", "", "M", "white", "nonhispanic", "F" if i % 2 == 0 else "M",
            "Boston MA", f"{i} Maple Ave", "Boston", "Massachusetts", "Suffolk", "02101", "42.3", "-71.0", "10", "5",
        ])
        c_rows.append(["2015-01-01", "", pid, eid, "44054006", "Diabetes"])
        m_rows.append([
            "2016-01-10T09:00:00Z", "", pid, "30000000-0000-0000-0000-000000000001", eid,
            "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet",
            "10", "0", "1", "10", "44054006", "Diabetes",
        ])
        if i <= 10:
            o_rows.append(["2016-02-01T08:00:00Z", pid, eid, "4548-4", "HbA1c", "6.4", "%", "numeric"])
        elif i == 11:
            # IFCC 48 mmol/mol -> 6.54% (MUST convert and count!)
            o_rows.append(["2016-02-01T08:00:00Z", pid, eid, "4548-4", "HbA1c", "48", "mmol/mol", "numeric"])
        elif i == 12:
            # Same calendar day -> MUST NOT count!
            o_rows.append(["2016-01-10T23:59:59Z", pid, eid, "4548-4", "HbA1c", "9.0", "%", "numeric"])
        else:
            # Underage patient with elevated HbA1c -> MUST NOT count!
            o_rows.append(["2016-02-01T08:00:00Z", pid, eid, "4548-4", "HbA1c", "7.5", "%", "numeric"])

    # Injected bad records
    # 1. Duplicate patient ID
    p_rows.append(p_rows[0])
    # 2. Death before birth
    p_rows.append(["10000000-0000-0000-0000-000000000999", "2000-01-01", "1995-01-01", "999-99-9999", "", "", "", "Ghost", "Bad", "", "", "S", "white", "nonhispanic", "M", "", "", "", "", "", "", "", "", "", ""])
    # 3. Unknown/orphan patient across all 3 event tables
    c_rows.append(["2018-01-01", "", "unknown-patient-id", "e1", "44054006", "Diabetes"])
    m_rows.append(["2018-01-01T00:00:00Z", "", "unknown-patient-id", "p1", "e2", "860975", "Metformin", "1", "0", "1", "1", "", ""])
    o_rows.append(["2018-01-01T00:00:00Z", "unknown-patient-id", "e3", "4548-4", "HbA1c", "7.0", "%", "numeric"])
    # 4. Impossible dates + stop_before_start + event_before_birth
    c_rows.append(["2021-02-30", "", p_rows[0][0], "e4", "44054006", "Diabetes"])
    m_rows.append(["2020-05-10T00:00:00Z", "2020-05-01T00:00:00Z", p_rows[0][0], "p1", "e5", "860975", "Metformin", "1", "0", "1", "1", "", ""])
    o_rows.append(["1969-12-31T00:00:00Z", p_rows[0][0], "e6", "4548-4", "HbA1c", "6.2", "%", "numeric"])
    # 5. Wrong unit, extreme value, non-numeric value, exact duplicate observation
    o_rows.append(["2017-01-01T00:00:00Z", p_rows[0][0], "e7", "4548-4", "HbA1c", "150", "mg/dL", "numeric"])
    o_rows.append(["2017-01-02T00:00:00Z", p_rows[0][0], "e8", "4548-4", "HbA1c", "999", "%", "numeric"])
    o_rows.append(["2017-01-03T00:00:00Z", p_rows[0][0], "e9", "4548-4", "HbA1c", "HIGH", "%", "numeric"])
    o_rows.append(o_rows[0])
    # 6. Duplicate prescription key (different cost)
    dup_med = list(m_rows[0])
    dup_med[7] = "99.99"
    m_rows.append(dup_med)

    _write_csv(folder / "patients.csv", PATIENT_HDR, p_rows)
    _write_csv(folder / "conditions.csv", COND_HDR, c_rows)
    _write_csv(folder / "medications.csv", MED_HDR, m_rows)
    _write_csv(folder / "observations.csv", OBS_HDR, o_rows)


def test_pipeline_catches_all_bad_inputs_and_preserves_answer_with_date_shift(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _build_adversarial_folder(data_dir)

    rep_plain = run_pipeline(PipelineConfig(data_dir=data_dir, output_dir=tmp_path / "out_plain", shift_dates=False, salt="test-salt"))
    rep_shift = run_pipeline(PipelineConfig(data_dir=data_dir, output_dir=tmp_path / "out_shift", shift_dates=True, salt="test-salt"))

    # Verify rejections were logged instead of silently dropped
    rej = rep_shift["rejections_by_table"]
    assert rej["patients"]["duplicate_patient_id"] == 1
    assert rej["patients"]["death_before_birth"] == 1
    assert rej["conditions"]["unknown_patient"] == 1
    assert rej["conditions"]["impossible_calendar_date"] == 1
    assert rej["medications"]["unknown_patient"] == 1
    assert rej["medications"]["stop_before_start"] == 1
    assert rej["medications"]["duplicate_prescription_key"] == 1
    assert rej["observations"]["unknown_patient"] == 1
    assert rej["observations"]["event_before_birth"] == 1
    assert rej["observations"]["incompatible_unit:mg/dL_expected_%"] == 1
    assert rej["observations"]["impossible_lab_value"] == 1
    assert rej["observations"]["invalid_numeric_value"] == 1
    assert rej["observations"]["exact_duplicate_observation"] == 1

    # Verify PII leak scanner passed with zero leaks
    assert rep_shift["pii_leak_scan"]["status"] == "PASS"
    assert rep_shift["pii_leak_scan"]["total_leaks"] == 0

    # Verify date shifting actually altered patient birth dates while preserving exact answer (11)
    with sqlite3.connect(tmp_path / "out_plain" / "clinical_store.db") as c1, sqlite3.connect(
        tmp_path / "out_shift" / "clinical_store.db"
    ) as c2:
        b1 = dict(c1.execute("SELECT patient_id, birth_date FROM patients").fetchall())
        b2 = dict(c2.execute("SELECT patient_id, birth_date FROM patients").fetchall())
        assert set(b1.keys()) == set(b2.keys())
        assert all(b1[k] != b2[k] for k in b1)

    ans_plain = ClinicalQueryEngine(tmp_path / "out_plain" / "clinical_store.db").answer_research_question()
    ans_shift = ClinicalQueryEngine(tmp_path / "out_shift" / "clinical_store.db").answer_research_question()
    assert ans_plain["cohort_count"] == 11
    assert ans_shift["cohort_count"] == 11


def test_pipeline_rejects_missing_files(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(FileNotFoundError):
        run_pipeline(PipelineConfig(data_dir=empty, output_dir=tmp_path / "out"))
