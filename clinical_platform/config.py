"""Configuration and defaults for the Mini Clinical Data Platform."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

REQUIRED_FILES = (
    "patients.csv",
    "conditions.csv",
    "medications.csv",
    "observations.csv",
)

MIN_COHORT_SIZE = 10
MIN_VALID_YEAR = 1850
DATE_SHIFT_MAX_DAYS = 365
DEFAULT_DB_NAME = "clinical_store.db"
DEFAULT_REPORT_NAME = "pipeline_report.json"
DEFAULT_REJECTIONS_NAME = "rejected_records_summary.csv"

# Ephemeral default salt is replaced by env var CLINICAL_PLATFORM_SALT or --salt.
# A stable default is NOT hardcoded as a secret for production; CLI generates a random
# salt and saves metadata (without exposing raw IDs) or accepts --salt for reproducibility.
ENV_SALT_KEY = "CLINICAL_PLATFORM_SALT"


@dataclass(frozen=True)
class PipelineConfig:
    data_dir: Path
    output_dir: Path
    shift_dates: bool = True
    salt: str = field(default_factory=lambda: os.environ.get(ENV_SALT_KEY, ""))
    min_cohort_size: int = MIN_COHORT_SIZE
    max_valid_year: int = field(default_factory=lambda: date.today().year + 1)
    min_valid_year: int = MIN_VALID_YEAR
    batch_size: int = 25_000
    scan_pii: bool = True

    @property
    def db_path(self) -> Path:
        return self.output_dir / DEFAULT_DB_NAME

    @property
    def report_path(self) -> Path:
        return self.output_dir / DEFAULT_REPORT_NAME

    @property
    def rejections_csv_path(self) -> Path:
        return self.output_dir / DEFAULT_REJECTIONS_NAME
