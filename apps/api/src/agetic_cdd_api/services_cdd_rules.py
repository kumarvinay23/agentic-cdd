"""CDD / databook selection rules: O2 check rows, O3 bridges, O7 history, N3 R-REC-01."""

from __future__ import annotations

from typing import Any, Iterable

from agetic_cdd_api.services_ontology import has_phrase, load_ontology, norm


def is_check_row_label(label: str, *, onto: Any | None = None) -> bool:
    """True when a P&L label is a CHECK / control row (phrase anywhere — O2)."""
    lab = norm(label)
    if not lab:
        return False
    phrases: list[str] = []
    if onto is not None:
        roles = getattr(onto, "roles", None) or {}
        phrases = [str(p) for p in (roles.get("check") or [])]
    if not phrases:
        try:
            onto = onto or load_ontology()
            phrases = [str(p) for p in (onto.roles.get("check") or [])]
        except Exception:
            phrases = ["check", "control", "difference check", "variance check"]
    return any(has_phrase(lab, norm(p)) for p in phrases if p)


def refuse_check_row_selection(label: str, *, onto: Any | None = None) -> bool:
    """Never SELECT a check row for margins / EBITDA (O2 done-when)."""
    return is_check_row_label(label, onto=onto)


def bridge_periods_compatible(
    left: dict[str, Any],
    right: dict[str, Any],
) -> bool:
    """O3 — bridges only across same period_type / months_covered / basis."""
    for key in ("period_type", "months_covered", "basis"):
        lv = left.get(key)
        rv = right.get(key)
        if lv is None or rv is None:
            continue
        if str(lv).upper() != str(rv).upper() and lv != rv:
            return False
    # Monthly point bridges refused when either side is a single month without FY/LTM.
    for side in (left, right):
        pt = str(side.get("period_type") or "").upper()
        months = side.get("months_covered")
        if pt in {"M", "MONTH", "MONTHLY"} and months in {1, "1"}:
            return False
    return True


def assert_bridge_allowed(left: dict[str, Any], right: dict[str, Any]) -> None:
    if not bridge_periods_compatible(left, right):
        raise ValueError(
            "O3: bridge refused — period_type / months_covered / basis mismatch "
            "or monthly-point bridge"
        )


def annual_bridge_ok(period_type: str | None, *, derived: bool = False) -> bool:
    """Annual bridges must come from DERIVED FY/LTM (O3)."""
    pt = str(period_type or "").upper()
    if pt in {"FY", "LTM", "TTM", "ANNUAL"}:
        return True
    return bool(derived and pt in {"DERIVED", "FY", "LTM"})


def check_r_rec_01(
    facts: Iterable[Any],
    *,
    concepts: tuple[str, ...] = ("revenue", "gross_profit", "ebitda"),
    ratio: float = 3.0,
) -> list[dict[str, Any]]:
    """N3 — block when same metric/period differs by >3x across entities (scale mix)."""
    # Group by (concept, period_type, period_end)
    groups: dict[tuple[str, str, str], list[tuple[str, float, str]]] = {}
    for fact in facts:
        concept = str(_attr(fact, "concept_id") or _attr(fact, "metric_key") or "").lower()
        if not any(c in concept for c in concepts):
            continue
        status = str(_attr(fact, "status") or "SELECTED")
        if status not in {"SELECTED", "DERIVED", "CANDIDATE", ""}:
            continue
        value = _attr(fact, "value")
        try:
            num = abs(float(value))
        except (TypeError, ValueError):
            continue
        if num <= 0:
            continue
        key = (
            concept,
            str(_attr(fact, "period_type") or ""),
            str(_attr(fact, "period_end") or ""),
        )
        groups.setdefault(key, []).append(
            (str(_attr(fact, "entity_id") or ""), num, str(_attr(fact, "fact_id") or ""))
        )
    flags: list[dict[str, Any]] = []
    for (concept, period_type, period_end), rows in groups.items():
        if len(rows) < 2:
            continue
        entities = {r[0] for r in rows}
        if len(entities) < 2:
            continue
        values = [r[1] for r in rows]
        lo, hi = min(values), max(values)
        if lo <= 0:
            continue
        if hi / lo > ratio:
            flags.append(
                {
                    "code": "R-REC-01",
                    "severity": "block",
                    "concept": concept,
                    "period_type": period_type,
                    "period_end": period_end,
                    "ratio": round(hi / lo, 2),
                    "fact_ids": [r[2] for r in rows],
                    "message": (
                        f"Cross-entity scale gap >{ratio}x on {concept} "
                        f"({period_type} {period_end}): {lo} vs {hi}."
                    ),
                    "passed": False,
                }
            )
    return flags


def scale_mismatch(display: str) -> bool:
    """O4 checker helper — reject polluted scale strings like '$160,216.69 million'."""
    text = str(display or "").strip().lower()
    if not text:
        return False
    # Raw unit figure paired with "million" / "billion" label is a fail.
    import re

    m = re.search(
        r"\$?\s*([\d,]+\.?\d*)\s*(million|billion|m|bn)\b",
        text,
    )
    if not m:
        return False
    try:
        num = float(m.group(1).replace(",", ""))
    except ValueError:
        return False
    unit = m.group(2)
    # Values already in millions should be smallish (< ~10_000). A six-digit
    # figure labeled million is almost certainly raw units mis-scaled.
    if unit in {"million", "m"} and num >= 10_000:
        return True
    if unit in {"billion", "bn"} and num >= 1_000:
        return True
    return False


def _attr(obj: Any, key: str) -> Any:
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)
