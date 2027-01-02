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
    booked = _book_matching_schedule(by_concept, records) or _book_borrowings(by_concept) or _pick(by_concept, "debt.balance", dimensioned=False)
    reconciled = _source_balance(by_concept, "SCHEDULE") or _pick(by_concept, "debt.balance", dimensioned=False)
    if booked is None or reconciled is None:
        return []
    booked, reconciled = _align_facility_periods(by_concept, booked, reconciled)
    if booked is None or reconciled is None:
        return []
    other = reconciled
    tied = abs(float(booked["value"]) - float(other["value"])) <= max(1.0, 0.0001 * abs(float(booked["value"])))
    insight = _build(
        deal_id,
        "FDD-13",
        "contradiction" if exceptions or not tied else "comparison",
        "CMP-FACILITY-EXCEPTION",
        [str(booked["fact_id"]), str(other["fact_id"])],
        facts={str(booked["fact_id"]): booked, str(other["fact_id"]): other},
        params={"exception_count": float(exceptions)},
        comparison_id="FDD-13.facility_exceptions",
    )
    return [insight] if insight else []


def _lease_insights(deal_id: str, by_concept: dict[str, dict[str, Any]]) -> list[Insight]:
    contractual = _pick(by_concept, "lease.rent_contractual")
    expense = _pick_period(by_concept, "lease.rent_expense_gaap") or _pick_period(by_concept, "fin.pl.opex.rent")
    if contractual is None or expense is None:
        return []
    term, notice, monthly = _lease_terms(deal_id, by_concept, contractual)
    insight = _build(
        deal_id,
        "FDD-14",
        "comparison",
        "CMP-LEASE-COVER",
        [str(expense["fact_id"]), str(contractual["fact_id"])],
        facts={str(expense["fact_id"]): expense, str(contractual["fact_id"]): contractual},
        params={"term_years": term, "notice_days": notice, "monthly_rent": monthly},
        comparison_id="FDD-14.lease_terms",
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
        params={"dilution": float(diluted["value"]) - float(issued["value"])},
    )
    return [insight] if insight else []


def _asset_insights(deal_id: str, by_concept: dict[str, dict[str, Any]]) -> list[Insight]:
    register = _pick(by_concept, "fin.fa.closing_nbv")
    books = _pick(by_concept, "fin.bs.ppe_net") or _pick(by_concept, "fin.bs.ppe_gross")
    if register is None or books is None:
        return []
    tied = abs(float(books["value"]) - float(register["value"])) <= max(1.0, 0.0001 * abs(float(books["value"])))
    insight = _build(
        deal_id,
        "FDD-17",
        "comparison" if tied else "contradiction",
        "CMP-ASSET-TIE",
        [str(books["fact_id"]), str(register["fact_id"])],
        facts={str(books["fact_id"]): books, str(register["fact_id"]): register},
        params={"tied": 1.0 if tied else 0.0},
        comparison_id="FDD-17.asset_tie",
    )
    return [insight] if insight else []


def _build(
    deal_id: str,
    schedule_id: str,
    kind: str,
    recipe_id: str,
    fact_ids: list[str],
    facts: dict[str, dict[str, Any]],
    params: dict[str, float] | None = None,
    comparison_id: str | None = None,
) -> Insight | None:
    try:
        return build_insight(
            deal_id=deal_id,
            schedule_id=schedule_id,
            kind=kind,
            recipe_id=recipe_id,
            input_fact_ids=fact_ids,
            facts=facts,
            params=params,
            comparison_id=comparison_id,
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
    annual = [row for row in rows if str(row.get("period_type") or "") == "FY"]
    rows = annual or rows
    rows.sort(key=lambda row: str(row.get("status") or "") not in {"SELECTED", "DERIVED"})
    rows.sort(key=lambda row: (str(row.get("period_end") or ""), -rank.get(str(row.get("period_type") or ""), 9)), reverse=True)
    chosen = dict(rows[0])
    chosen.setdefault("unit_type", chosen.get("unit_type") or "CURRENCY")
    chosen.setdefault("status", chosen.get("status") or "SELECTED")
    chosen.setdefault("evidence_tier", chosen.get("evidence_tier") or "B")
    return chosen


def _schedule_amounts(records: list[dict[str, Any]]) -> list[float]:
    reconciled = [
        float((row.get("fields") or {}).get("reconciled_balance"))
        for row in records
        if (row.get("fields") or {}).get("reconciled_balance") is not None
    ]
    if reconciled:
        return reconciled
    return [
        float((row.get("fields") or {}).get("balance"))
        for row in records
        if (row.get("fields") or {}).get("balance") is not None
    ]


def _book_matching_schedule(grouped: dict[str, list[dict[str, Any]]], records: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The book borrowings line whose balance matches a schedule population."""
    held = [
        row for row in records
        if (row.get("fields") or {}).get("exception") or str((row.get("fields") or {}).get("status") or "") == "exception"
    ]
    populations = [held, records] if held else [records]
    rank = {
        "fin.bs.borrowings_current": 0,
        "fin.bs.borrowings_non_current": 0,
        "drv.financial_debt": 1,
        "debt.balance": 2,
    }
    candidates = []
    for concept, order in rank.items():
        for row in grouped.get(concept) or []:
            if row.get("value") is None or str(row.get("status") or "") not in {"SELECTED", "DERIVED"}:
                continue
            candidates.append((order, row))
    if not candidates:
        return None
    best: tuple[tuple, dict[str, Any]] | None = None
    for population in populations:
        amounts = _schedule_amounts(population)
        if not amounts:
            continue
        schedule = sum(amounts)
        order, chosen = min(
            candidates,
            key=lambda item: (
                abs(float(item[1]["value"]) - schedule),
                item[0],
                0 if item[1].get("dimensions") else 1,
                str(item[1].get("fact_id") or ""),
            ),
        )
        gap = abs(float(chosen["value"]) - schedule)
        if gap > max(1.0, 0.02 * abs(schedule)):
            continue
        score = (gap / max(abs(schedule), 1.0), order, 0 if chosen.get("dimensions") else 1)
        if best is None or score < best[0]:
            best = (score, dict(chosen))
    return None if best is None else best[1]


def _book_borrowings(grouped: dict[str, list[dict[str, Any]]]) -> dict[str, Any] | None:
    """A stored book total. The returned fact keeps its own value and id."""
    sourced = _source_balance(grouped, "BOOK")
    if sourced:
        return sourced
    derived = _pick(grouped, "drv.financial_debt", dimensioned=False)
    if derived is not None and str(derived.get("status") or "") in {"SELECTED", "DERIVED"}:
        return derived
    current = _pick(grouped, "fin.bs.borrowings_current", dimensioned=False)
    non_current = _pick(grouped, "fin.bs.borrowings_non_current", dimensioned=False)
    if current is None:
        return non_current
    if non_current is None:
        return current
    if float(current.get("value") or 0) == 0:
        return non_current
    if float(non_current.get("value") or 0) == 0:
        return current
    return None


def _on_period(
    grouped: dict[str, list[dict[str, Any]]],
    concept_id: str,
    period_end: str,
    *,
    dimensioned: bool | None = False,
) -> dict[str, Any] | None:
    rows = [
        row for row in grouped.get(concept_id) or []
        if str(row.get("period_end") or "") == period_end
    ]
    if not rows:
        return None
    return _pick({concept_id: rows}, concept_id, dimensioned=dimensioned)


def _align_facility_periods(
    grouped: dict[str, list[dict[str, Any]]],
    booked: dict[str, Any],
    reconciled: dict[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Compare the book and the schedule on one as-at date."""
    book_period = str(booked.get("period_end") or "")
    schedule_period = str(reconciled.get("period_end") or "")
    if book_period == schedule_period:
        return booked, reconciled
    schedule_at_book = _source_balance(
        {key: [row for row in rows if str(row.get("period_end") or "") == book_period] for key, rows in grouped.items()},
        "SCHEDULE",
    ) or _on_period(grouped, "debt.balance", book_period)
    if schedule_at_book is not None:
        return booked, schedule_at_book
    book_at_schedule = _book_borrowings(
        {key: [row for row in rows if str(row.get("period_end") or "") == schedule_period] for key, rows in grouped.items()}
    ) or _on_period(grouped, "debt.balance", schedule_period)
    if book_at_schedule is not None:
        return book_at_schedule, reconciled
    return None, None


def _source_balance(grouped: dict[str, list[dict[str, Any]]], source: str) -> dict[str, Any] | None:
    rows = [
        row for row in grouped.get("debt.balance") or []
        if str((row.get("dimensions") or {}).get("balance_source") or "") == source
        and row.get("value") is not None
    ]
    if not rows:
        return None
    rows.sort(key=lambda row: str(row.get("period_end") or ""), reverse=True)
    return dict(rows[0])


def _lease_terms(
    deal_id: str,
    grouped: dict[str, list[dict[str, Any]]],
    contractual: dict[str, Any] | None = None,
) -> tuple[float, float, float]:
    term = _pick(grouped, "lease.term_years")
    notice = 0.0
    years = 0.0 if term is None else float(term.get("value") or 0)
    monthly = 0.0 if contractual is None else float(contractual.get("value") or 0) / 12
    try:
        from agetic_cdd_api.services_document_readers import load_records

        records = load_records(deal_id, "lease")
    except Exception:
        records = []
    if records:
        fields = records[0].get("fields") or {}
        if fields.get("term_years") is not None:
            years = float(fields["term_years"])
        if fields.get("notice_days") is not None:
            notice = float(fields["notice_days"])
        if fields.get("base_rent") is not None:
            monthly = float(fields["base_rent"])
    return years, notice, monthly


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
