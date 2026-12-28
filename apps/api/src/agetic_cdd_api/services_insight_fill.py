"""Mint missing cause, comparison and implication insights from stored facts.

Required comparisons stay the first source. When a schedule still has no cause,
comparison or implication, this pass builds one from driver, tree or period
facts already in the databook. Nothing here names a company or a deal figure.
"""

from __future__ import annotations

from typing import Any, Iterable, Optional

from agetic_cdd_api.services_comparisons import (
    ComparisonRun,
    _Pool,
    _dims,
    _end,
    comparison_policy,
)
from agetic_cdd_api.services_gap_search import schedule_index
from agetic_cdd_api.services_insights import Insight, InsightError, build_insight

FactRow = dict[str, Any]

_BRIDGE_CONCEPTS = (
    "fin.pl.revenue",
    "fin.pl.cost_of_sales",
    "fin.pl.gross_profit",
    "fin.pl.ebitda",
    "fin.pl.opex",
)

_SO_WHAT = {
    "CDD-02": "plan",
    "CDD-03": "concentration",
    "CDD-07": "concentration",
    "CDD-10": "plan",
    "CDD-11": "concentration",
    "FDD-07": "concentration",
    "FDD-09": "plan",
    "FDD-13": "concentration",
    "FDD-15": "concentration",
}


def fill_missing_insights(
    deal_id: str,
    rows: list[FactRow],
    run: ComparisonRun,
    *,
    threshold: Optional[float] = None,
    schedule_ids: Optional[Iterable[str]] = None,
) -> list[Insight]:
    """Insights for schedules whose required comparisons left a reasoning kind empty."""
    pool = _Pool(rows)
    facts = {str(row["fact_id"]): row for row in rows if row.get("fact_id")}
    wanted = [str(item) for item in (schedule_ids or []) if item] or [
        str(item["id"]) for item in schedule_index().values() if item.get("required_comparisons")
    ]
    by_schedule: dict[str, list[Insight]] = {}
    for insight in run.insights:
        by_schedule.setdefault(insight.schedule_id, []).append(insight)
    minted: list[Insight] = []
    seen = {item.insight_id for item in run.insights}
    for schedule_id in wanted:
        kinds = {item.kind for item in by_schedule.get(schedule_id) or []}
        concepts = _schedule_concepts(schedule_id)
        # CDD pages may use a stored P&L driver when their own concepts are absent.
        # An FDD schedule uses that fallback only when its own concepts can already move.
        native_ready = any(_period_pair(pool, concept)[0] is not None for concept in concepts)
        allow_bridge = native_ready or str(schedule_id).startswith("CDD")
        fallback = _bridge_concepts(pool, concepts) if allow_bridge else []
        if "cause" not in kinds:
            built = _mint_cause(deal_id, schedule_id, pool, facts, concepts, threshold)
            if built is None:
                built = _mint_cause(deal_id, schedule_id, pool, facts, fallback, threshold)
            if built is not None and built.insight_id not in seen:
                minted.append(built)
                seen.add(built.insight_id)
                kinds.add("cause")
        if not kinds & {"trend", "comparison", "contradiction"}:
            built = _mint_comparison(deal_id, schedule_id, pool, facts, concepts, threshold)
            if built is None:
                built = _mint_comparison(deal_id, schedule_id, pool, facts, fallback, threshold)
            if built is not None and built.insight_id not in seen:
                minted.append(built)
                seen.add(built.insight_id)
                kinds.add(built.kind)
        if "implication" not in kinds:
            built = _mint_implication(deal_id, schedule_id, pool, facts, concepts, threshold)
            if built is None:
                built = _mint_implication(deal_id, schedule_id, pool, facts, fallback, threshold)
            if built is not None and built.insight_id not in seen:
                minted.append(built)
                seen.add(built.insight_id)
    return minted


def _bridge_concepts(pool: _Pool, already: list[str]) -> list[str]:
    """P&L concepts that can still explain a movement when the schedule's own drivers are absent."""
    found = []
    for concept in _BRIDGE_CONCEPTS:
        if concept in already:
            continue
        earlier, later = _period_pair(pool, concept)
        if earlier is not None and later is not None:
            found.append(concept)
    return found


def _schedule_concepts(schedule_id: str) -> list[str]:
    schedule = schedule_index().get(schedule_id) or {}
    found: list[str] = []
    for key in ("lead_concepts", "required_concepts", "all_concepts"):
        for item in schedule.get(key) or []:
            concept = str(item.get("concept") if isinstance(item, dict) else item or "")
            if concept and concept not in found:
                found.append(concept)
    return found


def _bases() -> list[str]:
    return [str(item) for item in comparison_policy().get("actual_bases") or ["ACTUAL"]]


def _build(
    deal_id: str,
    schedule_id: str,
    kind: str,
    recipe_id: str,
    rows: list[FactRow],
    facts: dict[str, FactRow],
    threshold: Optional[float],
    comparison_id: str,
    params: Optional[dict[str, float]] = None,
) -> Optional[Insight]:
    try:
        return build_insight(
            deal_id=deal_id,
            schedule_id=schedule_id,
            kind=kind,
            recipe_id=recipe_id,
            input_fact_ids=[str(row["fact_id"]) for row in rows],
            facts=facts,
            materiality_threshold=threshold,
            comparison_id=comparison_id,
            params=params,
        )
    except (InsightError, KeyError, TypeError, ValueError):
        return None


def _period_pair(pool: _Pool, concept: str) -> tuple[Optional[FactRow], Optional[FactRow]]:
    bases = _bases()
    series = pool.annual(concept, pool.totals(concept, bases), bases)
    if len(series) >= 2:
        return series[-2], series[-1]
    latest = pool.latest(concept, pool.totals(concept, bases), bases)
    if latest is None:
        return None, None
    earlier = None
    for row in pool.series(pool.totals(concept, bases), None, bases):
        if _end(row) and _end(latest) and _end(row) < _end(latest):
            earlier = row
    return earlier, latest


def _member_driver(
    pool: _Pool,
    concept: str,
    earlier: FactRow,
    later: FactRow,
) -> Optional[list[FactRow]]:
    bases = _bases()
    split = str((pool.concepts.get(concept) or {}).get("split_dimension") or "")
    dimensions = [split] if split else []
    for row in pool.rows(concept, bases):
        dims = _dims(row)
        if len(dims) == 1:
            name = next(iter(dims))
            if name not in dimensions:
                dimensions.append(name)
    best: Optional[tuple[float, list[FactRow]]] = None
    for dimension in dimensions:
        members = pool.members(concept, dimension, bases)
        for member_rows in members.values():
            by_end = {_end(row): row for row in pool.annual(concept, member_rows, bases)}
            start, end = by_end.get(_end(earlier)), by_end.get(_end(later))
            if start is None or end is None:
                series = pool.series(member_rows, None, bases)
                by_end = {_end(row): row for row in series}
                start, end = by_end.get(_end(earlier)), by_end.get(_end(later))
            if start is None or end is None:
                continue
            change = abs(float(end["value"]) - float(start["value"]))
            if change and (best is None or change > best[0]):
                best = (change, [start, end, earlier, later])
    return None if best is None else best[1]


def _tree_driver(pool: _Pool, concept: str, earlier: FactRow, later: FactRow) -> Optional[tuple[list[FactRow], dict[str, float]]]:
    tree = pool.trees.get(concept)
    if not tree:
        return None
    bases = _bases()
    best: Optional[tuple[float, list[FactRow], dict[str, float]]] = None
    for child in tree.get("children") or []:
        child_id, weight = str(child.get("concept") or ""), float(child.get("weight") or 0)
        if not child_id or not weight:
            continue
        series = pool.annual(child_id, pool.totals(child_id, bases), bases)
        by_end = {_end(row): row for row in series}
        start, end = by_end.get(_end(earlier)), by_end.get(_end(later))
        if start is None or end is None:
            continue
        change = abs(weight * (float(end["value"]) - float(start["value"])))
        if change and (best is None or change > best[0]):
            best = (change, [start, end, earlier, later], {"weight": weight})
    return None if best is None else (best[1], best[2])


def _mint_cause(
    deal_id: str,
    schedule_id: str,
    pool: _Pool,
    facts: dict[str, FactRow],
    concepts: list[str],
    threshold: Optional[float],
) -> Optional[Insight]:
    for concept in concepts:
        earlier, later = _period_pair(pool, concept)
        if earlier is None or later is None or float(later["value"]) == float(earlier["value"]):
            continue
        driver = _member_driver(pool, concept, earlier, later)
        if driver is not None:
            built = _build(
                deal_id, schedule_id, "cause", "CMP-DRIVER", driver, facts, threshold,
                f"{schedule_id}.fallback_driver",
            )
            if built is not None:
                return built
        tree = _tree_driver(pool, concept, earlier, later)
        if tree is not None:
            rows, params = tree
            built = _build(
                deal_id, schedule_id, "cause", "CMP-TREE-DRIVER", rows, facts, threshold,
                f"{schedule_id}.fallback_tree", params,
            )
            if built is not None:
                return built
        built = _build(
            deal_id, schedule_id, "cause", "CMP-CHANGE", [earlier, later], facts, threshold,
            f"{schedule_id}.fallback_cause",
        )
        if built is not None:
            return built
    return None


def _mint_comparison(
    deal_id: str,
    schedule_id: str,
    pool: _Pool,
    facts: dict[str, FactRow],
    concepts: list[str],
    threshold: Optional[float],
) -> Optional[Insight]:
    for concept in concepts:
        earlier, later = _period_pair(pool, concept)
        if earlier is None or later is None:
            continue
        built = _build(
            deal_id, schedule_id, "comparison", "CMP-CHANGE", [earlier, later], facts, threshold,
            f"{schedule_id}.fallback_comparison",
        )
        if built is not None:
            return built
    return _mint_concentration(deal_id, schedule_id, pool, facts, concepts, threshold, kind="comparison")


def _latest_total_and_member(pool: _Pool, concept: str) -> Optional[tuple[FactRow, FactRow]]:
    bases = _bases()
    total = pool.latest(concept, pool.totals(concept, bases), bases)
    if total is None:
        return None
    split = str((pool.concepts.get(concept) or {}).get("split_dimension") or "")
    dimensions = [split] if split else []
    for row in pool.rows(concept, bases):
        dims = _dims(row)
        if len(dims) == 1:
            name = next(iter(dims))
            if name not in dimensions:
                dimensions.append(name)
    best: Optional[FactRow] = None
    for dimension in dimensions:
        for member_rows in pool.members(concept, dimension, bases).values():
            same = [row for row in member_rows if _end(row) == _end(total)]
            pick = pool.best(same, bases) if same else None
            if pick is None:
                continue
            if best is None or abs(float(pick["value"])) > abs(float(best["value"])):
                best = pick
    if best is None:
        return None
    return best, total


def _mint_concentration(
    deal_id: str,
    schedule_id: str,
    pool: _Pool,
    facts: dict[str, FactRow],
    concepts: list[str],
    threshold: Optional[float],
    *,
    kind: str,
) -> Optional[Insight]:
    for concept in concepts:
        pair = _latest_total_and_member(pool, concept)
        if pair is None:
            continue
        largest, total = pair
        if float(total["value"]) == 0:
            continue
        built = _build(
            deal_id, schedule_id, kind, "CMP-CONC", [largest, total], facts, threshold,
            f"{schedule_id}.fallback_{kind}",
        )
        if built is not None:
            return built
    return None


def _mint_implication(
    deal_id: str,
    schedule_id: str,
    pool: _Pool,
    facts: dict[str, FactRow],
    concepts: list[str],
    threshold: Optional[float],
) -> Optional[Insight]:
    recipe = _SO_WHAT.get(schedule_id) or "earnings"
    if recipe == "concentration":
        built = _mint_concentration(
            deal_id, schedule_id, pool, facts, concepts, threshold, kind="implication"
        )
        if built is not None:
            return built
    if recipe == "plan":
        planned = _mint_plan(deal_id, schedule_id, pool, facts, concepts, threshold)
        if planned is not None:
            return planned
    for concept in concepts:
        earlier, later = _period_pair(pool, concept)
        if earlier is None or later is None:
            continue
        built = _build(
            deal_id, schedule_id, "implication", "CMP-CHANGE", [earlier, later], facts, threshold,
            f"{schedule_id}.fallback_implication",
        )
        if built is not None:
            return built
    return _mint_concentration(
        deal_id, schedule_id, pool, facts, concepts, threshold, kind="implication"
    )


def _mint_plan(
    deal_id: str,
    schedule_id: str,
    pool: _Pool,
    facts: dict[str, FactRow],
    concepts: list[str],
    threshold: Optional[float],
) -> Optional[Insight]:
    actual_bases = _bases()
    plan_bases = [str(item) for item in comparison_policy().get("plan_bases") or []]
    for concept in concepts:
        actual = pool.latest(concept, pool.totals(concept, actual_bases), actual_bases)
        plan_rows = pool.totals(concept, plan_bases)
        plan = pool.latest(concept, plan_rows, plan_bases) if plan_rows else None
        if actual is None or plan is None:
            continue
        built = _build(
            deal_id, schedule_id, "implication", "CMP-PLAN", [actual, plan], facts, threshold,
            f"{schedule_id}.fallback_plan",
        )
        if built is not None:
            return built
    return None
