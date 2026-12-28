"""Aggregate-only cohort query engine with k-anonymity enforcement and differencing-attack detection."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from .config import MIN_COHORT_SIZE
from .db import connect_read
from .normalize import age_in_years

Operator = Literal[">", ">=", "<", "<=", "=="]

_OP_MAP: dict[str, str] = {
    ">": ">",
    ">=": ">=",
    "<": "<",
    "<=": "<=",
    "==": "=",
    "=": "=",
}


class PrivacyRefusalError(Exception):
    """Raised when a query result violates minimum cohort size (k) or strict differencing rules."""

    def __init__(self, code: str, message: str, audit_entry: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.audit_entry = audit_entry


@dataclass
class LabFilter:
    loinc_code: str
    operator: Operator = ">"
    value: float = 0.0
    after_first_medication: str | None = None
    strictly_after_date: bool = True


@dataclass
class MinAgeAtMedicationFilter:
    medication: str
    min_age: int


@dataclass
class CohortQuery:
    conditions: list[str] = field(default_factory=list)
    medications: list[str] = field(default_factory=list)
    min_age_at_first_medication: MinAgeAtMedicationFilter | None = None
    lab: LabFilter | None = None
    gender: str | None = None
    race: str | None = None
    ethnicity: str | None = None
    state: str | None = None
    strict_mode: bool = False

    def canonical_dict(self) -> dict[str, Any]:
        return {
            "conditions": sorted(c.strip().lower() for c in self.conditions if c.strip()),
            "medications": sorted(m.strip().lower() for m in self.medications if m.strip()),
            "min_age_at_first_medication": (
                {
                    "medication": self.min_age_at_first_medication.medication.strip().lower(),
                    "min_age": int(self.min_age_at_first_medication.min_age),
                }
                if self.min_age_at_first_medication
                else None
            ),
            "lab": (
                {
                    "loinc_code": self.lab.loinc_code.strip(),
                    "operator": self.lab.operator,
                    "value": float(self.lab.value),
                    "after_first_medication": (
                        self.lab.after_first_medication.strip().lower()
                        if self.lab.after_first_medication
                        else None
                    ),
                    "strictly_after_date": bool(self.lab.strictly_after_date),
                }
                if self.lab
                else None
            ),
            "gender": self.gender.strip().upper() if self.gender else None,
            "race": self.race.strip().lower() if self.race else None,
            "ethnicity": self.ethnicity.strip().lower() if self.ethnicity else None,
            "state": self.state.strip() if self.state else None,
        }


@dataclass
class _AuditRecord:
    query_id: str
    timestamp: str
    fingerprint: str
    filters: dict[str, Any]
    status: str
    count_returned: int | None
    differencing_alert: bool
    alert_reason: str | None
    related_query_id: str | None
    # Server-side only; NEVER serialized in any API response!
    _patient_set: frozenset[str] = field(repr=False)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "timestamp": self.timestamp,
            "fingerprint": self.fingerprint,
            "filters": self.filters,
            "status": self.status,
            "count_returned": self.count_returned,
            "differencing_alert": self.differencing_alert,
            "alert_reason": self.alert_reason,
            "related_query_id": self.related_query_id,
        }


class ClinicalQueryEngine:
    """Thread-safe aggregate-only query engine over a clean, pseudonymized SQLite clinical store."""

    def __init__(self, db_path: Path, min_cohort_size: int = MIN_COHORT_SIZE, audit_window: int = 200) -> None:
        self.db_path = db_path
        self.min_cohort_size = min_cohort_size
        self._lock = threading.Lock()
        self._audit_log: deque[_AuditRecord] = deque(maxlen=audit_window)

    def _connect(self) -> sqlite3.Connection:
        return connect_read(self.db_path)

    def _medication_patient_first_dates(self, conn: sqlite3.Connection, term: str) -> dict[str, str]:
        """Return {patient_id: earliest start_date} for patients matching generic name or RxNorm code."""
        t = term.strip().lower()
        # Exact match on RxNorm code OR substring match on normalized generic name (parameterized)
        rows = conn.execute(
            """
            SELECT patient_id, MIN(start_date) AS first_date
            FROM medications
            WHERE rxnorm_code = ? OR LOWER(generic_name) LIKE ?
            GROUP BY patient_id
            """,
            (term.strip(), f"%{t}%"),
        ).fetchall()
        return {r["patient_id"]: r["first_date"] for r in rows}

    def _condition_patients(self, conn: sqlite3.Connection, term: str) -> set[str]:
        t = term.strip()
        rows = conn.execute(
            """
            SELECT DISTINCT patient_id
            FROM conditions
            WHERE snomed_code = ? OR LOWER(description) LIKE ?
            """,
            (t, f"%{t.lower()}%"),
        ).fetchall()
        return {r["patient_id"] for r in rows}

    def _resolve_patient_set(self, conn: sqlite3.Connection, q: CohortQuery) -> set[str]:
        # Start with demographic base cohort (parameterized)
        clauses: list[str] = []
        params: list[Any] = []
        if q.gender:
            clauses.append("UPPER(gender) = ?")
            params.append(q.gender.strip().upper())
        if q.race:
            clauses.append("LOWER(race) = ?")
            params.append(q.race.strip().lower())
        if q.ethnicity:
            clauses.append("LOWER(ethnicity) = ?")
            params.append(q.ethnicity.strip().lower())
        if q.state:
            clauses.append("LOWER(state) = ?")
            params.append(q.state.strip().lower())

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = conn.execute(f"SELECT patient_id, birth_date FROM patients {where_sql}", params).fetchall()
        birth_dates = {r["patient_id"]: r["birth_date"] for r in rows}
        cohort: set[str] = set(birth_dates.keys())

        # Conditions (AND across requested conditions)
        for cond in q.conditions:
            if not cond.strip():
                continue
            cohort &= self._condition_patients(conn, cond)
            if not cohort:
                return set()

        # Medications (AND across requested medications)
        med_first_dates_cache: dict[str, dict[str, str]] = {}
        for med in q.medications:
            if not med.strip():
                continue
            key = med.strip().lower()
            if key not in med_first_dates_cache:
                med_first_dates_cache[key] = self._medication_patient_first_dates(conn, med)
            cohort &= set(med_first_dates_cache[key].keys())
            if not cohort:
                return set()

        # Min age at first medication
        if q.min_age_at_first_medication is not None:
            med_key = q.min_age_at_first_medication.medication.strip().lower()
            min_age = int(q.min_age_at_first_medication.min_age)
            if med_key not in med_first_dates_cache:
                med_first_dates_cache[med_key] = self._medication_patient_first_dates(
                    conn, q.min_age_at_first_medication.medication
                )
            first_dates = med_first_dates_cache[med_key]
            cohort = {
                pid
                for pid in cohort
                if pid in first_dates and age_in_years(birth_dates[pid], first_dates[pid]) >= min_age
            }
            if not cohort:
                return set()

        # Lab filter (optionally strictly after or on/after first medication date)
        if q.lab is not None:
            sql_op = _OP_MAP.get(q.lab.operator)
            if sql_op is None:
                raise ValueError(f"Unsupported comparison operator: {q.lab.operator}")
            loinc = q.lab.loinc_code.strip()
            threshold = float(q.lab.value)

            if q.lab.after_first_medication:
                ref_key = q.lab.after_first_medication.strip().lower()
                if ref_key not in med_first_dates_cache:
                    med_first_dates_cache[ref_key] = self._medication_patient_first_dates(
                        conn, q.lab.after_first_medication
                    )
                first_dates = med_first_dates_cache[ref_key]
                lab_rows = conn.execute(
                    f"""
                    SELECT patient_id, obs_date
                    FROM observations
                    WHERE loinc_code = ? AND obs_type = 'numeric' AND numeric_value {sql_op} ?
                    """,
                    (loinc, threshold),
                ).fetchall()
                matched: set[str] = set()
                strictly_after = q.lab.strictly_after_date
                for r in lab_rows:
                    pid = r["patient_id"]
                    if pid not in cohort or pid not in first_dates:
                        continue
                    fd = first_dates[pid]
                    od = r["obs_date"]
                    if (od > fd) if strictly_after else (od >= fd):
                        matched.add(pid)
                cohort = matched
            else:
                lab_rows = conn.execute(
                    f"""
                    SELECT DISTINCT patient_id
                    FROM observations
                    WHERE loinc_code = ? AND obs_type = 'numeric' AND numeric_value {sql_op} ?
                    """,
                    (loinc, threshold),
                ).fetchall()
                cohort &= {r["patient_id"] for r in lab_rows}

        return cohort

    def _detect_differencing_risk(
        self, candidate: frozenset[str], fingerprint: str
    ) -> tuple[bool, str | None, str | None]:
        """Check whether candidate differs from a prior distinct query by 1..K-1 patients."""
        k = self.min_cohort_size
        for prev in reversed(self._audit_log):
            if prev.fingerprint == fingerprint:
                continue
            if prev.status != "ALLOWED":
                continue
            ps = prev._patient_set
            if not ps or ps == candidate:
                continue
            # Check subset difference (|prev - cand| < k) or superset or small symmetric diff
            removed = len(ps - candidate)
            added = len(candidate - ps)
            sym_diff = removed + added
            if candidate < ps and 0 < removed < k:
                return True, "subset_difference_below_k", prev.query_id
            if ps < candidate and 0 < added < k:
                return True, "superset_difference_below_k", prev.query_id
            if 0 < sym_diff < k:
                return True, "symmetric_difference_below_k", prev.query_id
        return False, None, None

    def count_cohort(self, q: CohortQuery) -> dict[str, Any]:
        """Execute a cohort count query with k-anonymity enforcement and differencing-attack audit."""
        canonical = q.canonical_dict()
        fp = hashlib.sha256(json.dumps(canonical, sort_keys=True).encode("utf-8")).hexdigest()[:12]
        query_id = f"Q-{uuid.uuid4().hex[:8].upper()}"
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")

        conn = self._connect()
        try:
            patient_set = frozenset(self._resolve_patient_set(conn, q))
        finally:
            conn.close()

        count = len(patient_set)
        with self._lock:
            if count < self.min_cohort_size:
                rec = _AuditRecord(
                    query_id=query_id,
                    timestamp=now,
                    fingerprint=fp,
                    filters=canonical,
                    status="SUPPRESSED_BELOW_K",
                    count_returned=None,
                    differencing_alert=False,
                    alert_reason=None,
                    related_query_id=None,
                    _patient_set=patient_set,
                )
                self._audit_log.append(rec)
                raise PrivacyRefusalError(
                    code="COHORT_BELOW_K_THRESHOLD",
                    message=f"Suppressed: cohort count is below minimum privacy threshold (k={self.min_cohort_size}).",
                    audit_entry=rec.to_public_dict(),
                )

            diff_alert, alert_reason, related_qid = self._detect_differencing_risk(patient_set, fp)
            if diff_alert and q.strict_mode:
                rec = _AuditRecord(
                    query_id=query_id,
                    timestamp=now,
                    fingerprint=fp,
                    filters=canonical,
                    status="BLOCKED_DIFFERENCING_RISK",
                    count_returned=None,
                    differencing_alert=True,
                    alert_reason=alert_reason,
                    related_query_id=related_qid,
                    _patient_set=patient_set,
                )
                self._audit_log.append(rec)
                raise PrivacyRefusalError(
                    code="DIFFERENCING_RISK_BLOCKED",
                    message="Blocked in strict mode: combining this query with a recent query could isolate fewer than 10 individuals.",
                    audit_entry=rec.to_public_dict(),
                )

            rec = _AuditRecord(
                query_id=query_id,
                timestamp=now,
                fingerprint=fp,
                filters=canonical,
                status="ALLOWED",
                count_returned=count,
                differencing_alert=diff_alert,
                alert_reason=alert_reason,
                related_query_id=related_qid,
                _patient_set=patient_set,
            )
            self._audit_log.append(rec)

        return {
            "query_id": query_id,
            "cohort_count": count,
            "k_threshold": self.min_cohort_size,
            "query_fingerprint": fp,
            "filters": canonical,
            "privacy_audit": {
                "individual_records_exposed": False,
                "k_anonymity_passed": True,
                "differencing_risk_alert": diff_alert,
                "alert_reason": alert_reason,
                "related_query_id": related_qid,
            },
        }

    def get_stats(self) -> dict[str, Any]:
        """Return safe aggregate platform statistics and pipeline logs."""
        conn = self._connect()
        try:
            meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM metadata").fetchall()}
            counts = {
                "patients": conn.execute("SELECT COUNT(*) FROM patients").fetchone()[0],
                "conditions": conn.execute("SELECT COUNT(*) FROM conditions").fetchone()[0],
                "medications": conn.execute("SELECT COUNT(*) FROM medications").fetchone()[0],
                "observations": conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0],
                "rejected_records": conn.execute("SELECT COUNT(*) FROM rejected_records").fetchone()[0],
            }
            rejections = [
                {"table_name": r["table_name"], "reason": r["reason"], "count": r["cnt"]}
                for r in conn.execute(
                    "SELECT table_name, reason, COUNT(*) AS cnt FROM rejected_records GROUP BY table_name, reason ORDER BY table_name, cnt DESC"
                ).fetchall()
            ]
            normalizations = [
                {
                    "table_name": r["table_name"],
                    "rule_name": r["rule_name"],
                    "affected_rows": r["affected_rows"],
                    "description": r["description"],
                }
                for r in conn.execute(
                    "SELECT table_name, rule_name, affected_rows, description FROM normalization_log ORDER BY table_name, affected_rows DESC"
                ).fetchall()
            ]
        finally:
            conn.close()
        return {
            "metadata": meta,
            "table_counts": counts,
            "rejections": rejections,
            "normalizations": normalizations,
            "k_threshold": self.min_cohort_size,
        }

    def get_catalog(self, limit: int = 50) -> dict[str, Any]:
        """Return common conditions, generic drugs, and numeric labs with >= k patients."""
        k = self.min_cohort_size
        conn = self._connect()
        try:
            conditions = [
                {"snomed_code": r["snomed_code"], "description": r["description"], "patient_count": r["cnt"]}
                for r in conn.execute(
                    """
                    SELECT snomed_code, MIN(description) AS description, COUNT(DISTINCT patient_id) AS cnt
                    FROM conditions
                    GROUP BY snomed_code
                    HAVING cnt >= ?
                    ORDER BY cnt DESC
                    LIMIT ?
                    """,
                    (k, limit),
                ).fetchall()
            ]
            medications = [
                {"generic_name": r["generic_name"], "patient_count": r["cnt"]}
                for r in conn.execute(
                    """
                    SELECT generic_name, COUNT(DISTINCT patient_id) AS cnt
                    FROM medications
                    GROUP BY generic_name
                    HAVING cnt >= ?
                    ORDER BY cnt DESC
                    LIMIT ?
                    """,
                    (k, limit),
                ).fetchall()
            ]
            labs = [
                {"loinc_code": r["loinc_code"], "description": r["description"], "unit": r["unit"], "patient_count": r["cnt"]}
                for r in conn.execute(
                    """
                    SELECT loinc_code, MIN(description) AS description, MIN(unit) AS unit, COUNT(DISTINCT patient_id) AS cnt
                    FROM observations
                    WHERE obs_type = 'numeric'
                    GROUP BY loinc_code
                    HAVING cnt >= ?
                    ORDER BY cnt DESC
                    LIMIT ?
                    """,
                    (k, limit),
                ).fetchall()
            ]
        finally:
            conn.close()
        return {"conditions": conditions, "medications": medications, "labs": labs, "k_threshold": k}

    def get_audit_log(self) -> list[dict[str, Any]]:
        with self._lock:
            return [r.to_public_dict() for r in reversed(self._audit_log)]

    def reset_audit_log(self) -> None:
        with self._lock:
            self._audit_log.clear()

    def answer_research_question(self) -> dict[str, Any]:
        """Convenience wrapper calling the general cohort engine for the challenge question."""
        q = CohortQuery(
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
        )
        res = self.count_cohort(q)
        res["question"] = (
            "How many patients aged 18 or over when they started metformin, with type 2 diabetes, "
            "had at least one HbA1c above 5.7 after their first metformin date?"
        )
        return res
