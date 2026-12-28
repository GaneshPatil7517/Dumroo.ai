"""Unit tests for pseudonymization, date shifting, and PII leak detection."""

from __future__ import annotations

from datetime import date

from clinical_platform.privacy import (
    collect_pii_probes,
    patient_date_shift_days,
    pseudonymize_id,
    scan_text_for_pii,
    shift_iso_date,
)


def test_pseudonymize_id_stable_and_salted() -> None:
    raw = "8b0484cd-3dbd-8b8d-1b72-a32f74a5a846"
    p1 = pseudonymize_id(raw, "salt-a", prefix="PT")
    p2 = pseudonymize_id(raw, "salt-a", prefix="PT")
    p3 = pseudonymize_id(raw, "salt-b", prefix="PT")
    assert p1 == p2
    assert p1 != p3
    assert p1.startswith("PT-")
    assert raw not in p1


def test_date_shift_is_deterministic_nonzero_and_preserves_intervals() -> None:
    raw = "patient-xyz-123"
    off1 = patient_date_shift_days(raw, "salt-1")
    off2 = patient_date_shift_days(raw, "salt-1")
    assert off1 == off2
    assert off1 != 0
    assert -365 <= off1 <= 365

    d1, d2 = "2010-03-01", "2015-08-19"
    s1 = shift_iso_date(d1, off1)
    s2 = shift_iso_date(d2, off1)
    assert s1 != d1 and s2 != d2
    assert (date.fromisoformat(s2) - date.fromisoformat(s1)).days == (
        date.fromisoformat(d2) - date.fromisoformat(d1)
    ).days
    assert shift_iso_date(None, off1) is None


def test_pii_leak_scanner_catches_raw_values() -> None:
    probes = collect_pii_probes(
        [
            {
                "Id": "8b0484cd-3dbd-8b8d-1b72-a32f74a5a846",
                "SSN": "999-32-2242",
                "DRIVERS": "S99944366",
                "PASSPORT": "X13210523X",
                "ADDRESS": "648 Gutkowski Parade",
                "FIRST": "Gregg522",
                "LAST": "Cummerata161",
            }
        ]
    )
    clean_hits = scan_text_for_pii('{"patient_id": "PT-ABCDEF1234567890", "cohort_count": 66}', probes)
    assert clean_hits == {}

    dirty_hits = scan_text_for_pii(
        "Leaked 8b0484cd-3dbd-8b8d-1b72-a32f74a5a846 SSN 999-32-2242 Gregg522 Cummerata161",
        probes,
    )
    assert dirty_hits["ssn_pattern"] == 1
    assert dirty_hits["raw_uuid_pattern"] == 1
    assert dirty_hits["full_name"] == 1
