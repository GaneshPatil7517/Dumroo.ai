"""Privacy utilities: stable HMAC pseudonymization, per-patient date shifting, and PII leak scanning."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from datetime import date, timedelta
from pathlib import Path
from typing import Iterable

from .config import DATE_SHIFT_MAX_DAYS

SSN_PATTERN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
UUID_PATTERN = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)


def resolve_salt(explicit_salt: str | None = None) -> str:
    """Return an explicit salt or generate a fresh cryptographically random one."""
    if explicit_salt and explicit_salt.strip():
        return explicit_salt.strip()
    return secrets.token_hex(32)


def pseudonymize_id(raw_id: str, salt: str, prefix: str = "PT") -> str:
    """Map a raw identifier to a stable, non-reversible HMAC-SHA256 pseudonym."""
    digest = hmac.new(
        salt.encode("utf-8"),
        f"{prefix}:{raw_id.strip()}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{prefix}-{digest[:16].upper()}"


def patient_date_shift_days(raw_patient_id: str, salt: str, max_days: int = DATE_SHIFT_MAX_DAYS) -> int:
    """Compute a deterministic non-zero integer day offset in [-max_days, +max_days] per patient.

    Using the same offset across all four files preserves every interval, age at event,
    and ordering relationship while breaking exact calendar-date linkage.
    """
    digest = hmac.new(
        salt.encode("utf-8"),
        f"dateshift:{raw_patient_id.strip()}".encode("utf-8"),
        hashlib.sha256,
    ).digest()
    val = int.from_bytes(digest[:8], "big")
    # Pick from 2 * max_days possible non-zero values: [-max_days..-1, 1..max_days]
    span = 2 * max_days
    offset = (val % span) - max_days
    if offset >= 0:
        offset += 1
    return offset


def shift_iso_date(iso_date: str | None, offset_days: int) -> str | None:
    """Shift a YYYY-MM-DD string by offset_days; preserve None."""
    if iso_date is None or offset_days == 0:
        return iso_date
    shifted = date.fromisoformat(iso_date) + timedelta(days=offset_days)
    return shifted.isoformat()


def collect_pii_probes(patient_rows: Iterable[dict[str, str]], sample_limit: int = 250) -> dict[str, list[str]]:
    """Collect a sample of raw PII tokens from patients.csv purely in memory to audit outputs.

    Note: The probe values are NEVER written to disk or printed in reports.
    """
    probes: dict[str, set[str]] = {
        "patient_uuid": set(),
        "ssn": set(),
        "drivers": set(),
        "passport": set(),
        "address": set(),
        "full_name": set(),
    }
    for idx, row in enumerate(patient_rows):
        if idx >= sample_limit:
            break
        raw_id = (row.get("Id") or "").strip()
        if raw_id:
            probes["patient_uuid"].add(raw_id)
        ssn = (row.get("SSN") or "").strip()
        if ssn:
            probes["ssn"].add(ssn)
        drivers = (row.get("DRIVERS") or "").strip()
        if drivers and len(drivers) >= 6:
            probes["drivers"].add(drivers)
        passport = (row.get("PASSPORT") or "").strip()
        if passport and len(passport) >= 6:
            probes["passport"].add(passport)
        addr = (row.get("ADDRESS") or "").strip()
        if addr and len(addr) >= 8:
            probes["address"].add(addr)
        first = (row.get("FIRST") or "").strip()
        last = (row.get("LAST") or "").strip()
        if first and last:
            probes["full_name"].add(f"{first} {last}")
    return {k: sorted(v) for k, v in probes.items()}


def scan_text_for_pii(text: str, probes: dict[str, list[str]]) -> dict[str, int]:
    """Scan serialized output text for SSN patterns, raw UUIDs, and known PII probe strings."""
    findings: dict[str, int] = {}
    ssn_hits = len(SSN_PATTERN.findall(text))
    if ssn_hits:
        findings["ssn_pattern"] = ssn_hits
    uuid_hits = len(UUID_PATTERN.findall(text))
    if uuid_hits:
        findings["raw_uuid_pattern"] = uuid_hits
    for category, tokens in probes.items():
        hits = sum(1 for tok in tokens if tok and tok in text)
        if hits:
            findings[category] = hits
    return findings


def scan_output_files(paths: Iterable[Path], probes: dict[str, list[str]]) -> dict[str, object]:
    """Audit output text files (JSON/CSV) to ensure zero identifying details leaked."""
    file_results: dict[str, dict[str, int]] = {}
    total_hits = 0
    for path in paths:
        if not path.exists() or not path.is_file():
            continue
        content = path.read_text(encoding="utf-8", errors="ignore")
        hits = scan_text_for_pii(content, probes)
        if hits:
            file_results[path.name] = hits
            total_hits += sum(hits.values())
    return {
        "status": "PASS" if total_hits == 0 else "FAIL",
        "total_leaks": total_hits,
        "files_scanned": [p.name for p in paths if p.exists()],
        "findings": file_results,
    }
