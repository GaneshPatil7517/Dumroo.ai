"""SQLite schema, connection setup, and index management for the clinical store."""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS patients (
    patient_id TEXT PRIMARY KEY,
    birth_date TEXT NOT NULL,
    death_date TEXT,
    gender TEXT,
    race TEXT,
    ethnicity TEXT,
    marital_status TEXT,
    state TEXT
);

CREATE TABLE IF NOT EXISTS conditions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id TEXT NOT NULL,
    encounter_id TEXT,
    snomed_code TEXT NOT NULL,
    description TEXT NOT NULL,
    start_date TEXT NOT NULL,
    stop_date TEXT,
    quality_flag TEXT,
    FOREIGN KEY (patient_id) REFERENCES patients(patient_id)
);

CREATE TABLE IF NOT EXISTS medications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id TEXT NOT NULL,
    encounter_id TEXT,
    payer_id TEXT,
    rxnorm_code TEXT NOT NULL,
    generic_name TEXT NOT NULL,
    start_date TEXT NOT NULL,
    stop_date TEXT,
    reason_code TEXT,
    reason_description TEXT,
    dispenses INTEGER,
    quality_flag TEXT,
    FOREIGN KEY (patient_id) REFERENCES patients(patient_id)
);

CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id TEXT NOT NULL,
    encounter_id TEXT,
    loinc_code TEXT NOT NULL,
    description TEXT NOT NULL,
    obs_date TEXT NOT NULL,
    obs_type TEXT NOT NULL,
    numeric_value REAL,
    text_value TEXT,
    unit TEXT,
    quality_flag TEXT,
    FOREIGN KEY (patient_id) REFERENCES patients(patient_id)
);

CREATE TABLE IF NOT EXISTS rejected_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    table_name TEXT NOT NULL,
    source_row_number INTEGER NOT NULL,
    reason TEXT NOT NULL,
    detail TEXT,
    pseudonym_id TEXT
);

CREATE TABLE IF NOT EXISTS normalization_log (
    rule_name TEXT PRIMARY KEY,
    table_name TEXT NOT NULL,
    affected_rows INTEGER NOT NULL,
    description TEXT NOT NULL
);
"""

INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_conditions_code_patient ON conditions(snomed_code, patient_id);
CREATE INDEX IF NOT EXISTS idx_conditions_patient ON conditions(patient_id);
CREATE INDEX IF NOT EXISTS idx_medications_generic_patient ON medications(generic_name, patient_id, start_date);
CREATE INDEX IF NOT EXISTS idx_medications_rxnorm_patient ON medications(rxnorm_code, patient_id, start_date);
CREATE INDEX IF NOT EXISTS idx_observations_code_patient_date ON observations(loinc_code, patient_id, obs_date);
CREATE INDEX IF NOT EXISTS idx_observations_code_val ON observations(loinc_code, numeric_value);
CREATE INDEX IF NOT EXISTS idx_rejected_table_reason ON rejected_records(table_name, reason);
"""


def connect_write(db_path: Path) -> sqlite3.Connection:
    """Open a fresh SQLite connection tuned for fast bulk ingestion."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = OFF;")
    conn.execute("PRAGMA temp_store = MEMORY;")
    conn.execute("PRAGMA cache_size = -128000;")  # 128 MB cache
    conn.execute("PRAGMA foreign_keys = OFF;")
    conn.executescript(SCHEMA_SQL)
    conn.commit()
    return conn


def connect_read(db_path: Path) -> sqlite3.Connection:
    """Open a read-only SQLite connection for the Query API."""
    uri = f"file:{db_path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def finalize_indexes(conn: sqlite3.Connection) -> None:
    """Build analytical indexes after bulk inserts and optimize planner stats."""
    conn.executescript(INDEX_SQL)
    conn.execute("ANALYZE;")
    conn.commit()
