"""FastAPI aggregate-only Query API and single-page Researcher Explorer."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from .config import DEFAULT_DB_NAME, DEFAULT_REPORT_NAME, MIN_COHORT_SIZE
from .query_engine import (
    ClinicalQueryEngine,
    CohortQuery,
    LabFilter,
    MinAgeAtMedicationFilter,
    PrivacyRefusalError,
)

STATIC_DIR = Path(__file__).parent / "static"


class LabFilterModel(BaseModel):
    loinc_code: str = Field(..., min_length=1, max_length=32, description="LOINC code, e.g. 4548-4 for HbA1c")
    operator: Literal[">", ">=", "<", "<=", "=="] = ">"
    value: float = Field(..., description="Numeric threshold in canonical lab unit")
    after_first_medication: str | None = Field(default=None, max_length=120)
    strictly_after_date: bool = True


class MinAgeFilterModel(BaseModel):
    medication: str = Field(..., min_length=1, max_length=120)
    min_age: int = Field(..., ge=0, le=130)


class CohortQueryRequest(BaseModel):
    model_config = {"extra": "forbid"}  # Reject probing unknown/PII fields like ssn, first_name, patient_id

    conditions: list[str] = Field(default_factory=list, max_length=10)
    medications: list[str] = Field(default_factory=list, max_length=10)
    min_age_at_first_medication: MinAgeFilterModel | None = None
    lab: LabFilterModel | None = None
    gender: str | None = Field(default=None, max_length=16)
    race: str | None = Field(default=None, max_length=64)
    ethnicity: str | None = Field(default=None, max_length=64)
    state: str | None = Field(default=None, max_length=64)
    strict_mode: bool = False


def create_app(
    db_path: Path | None = None,
    report_path: Path | None = None,
    min_cohort_size: int = MIN_COHORT_SIZE,
) -> FastAPI:
    resolved_db = db_path or (Path("output") / DEFAULT_DB_NAME)
    resolved_report = report_path or (resolved_db.parent / DEFAULT_REPORT_NAME)
    engine = ClinicalQueryEngine(resolved_db, min_cohort_size=min_cohort_size)

    app = FastAPI(
        title="Mini Clinical Data Platform API",
        description=(
            "Privacy-preserving aggregate cohort Query API. Individual patient records, IDs, "
            "and dates are never returned. Cohorts smaller than k=10 are refused."
        ),
        version="1.0.0",
    )
    app.state.engine = engine

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def home() -> HTMLResponse:
        index = STATIC_DIR / "index.html"
        if not index.exists():
            return HTMLResponse("<h1>Mini Clinical Data Platform</h1><p>API running. Visit /docs.</p>")
        return HTMLResponse(index.read_text(encoding="utf-8"))

    @app.get("/health")
    def health() -> dict[str, object]:
        exists = resolved_db.exists()
        return {
            "status": "ok" if exists else "database_missing",
            "store_ready": exists,
            "k_threshold": min_cohort_size,
        }

    @app.get("/api/v1/stats")
    def stats() -> dict[str, object]:
        if not resolved_db.exists():
            raise HTTPException(status_code=503, detail="Clinical store not found. Run the pipeline first.")
        data = engine.get_stats()
        if resolved_report.exists():
            rep = json.loads(resolved_report.read_text(encoding="utf-8"))
            data["pii_leak_scan"] = rep.get("pii_leak_scan")
            data["elapsed_seconds"] = rep.get("elapsed_seconds")
            data["date_shift_enabled"] = rep.get("date_shift_enabled")
            data["canonical_unit_rules"] = rep.get("canonical_unit_rules")
        return data

    @app.get("/api/v1/catalog")
    def catalog(limit: int = Query(default=40, ge=1, le=200)) -> dict[str, object]:
        if not resolved_db.exists():
            raise HTTPException(status_code=503, detail="Clinical store not found.")
        return engine.get_catalog(limit=limit)

    @app.get("/api/v1/query/research-question")
    def research_question() -> JSONResponse:
        if not resolved_db.exists():
            raise HTTPException(status_code=503, detail="Clinical store not found.")
        try:
            return JSONResponse(engine.answer_research_question())
        except PrivacyRefusalError as exc:
            return JSONResponse(
                status_code=403,
                content={"error": exc.code, "message": exc.message, "audit": exc.audit_entry},
            )

    @app.get("/api/v1/research-funnel")
    def research_funnel() -> dict[str, object]:
        """Return privacy-checked (k-threshold) aggregate counts for each step of the challenge cohort."""
        if not resolved_db.exists():
            raise HTTPException(status_code=503, detail="Clinical store not found.")
        k = engine.min_cohort_size
        conn = engine._connect()
        try:
            steps_spec = [
                ("All Patients", "Clean, pseudonymized population", CohortQuery()),
                ("Type 2 Diabetes", "SNOMED 44054006 (any date)", CohortQuery(conditions=["44054006"])),
                ("T2D + Metformin", "Generic name normalized", CohortQuery(conditions=["44054006"], medications=["metformin"])),
                (
                    "Age ≥ 18 at First Dose",
                    "Exact calendar-date age check",
                    CohortQuery(
                        conditions=["44054006"],
                        medications=["metformin"],
                        min_age_at_first_medication=MinAgeAtMedicationFilter(medication="metformin", min_age=18),
                    ),
                ),
                (
                    "HbA1c > 5.7% Later",
                    "LOINC 4548-4 strictly after first start",
                    CohortQuery(
                        conditions=["44054006"],
                        medications=["metformin"],
                        min_age_at_first_medication=MinAgeAtMedicationFilter(medication="metformin", min_age=18),
                        lab=LabFilter(
                            loinc_code="4548-4",
                            operator=">",
                            value=5.7,
                            after_first_medication="metformin",
                            strictly_after_date=True,
                        ),
                    ),
                ),
            ]
            steps = []
            for label, detail, q in steps_spec:
                cnt = len(engine._resolve_patient_set(conn, q))
                steps.append(
                    {
                        "label": label,
                        "detail": detail,
                        "count": cnt if cnt >= k else None,
                        "suppressed": cnt < k,
                    }
                )
        finally:
            conn.close()
        return {"k_threshold": k, "steps": steps}

    @app.post("/api/v1/query/cohort")
    def query_cohort(body: CohortQueryRequest) -> JSONResponse:
        if not resolved_db.exists():
            raise HTTPException(status_code=503, detail="Clinical store not found.")
        q = CohortQuery(
            conditions=body.conditions,
            medications=body.medications,
            min_age_at_first_medication=(
                MinAgeAtMedicationFilter(
                    medication=body.min_age_at_first_medication.medication,
                    min_age=body.min_age_at_first_medication.min_age,
                )
                if body.min_age_at_first_medication
                else None
            ),
            lab=(
                LabFilter(
                    loinc_code=body.lab.loinc_code,
                    operator=body.lab.operator,
                    value=body.lab.value,
                    after_first_medication=body.lab.after_first_medication,
                    strictly_after_date=body.lab.strictly_after_date,
                )
                if body.lab
                else None
            ),
            gender=body.gender,
            race=body.race,
            ethnicity=body.ethnicity,
            state=body.state,
            strict_mode=body.strict_mode,
        )
        try:
            return JSONResponse(engine.count_cohort(q))
        except PrivacyRefusalError as exc:
            return JSONResponse(
                status_code=403,
                content={"error": exc.code, "message": exc.message, "audit": exc.audit_entry},
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/audit")
    def audit_log() -> dict[str, object]:
        entries = engine.get_audit_log()
        alerts = sum(1 for e in entries if e["differencing_alert"])
        return {
            "total_queries": len(entries),
            "differencing_alerts": alerts,
            "k_threshold": min_cohort_size,
            "queries": entries,
        }

    return app


# Module-level app for `uvicorn clinical_platform.api:app`
app = create_app()
