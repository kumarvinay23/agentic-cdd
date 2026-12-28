"""Render a schedule from databook facts when a page would otherwise be withheld.

A page stays withheld only when its schedule's required concepts are not in
the databook. The mapping from a page to a schedule follows the schedule's
concepts, not the deal.
"""

from __future__ import annotations

from typing import Any

from agetic_cdd_api.services_comparisons import comparison_facts
from agetic_cdd_api.services_gap_search import concepts_in_databook, schedule_concepts_ready, schedule_index


def databook_deal_id(deal_key: str) -> str:
    """Resolve a slug or a databook deal id to the id facts are stored under."""
    key = str(deal_key or "").strip()
    if not key:
        return key
    try:
        from agetic_cdd_api.services_published_pages import _deal_id

        return str(_deal_id(key) or key)
    except Exception:
        return key

# Only an explicit page id maps onto an ontology schedule. A section name is
# not enough: unmapped highlight pages stay withheld.
_PAGE_SCHEDULE = {
    "S009_company_snapshot": "CDD-01",
    "S023_h1_growth_drivers": "CDD-02",
    "S045_gf4_pricing_stability": "CDD-09",
    "S064_price_benchmarking": "CDD-09",
    "S080_l4_pricing": "CDD-09",
    "S034_market_definitions": "CDD-05",
    "S037_tam_walkdown": "CDD-05",
    "S041_gf1_demand": "CDD-06",
    "S006_survey_sample": "CDD-08",
    "S026_h2_lifecycle_fit": "CDD-08",
}


def schedule_for_page(page_id: str, section: str | None = None) -> str | None:
    del section  # kept so callers can still pass the slide section
    return _PAGE_SCHEDULE.get(page_id)


def fallback_page(
    deal_id: str,
    page_id: str,
    *,
    section: str | None = None,
    facts: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """A slide payload when the schedule can be rendered from the databook."""
    schedule_id = schedule_for_page(page_id, section)
    if not schedule_id:
        return None
    rows = facts if facts is not None else comparison_facts(databook_deal_id(deal_id))
    if not schedule_concepts_ready(schedule_id, rows):
        return None
    schedule = schedule_index().get(schedule_id) or {}
    present = concepts_in_databook(rows)
    table_rows = []
    refs = []
    for concept in schedule.get("required_concepts") or []:
        fact = _latest(rows, str(concept))
        if fact is None:
            continue
        table_rows.append([str(concept), _fmt(fact.get("value")), str(fact.get("period_end") or "")])
        refs.append([str(fact.get("fact_id") or "")])
    if not table_rows:
        return None
    title = _page_topic(page_id) or str(schedule.get("name") or schedule_id)
    return {
        "title": {
            "text": f"{title} — stored facts support this page until a composed claim is bound",
            "refs": refs[0],
            "kind": "fact",
        },
        "subtitle": {
            "text": "The page is built from stored facts because the schedule's required concepts are present.",
            "refs": refs[0],
            "kind": "fact",
        },
        "elements": {
            "table": {
                "type": "table",
                "columns": ["Concept", "Value", "Period"],
                "rows": table_rows,
                "row_refs": refs,
            },
            "left": {"type": "bullets", "items": []},
        },
        "fallback": {
            "schedule_id": schedule_id,
            "concepts": [concept for concept in schedule.get("required_concepts") or [] if concept in present],
        },
    }


def withheld_despite_databook(
    deal_id: str,
    withheld: list[dict[str, Any]],
    *,
    sections: dict[str, str] | None = None,
    facts: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Page ids that were withheld even though their schedule is in the databook."""
    rows = facts if facts is not None else comparison_facts(databook_deal_id(deal_id))
    bad = []
    sections = sections or {}
    for item in withheld:
        page_id = str(item.get("id") or item.get("page_id") or "")
        schedule_id = schedule_for_page(page_id, sections.get(page_id))
        if schedule_id and schedule_concepts_ready(schedule_id, rows):
            bad.append(page_id)
    return bad


def _page_topic(page_id: str) -> str:
    """The slide's own topic, used as the fallback title before composer overlay."""
    token = str(page_id or "")
    if "_" in token:
        token = token.split("_", 1)[1]
    words = [part for part in token.replace("-", "_").split("_") if part and not part.isdigit()]
    return " ".join(words).strip().capitalize()


def _latest(facts: list[dict[str, Any]], concept_id: str) -> dict[str, Any] | None:
    rows = [row for row in facts if str(row.get("concept_id") or "") == concept_id and row.get("value") is not None]
    if not rows:
        return None
    undimensioned = [row for row in rows if not (row.get("dimensions") or {})]
    pool = undimensioned or rows
    year_end = [row for row in pool if str(row.get("period_end") or "").endswith("-12-31")]
    pool = year_end or pool
    actual = [row for row in pool if str(row.get("basis") or "ACTUAL").upper() in {"ACTUAL", ""}]
    pool = actual or pool
    latest = max(str(row.get("period_end") or "") for row in pool)
    tied = [row for row in pool if str(row.get("period_end") or "") == latest]

    def magnitude(row: dict[str, Any]) -> float:
        try:
            return abs(float(row.get("value")))
        except (TypeError, ValueError):
            return 0.0

    return max(tied, key=magnitude)


def _fmt(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if abs(number) >= 100:
        return f"{number:,.1f}"
    return f"{number:,.4f}".rstrip("0").rstrip(".")
