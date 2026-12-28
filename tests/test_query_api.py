"""API tests covering aggregate counts, k-anonymity refusal, differencing detection, and safety."""

from __future__ import annotations

import csv
from pathlib import Path

from fastapi.testclient import TestClient

from clinical_platform.api import create_app
from clinical_platform.config import PipelineConfig
from clinical_platform.pipeline import run_pipeline

PATIENT_HDR = [
    "Id", "BIRTHDATE", "DEATHDATE", "SSN", "DRIVERS", "PASSPORT", "PREFIX", "FIRST", "LAST",
    "SUFFIX", "MAIDEN", "MARITAL", "RACE", "ETHNICITY", "GENDER", "BIRTHPLACE", "ADDRESS",
    "CITY", "STATE", "COUNTY", "ZIP", "LAT", "LON", "HEALTHCARE_EXPENSES", "HEALTHCARE_COVERAGE",
]


def _make_client(tmp_path: Path) -> TestClient:
    data = tmp_path / "api_data"
    data.mkdir(parents=True, exist_ok=True)
    p_rows, c_rows, m_rows, o_rows = [], [], [], []

    # 12 adult T2D metformin patients: 11 have HbA1c > 5.7, 1 has HbA1c == 5.7
    for i in range(1, 13):
        pid = f"a0000000-0000-0000-0000-{i:012d}"
        eid = f"b0000000-0000-0000-0000-{i:012d}"
        p_rows.append([
            pid, "1968-03-10", "", f"999-20-{i:04d}", f"S99920{i:02d}", f"X200{i:02d}X",
            "Ms.", f"SecretFirst{i}", f"SecretLast{i}", "", "", "M", "white", "nonhispanic",
            "F" if i == 1 else "M", "Boston MA", f"{i} Secret Ln", "Boston", "Massachusetts",
            "Suffolk", "02101", "42.3", "-71.0", "10", "5",
        ])
        c_rows.append(["2015-01-01", "", pid, eid, "44054006", "Diabetes"])
        if i == 1:
            # Rare condition with only 1 patient - must NOT appear in /catalog
            c_rows.append(["2015-02-01", "", pid, eid, "99999999", "Ultra rare syndrome"])
        m_rows.append(["2016-01-01T09:00:00Z", "", pid, "pay-1", eid, "860975", "Metformin 500 MG", "5", "0", "1", "5", "44054006", "Diabetes"])
        val = "5.7" if i == 1 else "6.9"
        o_rows.append(["2016-06-01T09:00:00Z", pid, eid, "4548-4", "HbA1c", val, "%", "numeric"])

    for name, hdr, rows in [
        ("patients.csv", PATIENT_HDR, p_rows),
        ("conditions.csv", ["START", "STOP", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION"], c_rows),
        ("medications.csv", ["START", "STOP", "PATIENT", "PAYER", "ENCOUNTER", "CODE", "DESCRIPTION", "BASE_COST", "PAYER_COVERAGE", "DISPENSES", "TOTALCOST", "REASONCODE", "REASONDESCRIPTION"], m_rows),
        ("observations.csv", ["DATE", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION", "VALUE", "UNITS", "TYPE"], o_rows),
    ]:
        with (data / name).open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(hdr)
            w.writerows(rows)

    out = tmp_path / "api_out"
    run_pipeline(PipelineConfig(data_dir=data, output_dir=out, shift_dates=True, salt="api-salt"))
    app = create_app(db_path=out / "clinical_store.db", report_path=out / "pipeline_report.json")
    return TestClient(app)


def test_api_flow_k_anonymity_differencing_and_no_pii(tmp_path: Path) -> None:
    client = _make_client(tmp_path)

    assert client.get("/").status_code == 200
    assert client.get("/health").json()["store_ready"] is True

    # Catalog suppresses rare condition with < 10 patients
    cat = client.get("/api/v1/catalog").json()
    codes = {c["snomed_code"] for c in cat["conditions"]}
    assert "44054006" in codes
    assert "99999999" not in codes

    # Research question returns 11 (>= 10)
    r1 = client.get("/api/v1/query/research-question")
    assert r1.status_code == 200
    body1 = r1.json()
    assert body1["cohort_count"] == 11
    assert "SecretFirst" not in r1.text
    assert "999-20-" not in r1.text

    # Single-patient probe (gender=F has count=1) refused with HTTP 403
    r_small = client.post("/api/v1/query/cohort", json={"conditions": ["44054006"], "gender": "F"})
    assert r_small.status_code == 403
    assert r_small.json()["error"] == "COHORT_BELOW_K_THRESHOLD"

    # Zero-patient probe also refused with HTTP 403
    r_zero = client.post("/api/v1/query/cohort", json={"conditions": ["00000000"]})
    assert r_zero.status_code == 403

    # Differencing attack: HbA1c >= 5.7 (12) vs earlier HbA1c > 5.7 (11) -> delta is 1 < 10!
    diff_payload = {
        "conditions": ["44054006"],
        "medications": ["metformin"],
        "min_age_at_first_medication": {"medication": "metformin", "min_age": 18},
        "lab": {"loinc_code": "4548-4", "operator": ">=", "value": 5.7, "after_first_medication": "metformin", "strictly_after_date": True},
    }
    r_alert = client.post("/api/v1/query/cohort", json=diff_payload)
    assert r_alert.status_code == 200
    assert r_alert.json()["privacy_audit"]["differencing_risk_alert"] is True
    assert r_alert.json()["privacy_audit"]["alert_reason"] == "superset_difference_below_k"

    # Same query in strict_mode is BLOCKED with HTTP 403
    diff_payload["strict_mode"] = True
    r_blocked = client.post("/api/v1/query/cohort", json=diff_payload)
    assert r_blocked.status_code == 403
    assert r_blocked.json()["error"] == "DIFFERENCING_RISK_BLOCKED"

    # Raw PII field probe rejected by Pydantic extra="forbid"
    assert client.post("/api/v1/query/cohort", json={"ssn": "999-20-0001"}).status_code == 422

    # SQL injection attempt harmlessly suppressed (0 < 10 -> 403) and patients table remains intact
    r_sqli = client.post("/api/v1/query/cohort", json={"medications": ["metformin'; DROP TABLE patients;--"]})
    assert r_sqli.status_code == 403
    assert client.get("/api/v1/stats").json()["table_counts"]["patients"] == 12

    # Audit endpoint records queries and alerts without leaking individual IDs
    audit = client.get("/api/v1/audit").json()
    assert audit["differencing_alerts"] >= 2
    assert "a0000000-" not in str(audit)
