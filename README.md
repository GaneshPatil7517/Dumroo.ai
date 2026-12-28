# Mini Clinical Data Platform

A reusable, privacy-preserving clinical ETL pipeline and aggregate-only cohort Query API built for **Dumroo.ai Hackathon - Problem 3 (Healthcare)**.

It turns the four raw Coherent/Synthea CSV files (`patients.csv`, `conditions.csv`, `medications.csv`, `observations.csv`) into one clean, pseudonymized SQLite store (`clinical_store.db`), logs every rejected/deduplicated row with its reason (zero PII), and exposes a FastAPI aggregate Query API + interactive web explorer that enforces **k-anonymity (`k=10`)** and detects **multi-query differencing attacks**.

> **Note:** Raw CSV datasets and generated databases are excluded via `.gitignore` and never uploaded.
>
> **Demo Walkthrough:** [demo/walkthrough.mp4](demo/walkthrough.mp4) (end-to-end UI, Safety Tests, and live `/docs` Swagger execution) | **One-Page Report:** [DESIGN_REPORT.md](DESIGN_REPORT.md)

---

## Key Features

- **Single-command, reusable pipeline:** Works on *any* folder containing the four CSVs with the same layout - no patient IDs, paths, or answers are hardcoded.
- **Full auditability:** Every rejected or deduplicated row is recorded in the `rejected_records` table and summarized in `output/rejected_records_summary.csv` and `output/pipeline_report.json`. Every normalization rule reports exact affected row counts.
- **Normalization:**
  - Single ISO calendar date format (`YYYY-MM-DD`) across all four tables, using calendar dates as written.
  - Generic lowercase drug names via brand/INN lookup + rule-based strength/dosage/salt stripping (e.g., `24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet` → `metformin`).
  - Canonical lab units per LOINC code (e.g., HbA1c `4548-4` in `%` with IFCC `mmol/mol` conversion; liver enzymes `[iU]/L` → `U/L`; eGFR `mL/min` → `mL/min/{1.73_m2}`; distribution-aware fix for Synthea's `10834-0` Globulin `g/L` mislabeling).
- **Privacy & Safety:**
  - Drops all direct identifiers (`FIRST`, `LAST`, `SSN`, `DRIVERS`, `PASSPORT`, `ADDRESS`, `CITY`, `COUNTY`, `ZIP`, `LAT`, `LON`, `BIRTHPLACE`, `PREFIX`, `SUFFIX`, `MAIDEN`, financial totals).
  - Replaces `Id`, `ENCOUNTER`, and `PAYER` with stable HMAC-SHA256 pseudonyms (`PT-...`, `ENC-...`, `PAY-...`).
  - **Optional Bonus - Per-patient date shifting:** Shifts all dates for each patient by a deterministic non-zero HMAC offset in `[-365, +365]` days across all four tables. Research question answers remain identical.
  - Automated **PII leak scanner** audits generated reports, summaries, and sampled DB rows after every run.
- **Aggregate-only Query API + Web Explorer:**
  - Never returns individual patient records, IDs, or dates.
  - Refuses any cohort count `< 10` (HTTP `403`, including `0`).
  - Suppresses rare conditions, medications, and labs (`< 10` patients) from `/api/v1/catalog`.
  - **Optional Bonus - Live Differencing-Attack Detector:** Server-side audit ledger compares each query's cohort set against recent queries and raises a `differencing_risk_alert` when two queries differ by `1–9` patients (and blocks them with HTTP `403` when `strict_mode: true`).

---

## Setup

Requires **Python 3.10+**.

```bash
pip install -r requirements.txt
```

*(Optional: set `CLINICAL_PLATFORM_SALT` in your environment for reproducible pseudonyms and date shifts across runs. If omitted, a fresh cryptographically random salt is generated per run.)*

---

## Quick Start (One Command)

Run the full pipeline (ingest → normalize → pseudonymize → date-shift → index → PII audit → answer research question) on any data folder:

```bash
python -m clinical_platform run --data-dir "/path/to/coherent-clinical-data-csv" --output-dir output
```

Pass `--no-shift-dates` to disable date shifting, or `--salt <value>` for reproducible IDs/shifts.

### Run the Live Demo (Research Question + Date-Shift Proof + Bad-Input Tests)

```bash
python scripts/run_demo.py --data-dir "/path/to/coherent-clinical-data-csv"
```

### Start the Query API & Web Explorer

```bash
python -m clinical_platform serve --db output/clinical_store.db --port 8000
```

Open `http://127.0.0.1:8000` for the interactive **Researcher Explorer & Privacy Console**, or `http://127.0.0.1:8000/docs` for interactive OpenAPI documentation.

### Run a Query from the CLI

```bash
python -m clinical_platform query --db output/clinical_store.db --research-question
```

### Run the Test Suite

```bash
pytest
```

---

## API Endpoints

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/` | Interactive Researcher Explorer & Privacy Console |
| `GET` | `/health` | Store readiness and `k`-anonymity threshold |
| `GET` | `/api/v1/stats` | Safe aggregate table counts, rejections, normalizations, PII scan result |
| `GET` | `/api/v1/catalog` | Conditions, generic drugs, and numeric labs with `≥ 10` patients |
| `GET` | `/api/v1/query/research-question` | Answers the challenge question using the general cohort engine |
| `POST` | `/api/v1/query/cohort` | Composable aggregate cohort count query (refuses `< 10`, rejects unknown PII fields) |
| `GET` | `/api/v1/audit` | Query audit & differencing-attack alert ledger (no patient IDs or sets exposed) |

Example `POST /api/v1/query/cohort` payload:

```json
{
  "conditions": ["44054006"],
  "medications": ["metformin"],
  "min_age_at_first_medication": { "medication": "metformin", "min_age": 18 },
  "lab": {
    "loinc_code": "4548-4",
    "operator": ">",
    "value": 5.7,
    "after_first_medication": "metformin",
    "strictly_after_date": true
  },
  "strict_mode": false
}
```

---

## Project Layout

```text
clinical_platform/
├── __main__.py          # CLI: run | query | serve
├── config.py            # Defaults, k=10 threshold, env salt key
├── privacy.py           # HMAC pseudonymization, date shifting, PII leak scanner
├── normalize.py         # Date parser, generic drug normalizer, LOINC unit rules
├── db.py                # SQLite schema, bulk tuning, analytical indexes
├── pipeline.py          # Ingestion, validation, rejection logging, audit reports
├── query_engine.py      # Aggregate cohort engine, k-anonymity, differencing detector
├── api.py               # FastAPI service + Pydantic strict schema validation
└── static/index.html    # Offline single-page Researcher Explorer UI
scripts/run_demo.py      # End-to-end demo (real data + date-shift + bad inputs)
tests/                   # 36 unit, privacy, adversarial bad-input, and API tests
DESIGN_REPORT.md         # One-page design, limits, multi-query defense, and AI log
```
