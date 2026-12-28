"""End-to-end demo script: runs the pipeline, answers the research question, proves date-shift
invariance, and demonstrates adversarial bad-input handling."""

from __future__ import annotations

import argparse
import csv
import json
import sys
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

# Allow running directly via `python scripts/run_demo.py`
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from clinical_platform.api import create_app
from clinical_platform.config import PipelineConfig
from clinical_platform.pipeline import run_pipeline
from clinical_platform.query_engine import ClinicalQueryEngine


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def _create_adversarial_dataset(folder: Path) -> None:
    """Create a small synthetic dataset containing 12 clean diabetic metformin patients
    plus deliberately broken inputs covering 6 distinct failure modes."""
    folder.mkdir(parents=True, exist_ok=True)

    p_hdr = ["Id", "BIRTHDATE", "DEATHDATE", "SSN", "DRIVERS", "PASSPORT", "PREFIX", "FIRST", "LAST", "SUFFIX", "MAIDEN", "MARITAL", "RACE", "ETHNICITY", "GENDER", "BIRTHPLACE", "ADDRESS", "CITY", "STATE", "COUNTY", "ZIP", "LAT", "LON", "HEALTHCARE_EXPENSES", "HEALTHCARE_COVERAGE"]
    p_rows = []
    c_rows = []
    m_rows = []
    o_rows = []

    for i in range(1, 13):
        pid = f"10000000-0000-0000-0000-{i:012d}"
        eid = f"20000000-0000-0000-0000-{i:012d}"
        p_rows.append([
            pid, "1970-05-01", "", f"999-10-{i:04d}", f"S99900{i:02d}", f"X9000{i:02d}X",
            "Mr.", f"SynthFirst{i}", f"SynthLast{i}", "", "", "M", "white", "nonhispanic", "M",
            "Boston MA US", f"{i} Test Street", "Boston", "Massachusetts", "Suffolk", "02101", "42.3", "-71.0", "100", "50"
        ])
        c_rows.append(["2015-01-10", "", pid, eid, "44054006", "Diabetes"])
        m_rows.append(["2016-01-10T09:00:00Z", "", pid, "30000000-0000-0000-0000-000000000001", eid, "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", "10", "0", "1", "10", "44054006", "Diabetes"])
        if i <= 10:
            # Valid HbA1c > 5.7 on later day
            o_rows.append(["2016-06-01T10:00:00Z", pid, eid, "4548-4", "Hemoglobin A1c", "6.8", "%", "numeric"])
        elif i == 11:
            # Convertible IFCC HbA1c (48 mmol/mol -> 6.54%) - SHOULD BE CONVERTED & COUNTED!
            o_rows.append(["2016-06-01T10:00:00Z", pid, eid, "4548-4", "Hemoglobin A1c", "48", "mmol/mol", "numeric"])
        else:
            # Same-day HbA1c > 5.7 - MUST NOT count as "strictly later day"
            o_rows.append(["2016-01-10T23:59:00Z", pid, eid, "4548-4", "Hemoglobin A1c", "8.1", "%", "numeric"])

    # --- Inject bad inputs ---
    # 1. Duplicate patient ID
    p_rows.append(p_rows[0])
    # 2. Death before birth
    p_rows.append(["10000000-0000-0000-0000-000000000999", "2000-01-01", "1990-01-01", "999-99-9999", "", "", "", "Bad", "Patient", "", "", "S", "white", "nonhispanic", "F", "", "", "", "", "", "", "", "", "", ""])
    # 3. Unknown / orphan patient records
    c_rows.append(["2018-01-01", "", "ghost-patient-000", "enc-ghost", "44054006", "Diabetes"])
    m_rows.append(["2018-01-01T00:00:00Z", "", "ghost-patient-000", "pay-1", "enc-ghost", "860975", "Metformin 500 MG", "10", "0", "1", "10", "", ""])
    o_rows.append(["2018-01-01T00:00:00Z", "ghost-patient-000", "enc-ghost", "4548-4", "HbA1c", "7.2", "%", "numeric"])
    # 4. Impossible dates & stop before start
    c_rows.append(["2021-02-30", "", p_rows[0][0], "enc-bad-d", "44054006", "Diabetes"])
    m_rows.append(["2020-05-10T00:00:00Z", "2020-05-01T00:00:00Z", p_rows[0][0], "pay-1", "enc-bad-stop", "860975", "Metformin 500 MG", "10", "0", "1", "10", "", ""])
    o_rows.append(["1965-01-01T00:00:00Z", p_rows[0][0], "enc-pre-birth", "4548-4", "HbA1c", "6.0", "%", "numeric"])
    # 5. Incompatible lab unit & impossible lab value & non-numeric value
    o_rows.append(["2017-01-01T00:00:00Z", p_rows[0][0], "enc-bad-u", "4548-4", "HbA1c", "150", "mg/dL", "numeric"])
    o_rows.append(["2017-01-02T00:00:00Z", p_rows[0][0], "enc-bad-v", "4548-4", "HbA1c", "999", "%", "numeric"])
    o_rows.append(["2017-01-03T00:00:00Z", p_rows[0][0], "enc-bad-t", "4548-4", "HbA1c", "HIGH", "%", "numeric"])
    # 6. Exact duplicate observation
    o_rows.append(o_rows[0])

    _write_csv(folder / "patients.csv", p_hdr, p_rows)
    _write_csv(folder / "conditions.csv", ["START", "STOP", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION"], c_rows)
    _write_csv(folder / "medications.csv", ["START", "STOP", "PATIENT", "PAYER", "ENCOUNTER", "CODE", "DESCRIPTION", "BASE_COST", "PAYER_COVERAGE", "DISPENSES", "TOTALCOST", "REASONCODE", "REASONDESCRIPTION"], m_rows)
    _write_csv(folder / "observations.csv", ["DATE", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION", "VALUE", "UNITS", "TYPE"], o_rows)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run full hackathon demo.")
    parser.add_argument("--data-dir", required=True, help="Path to folder containing the 4 raw CSVs.")
    args = parser.parse_args()
    data_dir = Path(args.data_dir)

    print("============================================================")
    print("  MINI CLINICAL DATA PLATFORM - FULL LIVE DEMO")
    print("============================================================")

    with tempfile.TemporaryDirectory(prefix="clinical_demo_") as tmp:
        tmp_path = Path(tmp)

        # 1. Real dataset WITHOUT date shifting vs WITH date shifting
        print("\n[1/4] Running pipeline on REAL dataset (no date shift)...")
        rep_plain = run_pipeline(PipelineConfig(data_dir=data_dir, output_dir=tmp_path / "plain", shift_dates=False, salt="demo-salt-fixed"))
        ans_plain = ClinicalQueryEngine((tmp_path / "plain" / "clinical_store.db")).answer_research_question()["cohort_count"]

        print("[2/4] Running pipeline on REAL dataset (WITH deterministic date shift)...")
        rep_shift = run_pipeline(PipelineConfig(data_dir=data_dir, output_dir=tmp_path / "shifted", shift_dates=True, salt="demo-salt-fixed"))
        eng_shift = ClinicalQueryEngine(tmp_path / "shifted" / "clinical_store.db")
        ans_shift = eng_shift.answer_research_question()

        print(f"      Source rows: patients={rep_shift['tables']['patients']['source_rows']:,}, "
              f"conditions={rep_shift['tables']['conditions']['source_rows']:,}, "
              f"medications={rep_shift['tables']['medications']['source_rows']:,}, "
              f"observations={rep_shift['tables']['observations']['source_rows']:,}")
        print(f"      Rejected/deduplicated rows logged: {rep_shift['total_rejected_rows']:,}")
        print(f"      PII leak scan: {rep_shift['pii_leak_scan']['status']} ({rep_shift['pii_leak_scan']['total_leaks']} leaks)")
        print(f"      Research question answer (unshifted): {ans_plain}")
        print(f"      Research question answer (shifted):   {ans_shift['cohort_count']}")
        print(f"      Date-shift invariance check: {'PASS' if ans_plain == ans_shift['cohort_count'] else 'FAIL'}")

        # 3. API privacy & differencing demo on real shifted store
        print("\n[3/4] Testing Query API privacy guardrails on real shifted store...")
        app = create_app(db_path=tmp_path / "shifted" / "clinical_store.db", report_path=tmp_path / "shifted" / "pipeline_report.json")
        client = TestClient(app)

        r_ok = client.get("/api/v1/query/research-question")
        print(f"      GET /api/v1/query/research-question -> HTTP {r_ok.status_code}, count={r_ok.json()['cohort_count']}")

        r_small = client.post("/api/v1/query/cohort", json={
            "conditions": ["44054006"],
            "medications": ["metformin"],
            "min_age_at_first_medication": {"medication": "metformin", "min_age": 18},
            "lab": {"loinc_code": "4548-4", "operator": ">", "value": 9.5, "after_first_medication": "metformin", "strictly_after_date": True},
        })
        print(f"      Small-cohort probe (HbA1c > 9.5%)   -> HTTP {r_small.status_code}, error={r_small.json()['error']}")

        r_diff = client.post("/api/v1/query/cohort", json={
            "conditions": ["44054006"],
            "medications": ["metformin"],
            "min_age_at_first_medication": {"medication": "metformin", "min_age": 18},
            "lab": {"loinc_code": "4548-4", "operator": ">=", "value": 5.7, "after_first_medication": "metformin", "strictly_after_date": True},
        })
        pa = r_diff.json()["privacy_audit"]
        print(f"      Differencing pair (HbA1c >= 5.7%)   -> HTTP {r_diff.status_code}, differencing_alert={pa['differencing_risk_alert']} ({pa['alert_reason']})")

        r_sqli = client.post("/api/v1/query/cohort", json={"medications": ["metformin'; DROP TABLE patients;--"]})
        print(f"      SQL injection probe                 -> HTTP {r_sqli.status_code}, error={r_sqli.json().get('error', 'ok')}")

        r_extra = client.post("/api/v1/query/cohort", json={"ssn": "999-12-3456"})
        print(f"      Raw PII field probe (ssn)           -> HTTP {r_extra.status_code} (rejected unknown field)")

        # 4. Adversarial synthetic dataset ("Break your own pipeline")
        print("\n[4/4] Running 'Break Your Own Pipeline' adversarial synthetic dataset...")
        adv_dir = tmp_path / "adv_data"
        adv_out = tmp_path / "adv_out"
        _create_adversarial_dataset(adv_dir)
        adv_rep = run_pipeline(PipelineConfig(data_dir=adv_dir, output_dir=adv_out, shift_dates=True, salt="adv-salt"))
        adv_ans = ClinicalQueryEngine(adv_out / "clinical_store.db").answer_research_question()
        print("      Injected bad rows caught:")
        for tbl, reasons in adv_rep["rejections_by_table"].items():
            for reason, cnt in reasons.items():
                print(f"        - {tbl:12s} | {reason:35s} | {cnt}")
        print(f"      Unit conversion (IFCC 48 mmol/mol -> 6.54%): {adv_rep['normalization_by_table']['observations']}")
        print(f"      Expected cohort count (10 % + 1 converted mmol/mol, excl. 1 same-day) = 11 | Actual = {adv_ans['cohort_count']}")
        print(f"      Adversarial PII leak scan: {adv_rep['pii_leak_scan']['status']}")

    print("\n============================================================")
    print("  DEMO COMPLETE")
    print("============================================================")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
