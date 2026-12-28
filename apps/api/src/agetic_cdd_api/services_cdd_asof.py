"""N2 — Document as-of date and per-column ACTUAL vs FORECAST basis.

Column basis = ACTUAL if ``period_end <= as_of_date``, else FORECAST.
Header tokens (budget / forecast / plan) override to FORECAST.
R-PER-05 blocks ACTUAL facts that end after the document's as_of_date.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any, Iterable

from agetic_cdd_api.services_databook_header import parse_header_date
from agetic_cdd_api.services_ontology import has_phrase, load_ontology, norm

_FORECAST_HEADER = re.compile(
    r"(?i)\b(forecast|budget|plan|proj(?:ection|ected)?|outlook|guidance)\b"
)
_AS_AT_PHRASES = (
    "as of",
    "as at",
    "as-at",
    "report date",
    "reporting date",
    "dated",
    "period ended",
    "period ending",
)


def sheet_as_at(rows: Iterable[Any], *, onto: Any | None = None) -> date | None:
    """Find an as-of / report date on a sheet from label+value pairs or header cells.

    ``rows`` may be openpyxl rows, (label, value) pairs, or plain strings.
    """
    phrases = list(_AS_AT_PHRASES)
    if onto is not None:
        roles = getattr(onto, "roles", None) or {}
        for phrase in roles.get("as_at") or []:
            if phrase and phrase not in phrases:
                phrases.append(str(phrase))
    for row in rows:
        texts = _row_texts(row)
        for text in texts:
            low = norm(text)
            if not any(has_phrase(low, norm(p)) for p in phrases):
                # Still try bare date cells near as-at context.
                if not any(tok in low for tok in ("as of", "as at", "report date", "dated")):
                    parsed = parse_header_date(text)
                    if parsed and _looks_like_as_at_row(texts):
                        y, m, d = parsed
                        return date(y, m, d)
                    continue
            parsed = parse_header_date(text)
            if parsed:
                y, m, d = parsed
                return date(y, m, d)
            # Label in one cell, date in another on same row.
            for other in texts:
                if other is text:
                    continue
                parsed = parse_header_date(other)
                if parsed:
                    y, m, d = parsed
                    return date(y, m, d)
    return None


def as_of_from_filename(name: str) -> date | None:
    """Fallback: parse a date from a document filename / title."""
    parsed = parse_header_date(str(name or ""))
    if not parsed:
        # FY2024 / 2024-12 style
        m = re.search(r"(20\d{2})[-_/ ]?(0[1-9]|1[0-2])(?:[-_/ ]?(\d{2}))?", str(name or ""))
        if not m:
            return None
        y, mo = int(m.group(1)), int(m.group(2))
        d = int(m.group(3) or 28)
        try:
            return date(y, mo, min(d, 28))
        except ValueError:
            return None
    y, mo, d = parsed
    return date(y, mo, d)


def resolve_document_as_of(
    *,
    sheet_rows: Iterable[Any] | None = None,
    filename: str | None = None,
    explicit: date | str | None = None,
    onto: Any | None = None,
) -> tuple[date | None, str]:
    """Return (as_of_date, source) preferring explicit → sheet → filename."""
    if explicit is not None:
        d = explicit if isinstance(explicit, date) else _parse_date(explicit)
        if d:
            return d, "explicit"
    if sheet_rows is not None:
        d = sheet_as_at(sheet_rows, onto=onto)
        if d:
            return d, "sheet_as_at"
    if filename:
        d = as_of_from_filename(filename)
        if d:
            return d, "filename"
    return None, "missing"


def column_basis(
    *,
    period_end: date | str | None,
    as_of_date: date | str | None,
    header: str | None = None,
    doc_type: str | None = None,
) -> str:
    """ACTUAL if period_end <= as_of; else FORECAST. Header/doc overrides."""
    hdr = str(header or "")
    if _FORECAST_HEADER.search(hdr):
        return "FORECAST"
    dt = str(doc_type or "").upper()
    if dt in {"FIN_MGMT_MODEL", "FIN_BUDGET", "FIN_FORECAST"}:
        # Plan authority: still allow historical columns as ACTUAL when dated.
        pass
    pe = _parse_date(period_end)
    ao = _parse_date(as_of_date)
    if pe is None or ao is None:
        # Without as-of, trust header tokens only; default ACTUAL for closed years.
        if pe is not None and pe.year < date.today().year:
            return "ACTUAL"
        return "ACTUAL" if pe is not None else "ACTUAL"
    if pe <= ao:
        return "ACTUAL"
    return "FORECAST"


def check_r_per_05(
    facts: Iterable[Any],
    *,
    document_as_of: dict[str, date | str | None] | None = None,
) -> list[dict[str, Any]]:
    """Block ACTUAL facts whose period_end is after the document as_of_date."""
    as_of_map = document_as_of or {}
    flags: list[dict[str, Any]] = []
    for fact in facts:
        basis = str(_attr(fact, "basis") or "").upper()
        if basis not in {"ACTUAL", ""}:
            continue
        # Empty basis treated as ACTUAL for the rule.
        if basis == "" and str(_attr(fact, "status") or "") not in {"SELECTED", "DERIVED", "CANDIDATE"}:
            continue
        pe = _parse_date(_attr(fact, "period_end"))
        if pe is None:
            continue
        doc_id = str(_attr(fact, "doc_id") or "")
        ao = _parse_date(as_of_map.get(doc_id) or _attr(fact, "as_of_date"))
        if ao is None:
            continue
        if pe > ao and basis == "ACTUAL":
            flags.append(
                {
                    "code": "R-PER-05",
                    "severity": "block",
                    "fact_id": _attr(fact, "fact_id"),
                    "period_end": _attr(fact, "period_end"),
                    "as_of_date": ao.isoformat(),
                    "message": (
                        f"ACTUAL fact period_end {pe.isoformat()} is after "
                        f"document as_of_date {ao.isoformat()}."
                    ),
                    "passed": False,
                }
            )
    return flags


def check_r_per_04_history(
    facts: Iterable[Any],
    *,
    latest_actual: date | str | None,
) -> list[dict[str, Any]]:
    """History views may only show ACTUAL facts with period_end <= latest_actual."""
    la = _parse_date(latest_actual)
    flags: list[dict[str, Any]] = []
    for fact in facts:
        basis = str(_attr(fact, "basis") or "").upper()
        if basis in {"PLAN", "FORECAST", "BUDGET"}:
            flags.append(
                {
                    "code": "R-PER-04",
                    "severity": "block",
                    "fact_id": _attr(fact, "fact_id"),
                    "basis": basis,
                    "message": "Plan/forecast basis facts may not sit in history views.",
                    "passed": False,
                }
            )
            continue
        if la is None:
            continue
        pe = _parse_date(_attr(fact, "period_end"))
        if pe is not None and pe > la and basis == "ACTUAL":
            flags.append(
                {
                    "code": "R-PER-04",
                    "severity": "block",
                    "fact_id": _attr(fact, "fact_id"),
                    "period_end": _attr(fact, "period_end"),
                    "message": "ACTUAL fact ends after latest_actual month.",
                    "passed": False,
                }
            )
    return flags


def filter_history_actuals(
    facts: Iterable[Any],
    *,
    latest_actual: date | str | None,
) -> list[Any]:
    """Keep only ACTUAL facts on/before latest_actual for history pages (O7)."""
    la = _parse_date(latest_actual)
    kept: list[Any] = []
    for fact in facts:
        basis = str(_attr(fact, "basis") or "ACTUAL").upper()
        if basis not in {"ACTUAL", ""}:
            continue
        pe = _parse_date(_attr(fact, "period_end"))
        if la is not None and pe is not None and pe > la:
            continue
        kept.append(fact)
    return kept


def _looks_like_as_at_row(texts: list[str]) -> bool:
    blob = " ".join(texts).lower()
    return any(p in blob for p in ("as of", "as at", "report date", "dated"))


def _row_texts(row: Any) -> list[str]:
    if isinstance(row, str):
        return [row]
    if isinstance(row, (tuple, list)) and len(row) == 2 and all(not hasattr(x, "value") for x in row):
        return [str(row[0] or ""), str(row[1] or "")]
    texts: list[str] = []
    try:
        for cell in row:
            val = getattr(cell, "value", cell)
            if val is None:
                continue
            texts.append(str(val))
    except TypeError:
        texts.append(str(row))
    return texts


def _attr(obj: Any, key: str) -> Any:
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)


def _parse_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None
