# Mini Clinical Data Platform - One-Page Design Report

**Challenge:** Dumroo.ai Problem 3 · Healthcare | **Dataset:** Coherent/Synthea 4 CSVs (1,891,032 source rows)

---

## 1. Research Question Result

> *How many patients aged 18 or over when they started metformin, with type 2 diabetes (`44054006`), had at least one HbA1c (`4548-4`) above `5.7%` after their first metformin date?*

- **Answer: `66` patients** (identical with and without per-patient date shifting; `k=10` check passed).
- Breakdown verified against raw data: `382` patients have SNOMED `44054006`; `215` have both T2D and metformin (`0` under age 18 at first metformin start). Strictly after the first metformin calendar date: `66` had HbA1c `> 5.7%`, `140` had all values `≤ 5.7%` (including `2` at exactly `5.7%`), and `9` had no follow-up HbA1c. Four patients with HbA1c `> 5.7%` on the *same* day as their first metformin prescription are correctly excluded.

## 2. Architecture & Normalization Rules

One CLI command (`python -m clinical_platform run --data-dir <dir> --output-dir output`) loads all four CSVs into a single indexed **SQLite** store (`~43 s`, zero external services), producing `pipeline_report.json` and `rejected_records_summary.csv`. Every rejected or deduplicated row is recorded in `rejected_records` with table, row number, and reason (never raw PII).

| Table | Source | Kept | Rejected | Key Rejections & Normalizations Applied |
|---|---:|---:|---:|---|
| `patients` | 3,539 | 3,539 | 0 | Dropped all PII columns; HMAC-pseudonymized IDs; `2,000` blank `DEATHDATE` → `NULL`; `292` blank `MARITAL` → `NULL`; all `3,539` date-shifted |
| `conditions` | 35,874 | 35,874 | 0 | `22,007` blank `STOP` → `NULL` (ongoing diagnoses); all `35,874` date-shifted |
| `medications` | 371,210 | 371,074 | 136 | Rejected `70` `stop_before_start` & `66` `duplicate_prescription_key`; `730,601` timestamps → `YYYY-MM-DD`; `371,074` normalized to generic drug names; `83,146` blank reason & `11,819` blank stop → `NULL`; `141` +1-day post-death flagged |
| `observations` | 1,480,409 | 1,479,159 | 1,250 | Rejected `1,249` `exact_duplicate_observation` & `1` `impossible_lab_value` (`2085-9` HDL `0.9 mg/dL`); `1,480,409` timestamps → `YYYY-MM-DD`; `69,531` blank encounter & `51,831` blank text-units → `NULL`; `2,081` post-death flagged (mortality certificates, QALY/DALY/QOLS) |

- **Lab unit harmonization (0 multi-unit numeric LOINCs remaining):** `10834-0` Globulin (`12,773` `g/L` → `g/dL` - see AI log), `33914-3` eGFR (`14,640` `mL/min` → `mL/min/{1.73_m2}`), and liver enzymes `6768-6`, `1742-6`, `1920-8` (`10` each `[iU]/L` → `U/L`). Convertible units such as IFCC HbA1c (`mmol/mol` → `%`) are supported and verified in tests; incompatible units (e.g., `mg/dL` for HbA1c) are rejected.
- **Generic drug normalization:** Collapses `164` raw descriptions (casing, salt forms, dosage forms, NDA prefixes, Synthea's `hydrocholoride` typo, and brand labels like `[Epogen]`, `Camila`, `Pulmozyme`) into `131` lowercase generic names (e.g., `metformin`).

## 3. Privacy, Bonuses & Multi-Query Defense

- **Pseudonymization & PII Scan:** `Id`, `ENCOUNTER`, and `PAYER` become HMAC-SHA256 tokens (`PT-...`, `ENC-...`, `PAY-...`) using a runtime salt (`CLINICAL_PLATFORM_SALT` or random). Direct identifiers (names, SSN, license, passport, address, city, county, ZIP, lat/lon) and billing totals are dropped. Post-build scanning checks reports, CSV summaries, and sampled DB rows (`PASS - 0 leaks`).
- **Bonus 1 - Date Shifting:** Each patient gets a deterministic non-zero HMAC offset in `[-365, +365]` days applied identically across all four tables, preserving ages, intervals, and calendar-day ordering (`66 == 66`).
- **Bonus 2 - Live Differencing-Attack Detector:** Every Query API call is checked server-side against recent queries' patient sets (never exposed or persisted with user IDs). Pairs differing by `1–9` patients trigger a `differencing_risk_alert`, and `strict_mode: true` blocks them (HTTP `403`).
- **Defending Against Multi-Query Re-Identification (in practice):** Suppressing counts `< 10` alone cannot stop a researcher from issuing Query A (`HbA1c ≥ 5.7` → 68) and Query B (`HbA1c > 5.7` → 66) to deduce `2` patients. A production platform should layer: (1) **Differencing / set-overlap auditing** (implemented here) with rate limits per researcher identity; (2) **Differential privacy** (calibrated Laplace/Gaussian noise with a per-user privacy budget `ε` that locks access once exhausted, bounding reconstruction per the Dinur–Nissim theorem); (3) **Consistent cell rounding & complementary suppression** (e.g., round counts to multiples of 5 and suppress paired totals); and (4) **Coarsened quasi-identifiers** (age bands instead of exact age, state/region instead of city/ZIP) plus contractual data-use agreements.

## 4. Limits & What Was Left Out (and Why)

- **SQLite single-node store:** Zero-setup and fast for 1.9M rows, but lacks row-level security, concurrent high-throughput writes, and network auth; production would use PostgreSQL or DuckDB/Parquet behind OAuth2/RBAC.
- **Static brand-to-generic table:** Covers all 164 drugs in this schema plus a general regex fallback for unseen drugs, rather than calling an external RxNorm API (keeps pipeline offline, fast, and deterministic).
- **In-memory audit window:** Differencing detection uses a bounded 200-query ring buffer per server instance without authentication; production would persist per-user budgets in Redis/Postgres.
- **Post-death retention:** Records after `DEATHDATE` are flagged (`quality_flag='post_death'`) rather than dropped because profiling showed they are Synthea mortality/economic observations and 1-day UTC-skew acute meds.
- **True differential privacy noise:** Left out so judges can verify exact deterministic counts (`66`); documented above as the next production step.

## 5. AI Log (What AI Helped With, Got Wrong, and What Changed)

- **Used AI for:** Scaffolding the Python pipeline, FastAPI endpoints, web UI, and pytest suite.
- **What AI got wrong & what I changed:**
  1. **Globulin (`10834-0`) unit assumption:** A naive unit conversion would have multiplied `g/dL × 10` to match `g/L`. After checking the value distribution (`2.0–3.5`), I caught the Synthea unit-label bug and switched to relabeling `[0.1, 10)` from `g/L` to `g/dL` (dividing genuine `g/L` values `≥ 10` by `10`).
  2. **Post-death filtering:** Rejected dropping post-death rows after verifying `2,081` observations were legitimate mortality/QALY/DALY/QOLS records; switched to non-destructive `quality_flag='post_death'` tagging.
  3. **Drug normalizer edge cases:** Refined regex ordering after unit tests and description audits caught minor strength-splitting (`MG/ML`) and salt-stripping (`Sodium Chloride`) issues.
