"""Normalization rules for dates, generic drug names, and clinical lab units."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date
from typing import Callable

# ---------------------------------------------------------------------------
# Date parsing & validation
# ---------------------------------------------------------------------------

ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[T ]|$)")


def parse_calendar_date(raw: str | None, min_year: int = 1850, max_year: int | None = None) -> tuple[str | None, str | None]:
    """Parse a date or ISO timestamp to calendar date YYYY-MM-DD as written in the file.

    Returns (normalized_date, error_reason). If raw is blank, returns (None, None).
    """
    if raw is None:
        return None, None
    s = raw.strip()
    if not s:
        return None, None
    m = ISO_DATE_RE.match(s)
    if not m:
        return None, "invalid_date_format"
    year_s, month_s, day_s = m.group(1), m.group(2), m.group(3)
    try:
        d = date(int(year_s), int(month_s), int(day_s))
    except ValueError:
        return None, "impossible_calendar_date"
    upper = max_year if max_year is not None else (date.today().year + 1)
    if d.year < min_year or d.year > upper:
        return None, "date_out_of_range"
    return d.isoformat(), None


def is_timestamp_string(raw: str | None) -> bool:
    return bool(raw and ("T" in raw or len(raw.strip()) > 10))


def age_in_years(birth_iso: str, ref_iso: str) -> int:
    """Compute completed integer years of age on calendar date ref_iso."""
    b = date.fromisoformat(birth_iso)
    r = date.fromisoformat(ref_iso)
    return r.year - b.year - ((r.month, r.day) < (b.month, b.day))


# ---------------------------------------------------------------------------
# Generic drug name normalization
# ---------------------------------------------------------------------------

# Brand-name and ambiguous shorthand mappings to INN/USAN generic ingredient(s).
# Derived from RxNorm/FDA drug labels; unknown drugs still pass through the
# general rule-based normalizer below.
BRAND_TO_GENERIC: dict[str, str] = {
    "camila": "norethindrone",
    "errin": "norethindrone",
    "jolivette": "norethindrone",
    "kyleena": "levonorgestrel",
    "liletta": "levonorgestrel",
    "mirena": "levonorgestrel",
    "nuvaring": "etonogestrel / ethinyl estradiol",
    "yaz": "drospirenone / ethinyl estradiol",
    "verzenio": "abemaciclib",
    "levora": "levonorgestrel / ethinyl estradiol",
    "natazia": "estradiol valerate / dienogest",
    "ortho tri-cyclen": "norgestimate / ethinyl estradiol",
    "trinessa": "norgestimate / ethinyl estradiol",
    "seasonique": "levonorgestrel / ethinyl estradiol",
    "norinyl": "norethindrone / mestranol",
    "estrostep fe": "norethindrone / ethinyl estradiol",
    "pulmozyme": "dornase alfa",
    "tegretol": "carbamazepine",
    "epogen": "epoetin alfa",
    "humulin": "insulin human isophane / regular insulin human",
    "humalog": "insulin lispro",
    "enovid": "mestranol / norethynodrel",
    "glucophage": "metformin",
}

# Known spelling quirks observed in Synthea/Coherent descriptions
TYPO_FIXES: dict[str, str] = {
    "hydrocholoride": "hydrochloride",
}

_SALT_WORDS = (
    "hydrochloride",
    "hydrobromide",
    "dihydrochloride",
    "monohydrate",
    "succinate",
    "bitartrate",
    "maleate",
    "tartrate",
    "potassium",
    "sodium",
    "sulfate",
    "acetate",
    "propionate",
    "valerate",
    "bromide",
    "fumarate",
    "mesylate",
    "besylate",
    "citrate",
    "phosphate",
    "gluconate",
    "chloride",
    "carbonate",
    "porcine",
    "modified",
    "macrocrystals",
)

_DOSAGE_FORMS_RE = re.compile(
    r"\b("
    r"extended release|delayed release|abuse-deterrent|chewable|oral tablet|"
    r"oral capsule|oral solution|oral suspension|injectable solution|"
    r"injectable suspension|inhalation solution|inhalant solution|"
    r"metered dose inhaler|dry powder inhaler|mucosal spray|prefilled syringe|"
    r"auto-injector|pen injector|transdermal system|transdermal patch|"
    r"topical cream|intrauterine system|vaginal ring|drug implant|"
    r"injection|tablet|capsule|patch|day pack|syrup|cream|spray|solution|suspension"
    r")\b",
    re.IGNORECASE,
)

_LEADING_PREFIX_RE = re.compile(
    r"^(?:nda\d+\s+)?(?:\d+(?:\.\d+)?\s*(?:hr|actuat|ml|mg|unt|day)\s+)+",
    re.IGNORECASE,
)

_STRENGTH_RE = re.compile(
    r"\b\d+(?:\.\d+)?(?:/\d+(?:\.\d+)?)?\s*(?:mg/ml|mg/hr|mg/actuat|unt/ml|mcg/ml|mg|mcg|g|ml|unt|%)\b(?:\s*per\s*\d+\s*hr)?",
    re.IGNORECASE,
)

_BRACKET_RE = re.compile(r"\[[^\]]*\]")
_PAREN_RE = re.compile(r"\(([^)]*)\)")
_SALT_RE = re.compile(r"\b(?:" + "|".join(_SALT_WORDS) + r")\b", re.IGNORECASE)
_SPACE_RE = re.compile(r"\s+")
_COMBO_SEP_RE = re.compile(r"\s*/\s*")


def _clean_ingredient(part: str) -> str:
    s = part.strip().lower()
    for wrong, right in TYPO_FIXES.items():
        s = s.replace(wrong, right)
    s = _STRENGTH_RE.sub("", s)
    s = _DOSAGE_FORMS_RE.sub("", s)
    s = _LEADING_PREFIX_RE.sub("", s.strip())
    without_salts = _SALT_RE.sub("", s)
    # Preserve salt-only drugs such as "Sodium Chloride" instead of stripping to empty
    if _SPACE_RE.sub(" ", without_salts).strip(" -"):
        s = without_salts
    s = re.sub(r"\b(?:oral|topical|injectable|inhaled|vaginal)\b", "", s)
    s = re.sub(r"[^a-z0-9\- ]+", " ", s)
    s = _SPACE_RE.sub(" ", s).strip(" -")
    return s


def normalize_drug_name(raw_description: str | None) -> str:
    """Normalize a medication description to a canonical lowercase generic name."""
    if not raw_description or not raw_description.strip():
        return "unknown"
    text = raw_description.strip()
    lower = text.lower()

    # Handle explicit brand/product names first (e.g., "Camila 28 Day Pack", "Pulmozyme (Dornase Alfa)")
    for brand, generic in BRAND_TO_GENERIC.items():
        if re.search(rf"\b{re.escape(brand)}\b", lower):
            # If it's a bracketed brand tag like "... [Epogen]", prefer our clean mapped generic.
            return generic

    # Handle "Brand (Generic)" form
    paren_match = _PAREN_RE.search(text)
    if paren_match:
        candidate = _clean_ingredient(paren_match.group(1))
        if candidate:
            return candidate

    # Strip bracketed brand suffixes
    text = _BRACKET_RE.sub("", text)
    # Remove leading pack/volume/duration prefixes and strengths BEFORE splitting on "/"
    # so concentration units like "50 MG/ML" or "0.09 MG/ACTUAT" are not split as combos.
    text = _LEADING_PREFIX_RE.sub("", text.strip())
    text = _STRENGTH_RE.sub("", text)
    # Split combination products on " / " or "DrugA/DrugB"
    parts = re.split(r"\s+/\s+|(?<=[A-Za-z])/(?=[A-Za-z])", text)
    cleaned_parts = []
    for part in parts:
        c = _clean_ingredient(part)
        if c and c not in cleaned_parts:
            cleaned_parts.append(c)
    if cleaned_parts:
        return " / ".join(cleaned_parts)
    # Fallback
    return _SPACE_RE.sub(" ", lower).strip()


# ---------------------------------------------------------------------------
# Observation unit normalization & validation
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class UnitConversionRule:
    canonical_unit: str
    # Maps lower-cased raw unit string -> callable converting numeric value to canonical unit
    converters: dict[str, Callable[[float], float]]
    # Optional physiological bounds (min_exclusive_or_inclusive, max) checked AFTER conversion
    min_value: float | None = None
    max_value: float | None = None
    note: str = ""


def _identity(x: float) -> float:
    return x


def _ifcc_to_ngsp_hba1c(mmol_per_mol: float) -> float:
    # Standard IFCC -> NGSP master equation
    return round((mmol_per_mol / 10.929) + 2.15, 2)


def _globulin_g_per_l_handler(x: float) -> float:
    # In the Coherent/Synthea CSV, LOINC 10834-0 carries values 2.0-3.5 labeled "g/L",
    # which are physiologically serum globulin in g/dL (normal 2.0-4.0 g/dL vs 20-40 g/L).
    # Values >= 10.0 are genuine g/L measurements and are divided by 10 to convert to g/dL.
    return round(x / 10.0, 2) if x >= 10.0 else x


UNIT_RULES: dict[str, UnitConversionRule] = {
    # HbA1c (%)
    "4548-4": UnitConversionRule(
        canonical_unit="%",
        converters={
            "%": _identity,
            "percent": _identity,
            "mmol/mol": _ifcc_to_ngsp_hba1c,
        },
        min_value=0.01,
        max_value=25.0,
        note="NGSP % canonical; IFCC mmol/mol converted via (x / 10.929) + 2.15",
    ),
    # Glucose (mg/dL)
    "2339-0": UnitConversionRule(
        canonical_unit="mg/dL",
        converters={"mg/dl": _identity, "mmol/l": lambda x: round(x * 18.0182, 2)},
        min_value=1.0,
        max_value=2000.0,
    ),
    "2345-7": UnitConversionRule(
        canonical_unit="mg/dL",
        converters={"mg/dl": _identity, "mmol/l": lambda x: round(x * 18.0182, 2)},
        min_value=1.0,
        max_value=2000.0,
    ),
    "15074-8": UnitConversionRule(
        canonical_unit="mg/dL",
        converters={"mg/dl": _identity, "mmol/l": lambda x: round(x * 18.0182, 2)},
        min_value=1.0,
        max_value=2000.0,
    ),
    # Lipids (mg/dL)
    "2093-3": UnitConversionRule(
        canonical_unit="mg/dL",
        converters={"mg/dl": _identity, "mmol/l": lambda x: round(x * 38.67, 2)},
        min_value=1.0,
        max_value=2000.0,
    ),
    "2085-9": UnitConversionRule(
        canonical_unit="mg/dL",
        converters={"mg/dl": _identity, "mmol/l": lambda x: round(x * 38.67, 2)},
        min_value=1.0,
        max_value=500.0,
    ),
    "18262-6": UnitConversionRule(
        canonical_unit="mg/dL",
        converters={"mg/dl": _identity, "mmol/l": lambda x: round(x * 38.67, 2)},
        min_value=1.0,
        max_value=1500.0,
    ),
    "2571-8": UnitConversionRule(
        canonical_unit="mg/dL",
        converters={"mg/dl": _identity, "mmol/l": lambda x: round(x * 88.57, 2)},
        min_value=1.0,
        max_value=5000.0,
    ),
    # Anthropometrics
    "8302-2": UnitConversionRule(
        canonical_unit="cm",
        converters={
            "cm": _identity,
            "m": lambda x: round(x * 100.0, 2),
            "in": lambda x: round(x * 2.54, 2),
            "[in_i]": lambda x: round(x * 2.54, 2),
        },
        min_value=20.0,
        max_value=280.0,
    ),
    "29463-7": UnitConversionRule(
        canonical_unit="kg",
        converters={
            "kg": _identity,
            "g": lambda x: round(x / 1000.0, 3),
            "lb": lambda x: round(x * 0.45359237, 2),
            "[lb_av]": lambda x: round(x * 0.45359237, 2),
        },
        min_value=0.3,
        max_value=500.0,
    ),
    # Temperature (Cel)
    "8310-5": UnitConversionRule(
        canonical_unit="Cel",
        converters={
            "cel": _identity,
            "c": _identity,
            "[degf]": lambda x: round((x - 32.0) * 5.0 / 9.0, 2),
            "degf": lambda x: round((x - 32.0) * 5.0 / 9.0, 2),
            "f": lambda x: round((x - 32.0) * 5.0 / 9.0, 2),
        },
        min_value=20.0,
        max_value=48.0,
    ),
    # Globulin (10834-0) - corrects Synthea g/L mislabeling while supporting real g/L
    "10834-0": UnitConversionRule(
        canonical_unit="g/dL",
        converters={
            "g/dl": _identity,
            "g/l": _globulin_g_per_l_handler,
        },
        min_value=0.1,
        max_value=15.0,
        note="g/L values in [0.1, 10) relabeled to g/dL (Synthea unit-label bug); values >= 10 divided by 10",
    ),
    # eGFR (33914-3) - canonical BSA-indexed notation
    "33914-3": UnitConversionRule(
        canonical_unit="mL/min/{1.73_m2}",
        converters={
            "ml/min/{1.73_m2}": _identity,
            "ml/min": _identity,
        },
        min_value=0.0,
        max_value=300.0,
        note="mL/min normalized to mL/min/{1.73_m2} (predicted eGFR per 1.73 m^2)",
    ),
    # Liver enzymes - UCUM [iU]/L is equivalent to U/L
    "6768-6": UnitConversionRule(
        canonical_unit="U/L",
        converters={"u/l": _identity, "[iu]/l": _identity, "iu/l": _identity},
        min_value=0.0,
    ),
    "1742-6": UnitConversionRule(
        canonical_unit="U/L",
        converters={"u/l": _identity, "[iu]/l": _identity, "iu/l": _identity},
        min_value=0.0,
    ),
    "1920-8": UnitConversionRule(
        canonical_unit="U/L",
        converters={"u/l": _identity, "[iu]/l": _identity, "iu/l": _identity},
        min_value=0.0,
    ),
}


def normalize_numeric_observation(
    loinc_code: str,
    raw_value: str,
    raw_unit: str,
) -> tuple[float | None, str | None, str | None, str | None]:
    """Parse, convert, and validate a numeric observation.

    Returns (numeric_value, canonical_unit, conversion_tag, reject_reason).
    conversion_tag is None when no conversion/relabeling was needed.
    """
    try:
        num = float(raw_value.strip())
    except (ValueError, AttributeError):
        return None, None, None, "invalid_numeric_value"
    if not math.isfinite(num):
        return None, None, None, "non_finite_numeric_value"

    unit_clean = (raw_unit or "").strip()
    if not unit_clean:
        return None, None, None, "missing_unit_for_numeric"

    rule = UNIT_RULES.get(loinc_code)
    if rule is None:
        return num, unit_clean, None, None

    unit_key = unit_clean.lower()
    converter = rule.converters.get(unit_key)
    if converter is None:
        return None, None, None, f"incompatible_unit:{unit_clean}_expected_{rule.canonical_unit}"

    converted = converter(num)
    if rule.min_value is not None and converted < rule.min_value:
        return None, None, None, "impossible_lab_value"
    if rule.max_value is not None and converted > rule.max_value:
        return None, None, None, "impossible_lab_value"

    conversion_tag = None
    if unit_clean != rule.canonical_unit:
        conversion_tag = f"unit_{loinc_code}:{unit_clean}->{rule.canonical_unit}"
    return converted, rule.canonical_unit, conversion_tag, None
