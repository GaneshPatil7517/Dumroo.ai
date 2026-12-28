"""Unit tests for date, generic drug, and lab unit normalization rules."""

from __future__ import annotations

import pytest

from clinical_platform.normalize import (
    age_in_years,
    normalize_drug_name,
    normalize_numeric_observation,
    parse_calendar_date,
)


class TestDateParsing:
    def test_plain_date(self) -> None:
        assert parse_calendar_date("2015-04-09") == ("2015-04-09", None)

    def test_timestamp_truncated_to_calendar_date(self) -> None:
        assert parse_calendar_date("2005-07-08T20:04:40Z") == ("2005-07-08", None)

    def test_blank_returns_none_without_error(self) -> None:
        assert parse_calendar_date("   ") == (None, None)
        assert parse_calendar_date(None) == (None, None)

    def test_impossible_calendar_date(self) -> None:
        assert parse_calendar_date("2021-02-30") == (None, "impossible_calendar_date")
        assert parse_calendar_date("2020-13-01") == (None, "impossible_calendar_date")

    def test_invalid_format(self) -> None:
        assert parse_calendar_date("04/09/2015") == (None, "invalid_date_format")
        assert parse_calendar_date("not-a-date") == (None, "invalid_date_format")

    def test_out_of_range_year(self) -> None:
        assert parse_calendar_date("1700-01-01") == (None, "date_out_of_range")
        assert parse_calendar_date("2099-01-01", max_year=2027) == (None, "date_out_of_range")

    def test_age_in_years_exact_birthday_boundary(self) -> None:
        assert age_in_years("2000-05-10", "2018-05-09") == 17
        assert age_in_years("2000-05-10", "2018-05-10") == 18
        assert age_in_years("2000-05-10", "2018-05-11") == 18


class TestDrugNormalization:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", "metformin"),
            ("lisinopril 10 MG Oral Tablet", "lisinopril"),
            ("amLODIPine 2.5 MG Oral Tablet", "amlodipine"),
            ("Carbamazepine[Tegretol]", "carbamazepine"),
            ("1 ML Epoetin Alfa 4000 UNT/ML Injection [Epogen]", "epoetin alfa"),
            ("Pulmozyme (Dornase Alfa)", "dornase alfa"),
            ("NDA020503 200 ACTUAT Albuterol 0.09 MG/ACTUAT Metered Dose Inhaler", "albuterol"),
            ("Camila 28 Day Pack", "norethindrone"),
            ("3 ML Amiodarone hydrocholoride 50 MG/ML Prefilled Syringe", "amiodarone"),
            ("PACLitaxel 100 MG Injection", "paclitaxel"),
            ("Paclitaxel 100 MG Injection", "paclitaxel"),
            ("1 ML medroxyPROGESTERone acetate 150 MG/ML Injection", "medroxyprogesterone"),
            ("1 ML medroxyprogesterone acetate 150 MG/ML Injection", "medroxyprogesterone"),
            ("Acetaminophen 325 MG / oxyCODONE Hydrochloride 5 MG Oral Tablet", "acetaminophen / oxycodone"),
            ("Acetaminophen 325 MG / Oxycodone Hydrochloride 5 MG Oral Tablet", "acetaminophen / oxycodone"),
        ],
    )
    def test_generic_drug_names(self, raw: str, expected: str) -> None:
        assert normalize_drug_name(raw) == expected


class TestUnitNormalization:
    def test_hba1c_percent_valid(self) -> None:
        val, unit, tag, err = normalize_numeric_observation("4548-4", "6.2", "%")
        assert (val, unit, tag, err) == (6.2, "%", None, None)

    def test_hba1c_ifcc_mmol_mol_converted(self) -> None:
        val, unit, tag, err = normalize_numeric_observation("4548-4", "48", "mmol/mol")
        assert err is None
        assert unit == "%"
        assert val == pytest.approx(6.54, abs=0.01)
        assert tag == "unit_4548-4:mmol/mol->%"

    def test_hba1c_incompatible_unit_rejected(self) -> None:
        val, unit, tag, err = normalize_numeric_observation("4548-4", "150", "mg/dL")
        assert val is None and err is not None and "incompatible_unit" in err

    def test_hba1c_impossible_value_rejected(self) -> None:
        assert normalize_numeric_observation("4548-4", "-2.5", "%")[3] == "impossible_lab_value"
        assert normalize_numeric_observation("4548-4", "99.9", "%")[3] == "impossible_lab_value"

    def test_globulin_synthea_mislabel_vs_real_metric(self) -> None:
        # Synthea mislabeled g/dL values (~2.0-3.5) as g/L -> keep numeric value, relabel to g/dL
        val1, unit1, tag1, err1 = normalize_numeric_observation("10834-0", "2.7", "g/L")
        assert (val1, unit1, err1) == (2.7, "g/dL", None)
        assert tag1 == "unit_10834-0:g/L->g/dL"
        # Genuine g/L value (e.g. 27.0 g/L) -> convert to 2.7 g/dL
        val2, unit2, _, err2 = normalize_numeric_observation("10834-0", "27.0", "g/L")
        assert (val2, unit2, err2) == (2.7, "g/dL", None)

    def test_liver_enzyme_iu_alias(self) -> None:
        val, unit, tag, err = normalize_numeric_observation("1742-6", "135.6", "[iU]/L")
        assert (val, unit, err) == (135.6, "U/L", None)
        assert tag == "unit_1742-6:[iU]/L->U/L"

    def test_egfr_unit_normalized(self) -> None:
        val, unit, _, err = normalize_numeric_observation("33914-3", "71.1", "mL/min")
        assert (val, unit, err) == (71.1, "mL/min/{1.73_m2}", None)

    def test_non_numeric_and_missing_unit_rejected(self) -> None:
        assert normalize_numeric_observation("4548-4", "HIGH", "%")[3] == "invalid_numeric_value"
        assert normalize_numeric_observation("4548-4", "NaN", "%")[3] == "non_finite_numeric_value"
        assert normalize_numeric_observation("4548-4", "6.1", "")[3] == "missing_unit_for_numeric"
