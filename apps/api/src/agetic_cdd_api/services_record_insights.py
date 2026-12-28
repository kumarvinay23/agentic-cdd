"""Insights from facility, lease, capitalisation and asset records.

Each generator reads the deal's records and the facts those records cite,
then stores insight records. Wording stays on the insight; the figures stay
on the facts.
"""

from __future__ import annotations

from typing import Any

from agetic_cdd_api.services_comparisons import comparison_facts
from agetic_cdd_api.services_document_readers import load_records
from agetic_cdd_api.services_insights import Insight, InsightError, build_insight, store_insights


def generate_record_insights(deal_id: str, *, store: bool = True) -> list[Insight]:
    facts = comparison_facts(deal_id)
    by_concept = _latest_by_concept(facts)
    built: list[Insight] = []
    built.extend(_facility_insights(deal_id, by_concept))
    built.extend(_lease_insights(deal_id, by_concept))
    built.extend(_capital_insights(deal_id, by_concept))
    built.extend(_asset_insights(deal_id, by_concept))
    if store and built:
        existing = []
        try:
            from agetic_cdd_api.services_insights import load_insights

            existing = [item for item in load_insights(deal_id) if item.recipe_id not in _RECORD_RECIPES]
        except Exception:
            existing = []
        store_insights(deal_id, [*existing, *built], replace=True)
    return built


_RECORD_RECIPES = frozenset(
    {
        "CMP-FACILITY-EXCEPTION",
        "CMP-LEASE-COVER",
        "CMP-CAP-DILUTION",
        "CMP-ASSET-TIE",
    }
)


def _facility_insights(deal_id: str, by_concept: dict[str, dict[str, Any]]) -> list[Insight]:
    records = [row for row in load_records(deal_id, "facility")]
    exceptions = 0
    for row in records:
        fields = row.get("fields") or {}
        if fields.get("exception") or str(fields.get("status") or "") == "exception":
            exceptions += 1
    booked = _pick(by_concept, "fin.bs.borrowings_non_current", dimensioned=False) or _pick(
        by_concept, "debt.balance", dimensioned=False
    )
    reconciled = _pick(by_concept, "debt.balance", dimensioned=False)
    if booked is None or reconciled is None:
        return []
    other = reconciled
    insight = _build(
        deal_id,
        "FDD-13",
        "contradiction" if exceptions else "comparison",
        "CMP-FACILITY-EXCEPTION",
        [str(booked["fact_id"]), str(other["fact_id"])],
        facts={str(booked["fact_id"]): booked, str(other["fact_id"]): other},
    )
    return [insight] if insight else []


def _lease_insights(deal_id: str, by_concept: dict[str, dict[str, Any]]) -> list[Insight]:
    contractual = _pick(by_concept, "lease.rent_contractual")
    expense = _pick_period(by_concept, "lease.rent_expense_gaap") or _pick_period(by_concept, "fin.pl.opex.rent")
    if contractual is None or expense is None:
        return []
    insight = _build(
        deal_id,
        "FDD-14",
        "comparison",
        "CMP-LEASE-COVER",
        [str(expense["fact_id"]), str(contractual["fact_id"])],
        facts={str(expense["fact_id"]): expense, str(contractual["fact_id"]): contractual},
    )
    return [insight] if insight else []


def _capital_insights(deal_id: str, by_concept: dict[str, dict[str, Any]]) -> list[Insight]:
    issued = _pick(by_concept, "fin.eq.shares_issued")
    diluted = _pick(by_concept, "fin.eq.shares_fully_diluted")
    if issued is None or diluted is None:
        return []
    insight = _build(
        deal_id,
        "FDD-16",
        "comparison",
        "CMP-CAP-DILUTION",
        [str(issued["fact_id"]), str(diluted["fact_id"])],
        facts={str(issued["fact_id"]): issued, str(diluted["fact_id"]): diluted},
    )
    return [insight] if insight else []


def _asset_insights(deal_id: str, by_concept: dict[str, dict[str, Any]]) -> list[Insight]:
    register = _pick(by_concept, "fin.fa.closing_nbv")
    books = _pick(by_concept, "fin.bs.ppe_net") or _pick(by_concept, "fin.bs.ppe_gross")
    if register is None or books is None:
        return []
    insight = _build(
        deal_id,
        "FDD-17",
        "comparison",
        "CMP-ASSET-TIE",
        [str(books["fact_id"]), str(register["fact_id"])],
        facts={str(books["fact_id"]): books, str(register["fact_id"]): register},
    )
    return [insight] if insight else []


def _build(
    deal_id: str,
    schedule_id: str,
    kind: str,
    recipe_id: str,
    fact_ids: list[str],
    facts: dict[str, dict[str, Any]],
) -> Insight | None:
    try:
        return build_insight(
            deal_id=deal_id,
            schedule_id=schedule_id,
            kind=kind,
            recipe_id=recipe_id,
            input_fact_ids=fact_ids,
            facts=facts,
        )
    except InsightError:
        return None


def _latest_by_concept(facts: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in facts:
        concept = str(row.get("concept_id") or "")
        if not concept or row.get("value") is None:
            continue
        grouped.setdefault(concept, []).append(row)
    return grouped


def _sum_dimensioned(grouped: dict[str, list[dict[str, Any]]], concept_id: str) -> dict[str, Any] | None:
    """One comparison row whose value is the sum of the latest facility balances."""
    rows = [row for row in grouped.get(concept_id) or [] if row.get("dimensions")]
    if not rows:
        return None
    latest = max(str(row.get("period_end") or "") for row in rows)
    current = [row for row in rows if str(row.get("period_end") or "") == latest]
    by_facility: dict[str, dict[str, Any]] = {}
    for row in current:
        key = str((row.get("dimensions") or {}).get("facility") or row.get("fact_id"))
        by_facility[key] = row
    chosen = dict(next(iter(by_facility.values())))
    chosen["value"] = sum(float(row.get("value") or 0) for row in by_facility.values())
    chosen.setdefault("unit_type", chosen.get("unit_type") or "CURRENCY")
    chosen.setdefault("status", chosen.get("status") or "SELECTED")
    chosen.setdefault("evidence_tier", chosen.get("evidence_tier") or "B")
    return chosen


def _pick_period(
    grouped: dict[str, list[dict[str, Any]]],
    concept_id: str,
) -> dict[str, Any] | None:
    """Prefer a full-year or last-twelve-month expense when several periods share a date."""
    rows = [row for row in grouped.get(concept_id) or [] if not row.get("dimensions")]
    if not rows:
        return _pick(grouped, concept_id)
    rank = {"FY": 0, "LTM": 1, "YTD": 2, "FM": 3}
    rows.sort(key=lambda row: str(row.get("status") or "") not in {"SELECTED", "DERIVED"})
    rows.sort(key=lambda row: (str(row.get("period_end") or ""), -rank.get(str(row.get("period_type") or ""), 9)), reverse=True)
    chosen = dict(rows[0])
    chosen.setdefault("unit_type", chosen.get("unit_type") or "CURRENCY")
    chosen.setdefault("status", chosen.get("status") or "SELECTED")
    chosen.setdefault("evidence_tier", chosen.get("evidence_tier") or "B")
    return chosen


def _pick(
    grouped: dict[str, list[dict[str, Any]]],
    concept_id: str,
    *,
    dimensioned: bool | None = None,
) -> dict[str, Any] | None:
    rows = list(grouped.get(concept_id) or [])
    if dimensioned is True:
        rows = [row for row in rows if row.get("dimensions")]
    elif dimensioned is False:
        plain = [row for row in rows if not row.get("dimensions")]
        rows = plain or rows
    else:
        plain = [row for row in rows if not row.get("dimensions")]
        rows = plain or rows
    if not rows:
        return None
    rows.sort(key=lambda row: str(row.get("status") or "") not in {"SELECTED", "DERIVED"})
    rows.sort(key=lambda row: float(row.get("value") or 0) == 0)
    rows.sort(key=lambda row: str(row.get("period_end") or ""), reverse=True)
    chosen = dict(rows[0])
    chosen.setdefault("unit_type", chosen.get("unit_type") or "CURRENCY")
    chosen.setdefault("status", chosen.get("status") or "SELECTED")
    chosen.setdefault("evidence_tier", chosen.get("evidence_tier") or "B")
    return chosen
