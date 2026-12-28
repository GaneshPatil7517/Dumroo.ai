"""CLI entry point: python -m clinical_platform <run|query|serve>."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .config import DEFAULT_DB_NAME, MIN_COHORT_SIZE, PipelineConfig
from .pipeline import run_pipeline
from .query_engine import (
    ClinicalQueryEngine,
    CohortQuery,
    LabFilter,
    MinAgeAtMedicationFilter,
    PrivacyRefusalError,
)


def _cmd_run(args: argparse.Namespace) -> int:
    config = PipelineConfig(
        data_dir=Path(args.data_dir),
        output_dir=Path(args.output_dir),
        shift_dates=not args.no_shift_dates,
        salt=args.salt or "",
        min_cohort_size=args.min_cohort_size,
    )
    report = run_pipeline(config)
    engine = ClinicalQueryEngine(config.db_path, min_cohort_size=config.min_cohort_size)
    rq = engine.answer_research_question()

    print("\n=== Mini Clinical Data Platform - Pipeline Complete ===")
    print(f"Elapsed:            {report['elapsed_seconds']} s")
    print(f"Date shifting:      {'ENABLED' if report['date_shift_enabled'] else 'DISABLED'}")
    print(f"SQLite store:       {config.db_path}")
    print(f"Pipeline report:    {config.report_path}")
    print(f"Rejections summary: {config.rejections_csv_path}")
    print("\nTable Ingestion Summary:")
    for tbl, info in report["tables"].items():
        print(
            f"  {tbl:13s} source={info['source_rows']:>9,}  kept={info['kept_rows']:>9,}  rejected={info['rejected_rows']:>6,}"
        )
    pii = report.get("pii_leak_scan", {})
    print(f"\nPII Leak Scan:      {pii.get('status', 'SKIPPED')} ({pii.get('total_leaks', 0)} leaks detected)")
    print(f"\nResearch Question Answer: {rq['cohort_count']} patients (k={rq['k_threshold']} passed)")
    return 0


def _cmd_query(args: argparse.Namespace) -> int:
    db_path = Path(args.db)
    engine = ClinicalQueryEngine(db_path, min_cohort_size=args.min_cohort_size)
    try:
        if args.research_question:
            result = engine.answer_research_question()
        else:
            lab = (
                LabFilter(
                    loinc_code=args.lab_code,
                    operator=args.lab_op,
                    value=args.lab_value,
                    after_first_medication=args.after_first_med,
                    strictly_after_date=True,
                )
                if args.lab_code
                else None
            )
            min_age = (
                MinAgeAtMedicationFilter(medication=args.min_age_med, min_age=args.min_age)
                if args.min_age_med is not None and args.min_age is not None
                else None
            )
            q = CohortQuery(
                conditions=args.condition or [],
                medications=args.medication or [],
                min_age_at_first_medication=min_age,
                lab=lab,
                gender=args.gender,
                race=args.race,
                ethnicity=args.ethnicity,
            )
            result = engine.count_cohort(q)
        print(json.dumps(result, indent=2))
        return 0
    except PrivacyRefusalError as exc:
        print(json.dumps({"error": exc.code, "message": exc.message, "audit": exc.audit_entry}, indent=2))
        return 2


def _cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from .api import create_app

    db_path = Path(args.db)
    app = create_app(db_path=db_path, min_cohort_size=args.min_cohort_size)
    print(f"Serving Mini Clinical Data Platform on http://{args.host}:{args.port} (db={db_path})")
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clinical_platform",
        description="Mini Clinical Data Platform: reusable clinical ETL, privacy, and cohort Query API.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Ingest, normalize, pseudonymize, and audit a 4-CSV clinical folder.")
    p_run.add_argument("--data-dir", required=True, help="Folder containing patients, conditions, medications, observations CSVs.")
    p_run.add_argument("--output-dir", default="output", help="Destination folder for SQLite store and audit reports.")
    p_run.add_argument("--no-shift-dates", action="store_true", help="Disable per-patient date shifting.")
    p_run.add_argument("--salt", default=None, help="Optional HMAC salt for reproducible IDs/shifts (or set CLINICAL_PLATFORM_SALT).")
    p_run.add_argument("--min-cohort-size", type=int, default=MIN_COHORT_SIZE, help="Minimum k-anonymity count (default: 10).")
    p_run.set_defaults(func=_cmd_run)

    p_query = sub.add_parser("query", help="Run an aggregate-only cohort query against the clean store.")
    p_query.add_argument("--db", default=str(Path("output") / DEFAULT_DB_NAME), help="Path to SQLite store.")
    p_query.add_argument("--research-question", action="store_true", help="Answer the challenge research question.")
    p_query.add_argument("--condition", action="append", help="SNOMED code or description (repeatable).")
    p_query.add_argument("--medication", action="append", help="Generic drug name or RxNorm code (repeatable).")
    p_query.add_argument("--min-age-med", default=None, help="Medication reference for minimum age filter.")
    p_query.add_argument("--min-age", type=int, default=None, help="Minimum age at first medication start date.")
    p_query.add_argument("--lab-code", default=None, help="LOINC code for lab filter.")
    p_query.add_argument("--lab-op", default=">", choices=[">", ">=", "<", "<=", "=="])
    p_query.add_argument("--lab-value", type=float, default=None)
    p_query.add_argument("--after-first-med", default=None, help="Only count labs strictly after first start of this drug.")
    p_query.add_argument("--gender", default=None)
    p_query.add_argument("--race", default=None)
    p_query.add_argument("--ethnicity", default=None)
    p_query.add_argument("--min-cohort-size", type=int, default=MIN_COHORT_SIZE)
    p_query.set_defaults(func=_cmd_query)

    p_serve = sub.add_parser("serve", help="Start the FastAPI Query API and web explorer.")
    p_serve.add_argument("--db", default=str(Path("output") / DEFAULT_DB_NAME), help="Path to SQLite store.")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8000)
    p_serve.add_argument("--min-cohort-size", type=int, default=MIN_COHORT_SIZE)
    p_serve.set_defaults(func=_cmd_serve)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
