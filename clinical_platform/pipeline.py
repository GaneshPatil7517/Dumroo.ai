"""End-to-end reusable clinical ingestion, normalization, and privacy pipeline."""

from __future__ import annotations

import csv
import hashlib
import json
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import REQUIRED_FILES, PipelineConfig
from .db import connect_write, finalize_indexes
from .normalize import (
    UNIT_RULES,
    is_timestamp_string,
    normalize_drug_name,
    normalize_numeric_observation,
    parse_calendar_date,
)
from .privacy import (
    collect_pii_probes,
    patient_date_shift_days,
    pseudonymize_id,
    resolve_salt,
    scan_output_files,
    shift_iso_date,
)

# Column contracts required for each CSV input
REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "patients.csv": ("Id", "BIRTHDATE"),
    "conditions.csv": ("START", "STOP", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION"),
    "medications.csv": ("START", "STOP", "PATIENT", "PAYER", "ENCOUNTER", "CODE", "DESCRIPTION"),
    "observations.csv": ("DATE", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION", "VALUE", "UNITS", "TYPE"),
}


@dataclass
class PatientMeta:
    pseudonym_id: str
    birth_date_raw: str
    death_date_raw: str | None
    offset_days: int


class _RejectionWriter:
    """Batched writer for non-PII rejection audit records."""

    def __init__(self, conn, batch_size: int = 10_000) -> None:
        self._conn = conn
        self._batch_size = batch_size
        self._buf: list[tuple[str, int, str, str | None, str | None]] = []
        self.counts: Counter[tuple[str, str]] = Counter()

    def record(
        self,
        table_name: str,
        source_row_number: int,
        reason: str,
        detail: str | None = None,
        pseudonym_id: str | None = None,
    ) -> None:
        self._buf.append((table_name, source_row_number, reason, detail, pseudonym_id))
        self.counts[(table_name, reason)] += 1
        if len(self._buf) >= self._batch_size:
            self.flush()

    def flush(self) -> None:
        if not self._buf:
            return
        self._conn.executemany(
            """
            INSERT INTO rejected_records (table_name, source_row_number, reason, detail, pseudonym_id)
            VALUES (?, ?, ?, ?, ?)
            """,
            self._buf,
        )
        self._buf.clear()


def _validate_data_dir(data_dir: Path) -> None:
    if not data_dir.exists() or not data_dir.is_dir():
        raise FileNotFoundError(f"Data directory does not exist: {data_dir}")
    missing = [name for name in REQUIRED_FILES if not (data_dir / name).is_file()]
    if missing:
        raise FileNotFoundError(f"Missing required CSV file(s) in {data_dir}: {', '.join(missing)}")


def _validate_columns(filename: str, fieldnames: list[str] | None) -> None:
    if not fieldnames:
        raise ValueError(f"{filename} has no header row.")
    present = set(fieldnames)
    missing = [col for col in REQUIRED_COLUMNS[filename] if col not in present]
    if missing:
        raise ValueError(f"{filename} is missing required column(s): {', '.join(missing)}")


def _clean_opt(val: str | None) -> str | None:
    if val is None:
        return None
    s = val.strip()
    return s if s else None


def _row_hash(*parts: str) -> bytes:
    h = hashlib.blake2b(digest_size=12)
    for p in parts:
        h.update(p.encode("utf-8", errors="replace"))
        h.update(b"\x1f")
    return h.digest()


def _parse_int_opt(val: str | None) -> int | None:
    s = _clean_opt(val)
    if s is None:
        return None
    try:
        return int(float(s))
    except ValueError:
        return None


def _ingest_patients(
    config: PipelineConfig,
    conn,
    rej: _RejectionWriter,
    norm_counts: Counter[tuple[str, str]],
    salt: str,
) -> tuple[dict[str, PatientMeta], dict[str, list[str]], int]:
    path = config.data_dir / "patients.csv"
    patients_map: dict[str, PatientMeta] = {}
    probe_sample: list[dict[str, str]] = []
    batch: list[tuple[Any, ...]] = []
    total_rows = 0

    with path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        _validate_columns("patients.csv", reader.fieldnames)
        for row_num, row in enumerate(reader, start=2):
            total_rows += 1
            if config.scan_pii and len(probe_sample) < 250:
                probe_sample.append(
                    {
                        "Id": row.get("Id", ""),
                        "SSN": row.get("SSN", ""),
                        "DRIVERS": row.get("DRIVERS", ""),
                        "PASSPORT": row.get("PASSPORT", ""),
                        "ADDRESS": row.get("ADDRESS", ""),
                        "FIRST": row.get("FIRST", ""),
                        "LAST": row.get("LAST", ""),
                    }
                )

            raw_id = _clean_opt(row.get("Id"))
            if raw_id is None:
                rej.record("patients", row_num, "missing_required_field", "Missing Id")
                continue

            if raw_id in patients_map:
                rej.record(
                    "patients",
                    row_num,
                    "duplicate_patient_id",
                    "Duplicate Id in patients.csv; first row retained",
                    patients_map[raw_id].pseudonym_id,
                )
                continue

            raw_birth = _clean_opt(row.get("BIRTHDATE"))
            if raw_birth is None:
                rej.record("patients", row_num, "missing_required_field", "Missing BIRTHDATE")
                continue

            birth_date, birth_err = parse_calendar_date(raw_birth, config.min_valid_year, config.max_valid_year)
            if birth_err or birth_date is None:
                rej.record("patients", row_num, birth_err or "invalid_date", "Invalid BIRTHDATE")
                continue
            if is_timestamp_string(raw_birth):
                norm_counts[("patients", "timestamp_to_date")] += 1

            raw_death = _clean_opt(row.get("DEATHDATE"))
            death_date: str | None = None
            if raw_death is not None:
                death_date, death_err = parse_calendar_date(raw_death, config.min_valid_year, config.max_valid_year)
                if death_err:
                    rej.record("patients", row_num, death_err, "Invalid DEATHDATE")
                    continue
                if death_date is not None and is_timestamp_string(raw_death):
                    norm_counts[("patients", "timestamp_to_date")] += 1
                if death_date is not None and death_date < birth_date:
                    rej.record("patients", row_num, "death_before_birth", "DEATHDATE precedes BIRTHDATE")
                    continue
            else:
                norm_counts[("patients", "blank_deathdate_to_null")] += 1

            pseudonym = pseudonymize_id(raw_id, salt, prefix="PT")
            offset = patient_date_shift_days(raw_id, salt) if config.shift_dates else 0
            if config.shift_dates:
                norm_counts[("patients", "date_shifted_records")] += 1

            # Track blank optional non-PII fields normalized to NULL
            marital = _clean_opt(row.get("MARITAL"))
            if marital is None:
                norm_counts[("patients", "blank_optional_to_null")] += 1

            # Track PII stripped count (names, SSN, drivers, passport, address, city, county, zip, lat/lon)
            norm_counts[("patients", "pii_columns_stripped")] += 1

            patients_map[raw_id] = PatientMeta(
                pseudonym_id=pseudonym,
                birth_date_raw=birth_date,
                death_date_raw=death_date,
                offset_days=offset,
            )

            batch.append(
                (
                    pseudonym,
                    shift_iso_date(birth_date, offset),
                    shift_iso_date(death_date, offset),
                    _clean_opt(row.get("GENDER")),
                    _clean_opt(row.get("RACE")),
                    _clean_opt(row.get("ETHNICITY")),
                    marital,
                    _clean_opt(row.get("STATE")),
                )
            )
            if len(batch) >= config.batch_size:
                conn.executemany(
                    "INSERT INTO patients (patient_id, birth_date, death_date, gender, race, ethnicity, marital_status, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    batch,
                )
                batch.clear()

    if batch:
        conn.executemany(
            "INSERT INTO patients (patient_id, birth_date, death_date, gender, race, ethnicity, marital_status, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            batch,
        )
    conn.commit()
    probes = collect_pii_probes(probe_sample) if config.scan_pii else {}
    return patients_map, probes, total_rows


def _ingest_conditions(
    config: PipelineConfig,
    conn,
    rej: _RejectionWriter,
    norm_counts: Counter[tuple[str, str]],
    patients_map: dict[str, PatientMeta],
    enc_cache: dict[str, str],
    salt: str,
) -> tuple[int, int]:
    path = config.data_dir / "conditions.csv"
    seen: set[bytes] = set()
    batch: list[tuple[Any, ...]] = []
    total_rows = 0
    kept_rows = 0

    with path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        _validate_columns("conditions.csv", reader.fieldnames)
        for row_num, row in enumerate(reader, start=2):
            total_rows += 1
            raw_patient = _clean_opt(row.get("PATIENT"))
            if raw_patient is None:
                rej.record("conditions", row_num, "missing_required_field", "Missing PATIENT")
                continue
            pmeta = patients_map.get(raw_patient)
            if pmeta is None:
                rej.record("conditions", row_num, "unknown_patient", "PATIENT not present in patients.csv")
                continue

            code = _clean_opt(row.get("CODE"))
            raw_start = _clean_opt(row.get("START"))
            desc = _clean_opt(row.get("DESCRIPTION")) or ""
            if code is None or raw_start is None:
                rej.record("conditions", row_num, "missing_required_field", "Missing CODE or START", pmeta.pseudonym_id)
                continue

            start_date, start_err = parse_calendar_date(raw_start, config.min_valid_year, config.max_valid_year)
            if start_err or start_date is None:
                rej.record("conditions", row_num, start_err or "invalid_date", "Invalid START date", pmeta.pseudonym_id)
                continue
            if is_timestamp_string(raw_start):
                norm_counts[("conditions", "timestamp_to_date")] += 1

            raw_stop = _clean_opt(row.get("STOP"))
            stop_date: str | None = None
            if raw_stop is not None:
                stop_date, stop_err = parse_calendar_date(raw_stop, config.min_valid_year, config.max_valid_year)
                if stop_err:
                    rej.record("conditions", row_num, stop_err, "Invalid STOP date", pmeta.pseudonym_id)
                    continue
                if stop_date is not None and is_timestamp_string(raw_stop):
                    norm_counts[("conditions", "timestamp_to_date")] += 1
                if stop_date is not None and stop_date < start_date:
                    rej.record("conditions", row_num, "stop_before_start", "STOP precedes START", pmeta.pseudonym_id)
                    continue
            else:
                norm_counts[("conditions", "blank_stop_to_null")] += 1

            if start_date < pmeta.birth_date_raw:
                rej.record("conditions", row_num, "event_before_birth", "Condition START precedes BIRTHDATE", pmeta.pseudonym_id)
                continue

            raw_enc = _clean_opt(row.get("ENCOUNTER")) or ""
            sig = _row_hash(start_date, stop_date or "", raw_patient, raw_enc, code)
            if sig in seen:
                rej.record("conditions", row_num, "duplicate_condition_row", "Duplicate condition key", pmeta.pseudonym_id)
                continue
            seen.add(sig)

            enc_id: str | None = None
            if raw_enc:
                enc_id = enc_cache.get(raw_enc)
                if enc_id is None:
                    enc_id = pseudonymize_id(raw_enc, salt, prefix="ENC")
                    enc_cache[raw_enc] = enc_id

            qflag: str | None = None
            if pmeta.death_date_raw and start_date > pmeta.death_date_raw:
                qflag = "post_death"
                norm_counts[("conditions", "flagged_post_death")] += 1

            offset = pmeta.offset_days
            if offset:
                norm_counts[("conditions", "date_shifted_records")] += 1

            batch.append(
                (
                    pmeta.pseudonym_id,
                    enc_id,
                    code,
                    desc,
                    shift_iso_date(start_date, offset),
                    shift_iso_date(stop_date, offset),
                    qflag,
                )
            )
            kept_rows += 1
            if len(batch) >= config.batch_size:
                conn.executemany(
                    "INSERT INTO conditions (patient_id, encounter_id, snomed_code, description, start_date, stop_date, quality_flag) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    batch,
                )
                batch.clear()

    if batch:
        conn.executemany(
            "INSERT INTO conditions (patient_id, encounter_id, snomed_code, description, start_date, stop_date, quality_flag) VALUES (?, ?, ?, ?, ?, ?, ?)",
            batch,
        )
    conn.commit()
    return total_rows, kept_rows


def _ingest_medications(
    config: PipelineConfig,
    conn,
    rej: _RejectionWriter,
    norm_counts: Counter[tuple[str, str]],
    patients_map: dict[str, PatientMeta],
    enc_cache: dict[str, str],
    payer_cache: dict[str, str],
    salt: str,
) -> tuple[int, int]:
    path = config.data_dir / "medications.csv"
    seen: set[bytes] = set()
    drug_cache: dict[str, str] = {}
    batch: list[tuple[Any, ...]] = []
    total_rows = 0
    kept_rows = 0

    with path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        _validate_columns("medications.csv", reader.fieldnames)
        for row_num, row in enumerate(reader, start=2):
            total_rows += 1
            raw_patient = _clean_opt(row.get("PATIENT"))
            if raw_patient is None:
                rej.record("medications", row_num, "missing_required_field", "Missing PATIENT")
                continue
            pmeta = patients_map.get(raw_patient)
            if pmeta is None:
                rej.record("medications", row_num, "unknown_patient", "PATIENT not present in patients.csv")
                continue

            code = _clean_opt(row.get("CODE"))
            raw_start = _clean_opt(row.get("START"))
            raw_desc = _clean_opt(row.get("DESCRIPTION"))
            if code is None or raw_start is None or raw_desc is None:
                rej.record(
                    "medications",
                    row_num,
                    "missing_required_field",
                    "Missing CODE, START, or DESCRIPTION",
                    pmeta.pseudonym_id,
                )
                continue

            start_date, start_err = parse_calendar_date(raw_start, config.min_valid_year, config.max_valid_year)
            if start_err or start_date is None:
                rej.record("medications", row_num, start_err or "invalid_date", "Invalid START date", pmeta.pseudonym_id)
                continue
            if is_timestamp_string(raw_start):
                norm_counts[("medications", "timestamp_to_date")] += 1

            raw_stop = _clean_opt(row.get("STOP"))
            stop_date: str | None = None
            if raw_stop is not None:
                stop_date, stop_err = parse_calendar_date(raw_stop, config.min_valid_year, config.max_valid_year)
                if stop_err:
                    rej.record("medications", row_num, stop_err, "Invalid STOP date", pmeta.pseudonym_id)
                    continue
                if stop_date is not None and is_timestamp_string(raw_stop):
                    norm_counts[("medications", "timestamp_to_date")] += 1
                if stop_date is not None and stop_date < start_date:
                    rej.record(
                        "medications",
                        row_num,
                        "stop_before_start",
                        "Medication STOP precedes START",
                        pmeta.pseudonym_id,
                    )
                    continue
            else:
                norm_counts[("medications", "blank_stop_to_null")] += 1

            if start_date < pmeta.birth_date_raw:
                rej.record(
                    "medications",
                    row_num,
                    "event_before_birth",
                    "Medication START precedes BIRTHDATE",
                    pmeta.pseudonym_id,
                )
                continue

            raw_enc = _clean_opt(row.get("ENCOUNTER")) or ""
            sig = _row_hash(raw_start, raw_stop or "", raw_patient, raw_enc, code)
            if sig in seen:
                rej.record(
                    "medications",
                    row_num,
                    "duplicate_prescription_key",
                    "Duplicate (START, STOP, PATIENT, ENCOUNTER, CODE); first row retained",
                    pmeta.pseudonym_id,
                )
                continue
            seen.add(sig)

            generic_name = drug_cache.get(raw_desc)
            if generic_name is None:
                generic_name = normalize_drug_name(raw_desc)
                drug_cache[raw_desc] = generic_name
            if generic_name != raw_desc:
                norm_counts[("medications", "generic_drug_name_normalized")] += 1

            enc_id: str | None = None
            if raw_enc:
                enc_id = enc_cache.get(raw_enc)
                if enc_id is None:
                    enc_id = pseudonymize_id(raw_enc, salt, prefix="ENC")
                    enc_cache[raw_enc] = enc_id

            raw_payer = _clean_opt(row.get("PAYER"))
            payer_id: str | None = None
            if raw_payer:
                payer_id = payer_cache.get(raw_payer)
                if payer_id is None:
                    payer_id = pseudonymize_id(raw_payer, salt, prefix="PAY")
                    payer_cache[raw_payer] = payer_id

            reason_code = _clean_opt(row.get("REASONCODE"))
            reason_desc = _clean_opt(row.get("REASONDESCRIPTION"))
            if reason_code is None:
                norm_counts[("medications", "blank_reason_to_null")] += 1

            qflag: str | None = None
            if pmeta.death_date_raw and start_date > pmeta.death_date_raw:
                qflag = "post_death"
                norm_counts[("medications", "flagged_post_death")] += 1

            offset = pmeta.offset_days
            if offset:
                norm_counts[("medications", "date_shifted_records")] += 1

            batch.append(
                (
                    pmeta.pseudonym_id,
                    enc_id,
                    payer_id,
                    code,
                    generic_name,
                    shift_iso_date(start_date, offset),
                    shift_iso_date(stop_date, offset),
                    reason_code,
                    reason_desc,
                    _parse_int_opt(row.get("DISPENSES")),
                    qflag,
                )
            )
            kept_rows += 1
            if len(batch) >= config.batch_size:
                conn.executemany(
                    """
                    INSERT INTO medications (
                        patient_id, encounter_id, payer_id, rxnorm_code, generic_name,
                        start_date, stop_date, reason_code, reason_description, dispenses, quality_flag
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    batch,
                )
                batch.clear()

    if batch:
        conn.executemany(
            """
            INSERT INTO medications (
                patient_id, encounter_id, payer_id, rxnorm_code, generic_name,
                start_date, stop_date, reason_code, reason_description, dispenses, quality_flag
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            batch,
        )
    conn.commit()
    return total_rows, kept_rows


def _ingest_observations(
    config: PipelineConfig,
    conn,
    rej: _RejectionWriter,
    norm_counts: Counter[tuple[str, str]],
    patients_map: dict[str, PatientMeta],
    enc_cache: dict[str, str],
    salt: str,
) -> tuple[int, int]:
    path = config.data_dir / "observations.csv"
    seen: set[bytes] = set()
    batch: list[tuple[Any, ...]] = []
    total_rows = 0
    kept_rows = 0
    min_year = config.min_valid_year
    max_year = config.max_valid_year
    shift_enabled = config.shift_dates

    with path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        _validate_columns("observations.csv", reader.fieldnames)
        for row_num, row in enumerate(reader, start=2):
            total_rows += 1
            raw_patient = row.get("PATIENT")
            if not raw_patient:
                rej.record("observations", row_num, "missing_required_field", "Missing PATIENT")
                continue
            raw_patient = raw_patient.strip()
            pmeta = patients_map.get(raw_patient)
            if pmeta is None:
                rej.record("observations", row_num, "unknown_patient", "PATIENT not present in patients.csv")
                continue

            code = (row.get("CODE") or "").strip()
            raw_date = (row.get("DATE") or "").strip()
            raw_value = row.get("VALUE")
            obs_type = (row.get("TYPE") or "").strip().lower()
            if not code or not raw_date or raw_value is None or not raw_value.strip():
                rej.record(
                    "observations",
                    row_num,
                    "missing_required_field",
                    "Missing CODE, DATE, or VALUE",
                    pmeta.pseudonym_id,
                )
                continue
            raw_value = raw_value.strip()

            obs_date, date_err = parse_calendar_date(raw_date, min_year, max_year)
            if date_err or obs_date is None:
                rej.record("observations", row_num, date_err or "invalid_date", "Invalid DATE", pmeta.pseudonym_id)
                continue
            if is_timestamp_string(raw_date):
                norm_counts[("observations", "timestamp_to_date")] += 1

            if obs_date < pmeta.birth_date_raw:
                rej.record(
                    "observations",
                    row_num,
                    "event_before_birth",
                    "Observation DATE precedes BIRTHDATE",
                    pmeta.pseudonym_id,
                )
                continue

            raw_enc = (row.get("ENCOUNTER") or "").strip()
            raw_desc = (row.get("DESCRIPTION") or "").strip()
            raw_unit = (row.get("UNITS") or "").strip()

            sig = _row_hash(raw_date, raw_patient, raw_enc, code, raw_desc, raw_value, raw_unit, obs_type)
            if sig in seen:
                rej.record(
                    "observations",
                    row_num,
                    "exact_duplicate_observation",
                    "Exact duplicate across all 8 columns; first row retained",
                    pmeta.pseudonym_id,
                )
                continue
            seen.add(sig)

            numeric_value: float | None = None
            text_value: str | None = None
            canonical_unit: str | None = raw_unit or None

            if obs_type == "numeric":
                num_val, norm_unit, conv_tag, rej_reason = normalize_numeric_observation(code, raw_value, raw_unit)
                if rej_reason is not None:
                    rej.record("observations", row_num, rej_reason, f"LOINC {code}", pmeta.pseudonym_id)
                    continue
                numeric_value = num_val
                canonical_unit = norm_unit
                if conv_tag:
                    norm_counts[("observations", conv_tag)] += 1
            else:
                text_value = raw_value
                if not raw_unit:
                    norm_counts[("observations", "blank_unit_on_text_to_null")] += 1

            enc_id: str | None = None
            if raw_enc:
                enc_id = enc_cache.get(raw_enc)
                if enc_id is None:
                    enc_id = pseudonymize_id(raw_enc, salt, prefix="ENC")
                    enc_cache[raw_enc] = enc_id
            else:
                norm_counts[("observations", "blank_encounter_to_null")] += 1

            qflag: str | None = None
            if pmeta.death_date_raw and obs_date > pmeta.death_date_raw:
                qflag = "post_death"
                norm_counts[("observations", "flagged_post_death")] += 1

            offset = pmeta.offset_days
            if shift_enabled and offset:
                norm_counts[("observations", "date_shifted_records")] += 1
                obs_date = shift_iso_date(obs_date, offset) or obs_date

            batch.append(
                (
                    pmeta.pseudonym_id,
                    enc_id,
                    code,
                    raw_desc,
                    obs_date,
                    obs_type or "text",
                    numeric_value,
                    text_value,
                    canonical_unit,
                    qflag,
                )
            )
            kept_rows += 1
            if len(batch) >= config.batch_size:
                conn.executemany(
                    """
                    INSERT INTO observations (
                        patient_id, encounter_id, loinc_code, description, obs_date,
                        obs_type, numeric_value, text_value, unit, quality_flag
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    batch,
                )
                batch.clear()

    if batch:
        conn.executemany(
            """
            INSERT INTO observations (
                patient_id, encounter_id, loinc_code, description, obs_date,
                obs_type, numeric_value, text_value, unit, quality_flag
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            batch,
        )
    conn.commit()
    return total_rows, kept_rows


_RULE_DESCRIPTIONS: dict[str, str] = {
    "timestamp_to_date": "Truncated ISO-8601 UTC timestamp to calendar date YYYY-MM-DD as written.",
    "blank_deathdate_to_null": "Blank DEATHDATE stored as SQL NULL (living patient).",
    "blank_stop_to_null": "Blank STOP date stored as SQL NULL (ongoing condition/prescription).",
    "blank_optional_to_null": "Blank optional demographic field stored as SQL NULL.",
    "blank_reason_to_null": "Blank REASONCODE/REASONDESCRIPTION stored as SQL NULL.",
    "blank_encounter_to_null": "Blank ENCOUNTER stored as SQL NULL (standalone observation).",
    "blank_unit_on_text_to_null": "Blank UNITS on TYPE=text observation stored as SQL NULL.",
    "generic_drug_name_normalized": "Mapped brand/dosage/salt description to lowercase generic ingredient name.",
    "pii_columns_stripped": "Removed direct identifiers (names, SSN, drivers, passport, address, city, county, zip, lat/lon) and pseudonymized IDs.",
    "date_shifted_records": "Shifted all dates for each patient by a deterministic non-zero HMAC day offset in [-365, +365].",
    "flagged_post_death": "Retained post-death record (e.g. mortality certificate, QALY/DALY, or 1-day UTC-skew acute med) with quality_flag='post_death'.",
}


def run_pipeline(config: PipelineConfig) -> dict[str, Any]:
    """Execute the full ingestion -> normalization -> privacy -> audit pipeline."""
    t0 = time.perf_counter()
    _validate_data_dir(config.data_dir)
    config.output_dir.mkdir(parents=True, exist_ok=True)
    salt = resolve_salt(config.salt)

    conn = connect_write(config.db_path)
    rej = _RejectionWriter(conn)
    norm_counts: Counter[tuple[str, str]] = Counter()
    enc_cache: dict[str, str] = {}
    payer_cache: dict[str, str] = {}

    try:
        patients_map, probes, pat_total = _ingest_patients(config, conn, rej, norm_counts, salt)
        cond_total, cond_kept = _ingest_conditions(config, conn, rej, norm_counts, patients_map, enc_cache, salt)
        med_total, med_kept = _ingest_medications(config, conn, rej, norm_counts, patients_map, enc_cache, payer_cache, salt)
        obs_total, obs_kept = _ingest_observations(config, conn, rej, norm_counts, patients_map, enc_cache, salt)
        rej.flush()

        # Persist normalization summary in SQLite
        norm_rows = []
        for (table, rule), count in sorted(norm_counts.items()):
            desc = _RULE_DESCRIPTIONS.get(rule)
            if desc is None and rule.startswith("unit_"):
                desc = f"Normalized lab unit to canonical unit ({rule})."
            norm_rows.append((f"{table}:{rule}", table, int(count), desc or rule))
        conn.executemany(
            "INSERT INTO normalization_log (rule_name, table_name, affected_rows, description) VALUES (?, ?, ?, ?)",
            norm_rows,
        )

        # Metadata (never stores raw salt or raw paths with secrets)
        salt_fp = hashlib.sha256(salt.encode("utf-8")).hexdigest()[:12]
        meta_items = [
            ("schema_version", "1.0.0"),
            ("date_shift_enabled", "true" if config.shift_dates else "false"),
            ("min_cohort_size", str(config.min_cohort_size)),
            ("salt_fingerprint", salt_fp),
            ("patients_ingested", str(len(patients_map))),
        ]
        conn.executemany("INSERT INTO metadata (key, value) VALUES (?, ?)", meta_items)
        conn.commit()

        finalize_indexes(conn)

        # Write non-PII rejection summary CSV
        with config.rejections_csv_path.open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["table_name", "reason", "rejected_count"])
            for (table, reason), count in sorted(rej.counts.items()):
                writer.writerow([table, reason, count])

        # Build structured JSON pipeline report
        rejections_by_table: dict[str, dict[str, int]] = {}
        for (table, reason), count in sorted(rej.counts.items()):
            rejections_by_table.setdefault(table, {})[reason] = int(count)

        normalization_by_table: dict[str, dict[str, int]] = {}
        for (table, rule), count in sorted(norm_counts.items()):
            normalization_by_table.setdefault(table, {})[rule] = int(count)

        elapsed_s = round(time.perf_counter() - t0, 2)
        report: dict[str, Any] = {
            "status": "SUCCESS",
            "elapsed_seconds": elapsed_s,
            "date_shift_enabled": config.shift_dates,
            "min_cohort_size": config.min_cohort_size,
            "salt_fingerprint": salt_fp,
            "tables": {
                "patients": {"source_rows": pat_total, "kept_rows": len(patients_map), "rejected_rows": pat_total - len(patients_map)},
                "conditions": {"source_rows": cond_total, "kept_rows": cond_kept, "rejected_rows": cond_total - cond_kept},
                "medications": {"source_rows": med_total, "kept_rows": med_kept, "rejected_rows": med_total - med_kept},
                "observations": {"source_rows": obs_total, "kept_rows": obs_kept, "rejected_rows": obs_total - obs_kept},
            },
            "rejections_by_table": rejections_by_table,
            "total_rejected_rows": int(sum(rej.counts.values())),
            "normalization_by_table": normalization_by_table,
            "canonical_unit_rules": {
                code: {"canonical_unit": rule.canonical_unit, "accepted_units": list(rule.converters.keys()), "note": rule.note}
                for code, rule in UNIT_RULES.items()
            },
        }
        config.report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

        if config.scan_pii:
            pii_audit = scan_output_files([config.report_path, config.rejections_csv_path], probes)
            # Also sample pseudonymized DB columns (patients & rejected_records details)
            db_sample_parts: list[str] = []
            for r in conn.execute("SELECT patient_id, birth_date, death_date, gender, race, ethnicity, marital_status, state FROM patients LIMIT 250"):
                db_sample_parts.append(" ".join(str(x or "") for x in r))
            for r in conn.execute("SELECT table_name, reason, detail, pseudonym_id FROM rejected_records LIMIT 250"):
                db_sample_parts.append(" ".join(str(x or "") for x in r))
            from .privacy import scan_text_for_pii

            db_hits = scan_text_for_pii("\n".join(db_sample_parts), probes)
            if db_hits:
                pii_audit["status"] = "FAIL"
                pii_audit["total_leaks"] = int(pii_audit["total_leaks"]) + sum(db_hits.values())
                pii_audit["findings"]["sqlite_sample"] = db_hits
            report["pii_leak_scan"] = pii_audit
            config.report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

        return report
    finally:
        conn.close()
