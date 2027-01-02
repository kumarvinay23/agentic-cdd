"""Unit-aware reading of printed figures.

A printed figure carries a unit and a precision. ``USD 1.5m`` is a currency
amount rounded to the nearest hundred thousand; ``13.0%`` is a fraction rounded
to a tenth of a point. A figure matches a stored value only when the units are
compatible and the stored value rounds to what is printed.
"""

from __future__ import annotations

import functools
import math
import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional

CURRENCY = "currency"
PERCENT = "percent"
MULTIPLE = "multiple"
DAYS = "days"
YEARS = "years"
NUMBER = "number"

_CURRENCY_CODES = {"USD": "USD", "EUR": "EUR", "GBP": "GBP", "INR": "INR", "CAD": "CAD", "AUD": "AUD",
                   "CHF": "CHF", "JPY": "JPY", "SGD": "SGD", "AED": "AED", "KES": "KES", "ZAR": "ZAR"}
_CURRENCY_SIGNS = {"$": "USD", "€": "EUR", "£": "GBP", "₹": "INR", "¥": "JPY"}
_SCALES = {
    "k": 1e3, "thousand": 1e3,
    "m": 1e6, "mm": 1e6, "mn": 1e6, "million": 1e6,
    "b": 1e9, "bn": 1e9, "billion": 1e9,
}

_MONTH = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?"
    r"|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?"
)
_DATE_RE = re.compile(
    rf"\b{_MONTH}[\s\-/']+\d{{1,4}}(?:st|nd|rd|th)?(?:,?\s+\d{{4}})?\b(?![.,]\d|\s?%)"
    rf"|\b\d{{1,2}}[\s\-]{_MONTH}(?:[\s\-,]+\d{{2,4}})?\b"
    r"|\b(?:19|20)\d{2}-\d{2}(?:-\d{2})?\b"
    r"|\b\d{1,2}/\d{1,2}/\d{2,4}\b"
    r"|\b(?:19|20)\d{2}[AEFPB]\b"
    r"|\b(?:FY|CY|H[12]|Q[1-4])\s?'?\d{2,4}[AEFPB]?\b"
    r"|\b\d{1,2}M\s?(?:FY)?\d{2,4}\b"
    r"|\b(?:slides?|pages?|pp?\.|no\.|#)\s*\d+\b",
    re.I,
)
_ID_RE = re.compile(r"\b[A-Za-z][A-Za-z_]*[-_]?\d[\w.\-]*")

_FIGURE_RE = re.compile(
    r"(?<![\w.])"
    r"(?P<sign>[-−–]\s?)?"
    r"(?P<paren>\()?"
    rf"(?:(?P<code>{'|'.join(_CURRENCY_CODES)})\s?|(?P<sym>[$€£₹¥])\s?)?"
    r"(?P<sign2>[-−])?"
    r"(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(?:"
    r"(?P<pct>\s?%|\s?(?:percent|per\s?cent|percentage\s+points?|pp|pts?|points?)\b)"
    r"|(?P<bps>\s?bps\b|\s?basis\s+points?\b)"
    r"|(?P<mult>\s?[x×](?![\w]))"
    r"|(?P<scale>(?:bn|mm|mn|[kKmMbB])(?![A-Za-z])|\s(?:thousand|million|billion)\b)"
    r"|(?P<days>[\s\-]days?\b)"
    r"|(?P<years>[\s\-](?:years?|yrs?)\b)"
    r")?",
    re.I,
)
_RANGE_RE = re.compile(r"^\s?(?:–|—|-|to)\s?$")


@dataclass(frozen=True)
class Figure:
    """One printed number in stored units."""

    text: str
    value: float
    unit: str
    tolerance: float
    currency: str = ""
    scaled: bool = False
    start: int = 0
    end: int = 0


@dataclass(frozen=True)
class Expected:
    """A stored value a printed figure may stand for."""

    value: float
    unit_type: str = ""
    currency: str = ""
    tolerance: float = 0.0


_COMPATIBLE = {
    "CURRENCY": {CURRENCY},
    "CURRENCY_PER_UNIT": {CURRENCY},
    "PERCENT": {PERCENT},
    "RATIO": {MULTIPLE, NUMBER, PERCENT},
    "MULTIPLE": {MULTIPLE, NUMBER},
    "DAYS": {DAYS, NUMBER},
    "YEARS": {YEARS, NUMBER},
    "COUNT": {NUMBER},
    "VOLUME": {NUMBER},
    "MASS": {NUMBER},
    "SCORE": {NUMBER},
    "OTHER": {NUMBER},
}


def _mask(text: str) -> str:
    from agetic_cdd_api.services_fdd_tokens import TOKEN_RE, _PERIOD_LABEL_RE

    def blank(match: re.Match[str]) -> str:
        return " " * len(match.group(0))

    for pattern in (TOKEN_RE, re.compile(r"\{\{[^{}]+\}\}"), _DATE_RE, _PERIOD_LABEL_RE, _ID_RE):
        text = pattern.sub(blank, text)
    return text


def parse_figures(text: str) -> list[Figure]:
    """Every figure printed in ``text``, skipping dates, periods and identifiers."""
    masked = _mask(str(text or ""))
    out: list[Figure] = []
    for match in _FIGURE_RE.finditer(masked):
        digits = match.group("num").replace(",", "")
        decimals = len(digits.partition(".")[2])
        number = float(digits)
        step = 10.0 ** -decimals
        code = (match.group("code") or "").upper()
        currency = _CURRENCY_CODES.get(code) or _CURRENCY_SIGNS.get(match.group("sym") or "", "")
        scale_word = (match.group("scale") or "").strip().lower()
        unit, factor = NUMBER, 1.0
        if match.group("pct"):
            unit, factor = PERCENT, 0.01
        elif match.group("bps"):
            unit, factor = PERCENT, 0.0001
        elif match.group("mult"):
            unit = MULTIPLE
        elif match.group("days"):
            unit = DAYS
        elif match.group("years"):
            unit = YEARS
        elif scale_word:
            factor = _SCALES[scale_word]
        if currency and unit in {NUMBER, DAYS, YEARS}:
            unit = CURRENCY
        end = match.end()
        if unit == NUMBER and end < len(masked) and (masked[end].isalnum() or masked[end] == "_"):
            continue
        if unit == NUMBER and not scale_word and decimals == 0 and "," not in match.group("num") and 1900 <= number <= 2100:
            continue
        negative = bool(match.group("sign") or match.group("sign2"))
        if match.group("paren") and masked[end:end + 1] == ")":
            negative = True
        value = number * factor
        out.append(Figure(
            text=str(text)[match.start("num") if not currency and not negative else match.start():end].strip().lstrip("("),
            value=-value if negative else value,
            unit=unit,
            tolerance=step * factor / 2,
            currency=currency,
            scaled=bool(scale_word),
            start=match.start() if (currency or negative or match.group("code") or match.group("sym")) else match.start("num"),
            end=end,
        ))
    return _share_range_units(masked, out)


def _share_range_units(text: str, figures: list[Figure]) -> list[Figure]:
    """``10–12%`` and ``$15.4–24.5m`` print the unit once for both ends."""
    out = list(figures)
    for i in range(len(out) - 1):
        left, right = out[i], out[i + 1]
        gap = text[left.end:right.start]
        gap_plain = re.sub(rf"{'|'.join(_CURRENCY_CODES)}|[$€£₹¥]", "", gap, flags=re.I)
        if not _RANGE_RE.match(gap_plain):
            continue
        # Two fully specified currency figures are not a shared-unit range.
        if left.currency and right.currency:
            continue
        if left.unit in {NUMBER, CURRENCY} and not left.scaled and (right.scaled or right.unit in {PERCENT, MULTIPLE, DAYS, YEARS}):
            right_digits = re.search(r"\d[\d,]*(?:\.\d+)?", right.text)
            raw = float(right_digits.group(0).replace(",", "")) if right_digits else 0.0
            if raw:
                factor = abs(right.value) / raw
                unit = CURRENCY if left.unit == CURRENCY and right.unit == NUMBER else right.unit
                out[i] = Figure(left.text, left.value * factor, unit, left.tolerance * factor,
                                left.currency or right.currency, right.scaled, left.start, left.end)
                left = out[i]
        if left.unit == CURRENCY and right.unit == NUMBER:
            out[i + 1] = Figure(right.text, abs(right.value), CURRENCY, right.tolerance, left.currency,
                                right.scaled, right.start, right.end)
        elif right.value < 0:
            out[i + 1] = Figure(right.text, abs(right.value), right.unit, right.tolerance, right.currency,
                                right.scaled, right.start, right.end)
    return out


def compatible(figure: Figure, unit_type: str) -> bool:
    if not unit_type:
        return True
    allowed = _COMPATIBLE.get(unit_type.upper())
    return allowed is None or figure.unit in allowed


def matches(figure: Figure, expected: Expected) -> bool:
    """True when ``expected`` rounds to the printed figure in a compatible unit."""
    if not compatible(figure, expected.unit_type):
        # A stored amount with no currency code is printed bare, as "1.5m" or "29.19".
        bare = expected.unit_type.upper() in {"CURRENCY", "CURRENCY_PER_UNIT"} and not expected.currency \
            and figure.unit == NUMBER and (figure.scaled or abs(float(expected.value)) < 1e3
                                           or expected.unit_type.upper() == "CURRENCY_PER_UNIT")
        if not bare:
            return False
    if figure.currency and expected.currency and figure.currency != expected.currency.upper():
        return False
    printed, stored = abs(figure.value), abs(float(expected.value))
    tolerance = max(figure.tolerance, expected.tolerance)
    slack = max(1e-9, stored * 1e-9)
    return abs(printed - stored) <= tolerance + slack


def find_figure(figures: Iterable[Figure], expected: Expected) -> Optional[Figure]:
    return next((item for item in figures if matches(item, expected)), None)


def text_has(text: str, value: float, unit_type: str = "", *, tolerance: float = 0.0) -> bool:
    return find_figure(parse_figures(text), Expected(float(value), unit_type, tolerance=tolerance)) is not None


def expected_from(item: Any) -> Expected:
    """An answer-key figure: a bare number or ``{value, unit, currency, tolerance}``."""
    if isinstance(item, Mapping):
        return Expected(
            value=float(item["value"]),
            unit_type=str(item.get("unit") or item.get("unit_type") or ""),
            currency=str(item.get("currency") or ""),
            tolerance=float(item.get("tolerance") or 0.0),
        )
    return Expected(value=float(item))


def fact_expected(row: Mapping[str, Any]) -> Optional[Expected]:
    value = row.get("value")
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return Expected(number, str(row.get("unit_type") or ""), str(row.get("currency") or ""))


@functools.lru_cache(maxsize=256)
def _template_modifiers(kind: str, recipe_id: str) -> dict[str, frozenset[str]]:
    """Results a sentence template prints in another unit, such as a ratio shown as a percent."""
    from agetic_cdd_api.services_composer import template_for

    found: dict[str, set[str]] = {}
    for text in template_for(kind, recipe_id).values():
        text = str(text)
        for head, name in re.findall(r"\{(pts|pct|num|n):([^}]+)\}", text):
            key = f"input:{name}" if head == "n" else name
            units = found.setdefault(key, set())
            units.add("OTHER" if head in {"num", "n"} else "PERCENT")
            if head in {"num", "n"} and re.search(r"basis points|bps", text):
                units.add("BPS")
    return {name: frozenset(units) for name, units in found.items()}


def _modified_results(insight: Any) -> dict[str, frozenset[str]]:
    return _template_modifiers(str(insight.kind), str(insight.recipe_id))


def _modified(value: float, units: Iterable[str]) -> list[Expected]:
    return [Expected(value / 1e4, "PERCENT") if unit == "BPS" else Expected(value, unit) for unit in units]


def insight_expected(insight: Any, facts: Mapping[str, Mapping[str, Any]]) -> list[Expected]:
    """Every value an insight can print: its results, inputs, params and materiality."""
    out: list[Expected] = []
    modified = _modified_results(insight)
    for result in insight.results:
        if result.value is not None:
            out.append(Expected(float(result.value), str(result.unit_type or ""), str(result.currency or "")))
            out.extend(_modified(float(result.value), modified.get(result.name, ())))
    if any(key.startswith("input:") for key in modified):
        from agetic_cdd_api.services_composer import _roles

        for role, row in _roles(insight, facts).items():
            if row.get("value") is not None:
                out.extend(_modified(float(row["value"]), modified.get(f"input:{role}", ())))
    currency = next((str(r.currency) for r in insight.results if r.currency), "") or next(
        (str((facts.get(f) or {}).get("currency")) for f in insight.input_fact_ids if (facts.get(f) or {}).get("currency")), "")
    from agetic_cdd_api.services_insights import _param_unit

    for name, raw in (insight.params or {}).items():
        if not isinstance(raw, (int, float)):
            continue
        unit = _param_unit(str(name))
        out.append(Expected(float(raw), unit, currency if unit == "CURRENCY" else ""))
        if "day" in str(name):
            out.append(Expected(float(raw), "DAYS"))
        if "year" in str(name):
            out.append(Expected(float(raw), "YEARS"))
        out.append(Expected(float(raw), "PERCENT"))
        out.append(Expected(float(raw), "OTHER"))
        out.append(Expected(float(raw), "COUNT"))
    materiality = insight.materiality
    if materiality.ratio is not None:
        out.append(Expected(float(materiality.ratio), "MULTIPLE"))
    for raw in (materiality.amount, materiality.threshold):
        if raw is not None:
            out.append(Expected(float(raw), "CURRENCY", currency))
    for fact_id in insight.input_fact_ids:
        found = fact_expected(facts.get(fact_id) or {})
        if found is not None:
            out.append(found)
    return out


def label_text(insights: Iterable[Any], facts: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """Names and members an insight prints, whose digits are not figures."""
    from agetic_cdd_api.services_composer import fact_words

    labels: set[str] = set()
    for insight in insights:
        for fact_id in insight.input_fact_ids:
            row = facts.get(fact_id)
            if not row:
                continue
            for modifier in ("name", "member"):
                word = fact_words(dict(row), modifier)
                if word and any(ch.isdigit() for ch in word):
                    labels.add(word)
    return sorted(labels, key=len, reverse=True)


def unsupported(text: str, support: Iterable[Expected], *, labels: Iterable[str] = ()) -> list[Figure]:
    """Printed figures that none of the supporting values explain."""
    body = str(text or "")
    for label in labels:
        body = re.sub(re.escape(label), " ", body, flags=re.I)
    pool = list(support)
    return [item for item in parse_figures(body) if not any(matches(item, value) for value in pool)]
