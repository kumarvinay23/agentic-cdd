"""Comparisons each schedule requires, run as generic recipes on the deal's facts.

A schedule names its ``required_comparisons`` in the ontology: a recipe, a
selector, and the concepts and dimensions they run on. The selector picks the
input facts by concept, period policy, basis and dimension; the recipe turns
them into an insight record. A comparison the deal cannot run returns a reason
code from ``comparison_reason_codes`` instead, so the page can show why.

Sector pack files in ``databook_sql/sector_packs`` add recipes and comparisons;
a new sector needs only a new file. Nothing here names a company, an account
label or a deal figure.
"""

from __future__ import annotations

import ast
import hashlib
import json
import logging
import calendar
import math
import os
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Optional

from agetic_cdd_api.services_ontology import load_ontology

logger = logging.getLogger(__name__)

PACK_DIR = Path(__file__).resolve().parent / "databook_sql" / "sector_packs"
PACK_DIRS_ENV = "AGETIC_CDD_SECTOR_PACK_DIRS"

FactRow = dict[str, Any]

_ID_RE = re.compile(r"^(?P<schedule>[A-Z]{3}-\d{2})\.[a-z0-9_]+$")
_RECIPE_ID_RE = re.compile(r"^CMP-[A-Z0-9-]+$")
_PACK_KEYS = {"pack_id", "recipes", "comparisons", "concepts", "templates"}
_RECIPE_KEYS = {"id", "kinds", "inputs", "params", "outputs", "note"}
_OUTPUT_UNITS = {"INPUT", "FIRST", "LAST", "RATE"}
_RECIPE_VARIABLES = {"years", "months_elapsed", "months_remaining"}
_EXPR_CONSTANTS = {0, 1}
_LAST_RUNS: dict[str, "ComparisonRun"] = {}
_PACK_CACHE: dict[tuple, dict[str, dict[str, Any]]] = {}


@dataclass
class NotComputable:
    schedule_id: str
    comparison_id: str
    recipe_id: str
    reason_code: str
    detail: str = ""
    pack_id: Optional[str] = None


@dataclass
class ComparisonRun:
    deal_id: str
    schedules: list[str] = field(default_factory=list)
    insights: list[Any] = field(default_factory=list)
    not_computable: list[NotComputable] = field(default_factory=list)

    def coverage(self) -> dict[str, dict[str, Any]]:
        """Per schedule: insights built, or the logged reasons when none could be."""
        out: dict[str, dict[str, Any]] = {}
        for schedule_id in self.schedules:
            built = [item for item in self.insights if item.schedule_id == schedule_id]
            reasons = [item for item in self.not_computable if item.schedule_id == schedule_id]
            out[schedule_id] = {
                "insights": len(built),
                "kinds": sorted({item.kind for item in built}),
                "comparisons": sorted({item.comparison_id for item in built if item.comparison_id}),
                "reasons": [{"comparison_id": item.comparison_id, "reason_code": item.reason_code, "detail": item.detail} for item in reasons],
                "covered": bool(built or reasons),
            }
        return out

    def as_dict(self) -> dict[str, Any]:
        return {
            "deal_id": self.deal_id,
            "insights": [item.model_dump() for item in self.insights],
            "not_computable": [asdict(item) for item in self.not_computable],
            "coverage": self.coverage(),
        }


@dataclass
class _Pick:
    rows: list[FactRow]
    params: dict[str, float] = field(default_factory=dict)


class _Skip(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


# ------------------------------------------------------------------ configuration


def comparison_policy() -> dict[str, Any]:
    return dict(load_ontology().b.get("comparison_policy") or {})


def comparison_selectors() -> dict[str, dict[str, Any]]:
    return {item["id"]: item for item in load_ontology().b.get("comparison_selectors") or []}


def comparison_reason_codes() -> dict[str, str]:
    return {item["code"]: item["meaning"] for item in load_ontology().b.get("comparison_reason_codes") or []}


def ratio_units_compatible(numerator_unit: str | None, denominator_unit: str | None) -> bool:
    """True when two units can form a cover, share, or period count."""
    top = str(numerator_unit or "").upper()
    bottom = str(denominator_unit or "").upper()
    if not top or not bottom:
        return True
    if top == bottom:
        return True
    return (top, bottom) == ("CURRENCY", "CURRENCY_PER_UNIT")


def ratio_pick_units_ok(rows: Iterable[FactRow]) -> bool:
    items = [row for row in rows if isinstance(row, Mapping)]
    if len(items) < 2:
        return True
    return ratio_units_compatible(items[0].get("unit_type"), items[1].get("unit_type"))


def insight_ratio_units_ok(insight: Any, facts: Mapping[str, Mapping[str, Any]]) -> bool:
    """False when a stored ratio insight divides incompatible units."""
    if str(getattr(insight, "recipe_id", "") or "") != "CMP-RATIO":
        return True
    ids = list(getattr(insight, "input_fact_ids", None) or [])
    rows = [facts.get(str(fact_id)) or {} for fact_id in ids]
    return ratio_pick_units_ok(rows)


def sector_pack_dirs() -> list[Path]:
    dirs = [PACK_DIR]
    for part in os.environ.get(PACK_DIRS_ENV, "").split(os.pathsep):
        if part.strip():
            dirs.append(Path(part.strip()))
    return dirs


def sector_pack_files() -> dict[str, dict[str, Any]]:
    """Every sector pack file, keyed by pack id. Re-read when a file changes."""
    paths = [path for folder in sector_pack_dirs() if folder.is_dir() for path in sorted(folder.glob("*.json"))]
    key = tuple((str(path), path.stat().st_mtime_ns) for path in paths)
    cached = _PACK_CACHE.get(key)
    if cached is not None:
        return cached
    packs: dict[str, dict[str, Any]] = {}
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("sector pack %s is unreadable: %s", path, exc)
            continue
        if not isinstance(data, dict):
            continue
        pack_id = str(data.get("pack_id") or path.stem)
        packs[pack_id] = {**data, "pack_id": pack_id, "path": str(path)}
    _PACK_CACHE.clear()
    _PACK_CACHE[key] = packs
    return packs


def sector_pack_recipes() -> list[dict[str, Any]]:
    return [dict(item, pack_id=pack_id) for pack_id, pack in sector_pack_files().items() for item in pack.get("recipes") or []]


def required_comparisons(
    schedule_ids: Optional[Iterable[str]] = None,
    sector_packs: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Comparisons from schedule config, then from the deal's sector pack files."""
    wanted = set(schedule_ids) if schedule_ids else None
    specs: list[dict[str, Any]] = []
    for schedule in load_ontology().b.get("schedules") or []:
        for spec in schedule.get("required_comparisons") or []:
            specs.append({**spec, "schedule_id": schedule["id"]})
    packs = sector_pack_files()
    for pack_id in dict.fromkeys(sector_packs):
        for spec in (packs.get(pack_id) or {}).get("comparisons") or []:
            specs.append({**spec, "pack_id": pack_id})
    return [spec for spec in specs if wanted is None or spec.get("schedule_id") in wanted]


def deal_sector_packs(deal_id: str) -> list[str]:
    from agetic_cdd_api.services_deal_profile import published_databook

    try:
        published = published_databook(deal_id) or {}
    except Exception:  # noqa: BLE001 - a missing profile means no packs
        return []
    return [str(item) for item in published.get("sector_packs") or [] if item]


# ------------------------------------------------------------------ run


def run_comparisons(
    deal_id: str,
    facts: Optional[Iterable[FactRow]] = None,
    *,
    schedule_ids: Optional[Iterable[str]] = None,
    sector_packs: Optional[Iterable[str]] = None,
    materiality_threshold: Optional[float] = None,
    store: bool = False,
) -> ComparisonRun:
    """Run every required comparison for the deal. Each one yields insights or a reason."""
    from agetic_cdd_api.services_insights import InsightError, build_insight, deal_materiality, store_insights

    from_repository = facts is None
    rows = comparison_facts(deal_id) if from_repository else [dict(row) for row in facts]
    rows = with_annual_rollups(rows)
    lookup = _FactLookup(rows, fallback=from_repository)
    packs = list(sector_packs) if sector_packs is not None else deal_sector_packs(deal_id)
    specs = required_comparisons(schedule_ids, packs)
    order = [str(item["id"]) for item in load_ontology().b.get("schedules") or []]
    run = ComparisonRun(
        deal_id=deal_id,
        schedules=sorted({str(spec["schedule_id"]) for spec in specs}, key=lambda item: order.index(item) if item in order else len(order)),
    )
    threshold = materiality_threshold
    if threshold is None:
        threshold = deal_materiality(deal_id, None if from_repository else lookup)
    pool = _Pool(rows)
    seen: set[str] = set()
    for spec in specs:
        reason = _reason(spec)
        try:
            picks = _select(pool, spec)
        except _Skip as skip:
            run.not_computable.append(reason(skip.code, skip.detail))
            continue
        if str(spec.get("recipe") or "") == "CMP-RATIO":
            kept = [pick for pick in picks if ratio_pick_units_ok(pick.rows)]
            if picks and not kept:
                run.not_computable.append(reason("NOT_COMPUTABLE", "the two inputs have units that cannot form a ratio"))
                continue
            picks = kept
        built, error = 0, ""
        for pick in picks:
            try:
                insight = build_insight(
                    deal_id=deal_id,
                    schedule_id=str(spec["schedule_id"]),
                    kind=str(spec["kind"]),
                    recipe_id=str(spec["recipe"]),
                    input_fact_ids=[str(row["fact_id"]) for row in pick.rows],
                    facts=lookup,
                    materiality_threshold=threshold,
                    params={**pick.params, **(spec.get("params") or {})},
                    comparison_id=str(spec["id"]),
                )
            except InsightError as exc:
                error = str(exc)
                continue
            if insight.insight_id not in seen:
                seen.add(insight.insight_id)
                run.insights.append(insight)
            built += 1
        if not built:
            run.not_computable.append(reason("NOT_COMPUTABLE", error or "the selector returned no inputs"))
    for item in run.not_computable:
        logger.info("comparison %s not computable for %s: %s %s", item.comparison_id, deal_id, item.reason_code, item.detail)
    _LAST_RUNS[deal_id] = run
    if store:
        store_insights(deal_id, run.insights)
    return run


def last_comparison_run(deal_id: str) -> Optional[ComparisonRun]:
    return _LAST_RUNS.get(deal_id)


def comparison_coverage_report(
    deal_id: str,
    facts: Optional[Iterable[FactRow]] = None,
    *,
    sector_packs: Optional[Iterable[str]] = None,
    run: Optional[ComparisonRun] = None,
) -> dict[str, Any]:
    """Each required comparison that could not run, with its reason and the concepts behind it."""
    given = None if facts is None else [dict(row) for row in facts]
    rows = with_annual_rollups(comparison_facts(deal_id) if given is None else given)
    packs = list(sector_packs) if sector_packs is not None else deal_sector_packs(deal_id)
    run = run or run_comparisons(deal_id, given, sector_packs=packs)
    specs = {str(spec["id"]): spec for spec in required_comparisons(None, packs)}
    pool = _Pool(rows)
    meanings = comparison_reason_codes()
    skipped: list[dict[str, Any]] = []
    for item in run.not_computable:
        spec = specs.get(item.comparison_id) or {}
        concepts = [str(spec["concept"])] if spec.get("concept") else []
        concepts += [str(_role(role).get("concept") or "") for role in spec.get("concepts") or []]
        concepts = [concept for concept in dict.fromkeys(concepts) if concept]
        named = [concept for concept in concepts if re.search(rf"(?<![\w.]){re.escape(concept)}(?![\w.])", item.detail)]
        absent = [concept for concept in concepts if not pool.primary.get(concept)]
        skipped.append({
            "schedule_id": item.schedule_id,
            "comparison_id": item.comparison_id,
            "recipe_id": item.recipe_id,
            "kind": str(spec.get("kind") or ""),
            "selector": str(spec.get("select") or ""),
            "reason_code": item.reason_code,
            "reason": meanings.get(item.reason_code, ""),
            "detail": item.detail,
            "missing_concepts": named or absent or concepts,
            "absent_concepts": absent,
            **({"pack_id": item.pack_id} if item.pack_id else {}),
        })
    failed = {item["comparison_id"] for item in skipped}
    built = {spec_id for spec_id in specs if spec_id not in failed}
    by_schedule: dict[str, dict[str, int]] = {}
    for spec in specs.values():
        bucket = by_schedule.setdefault(str(spec["schedule_id"]), {"required": 0, "computed": 0, "not_computable": 0})
        bucket["required"] += 1
        bucket["computed"] += int(str(spec["id"]) in built)
    for item in skipped:
        if item["schedule_id"] in by_schedule:
            by_schedule[item["schedule_id"]]["not_computable"] += 1
    absent_counts = Counter(concept for item in skipped for concept in item["absent_concepts"])
    return {
        "deal_id": deal_id,
        "required": len(specs),
        "computed": len(built),
        "not_computable_count": len(skipped),
        "by_reason": dict(Counter(item["reason_code"] for item in skipped).most_common()),
        "by_schedule": by_schedule,
        "absent_concepts": dict(absent_counts.most_common()),
        "not_computable": skipped,
    }


def with_annual_rollups(rows: list[FactRow]) -> list[FactRow]:
    """Add in-memory FY, YTD, member-total and materiality facts derived from stored figures."""
    return _with_materiality_fact(_with_market_rate_totals(_with_member_totals(_with_ytd_rollups(_with_fy_rollups(rows)))))


def _with_fy_rollups(rows: list[FactRow]) -> list[FactRow]:
    """Add an in-memory FY total when twelve selected months cover a fiscal year and no FY fact exists."""
    existing = {
        (
            str(row.get("concept_id") or ""),
            str(row.get("basis") or ""),
            str(row.get("period_end") or "")[:10],
            json.dumps(row.get("dimensions") or {}, sort_keys=True),
        )
        for row in rows
        if row.get("period_type") == "FY"
    }
    groups: dict[tuple, list[FactRow]] = {}
    for row in rows:
        if row.get("period_type") != "FM" or row.get("value") is None:
            continue
        if row.get("status") not in (comparison_policy().get("statuses") or ["SELECTED", "DERIVED"]):
            continue
        year = row.get("fiscal_year")
        end = _end(row)
        if year is None and end is not None:
            year = end.year
        if year is None:
            continue
        dims = json.dumps(row.get("dimensions") or {}, sort_keys=True)
        key = (str(row.get("concept_id") or ""), str(row.get("basis") or ""), int(year), dims, str(row.get("entity_id") or ""))
        groups.setdefault(key, []).append(row)
    rolled: list[FactRow] = []
    for (concept, basis, year, dims, entity), months in groups.items():
        by_end = {}
        for row in months:
            by_end[str(row.get("period_end") or "")[:10]] = row
        if len(by_end) < 12:
            continue
        chosen = [by_end[key] for key in sorted(by_end)[-12:]]
        last = chosen[-1]
        period_end = str(last.get("period_end") or "")[:10]
        marker = (concept, basis, period_end, dims)
        if marker in existing:
            continue
        nature = str((load_ontology().concepts.get(concept) or {}).get("period_nature") or "duration")
        if nature != "duration":
            continue
        value = sum(float(row["value"]) for row in chosen)
        fact_id = "fyroll-" + hashlib.sha1(f"{concept}|{basis}|{year}|{dims}|{entity}".encode()).hexdigest()[:12]
        rolled.append({
            **dict(last),
            "fact_id": fact_id,
            "value": value,
            "period_type": "FY",
            "period_end": period_end,
            "months_covered": 12,
            "fiscal_year": year,
            "status": "DERIVED",
            "derived_from": [str(row["fact_id"]) for row in chosen],
            "source_location_ids": list(dict.fromkeys(loc for row in chosen for loc in (row.get("source_location_ids") or []))),
        })
        existing.add(marker)
    return list(rows) + rolled


def _fy_end_month(rows: list[FactRow]) -> Optional[int]:
    months = [end.month for row in rows if row.get("period_type") == "FY" for end in [_end(row)] if end is not None]
    return max(set(months), key=months.count) if months else None


def _month_shift(end: date, months: int) -> date:
    month = end.month - 1 + months
    year = end.year + month // 12
    month = month % 12 + 1
    day = min(end.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _with_ytd_rollups(rows: list[FactRow]) -> list[FactRow]:
    """Add an in-memory YTD total from stored months when the same months exist this year and last."""
    statuses = set(comparison_policy().get("statuses") or ["SELECTED", "DERIVED"])
    existing = {
        (
            str(row.get("concept_id") or ""),
            str(row.get("basis") or ""),
            str(row.get("period_end") or "")[:10],
            json.dumps(row.get("dimensions") or {}, sort_keys=True),
        )
        for row in rows
        if row.get("period_type") == "YTD"
    }
    fy_month = _fy_end_month(rows) or 12
    month_rows = [
        row for row in rows
        if row.get("period_type") == "FM" and row.get("value") is not None and row.get("status") in statuses
    ]
    latest = max((_end(row) for row in month_rows if _end(row) is not None), default=None)
    if latest is None:
        return rows
    start_month = (fy_month % 12) + 1
    months_covered = (latest.month - start_month) % 12 + 1
    groups: dict[tuple, dict[tuple[int, int], FactRow]] = {}
    for row in month_rows:
        end = _end(row)
        if end is None:
            continue
        nature = str((load_ontology().concepts.get(str(row.get("concept_id") or "")) or {}).get("period_nature") or "duration")
        if nature != "duration":
            continue
        dims = json.dumps(row.get("dimensions") or {}, sort_keys=True)
        key = (str(row.get("concept_id") or ""), str(row.get("basis") or ""), dims, str(row.get("entity_id") or ""))
        groups.setdefault(key, {})[(end.year, end.month)] = row
    rolled: list[FactRow] = []
    ends = [latest, date(latest.year - 1, latest.month, min(latest.day, calendar.monthrange(latest.year - 1, latest.month)[1]))]
    for key, by_month in groups.items():
        concept, basis, dims, entity = key
        for ytd_end in ends:
            window: list[FactRow] = []
            cursor = _month_shift(ytd_end, 1 - months_covered)
            for _ in range(months_covered):
                match = by_month.get((cursor.year, cursor.month))
                if match is None:
                    window = []
                    break
                window.append(match)
                cursor = _month_shift(cursor, 1)
            if len(window) != months_covered:
                continue
            last = window[-1]
            period_end = str(last.get("period_end") or "")[:10]
            marker = (concept, basis, period_end, dims)
            if marker in existing:
                continue
            rolled.append({
                **dict(last),
                "fact_id": "ytdroll-" + hashlib.sha1(f"{concept}|{basis}|{period_end}|{dims}|{entity}".encode()).hexdigest()[:12],
                "value": sum(float(row["value"]) for row in window),
                "period_type": "YTD",
                "period_end": period_end,
                "months_covered": months_covered,
                "status": "DERIVED",
                "derived_from": [str(row["fact_id"]) for row in window],
                "source_location_ids": list(dict.fromkeys(loc for row in window for loc in (row.get("source_location_ids") or []))),
            })
            existing.add(marker)
    return list(rows) + rolled


def _with_materiality_fact(rows: list[FactRow]) -> list[FactRow]:
    """Add the deal materiality threshold from stored earnings and revenue when it is not already on record."""
    from agetic_cdd_api.services_insights import _fallback_materiality, _latest_amount, _usable_statuses

    policy = (load_ontology().b.get("insight_policy") or {}).get("materiality") or {}
    concept = str(policy.get("concept_id") or "")
    usable = set(_usable_statuses()) - {"COMPARATIVE"}
    if not concept or any(row.get("concept_id") == concept and row.get("status") in usable and row.get("value") is not None for row in rows):
        return rows
    amount = _fallback_materiality(rows, usable)
    if amount is None:
        return rows
    periods = [str(item) for item in policy.get("period_preference") or ["FY", "LTM"]]
    source = _latest_amount(rows, str(policy.get("fallback_concept_id") or ""), usable, periods) or _latest_amount(
        rows, str(policy.get("revenue_concept_id") or ""), usable, periods
    )
    if source is None:
        return rows
    deal_id = str(source.get("deal_id") or next((row.get("deal_id") for row in rows if row.get("deal_id")), ""))
    derived = [
        str(row["fact_id"]) for row in rows
        if row.get("concept_id") in {policy.get("fallback_concept_id"), policy.get("revenue_concept_id")}
        and row.get("fact_id") and row.get("status") in usable
    ][:2]
    fact_id = "mat-" + hashlib.sha1(f"{deal_id}|{concept}|{amount}".encode()).hexdigest()[:12]
    return list(rows) + [{
        "fact_id": fact_id,
        "deal_id": deal_id,
        "entity_id": source.get("entity_id") or "CONSOLIDATED",
        "concept_id": concept,
        "value": float(amount),
        "unit_type": "CURRENCY",
        "currency": source.get("currency"),
        "period_type": "POINT",
        "period_end": source.get("period_end"),
        "basis": "ACTUAL",
        "dimensions": {},
        "status": "DERIVED",
        "evidence_tier": source.get("evidence_tier") or "B",
        "source_location_ids": list(source.get("source_location_ids") or []),
        "derived_from": derived or [str(source["fact_id"])],
        "formula": "FDD materiality on the latest full year or LTM",
    }]


def _split_dims(row: FactRow) -> dict[str, Any]:
    dims = dict(row.get("dimensions") or {})
    dims.pop("view", None)
    return dims


def _with_member_totals(rows: list[FactRow]) -> list[FactRow]:
    """Add a derived total when a concept is stored only as members of one dimension."""
    statuses = set(comparison_policy().get("statuses") or ["SELECTED", "DERIVED"])
    views = [str(item) for item in comparison_policy().get("total_view_preference") or []]
    existing = {
        (
            str(row.get("concept_id") or ""),
            str(row.get("basis") or ""),
            str(row.get("period_type") or ""),
            str(row.get("period_end") or "")[:10],
            str(row.get("entity_id") or ""),
        )
        for row in rows
        if row.get("value") is not None and row.get("status") in statuses and not _split_dims(row)
    }
    grouped: dict[tuple, list[FactRow]] = {}
    for row in rows:
        if row.get("value") is None or row.get("status") not in statuses:
            continue
        split = _split_dims(row)
        if len(split) != 1:
            continue
        view = str((row.get("dimensions") or {}).get("view") or "")
        key = (
            str(row.get("concept_id") or ""),
            str(row.get("basis") or ""),
            str(row.get("period_type") or ""),
            str(row.get("period_end") or "")[:10],
            str(row.get("entity_id") or ""),
            view,
            next(iter(split)),
        )
        grouped.setdefault(key, []).append(row)
    preferred_view: dict[tuple[str, str, str], tuple[int, str]] = {}
    for key in grouped:
        concept, basis, _period_type, _period_end, entity, view, _dimension = key
        concept_key = (concept, basis, entity)
        rank = views.index(view) if view in views else (len(views) if view else -1)
        current = preferred_view.get(concept_key)
        if current is None or rank < current[0]:
            preferred_view[concept_key] = (rank, view)
    chosen: dict[tuple, list[FactRow]] = {}
    for key, items in grouped.items():
        concept, basis, period_type, period_end, entity, view, _dimension = key
        total_key = (concept, basis, period_type, period_end, entity)
        if total_key in existing or not items:
            continue
        if view != preferred_view.get((concept, basis, entity), (0, view))[1]:
            continue
        chosen[total_key] = items
    rolled: list[FactRow] = []
    for total_key, items in chosen.items():
        concept, basis, period_type, period_end, entity = total_key
        last = items[0]
        rolled.append({
            **dict(last),
            "fact_id": "memsum-" + hashlib.sha1(f"{concept}|{basis}|{period_type}|{period_end}|{entity}".encode()).hexdigest()[:12],
            "value": sum(float(row["value"]) for row in items),
            "dimensions": {},
            "status": "DERIVED",
            "derived_from": [str(row["fact_id"]) for row in items],
            "source_location_ids": list(dict.fromkeys(loc for row in items for loc in (row.get("source_location_ids") or []))),
            "formula": "sum of stored members",
        })
        existing.add(total_key)
    return list(rows) + rolled


def _with_market_rate_totals(rows: list[FactRow]) -> list[FactRow]:
    """Add an undimensioned market rate when members state one usable total."""
    statuses = set(comparison_policy().get("statuses") or ["SELECTED", "DERIVED"])
    concepts = {item["id"]: item for item in load_ontology().b.get("concepts") or []}
    existing = {
        (
            str(row.get("concept_id") or ""),
            str(row.get("basis") or ""),
            str(row.get("period_type") or ""),
            str(row.get("period_end") or "")[:10],
            str(row.get("entity_id") or ""),
        )
        for row in rows
        if row.get("value") is not None and row.get("status") in statuses and not _dims(row)
    }
    grouped: dict[tuple[str, str, str, str, str], list[FactRow]] = {}
    for row in rows:
        concept = str(row.get("concept_id") or "")
        if str((concepts.get(concept) or {}).get("concept_class") or "") != "market_measure":
            continue
        if row.get("value") is None or row.get("status") not in statuses:
            continue
        dims = _dims(row)
        if not dims or set(dims) == {"view"}:
            continue
        key = (
            concept,
            str(row.get("basis") or ""),
            str(row.get("period_type") or ""),
            str(row.get("period_end") or "")[:10],
            str(row.get("entity_id") or ""),
        )
        grouped.setdefault(key, []).append(row)
    rolled: list[FactRow] = []
    for key, items in grouped.items():
        if key in existing or not items:
            continue
        picked, formula = _market_rate_members(items)
        if not picked:
            continue
        concept, basis, period_type, period_end, entity = key
        last = picked[0]
        rolled.append({
            **dict(last),
            "fact_id": "mktrate-" + hashlib.sha1(f"{concept}|{basis}|{period_type}|{period_end}|{entity}".encode()).hexdigest()[:12],
            "dimensions": {},
            "status": "DERIVED",
            "derived_from": [str(row["fact_id"]) for row in picked],
            "source_location_ids": list(dict.fromkeys(loc for row in picked for loc in (row.get("source_location_ids") or []))),
            "formula": formula,
        })
        existing.add(key)
    return list(rows) + rolled


def _market_rate_members(items: list[FactRow]) -> tuple[list[FactRow], str]:
    def unanimous(members: list[FactRow]) -> list[FactRow]:
        values = {round(float(row["value"]), 8) for row in members if row.get("value") is not None}
        return members if members and len(values) == 1 else []

    hit = unanimous(items)
    if hit:
        return hit, "stated market rate"
    scoped = [row for row in items if str(_dims(row).get("market_scope") or "") == "CURRENT"]
    hit = unanimous(scoped)
    if hit:
        return hit, "stated current-scope market rate"
    home = [row for row in (scoped or items) if str(_dims(row).get("driver") or "") == "HOME"]
    hit = unanimous(home)
    if hit:
        return hit, "stated homes market rate"
    return [], ""


def comparison_facts(deal_id: str) -> list[FactRow]:
    """The deal's facts from the repository and the databook database."""
    from agetic_cdd_api.services_fact_repository import facts_for
    from agetic_cdd_api.services_insights import _json_list, _sql
    from agetic_cdd_api.settings import settings

    rows: dict[str, FactRow] = {}
    url = settings.databook_database_url.strip()
    if url:
        from agetic_cdd_api.services_databook_migrate import psql

        result = psql(url, f"SELECT coalesce(json_agg(row_to_json(f)), '[]'::json)::text FROM fact f WHERE f.deal_id = {_sql(deal_id)};")
        if result.returncode == 0:
            rows.update({str(row["fact_id"]): row for row in _json_list(result.stdout) if isinstance(row, dict) and row.get("fact_id")})
    for row in facts_for(deal_id):
        if row.get("fact_id"):
            rows[str(row["fact_id"])] = dict(row)
    return list(rows.values())


def _reason(spec: dict[str, Any]) -> Callable[[str, str], NotComputable]:
    def make(code: str, detail: str) -> NotComputable:
        return NotComputable(
            schedule_id=str(spec.get("schedule_id") or ""),
            comparison_id=str(spec.get("id") or ""),
            recipe_id=str(spec.get("recipe") or ""),
            reason_code=code,
            detail=detail,
            pack_id=spec.get("pack_id"),
        )

    return make


class _FactLookup(Mapping):
    """Facts by id; with fallback, ids not loaded are read from the repository."""

    def __init__(self, rows: list[FactRow], *, fallback: bool) -> None:
        self._rows = {str(row["fact_id"]): row for row in rows if row.get("fact_id")}
        self._fallback = fallback

    def __getitem__(self, fact_id: str) -> FactRow:
        row = self._rows.get(fact_id)
        if row is None and self._fallback:
            from agetic_cdd_api.services_insights import repository_fact

            row = repository_fact(fact_id)
            if row is not None:
                self._rows[fact_id] = row
        if row is None:
            raise KeyError(fact_id)
        return row

    def __iter__(self) -> Iterator[str]:
        return iter(self._rows)

    def __len__(self) -> int:
        return len(self._rows)


# ------------------------------------------------------------------ fact pool


def _end(row: FactRow) -> Optional[date]:
    text = str(row.get("period_end") or "").strip()[:10]
    try:
        return date.fromisoformat(text) if text else None
    except ValueError:
        return None


def _dims(row: FactRow) -> dict[str, Any]:
    dims = row.get("dimensions") or {}
    if isinstance(dims, str):
        try:
            dims = json.loads(dims)
        except ValueError:
            dims = {}
    return dims if isinstance(dims, dict) else {}


def _months(start: date, end: date) -> int:
    return (end.year - start.year) * _year_months() + (end.month - start.month)


def _year_months() -> int:
    for item in load_ontology().b.get("period_types") or []:
        if item.get("id") == "FY":
            return int(item["months"])
    raise RuntimeError("the ontology has no FY period type")


class _Pool:
    """Usable facts by concept, with the period, basis and dimension lookups selectors need."""

    def __init__(self, rows: list[FactRow]) -> None:
        policy = comparison_policy()
        onto = load_ontology().b
        self.policy = policy
        self.concepts = {item["id"]: item for item in onto.get("concepts") or []}
        for pack in sector_pack_files().values():
            for concept in pack.get("concepts") or []:
                if isinstance(concept, dict) and concept.get("id"):
                    self.concepts.setdefault(concept["id"], concept)
        self.trees = {item["parent"]: item for item in onto.get("summation_trees") or [] if item.get("parent")}
        tiers = [str(item["id"]) for item in onto.get("evidence_tiers") or []]
        statuses = list(policy.get("statuses") or [])
        second = set(policy.get("second_source_statuses") or [])
        self.primary: dict[str, list[FactRow]] = {}
        self.second: dict[str, list[FactRow]] = {}
        for row in rows:
            if row.get("value") is None or not row.get("fact_id"):
                continue
            concept = str(row.get("concept_id") or "")
            if row.get("status") in statuses:
                self.primary.setdefault(concept, []).append(row)
            elif row.get("status") in second:
                self.second.setdefault(concept, []).append(row)
        fy_ends = {_end(row) for items in self.primary.values() for row in items if row.get("period_type") == "FY"} - {None}
        months = [item.month for item in fy_ends]
        year_end_month = max(set(months), key=months.count) if months else None
        self.fy_ends = {item for item in fy_ends if year_end_month is None or item.month == year_end_month}

        def rank(row: FactRow) -> tuple:
            status = statuses.index(row["status"]) if row.get("status") in statuses else len(statuses)
            tier = tiers.index(row["evidence_tier"]) if row.get("evidence_tier") in tiers else len(tiers)
            return status, tier, str(row["fact_id"])

        self.rank = rank
        self._entity: dict[str, Any] = {}

    # ---- concept facts

    def nature(self, concept: str) -> str:
        return str((self.concepts.get(concept) or {}).get("period_nature") or "duration")

    def concept_class(self, concept: str) -> str:
        return str((self.concepts.get(concept) or {}).get("concept_class") or "")

    def entity(self, concept: str) -> Any:
        if concept not in self._entity:
            counts = Counter(row.get("entity_id") for row in self.primary.get(concept) or [])
            preferred = [item for item in self.policy.get("entity_preference") or [] if item in counts]
            self._entity[concept] = preferred[0] if preferred else (counts.most_common(1)[0][0] if counts else None)
        return self._entity[concept]

    def rows(self, concept: str, bases: list[str], *, second: bool = False) -> list[FactRow]:
        source = self.second if second else self.primary
        entity = self.entity(concept)
        return [row for row in source.get(concept) or [] if row.get("entity_id") == entity and row.get("basis") in bases]

    def totals(self, concept: str, bases: list[str]) -> list[FactRow]:
        rows = self.rows(concept, bases)
        views = [str(item) for item in self.policy.get("total_view_preference") or []]
        grouped: dict[tuple[Any, ...], list[FactRow]] = {}
        for row in rows:
            dims = _dims(row)
            if dims and set(dims) != {"view"}:
                continue
            key = (row.get("basis"), row.get("period_type"), str(row.get("period_end") or "")[:10], row.get("entity_id"))
            grouped.setdefault(key, []).append(row)
        chosen: list[FactRow] = []
        for items in grouped.values():
            picked = None
            for view in views:
                hit = [row for row in items if _dims(row) == {"view": view}]
                if hit:
                    picked = hit
                    break
            if picked is None:
                picked = [row for row in items if not _dims(row)]
            chosen.extend(picked)
        if chosen:
            return chosen
        if self.concept_class(concept) == "market_measure":
            return self._unanimous_market_rate(rows)
        return []

    def _unanimous_market_rate(self, rows: list[FactRow]) -> list[FactRow]:
        """A market rate stated on every member can stand as the total."""
        if not rows:
            return []
        latest = max((_end(row) or date.min) for row in rows)
        current = [row for row in rows if (_end(row) or date.min) == latest]

        def unanimous(items: list[FactRow], formula: str) -> list[FactRow]:
            values = {round(float(row["value"]), 8) for row in items if row.get("value") is not None}
            if not items or len(values) != 1:
                return []
            chosen = min(items, key=self.rank)
            concept = str(chosen.get("concept_id") or "")
            basis = str(chosen.get("basis") or "")
            period_type = str(chosen.get("period_type") or "")
            period_end = str(chosen.get("period_end") or "")[:10]
            entity = str(chosen.get("entity_id") or "")
            return [{
                **dict(chosen),
                "fact_id": "mktrate-" + hashlib.sha1(f"{concept}|{basis}|{period_type}|{period_end}|{entity}".encode()).hexdigest()[:12],
                "dimensions": {},
                "status": "DERIVED",
                "derived_from": [str(row["fact_id"]) for row in items],
                "formula": formula,
            }]

        hit = unanimous(current, "stated market rate")
        if hit:
            return hit
        scoped = [row for row in current if str(_dims(row).get("market_scope") or "") == "CURRENT"]
        hit = unanimous(scoped, "stated current-scope market rate")
        if hit:
            return hit
        # A homes price is the unit rate that can sit beside a billed household price.
        home = [row for row in (scoped or current) if str(_dims(row).get("driver") or "") == "HOME"]
        return unanimous(home, "stated homes market rate")

    def members(self, concept: str, dimension: str, bases: list[str]) -> dict[str, list[FactRow]]:
        out: dict[str, list[FactRow]] = {}
        for row in self.rows(concept, bases):
            dims = dict(_dims(row))
            if dimension != "view":
                dims.pop("view", None)
            if len(dims) == 1 and dimension in dims:
                out.setdefault(str(dims[dimension]), []).append(row)
        return out

    def member_rows(self, concept: str, dimension: str, member: str, bases: list[str]) -> list[FactRow]:
        return self.members(concept, dimension, bases).get(member) or []

    # ---- series

    def best(self, rows: list[FactRow], bases: list[str]) -> FactRow:
        return min(rows, key=lambda row: (bases.index(row["basis"]) if row.get("basis") in bases else len(bases), *self.rank(row)))

    def series(self, rows: list[FactRow], period_types: Optional[list[str]], bases: list[str]) -> list[FactRow]:
        """One row per period, oldest first."""
        groups: dict[tuple, list[FactRow]] = {}
        for row in rows:
            if period_types is not None and row.get("period_type") not in period_types:
                continue
            groups.setdefault((row.get("period_type"), _end(row)), []).append(row)
        picked = [self.best(items, bases) for items in groups.values()]
        return sorted(picked, key=lambda row: (_end(row) or date.min, str(row.get("period_type"))))

    def annual(self, concept: str, rows: list[FactRow], bases: list[str]) -> list[FactRow]:
        nature = self.nature(concept)
        if nature == "instant":
            as_at = self.series([row for row in rows if _end(row) in self.fy_ends], ["AS_AT"], bases)
            if len(as_at) >= 2:
                return as_at
            # Some rooms store a year-end stock as an FY figure rather than an AS_AT balance.
            fy = self.series(rows, ["FY"], bases)
            return fy or as_at
        if nature == "none":
            return self.series([row for row in rows if _end(row) is not None], None, bases)
        return self.series(rows, ["FY"], bases)

    def typed(self, rows: list[FactRow], period_type: str, bases: list[str]) -> list[FactRow]:
        return self.series(rows, [period_type], bases)

    def latest_types(self, concept: str) -> list[Optional[str]]:
        types = (self.policy.get("latest_period_types") or {}).get(self.nature(concept)) or ["FY"]
        return list(types)

    def latest(self, concept: str, rows: list[FactRow], bases: list[str]) -> Optional[FactRow]:
        for period_type in self.latest_types(concept):
            found = self.typed(rows, period_type, bases)
            if found:
                return found[-1]
        found = self.series(rows, None, bases)
        return found[-1] if found else None

    def periodic(self, concept: str, rows: list[FactRow], bases: list[str]) -> list[list[FactRow]]:
        """Series of each preferred period type, in preference order."""
        out = [self.typed(rows, period_type, bases) for period_type in self.latest_types(concept)]
        return [items for items in out if items]


# ------------------------------------------------------------------ selectors


def _select(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    selector = _SELECTORS.get(str(spec.get("select") or ""))
    if selector is None:
        raise _Skip("NOT_COMPUTABLE", f"unknown selector {spec.get('select')}")
    return selector(pool, spec)


def _concept(spec: dict[str, Any]) -> str:
    concept = str(spec.get("concept") or "")
    if not concept:
        raise _Skip("NOT_COMPUTABLE", "the comparison names no concept")
    return concept


def _bases(spec: dict[str, Any], key: str = "actual_bases") -> list[str]:
    return [str(item) for item in spec.get("bases") or comparison_policy().get(key) or []]


def _plan_bases() -> list[str]:
    return [str(item) for item in comparison_policy().get("plan_bases") or []]


def _need(series: list[FactRow], concept: str, count: int = 2) -> None:
    if not series:
        raise _Skip("NO_INPUT", f"{concept}: no usable fact")
    if len(series) < count:
        raise _Skip("ONE_PERIOD", f"{concept}: one period on record")


def _year_before(series: list[FactRow], row: FactRow) -> Optional[FactRow]:
    end = _end(row)
    if end is None:
        return None
    for item in series:
        other = _end(item)
        if other and _months(other, end) == _year_months() and item.get("months_covered") == row.get("months_covered"):
            return item
    return None


def _ytd_pair(pool: _Pool, concept: str, bases: list[str]) -> tuple[FactRow, FactRow]:
    ytd = pool.typed(pool.totals(concept, bases), "YTD", bases)
    if not ytd:
        raise _Skip("NO_INPUT", f"{concept}: no year-to-date figure")
    latest = ytd[-1]
    prior = _year_before(ytd, latest)
    if prior is None:
        raise _Skip("NO_PRIOR_PERIOD", f"{concept}: no prior year-to-date for {latest.get('period_end')}")
    return prior, latest


def _plan_year_for(pool: _Pool, concept: str, row: FactRow) -> FactRow:
    plans = pool.typed(pool.totals(concept, _plan_bases()), "FY", _plan_bases())
    if not plans:
        raise _Skip("NO_PLAN", f"{concept}: no plan figure")
    end = _end(row)
    for plan in plans:
        plan_end = _end(plan)
        if end and plan_end and 0 <= _months(end, plan_end) < _year_months():
            return plan
    raise _Skip("NO_PLAN", f"{concept}: no plan year covering {row.get('period_end')}")


def _effective_bases(pool: _Pool, concept: str, bases: list[str]) -> list[str]:
    """Requested bases, then other observed bases, then plan, when a two-year series is missing."""
    series = pool.annual(concept, pool.totals(concept, bases), bases)
    if len(series) >= 2:
        return bases
    observed = [str(item) for item in comparison_policy().get("observed_bases") or []]
    for basis in observed:
        if basis in bases:
            continue
        found = pool.annual(concept, pool.totals(concept, [basis]), [basis])
        if len(found) >= 2:
            return [basis]
    plan = _plan_bases()
    if set(bases) & set(plan):
        return bases
    planned = pool.annual(concept, pool.totals(concept, plan), plan)
    return plan if len(planned) >= 2 else bases


def _plan_window(pool: _Pool, series: list[FactRow]) -> list[FactRow]:
    """The two plan years nearest the latest observed month, when a long plan is the only series."""
    if len(series) <= 2:
        return series
    latest = max(
        (
            end
            for rows in pool.primary.values()
            for row in rows
            if row.get("period_type") in {"FM", "YTD", "LTM", "AS_AT"}
            for end in [_end(row)]
            if end is not None
        ),
        default=None,
    )
    if latest is None:
        return series[:2]
    ahead = [row for row in series if (_end(row) or date.min) >= latest]
    return ahead[:2] if len(ahead) >= 2 else series[:2]


def _annual_series(pool: _Pool, concept: str, bases: list[str]) -> list[FactRow]:
    """Actual fiscal years, or plan years when the deal has fewer than two actual years."""
    used = _effective_bases(pool, concept, bases)
    return pool.annual(concept, pool.totals(concept, used), used)


def _last_two_series(pool: _Pool, concept: str, bases: list[str]) -> list[FactRow]:
    used = _effective_bases(pool, concept, bases)
    series = pool.annual(concept, pool.totals(concept, used), used)
    if used != bases and set(used) <= set(_plan_bases()):
        return _plan_window(pool, series)
    return series


def _fy_last_two(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept, bases = _concept(spec), _bases(spec)
    series = _last_two_series(pool, concept, bases)
    _need(series, concept)
    return [_Pick([series[-2], series[-1]])]


def _fy_prior_two(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept, bases = _concept(spec), _bases(spec)
    series = _annual_series(pool, concept, bases)
    _need(series, concept, 3)
    return [_Pick([series[-3], series[-2]])]


def _fy_first_last(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept, bases = _concept(spec), _bases(spec)
    series = _annual_series(pool, concept, bases)
    _need(series, concept)
    return [_Pick([series[0], series[-1]])]


def _ytd_vs_prior_ytd(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    prior, latest = _ytd_pair(pool, _concept(spec), _bases(spec))
    return [_Pick([prior, latest])]


def _ltm_vs_fy(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept, bases = _concept(spec), _bases(spec)
    totals = pool.totals(concept, bases)
    ltm, fy = pool.typed(totals, "LTM", bases), pool.typed(totals, "FY", bases)
    if not ltm or not fy:
        raise _Skip("NO_INPUT", f"{concept}: needs an LTM and a fiscal-year figure")
    if (_end(ltm[-1]) or date.min) <= (_end(fy[-1]) or date.min):
        raise _Skip("SAME_PERIOD", f"{concept}: the LTM ends with the latest fiscal year")
    return [_Pick([fy[-1], ltm[-1]])]


def _as_at_yoy(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept, bases = _concept(spec), _bases(spec)
    series = pool.typed(pool.totals(concept, bases), "AS_AT", bases)
    _need(series, concept, 1)
    prior = _year_before(series, series[-1])
    if prior is None:
        raise _Skip("NO_PRIOR_PERIOD", f"{concept}: no balance a year before {series[-1].get('period_end')}")
    return [_Pick([prior, series[-1]])]


def _actual_vs_plan_fy(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept, bases = _concept(spec), _bases(spec)
    actual = pool.annual(concept, pool.totals(concept, bases), bases)
    plans = {_end(row): row for row in pool.typed(pool.totals(concept, _plan_bases()), "FY", _plan_bases())}
    if not actual:
        raise _Skip("NO_INPUT", f"{concept}: no actual fiscal year")
    if not plans:
        raise _Skip("NO_PLAN", f"{concept}: no plan figure")
    for row in reversed(actual):
        plan = plans.get(_end(row))
        if plan is not None:
            return [_Pick([row, plan])]
    raise _Skip("NO_PLAN", f"{concept}: no plan for an actual fiscal year")


def _actual_vs_plan_ytd(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept, bases = _concept(spec), _bases(spec)
    actual = pool.typed(pool.totals(concept, bases), "YTD", bases)
    if not actual:
        raise _Skip("NO_INPUT", f"{concept}: no year-to-date figure")
    plans = {_end(row): row for row in pool.typed(pool.totals(concept, _plan_bases()), "YTD", _plan_bases())}
    plan = plans.get(_end(actual[-1]))
    if plan is None:
        raise _Skip("NO_PLAN", f"{concept}: no plan for the year to {actual[-1].get('period_end')}")
    return [_Pick([actual[-1], plan])]


def _actual_to_plan_end(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept, bases = _concept(spec), _bases(spec)
    actual = pool.annual(concept, pool.totals(concept, bases), bases)
    if not actual:
        raise _Skip("NO_INPUT", f"{concept}: no actual fiscal year")
    last_end = _end(actual[-1]) or date.min
    plans = [row for row in pool.typed(pool.totals(concept, _plan_bases()), "FY", _plan_bases()) if (_end(row) or date.min) > last_end]
    if not plans:
        raise _Skip("NO_PLAN", f"{concept}: no plan year after the latest actual")
    return [_Pick([actual[-1], plans[-1]])]


def _ytd_vs_plan_fy(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept, bases = _concept(spec), _bases(spec)
    ytd = pool.typed(pool.totals(concept, bases), "YTD", bases)
    if not ytd:
        raise _Skip("NO_INPUT", f"{concept}: no year-to-date figure")
    if int(ytd[-1].get("months_covered") or 0) >= _year_months():
        raise _Skip("SAME_PERIOD", f"{concept}: the year to date is a full year")
    return [_Pick([ytd[-1], _plan_year_for(pool, concept, ytd[-1])])]


def _momentum(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept, bases = _concept(spec), _bases(spec)
    prior_ytd, ytd = _ytd_pair(pool, concept, bases)
    plan = _plan_year_for(pool, concept, ytd)
    prior_full = _year_before(pool.typed(pool.totals(concept, bases), "FY", bases), plan)
    if prior_full is None:
        raise _Skip("NO_PRIOR_PERIOD", f"{concept}: no actual year before the plan year")
    return [_Pick([prior_ytd, ytd, prior_full, plan])]


def _pair_roles(spec: dict[str, Any]) -> tuple[tuple[str, list[str]], tuple[str, list[str]]]:
    roles = [_role(item) for item in spec.get("concepts") or []]
    if len(roles) != 2 or not all(role.get("concept") for role in roles):
        raise _Skip("NOT_COMPUTABLE", "the comparison needs two concepts")
    default = _bases(spec)
    first, second = ((str(role["concept"]), [str(item) for item in role.get("bases") or default]) for role in roles)
    return first, second


def _annual_pair(pool: _Pool, spec: dict[str, Any]) -> tuple[str, str, dict, dict, list[date]]:
    (left, left_bases), (right, right_bases) = _pair_roles(spec)
    top = {_end(row): row for row in pool.annual(left, pool.totals(left, left_bases), left_bases)}
    bottom = {_end(row): row for row in pool.annual(right, pool.totals(right, right_bases), right_bases)}
    if not top or not bottom:
        raise _Skip("NO_INPUT", f"{left if not top else right}: no usable fact")
    common = sorted(set(top) & set(bottom) - {None})
    if len(common) < 2:
        left_bases = _effective_bases(pool, left, left_bases)
        right_bases = _effective_bases(pool, right, right_bases)
        top = {_end(row): row for row in pool.annual(left, pool.totals(left, left_bases), left_bases)}
        bottom = {_end(row): row for row in pool.annual(right, pool.totals(right, right_bases), right_bases)}
        common = sorted(set(top) & set(bottom) - {None})
    if len(common) < 2:
        raise _Skip("ONE_PERIOD", f"{left} and {right} share fewer than two years")
    return left, right, top, bottom, common


def _ratio_fy_last_two(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    _left, _right, top, bottom, common = _annual_pair(pool, spec)
    earlier, later = common[-2], common[-1]
    return [_Pick([top[earlier], bottom[earlier], top[later], bottom[later]])]


def _pair_fy_first_last(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    _left, _right, top, bottom, common = _annual_pair(pool, spec)
    first, last = common[0], common[-1]
    return [_Pick([top[first], bottom[first], top[last], bottom[last]])]


def _ratio_ytd_vs_prior_ytd(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    (numerator, top_bases), (denominator, bottom_bases) = _pair_roles(spec)
    top_prior, top_ytd = _ytd_pair(pool, numerator, top_bases)
    bottom_prior, bottom_ytd = _ytd_pair(pool, denominator, bottom_bases)
    if _end(top_ytd) != _end(bottom_ytd) or _end(top_prior) != _end(bottom_prior):
        raise _Skip("NO_INPUT", f"{numerator} and {denominator} do not share the year-to-date periods")
    return [_Pick([top_prior, bottom_prior, top_ytd, bottom_ytd])]


def _dimension_candidates(pool: _Pool, spec: dict[str, Any], concept: str) -> list[str]:
    raw = spec.get("dimension")
    names = raw if isinstance(raw, list) else [raw]
    token = comparison_policy().get("split_dimension_token")
    out: list[str] = []
    for name in names:
        if not name:
            continue
        if name == token:
            name = (pool.concepts.get(concept) or {}).get("split_dimension")
        if name and name not in out:
            out.append(str(name))
    return out


def _members_by_dimension(pool: _Pool, spec: dict[str, Any], concept: str, bases: list[str]) -> tuple[str, dict[str, list[FactRow]]]:
    candidates = _dimension_candidates(pool, spec, concept)
    for dimension in candidates:
        members = pool.members(concept, dimension, bases)
        if members:
            return dimension, members
    raise _Skip("NO_MEMBERS", f"{concept}: not split by {', '.join(candidates) or 'any dimension'}")


def _top(spec: dict[str, Any]) -> int:
    return int(spec.get("top") or comparison_policy().get("default_top") or 1)


def _member_change_fy_last_two(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept = _concept(spec)
    bases = _effective_bases(pool, concept, _bases(spec))
    totals = pool.annual(concept, pool.totals(concept, bases), bases)
    _need(totals, concept)
    earlier, later = totals[-2], totals[-1]
    if float(later["value"]) == float(earlier["value"]):
        raise _Skip("NOT_COMPUTABLE", f"{concept}: the total did not change")
    _dimension, members = _members_by_dimension(pool, spec, concept, bases)
    moves: list[tuple[float, _Pick]] = []
    for rows in members.values():
        by_end = {_end(row): row for row in pool.annual(concept, rows, bases)}
        start, end = by_end.get(_end(earlier)), by_end.get(_end(later))
        if start is None or end is None:
            continue
        change = float(end["value"]) - float(start["value"])
        if change:
            moves.append((abs(change), _Pick([start, end, earlier, later])))
    if not moves:
        raise _Skip("NO_MEMBERS", f"{concept}: no member moved between the two latest years")
    _must_explain(concept, float(later["value"]) - float(earlier["value"]), [item[1].rows[1] for item in moves], [item[1].rows[0] for item in moves])
    moves.sort(key=lambda item: -item[0])
    return [pick for _size, pick in moves[: _top(spec)]]


def _tree_change_ytd_vs_prior_ytd(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept = _concept(spec)
    bases = _effective_bases(pool, concept, _bases(spec))
    tree = pool.trees.get(concept)
    if not tree:
        raise _Skip("NO_TREE", f"{concept}: no summation tree")
    earlier, later = _ytd_pair(pool, concept, bases)
    if float(later["value"]) == float(earlier["value"]):
        raise _Skip("NOT_COMPUTABLE", f"{concept}: the total did not change")
    moves: list[tuple[float, _Pick]] = []
    for child in tree.get("children") or []:
        child_id, weight = str(child.get("concept") or ""), float(child.get("weight") or 0)
        by_end = {_end(row): row for row in pool.typed(pool.totals(child_id, bases), "YTD", bases)}
        start, end = by_end.get(_end(earlier)), by_end.get(_end(later))
        if start is None or end is None or not weight:
            continue
        change = weight * (float(end["value"]) - float(start["value"]))
        if change:
            moves.append((abs(change), _Pick([start, end, earlier, later], {"weight": weight})))
    if not moves:
        raise _Skip("NO_TREE", f"{concept}: no child of the tree is on record for both year-to-date periods")
    _must_explain(
        concept,
        float(later["value"]) - float(earlier["value"]),
        [item[1].rows[1] for item in moves],
        [item[1].rows[0] for item in moves],
        [item[1].params["weight"] for item in moves],
    )
    moves.sort(key=lambda item: -item[0])
    return [pick for _size, pick in moves[: _top(spec)]]


def _tree_change_fy_last_two(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept = _concept(spec)
    bases = _effective_bases(pool, concept, _bases(spec))
    tree = pool.trees.get(concept)
    if not tree:
        raise _Skip("NO_TREE", f"{concept}: no summation tree")
    totals = pool.annual(concept, pool.totals(concept, bases), bases)
    _need(totals, concept)
    earlier, later = totals[-2], totals[-1]
    if float(later["value"]) == float(earlier["value"]):
        raise _Skip("NOT_COMPUTABLE", f"{concept}: the total did not change")
    moves: list[tuple[float, _Pick]] = []
    for child in tree.get("children") or []:
        child_id, weight = str(child.get("concept") or ""), float(child.get("weight") or 0)
        by_end = {_end(row): row for row in pool.annual(child_id, pool.totals(child_id, bases), bases)}
        start, end = by_end.get(_end(earlier)), by_end.get(_end(later))
        if start is None or end is None or not weight:
            continue
        change = weight * (float(end["value"]) - float(start["value"]))
        if change:
            moves.append((abs(change), _Pick([start, end, earlier, later], {"weight": weight})))
    if not moves:
        raise _Skip("NO_TREE", f"{concept}: no child of the tree is on record for both years")
    _must_explain(
        concept,
        float(later["value"]) - float(earlier["value"]),
        [item[1].rows[1] for item in moves],
        [item[1].rows[0] for item in moves],
        [item[1].params["weight"] for item in moves],
    )
    moves.sort(key=lambda item: -item[0])
    return [pick for _size, pick in moves[: _top(spec)]]


def _must_explain(
    concept: str, change: float, later: list[FactRow], earlier: list[FactRow], weights: Optional[list[float]] = None
) -> None:
    """Parts drive a movement only when what they leave unexplained is no bigger than the movement."""
    weights = weights or [1.0] * len(later)
    explained = sum(w * (float(b["value"]) - float(a["value"])) for w, a, b in zip(weights, earlier, later))
    if not math.isclose(change, explained) and abs(change - explained) > abs(change):
        raise _Skip("NOT_RECONCILED", f"{concept}: the parts on record do not add up to the movement in the total")


def _largest(rows: list[FactRow]) -> FactRow:
    return max(rows, key=lambda row: (abs(float(row["value"])), str(row["fact_id"])))


def _largest_member_latest(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept, bases = _concept(spec), _bases(spec)
    _dimension, members = _members_by_dimension(pool, spec, concept, bases)
    for totals in pool.periodic(concept, pool.totals(concept, bases), bases):
        for total in reversed(totals):
            key = (total.get("period_type"), _end(total))
            at = [row for rows in members.values() for row in pool.series(rows, [key[0]], bases) if _end(row) == key[1]]
            if at:
                return [_Pick([_largest(at), total])]
    raise _Skip("NO_MEMBERS", f"{concept}: no period has both members and a total")


def _largest_member_fy_last_two(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept = _concept(spec)
    bases = _effective_bases(pool, concept, _bases(spec))
    totals = pool.annual(concept, pool.totals(concept, bases), bases)
    _need(totals, concept)
    earlier, later = totals[-2], totals[-1]
    _dimension, members = _members_by_dimension(pool, spec, concept, bases)
    pairs = []
    for rows in members.values():
        by_end = {_end(row): row for row in pool.annual(concept, rows, bases)}
        if _end(later) in by_end:
            pairs.append((by_end.get(_end(earlier)), by_end[_end(later)]))
    if not pairs:
        raise _Skip("NO_MEMBERS", f"{concept}: no member in the latest year")
    start, end = max(pairs, key=lambda pair: (abs(float(pair[1]["value"])), str(pair[1]["fact_id"])))
    if start is None:
        raise _Skip("NO_PRIOR_PERIOD", f"{concept}: the largest member has no prior year")
    return [_Pick([start, end, earlier, later])]


def _largest_member_trend(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept, bases = _concept(spec), _bases(spec)
    _dimension, members = _members_by_dimension(pool, spec, concept, bases)
    for period_type in pool.latest_types(concept):
        series = {member: pool.series(rows, [period_type], bases) for member, rows in members.items()}
        series = {member: items for member, items in series.items() if items}
        if not series:
            continue
        latest_end = max(_end(items[-1]) or date.min for items in series.values())
        at = [items for items in series.values() if (_end(items[-1]) or date.min) == latest_end]
        items = max(at, key=lambda rows: (abs(float(rows[-1]["value"])), str(rows[-1]["fact_id"])))
        if len(items) < 2:
            raise _Skip("ONE_PERIOD", f"{concept}: the largest member has one period on record")
        return [_Pick([items[-2], items[-1]])]
    raise _Skip("NO_MEMBERS", f"{concept}: no member has a usable period")


def _member_vs_member(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept, bases = _concept(spec), _bases(spec, "observed_bases")
    dimension = str(spec.get("dimension") or "")
    first, second = [str(item) for item in spec.get("members") or []][:2]
    left = {(row.get("period_type"), _end(row)): row for row in pool.series(pool.member_rows(concept, dimension, first, bases), None, bases)}
    right = {(row.get("period_type"), _end(row)): row for row in pool.series(pool.member_rows(concept, dimension, second, bases), None, bases)}
    if not left or not right:
        raise _Skip("NO_MEMBERS", f"{concept}: needs {dimension} {first} and {second}")
    common = [key for key in left if key in right]
    if not common:
        raise _Skip("NO_INPUT", f"{concept}: {first} and {second} share no period")
    key = max(common, key=lambda item: (item[1] or date.min, str(item[0])))
    return [_Pick([left[key], right[key]])]


def _authority_rank(row: FactRow) -> int:
    from agetic_cdd_api.services_resolver import _rank

    return _rank(row)


def _order_by_authority(left: FactRow, right: FactRow) -> tuple[FactRow, FactRow]:
    """Higher authority first; equal authority keeps the selected status first."""
    if _authority_rank(right) < _authority_rank(left):
        return right, left
    return left, right


def _reconciliation_pairs(deal_id: str, selected_id: str) -> list[str]:
    from agetic_cdd_api.services_insights import _json_list, _sql
    from agetic_cdd_api.settings import settings

    url = settings.databook_database_url.strip()
    if not url or not deal_id:
        return []
    from agetic_cdd_api.services_databook_migrate import psql

    result = psql(
        url,
        "SELECT coalesce(json_agg(comparative_fact_id), '[]'::json)::text FROM reconciliation "
        f"WHERE deal_id = {_sql(deal_id)} AND selected_fact_id = {_sql(selected_id)};",
    )
    return [str(item) for item in _json_list(result.stdout)] if result.returncode == 0 else []


def _source_comparative_latest(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept, bases = _concept(spec), _bases(spec)
    selected = pool.latest(concept, pool.totals(concept, bases), bases)
    if selected is None:
        raise _Skip("NO_INPUT", f"{concept}: no usable fact")
    key = (selected.get("period_type"), _end(selected), selected.get("basis"))
    linked = {str(item) for item in selected.get("comparative_fact_ids") or []}
    linked.update(_reconciliation_pairs(str(selected.get("deal_id") or ""), str(selected.get("fact_id") or "")))
    others = [
        row
        for row in pool.rows(concept, bases, second=True)
        if ((row.get("period_type"), _end(row), row.get("basis")) == key or str(row["fact_id"]) in linked)
        and (not _dims(row) or _dims(row) == _dims(selected) or str(row["fact_id"]) in linked)
    ]
    if not others:
        members = [
            row
            for row in pool.rows(concept, bases, second=True)
            if _dims(row) and (row.get("period_type"), _end(row), row.get("basis")) == key
        ]
        others = members
    if not others:
        raise _Skip("NO_SECOND_SOURCE", f"{concept}: no second source for {selected.get('period_end')}")
    others.sort(key=lambda row: (-abs(float(row["value"]) - float(selected["value"])), str(row["fact_id"])))
    picks = []
    for row in others[: _top(spec)]:
        first, second = _order_by_authority(selected, row)
        picks.append(_Pick([first, second]))
    return picks


def _bridge_fy_last_two(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    roles = [_role(item) for item in spec.get("concepts") or []]
    if len(roles) != 3:
        raise _Skip("NOT_COMPUTABLE", "the comparison needs revenue, cost and earnings")
    series = []
    for role in roles:
        concept = str(role.get("concept") or "")
        bases = _effective_bases(pool, concept, [str(item) for item in role.get("bases") or _bases(spec)])
        rows = {_end(row): row for row in pool.annual(concept, pool.totals(concept, bases), bases)}
        if len(rows) < 2:
            raise _Skip("ONE_PERIOD", f"{concept}: fewer than two fiscal years")
        series.append(rows)
    common = sorted(set(series[0]) & set(series[1]) & set(series[2]) - {None})
    if len(common) < 2:
        raise _Skip("ONE_PERIOD", "the bridge concepts share fewer than two years")
    earlier, later = common[-2], common[-1]
    return [_Pick([series[0][earlier], series[0][later], series[1][earlier], series[1][later], series[2][earlier], series[2][later]])]


def _fy_path_ytd(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept, bases = _concept(spec), _bases(spec)
    series = _annual_series(pool, concept, bases)
    _need(series, concept, 3)
    prior, latest = _ytd_pair(pool, concept, bases)
    return [_Pick([series[-3], series[-2], series[-1], prior, latest])]


def _member_fy_series(pool: _Pool, concept: str, dimension: str, bases: list[str]) -> dict[str, list[FactRow]]:
    out: dict[str, list[FactRow]] = {}
    for member, rows in pool.members(concept, dimension, bases).items():
        annual = pool.annual(concept, rows, bases)
        if annual:
            out[member] = annual
    return out


def _member_series(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    roles = [_role(item) for item in spec.get("concepts") or []]
    if len(roles) != 2:
        raise _Skip("NOT_COMPUTABLE", "the comparison needs a series split and a flat-member split")
    first, second = roles
    first_bases = [str(item) for item in first.get("bases") or _bases(spec)]
    second_bases = [str(item) for item in second.get("bases") or _bases(spec)]
    series_members = {
        member: rows
        for member, rows in _member_fy_series(pool, str(first["concept"]), str(first.get("dimension") or ""), first_bases).items()
        if _detail_member(member)
    }
    long = {member: rows for member, rows in series_members.items() if len(rows) >= 3}
    if not long:
        raise _Skip("ONE_PERIOD", f"{first.get('concept')}: no member has three fiscal years")
    chosen = max(long.values(), key=lambda rows: (abs(float(rows[-1]["value"])), str(rows[-1]["fact_id"])))
    flat_members = {
        member: rows
        for member, rows in _member_fy_series(pool, str(second["concept"]), str(second.get("dimension") or ""), second_bases).items()
        if _detail_member(member)
    }
    flats = []
    for rows in flat_members.values():
        if len(rows) < 2 or float(rows[-2]["value"]) == 0:
            continue
        flats.append((abs(float(rows[-1]["value"]) / float(rows[-2]["value"]) - 1), rows[-2], rows[-1]))
    if not flats:
        raise _Skip("NO_MEMBERS", f"{second.get('concept')}: no member has two fiscal years")
    flats.sort(key=lambda item: (item[0], str(item[2]["fact_id"])))
    _size, flat_base, flat_current = flats[0]
    return [_Pick([chosen[-3], chosen[-2], chosen[-1], flat_base, flat_current])]


def _balance_since_fye(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept, bases = _concept(spec), _bases(spec)
    series = pool.typed(pool.totals(concept, bases), "AS_AT", bases)
    _need(series, concept, 1)
    year_ends = [row for row in series if _end(row) in pool.fy_ends]
    if not year_ends:
        raise _Skip("NO_PRIOR_PERIOD", f"{concept}: no fiscal year-end balance")
    year_end = year_ends[-1]
    later = [row for row in series if (_end(row) or date.min) > (_end(year_end) or date.min)]
    if not later:
        raise _Skip("SAME_PERIOD", f"{concept}: no balance after {year_end.get('period_end')}")
    return [_Pick([year_end, later[-1]])]


def _cumulative_since_fye(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept, bases = _concept(spec), _bases(spec)
    years = pool.annual(concept, pool.totals(concept, bases), bases)
    ytd = pool.typed(pool.totals(concept, bases), "YTD", bases)
    if not years:
        raise _Skip("NO_INPUT", f"{concept}: no fiscal-year flow")
    if not ytd:
        raise _Skip("NO_INPUT", f"{concept}: no year-to-date flow")
    year_flow = years[-1]
    later = [row for row in ytd if (_end(row) or date.min) > (_end(year_flow) or date.min)]
    if not later:
        raise _Skip("NO_PRIOR_PERIOD", f"{concept}: no year to date after {year_flow.get('period_end')}")
    return [_Pick([year_flow, later[-1]])]


def _momentum_to_last_plan(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept, bases = _concept(spec), _bases(spec)
    years = pool.annual(concept, pool.totals(concept, bases), bases)
    _need(years, concept)
    last_fy, prior_fy = years[-1], years[-2]
    prior_ytd, ytd = _ytd_pair(pool, concept, bases)
    plans = [row for row in pool.typed(pool.totals(concept, _plan_bases()), "FY", _plan_bases()) if (_end(row) or date.min) > (_end(last_fy) or date.min)]
    if not plans:
        raise _Skip("NO_PLAN", f"{concept}: no plan year after the latest actual")
    return [_Pick([last_fy, prior_fy, prior_ytd, ytd, plans[-1]])]


def _member_drivers_prior_year(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept = _concept(spec)
    bases = _effective_bases(pool, concept, _bases(spec))
    totals = pool.annual(concept, pool.totals(concept, bases), bases)
    _need(totals, concept, 3)
    earlier, later = totals[-3], totals[-2]
    if float(later["value"]) == float(earlier["value"]):
        raise _Skip("NOT_COMPUTABLE", f"{concept}: the total did not change")
    _dimension, members = _members_by_dimension(pool, spec, concept, bases)
    moves: list[tuple[float, _Pick]] = []
    for rows in members.values():
        by_end = {_end(row): row for row in pool.annual(concept, rows, bases)}
        start, end = by_end.get(_end(earlier)), by_end.get(_end(later))
        if start is None or end is None:
            continue
        change = float(end["value"]) - float(start["value"])
        if change:
            moves.append((abs(change), _Pick([start, end, earlier, later])))
    if not moves:
        raise _Skip("NO_MEMBERS", f"{concept}: no member moved between the prior two years")
    _must_explain(concept, float(later["value"]) - float(earlier["value"]), [item[1].rows[1] for item in moves], [item[1].rows[0] for item in moves])
    moves.sort(key=lambda item: -item[0])
    return [pick for _size, pick in moves[: _top(spec)]]


def _tokens(text: str) -> set[str]:
    return {item for item in re.findall(r"[a-z0-9]+", str(text or "").lower()) if len(item) > 1}


def _member_name(row: FactRow) -> str:
    dims = _dims(row)
    return " ".join(str(value) for value in dims.values()) if dims else str(row.get("concept_id") or "")


def _detail_member(name: str) -> bool:
    """A split member that is neither a total nor a printed share."""
    text = str(name or "")
    return "%" not in text and "total" not in _tokens(text)


def _member_run_rate_vs_plan(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    roles = [_role(item) for item in spec.get("concepts") or []]
    if len(roles) != 2:
        raise _Skip("NOT_COMPUTABLE", "the comparison needs a year-to-date split and a plan split")
    actual, plan = roles
    actual_bases = [str(item) for item in actual.get("bases") or _bases(spec)]
    plan_bases = [str(item) for item in plan.get("bases") or _plan_bases()]
    actual_dim = str(actual.get("dimension") or "")
    plan_dim = str(plan.get("dimension") or actual_dim)
    ytd_members = []
    for member, rows in pool.members(str(actual["concept"]), actual_dim, actual_bases).items():
        if not _detail_member(member):
            continue
        series = pool.typed(rows, "YTD", actual_bases)
        if series:
            ytd_members.append(series[-1])
    if not ytd_members:
        raise _Skip("NO_MEMBERS", f"{actual.get('concept')}: no year-to-date member")
    ytd = max(ytd_members, key=lambda row: (abs(float(row["value"])), str(row["fact_id"])))
    plan_rows = []
    for member, rows in pool.members(str(plan["concept"]), plan_dim, plan_bases).items():
        if not _detail_member(member):
            continue
        series = pool.typed(rows, "FY", plan_bases)
        if series:
            ahead = [row for row in series if (_end(row) or date.min) >= (_end(ytd) or date.min)]
            plan_rows.append(ahead[0] if ahead else series[-1])
    if not plan_rows:
        raise _Skip("NO_PLAN", f"{plan.get('concept')}: no plan member")
    months = int(ytd.get("months_covered") or 0) or 1
    run_rate = float(ytd["value"]) / months * _year_months()
    wanted = _tokens(_member_name(ytd))
    ranked = sorted(
        plan_rows,
        key=lambda row: (-len(wanted & _tokens(_member_name(row))), abs(float(row["value"]) - run_rate), str(row["fact_id"])),
    )
    return [_Pick([ytd, ranked[0]])]


def _source_member_tie(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    roles = [_role(item) for item in spec.get("concepts") or []]
    if len(roles) != 2:
        raise _Skip("NOT_COMPUTABLE", "the comparison needs a second-source total and a selected split")
    source, ledger = roles
    source_bases = [str(item) for item in source.get("bases") or _bases(spec)]
    ledger_bases = [str(item) for item in ledger.get("bases") or _bases(spec)]
    totals = pool.annual(str(source["concept"]), pool.totals(str(source["concept"]), source_bases), source_bases)
    members = []
    for dimension in (source.get("dimension"), "customer", "segment", "service_line"):
        if not dimension:
            continue
        found = {
            member: rows
            for member, rows in pool.members(str(source["concept"]), str(dimension), source_bases).items()
            if "%" not in member
        }
        if found:
            members = [pool.annual(str(source["concept"]), rows, source_bases)[-1] for rows in found.values() if pool.annual(str(source["concept"]), rows, source_bases)]
            break
    totals_named = [row for row in members if "total" in _tokens(_member_name(row))]
    if totals_named:
        totals = [max(totals_named, key=lambda row: (_end(row) or date.min, abs(float(row["value"]))))]
        members = [row for row in members if "total" not in _tokens(_member_name(row))]
    elif not totals and members:
        sample = members[0]
        total = dict(sample)
        total["value"] = sum(float(row["value"]) for row in members if _end(row) == _end(sample))
        totals = [total]
    if not totals:
        raise _Skip("NO_INPUT", f"{source.get('concept')}: no second-source total")
    source_total = totals[-1]
    ledger_members = []
    for dimension in ("service_line", "segment", "customer", "split"):
        found = pool.members(str(ledger["concept"]), dimension, ledger_bases)
        if found:
            for rows in found.values():
                annual = pool.annual(str(ledger["concept"]), rows, ledger_bases)
                hit = next((row for row in annual if _end(row) == _end(source_total)), None)
                if hit is not None:
                    ledger_members.append(hit)
            if ledger_members:
                break
    if not ledger_members:
        selected = pool.latest(str(ledger["concept"]), pool.totals(str(ledger["concept"]), ledger_bases), ledger_bases)
        if selected is None:
            raise _Skip("NO_INPUT", f"{ledger.get('concept')}: no selected figure")
        first, second = _order_by_authority(selected, source_total)
        return [_Pick([first, second])]
    # Match the named second-source total, not every leftover member token.
    group = _tokens(_member_name(source_total)) - {"total"}
    if not group:
        for row in members:
            group |= _tokens(_member_name(row))
        group -= {"total"}
    group |= _tokens(str((source_total.get("mapping") or {}).get("sheet") or (source_total.get("mapping") or {}).get("row_label_as_read") or ""))
    source_amount = abs(float(source_total["value"]))
    ranked = sorted(
        ledger_members,
        key=lambda row: (
            -len(group & _tokens(_member_name(row))),
            abs(abs(float(row["value"])) - source_amount),
            str(row["fact_id"]),
        ),
    )
    chosen = ranked[0]
    if not (group & _tokens(_member_name(chosen))) and len(ledger_members) > 1:
        chosen = min(ledger_members, key=lambda row: (abs(abs(float(row["value"])) - source_amount), str(row["fact_id"])))
    first, second = _order_by_authority(chosen, source_total)
    return [_Pick([first, second])]


def _role(item: Any) -> dict[str, Any]:
    return dict(item) if isinstance(item, dict) else {"concept": str(item)}


def _role_rows(pool: _Pool, role: dict[str, Any]) -> list[FactRow]:
    concept = str(role.get("concept") or "")
    bases = _bases(role, "observed_bases")
    member = role.get("member")
    if not member:
        return pool.totals(concept, bases)
    dimension = str(role.get("dimension") or "")
    if member != comparison_policy().get("largest_member_token"):
        return pool.member_rows(concept, dimension, str(member), bases)
    members = pool.members(concept, dimension, bases)
    latest = [row for rows in members.values() if (row := pool.latest(concept, rows, bases)) is not None]
    if not latest:
        return []
    newest = max(_end(row) or date.min for row in latest)
    return [_largest([row for row in latest if (_end(row) or date.min) == newest])]


def _concepts_latest(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    roles = [_role(item) for item in spec.get("concepts") or []]
    if not roles:
        raise _Skip("NOT_COMPUTABLE", "the comparison names no concepts")
    candidates: list[list[FactRow]] = []
    for role in roles:
        rows = _role_rows(pool, role)
        if not rows:
            raise _Skip("NO_INPUT", f"{role.get('concept')}: no usable fact")
        candidates.append(rows)
    aligned = [
        index
        for index, role in enumerate(roles)
        if pool.nature(str(role["concept"])) != "none" and pool.concept_class(str(role["concept"])) != "market_measure"
    ]
    picked: dict[int, FactRow] = {}
    if any(pool.nature(str(roles[index]["concept"])) == "instant" for index in aligned):
        for index in aligned:
            if pool.nature(str(roles[index]["concept"])) == "duration":
                candidates[index] = [row for row in candidates[index] if row.get("months_covered") == _year_months()]
    if len(aligned) > 1:
        ends = None
        for index in aligned:
            role_ends = {_end(row) for row in candidates[index]} - {None}
            ends = role_ends if ends is None else ends & role_ends
        if not ends:
            names = ", ".join(str(roles[index]["concept"]) for index in aligned)
            raise _Skip("NO_INPUT", f"{names}: no common period")
        common = max(ends)
        duration_only = all(pool.nature(str(roles[index]["concept"])) == "duration" for index in aligned)
        # A year-to-date latest period is a partial year. Two duration flows also compare at the last common year end.
        partial = any(
            pool.nature(str(roles[index]["concept"])) == "duration"
            and {row.get("period_type") for row in candidates[index] if _end(row) == common} <= {"YTD"}
            for index in aligned
        )
        if duration_only or partial:
            fy_ends = None
            for index in aligned:
                nature = pool.nature(str(roles[index]["concept"]))
                if nature == "instant":
                    role_fy = {_end(row) for row in candidates[index] if row.get("period_type") == "AS_AT" and _end(row) in pool.fy_ends} - {None}
                else:
                    role_fy = {_end(row) for row in candidates[index] if row.get("period_type") == "FY"} - {None}
                fy_ends = role_fy if fy_ends is None else fy_ends & role_fy
            if fy_ends:
                common = max(fy_ends)
        for index in aligned:
            role = roles[index]
            at = [row for row in candidates[index] if _end(row) == common]
            picked[index] = pool.latest(str(role["concept"]), at, _bases(role, "observed_bases")) or at[0]
    for index, role in enumerate(roles):
        if index not in picked:
            row = pool.latest(str(role["concept"]), candidates[index], _bases(role, "observed_bases"))
            if row is None:
                raise _Skip("NO_INPUT", f"{role.get('concept')}: no usable fact")
            picked[index] = row
    return [_Pick([picked[index] for index in range(len(roles))])]


def _basis_vs_actual(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept = _concept(spec)
    actual_bases, other_bases = _bases({}), [str(item) for item in spec.get("bases") or []]
    if not other_bases:
        raise _Skip("NOT_COMPUTABLE", "the comparison names no basis to compare with actual")
    actual_rows, other_rows = pool.totals(concept, actual_bases), pool.totals(concept, other_bases)
    if not actual_rows:
        raise _Skip("NO_INPUT", f"{concept}: no actual figure")
    if not other_rows:
        raise _Skip("NO_BASIS", f"{concept}: no {'/'.join(other_bases)} figure")
    for period_type in pool.latest_types(concept):
        actual = {_end(row): row for row in pool.typed(actual_rows, period_type, actual_bases)}
        other = {_end(row): row for row in pool.typed(other_rows, period_type, other_bases)}
        common = sorted(set(actual) & set(other) - {None})
        if common:
            return [_Pick([actual[common[-1]], other[common[-1]]])]
    raise _Skip("NO_BASIS", f"{concept}: no period has both actual and {'/'.join(other_bases)}")


def _months_series(pool: _Pool, spec: dict[str, Any]) -> tuple[str, list[FactRow]]:
    concept, bases = _concept(spec), _bases(spec)
    series = pool.typed(pool.totals(concept, bases), "FM", bases)
    if not series:
        raise _Skip("NO_INPUT", f"{concept}: no monthly figure")
    return concept, series


def _fm_latest_vs_year_ago(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept, series = _months_series(pool, spec)
    prior = _year_before(series, series[-1])
    if prior is None:
        raise _Skip("NO_PRIOR_PERIOD", f"{concept}: no month a year before {series[-1].get('period_end')}")
    return [_Pick([prior, series[-1]])]


def _fm_latest_vs_prior(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept, series = _months_series(pool, spec)
    latest = series[-1]
    end = _end(latest)
    prior = next((row for row in reversed(series[:-1]) if end and _end(row) and _months(_end(row), end) == 1), None)
    if prior is None:
        raise _Skip("NO_PRIOR_PERIOD", f"{concept}: no month before {latest.get('period_end')}")
    return [_Pick([prior, latest])]


def _monthly_range_ltm(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept, series = _months_series(pool, spec)
    end = _end(series[-1])
    window = [row for row in series if end and _end(row) and 0 <= _months(_end(row), end) < _year_months()]
    if len(window) < 2:
        raise _Skip("ONE_PERIOD", f"{concept}: fewer than two months in the latest twelve")
    lowest = min(window, key=lambda row: (float(row["value"]), str(row["fact_id"])))
    highest = max(window, key=lambda row: (float(row["value"]), str(row["fact_id"])))
    if lowest is highest:
        raise _Skip("SAME_PERIOD", f"{concept}: every month has the same value")
    return [_Pick([lowest, highest])]


def _tree_largest_child_latest(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept, bases = _concept(spec), _bases(spec)
    tree = pool.trees.get(concept)
    if not tree:
        raise _Skip("NO_TREE", f"{concept}: no summation tree")
    totals = pool.annual(concept, pool.totals(concept, bases), bases)
    _need(totals, concept, 1)
    children = [
        (float(child.get("weight") or 0), {_end(row): row for row in pool.annual(str(child.get("concept")), pool.totals(str(child.get("concept")), bases), bases)})
        for child in tree.get("children") or []
    ]
    for total in reversed(totals):
        at = [(abs(weight * float(rows[_end(total)]["value"])), rows[_end(total)]) for weight, rows in children if weight and _end(total) in rows]
        if at:
            return [_Pick([max(at, key=lambda item: (item[0], str(item[1]["fact_id"])))[1], total])]
    raise _Skip("NO_TREE", f"{concept}: no child of the tree is on record with the total")


def _latest(pool: _Pool, spec: dict[str, Any]) -> list[_Pick]:
    concept, bases = _concept(spec), _bases(spec, "observed_bases")
    row = pool.latest(concept, pool.totals(concept, bases), bases)
    if row is None:
        raise _Skip("NO_INPUT", f"{concept}: no usable fact")
    return [_Pick([row])]


_SELECTORS: dict[str, Callable[[_Pool, dict[str, Any]], list[_Pick]]] = {
    "FY_LAST_TWO": _fy_last_two,
    "FY_PRIOR_TWO": _fy_prior_two,
    "FY_FIRST_LAST": _fy_first_last,
    "YTD_VS_PRIOR_YTD": _ytd_vs_prior_ytd,
    "LTM_VS_FY": _ltm_vs_fy,
    "AS_AT_YOY": _as_at_yoy,
    "ACTUAL_VS_PLAN_FY": _actual_vs_plan_fy,
    "ACTUAL_VS_PLAN_YTD": _actual_vs_plan_ytd,
    "ACTUAL_TO_PLAN_END": _actual_to_plan_end,
    "YTD_VS_PLAN_FY": _ytd_vs_plan_fy,
    "MOMENTUM": _momentum,
    "RATIO_FY_LAST_TWO": _ratio_fy_last_two,
    "RATIO_YTD_VS_PRIOR_YTD": _ratio_ytd_vs_prior_ytd,
    "MEMBER_CHANGE_FY_LAST_TWO": _member_change_fy_last_two,
    "TREE_CHANGE_FY_LAST_TWO": _tree_change_fy_last_two,
    "TREE_CHANGE_YTD_VS_PRIOR_YTD": _tree_change_ytd_vs_prior_ytd,
    "LARGEST_MEMBER_LATEST": _largest_member_latest,
    "LARGEST_MEMBER_FY_LAST_TWO": _largest_member_fy_last_two,
    "LARGEST_MEMBER_TREND": _largest_member_trend,
    "MEMBER_VS_MEMBER": _member_vs_member,
    "SOURCE_COMPARATIVE_LATEST": _source_comparative_latest,
    "CONCEPTS_LATEST": _concepts_latest,
    "LATEST": _latest,
    "BASIS_VS_ACTUAL": _basis_vs_actual,
    "FM_LATEST_VS_YEAR_AGO": _fm_latest_vs_year_ago,
    "FM_LATEST_VS_PRIOR": _fm_latest_vs_prior,
    "MONTHLY_RANGE_LTM": _monthly_range_ltm,
    "PAIR_FY_FIRST_LAST": _pair_fy_first_last,
    "TREE_LARGEST_CHILD_LATEST": _tree_largest_child_latest,
    "BRIDGE_FY_LAST_TWO": _bridge_fy_last_two,
    "FY_PATH_YTD": _fy_path_ytd,
    "MEMBER_SERIES": _member_series,
    "BALANCE_SINCE_FYE": _balance_since_fye,
    "CUMULATIVE_SINCE_FYE": _cumulative_since_fye,
    "MOMENTUM_TO_LAST_PLAN": _momentum_to_last_plan,
    "MEMBER_DRIVERS_PRIOR_YEAR": _member_drivers_prior_year,
    "MEMBER_RUN_RATE_VS_PLAN": _member_run_rate_vs_plan,
    "SOURCE_MEMBER_TIE": _source_member_tie,
}


# ------------------------------------------------------------------ config checks


def comparison_config_faults() -> list[str]:
    """Check recipes, schedule comparisons and pack files against the ontology's closed lists.

    Comparisons may name only recipes, selectors, concepts, dimensions, closed
    dimension members and bases; numbers appear only in params and top.
    """
    onto = load_ontology().b
    policy = comparison_policy()
    faults: list[str] = []
    packs = sector_pack_files()
    concepts = {item["id"]: item for item in onto.get("concepts") or []}
    for pack_id, pack in packs.items():
        extra = sorted(set(pack) - _PACK_KEYS - {"path"})
        if extra:
            faults.append(f"pack {pack_id}: unexpected keys {extra}")
        if pack_id not in (onto.get("sector_packs") or {}) and not pack.get("concepts"):
            faults.append(f"pack {pack_id}: not an ontology sector pack and declares no concepts")
        concepts.update({item["id"]: item for item in pack.get("concepts") or [] if isinstance(item, dict) and item.get("id")})
    dimensions = {item["id"]: item for item in onto.get("dimensions") or []}
    bases = {item["id"] for item in onto.get("bases") or []}
    kinds = {item["id"] for item in onto.get("insight_kinds") or []}
    units = {item["id"] if isinstance(item, dict) else item for item in onto.get("unit_types") or []} | _OUTPUT_UNITS
    schedules = {item["id"] for item in onto.get("schedules") or []}
    selectors = comparison_selectors()

    recipes: dict[str, dict[str, Any]] = {}
    sources = [("ontology", item) for item in onto.get("insight_recipes") or []]
    sources += [(f"pack {pack_id}", item) for pack_id, pack in packs.items() for item in pack.get("recipes") or []]
    for source, recipe in sources:
        faults.extend(f"{source}: {fault}" for fault in _recipe_faults(recipe, kinds, units))
        if recipe.get("id") in recipes:
            faults.append(f"{source}: recipe {recipe.get('id')} is defined twice")
        recipes[str(recipe.get("id"))] = recipe

    seen: set[str] = set()
    allowed_keys = set(policy.get("spec_keys") or [])
    for spec in required_comparisons(sector_packs=list(packs)):
        where = f"{spec.get('pack_id') or 'ontology'} {spec.get('id')}"
        extra = sorted(set(spec) - allowed_keys - {"schedule_id", "pack_id"})
        if extra:
            faults.append(f"{where}: unexpected keys {extra}")
        match = _ID_RE.match(str(spec.get("id") or ""))
        if not match or match.group("schedule") != spec.get("schedule_id"):
            faults.append(f"{where}: id must be <schedule>.<slug> for {spec.get('schedule_id')}")
        if spec.get("schedule_id") not in schedules:
            faults.append(f"{where}: unknown schedule {spec.get('schedule_id')}")
        if spec.get("id") in seen:
            faults.append(f"{where}: duplicate comparison id")
        seen.add(str(spec.get("id")))
        recipe = recipes.get(str(spec.get("recipe")))
        selector = selectors.get(str(spec.get("select")))
        if recipe is None:
            faults.append(f"{where}: unknown recipe {spec.get('recipe')}")
            continue
        if spec.get("kind") not in (recipe.get("kinds") or []):
            faults.append(f"{where}: recipe {recipe['id']} does not produce {spec.get('kind')} insights")
        if selector is None or spec.get("select") not in _SELECTORS:
            faults.append(f"{where}: unknown selector {spec.get('select')}")
            continue
        slots = selector.get("slots")
        arity = len(spec.get("concepts") or []) if not isinstance(slots, list) else len(slots)
        if arity != len(recipe.get("inputs") or []):
            faults.append(f"{where}: selector {selector['id']} gives {arity} inputs, recipe {recipe['id']} takes {len(recipe.get('inputs') or [])}")
        given = set(selector.get("params") or []) | set((spec.get("params") or {}).keys())
        if given != set(recipe.get("params") or []):
            faults.append(f"{where}: params {sorted(given)} do not match recipe params {sorted(recipe.get('params') or [])}")
        for name, value in (spec.get("params") or {}).items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                faults.append(f"{where}: param {name} is not a number")
        if "top" in spec and (isinstance(spec["top"], bool) or not isinstance(spec["top"], int) or spec["top"] < 1):
            faults.append(f"{where}: top must be a positive integer")
        roles = [_role(item) for item in spec.get("concepts") or []]
        if spec.get("concept"):
            roles.append({"concept": spec["concept"], "dimension": spec.get("dimension"), "bases": spec.get("bases")})
            for member in spec.get("members") or []:
                roles.append({"concept": spec["concept"], "dimension": spec.get("dimension"), "member": member})
        for role in roles:
            faults.extend(f"{where}: {fault}" for fault in _role_faults(role, policy, concepts, dimensions, bases))
        if spec.get("bases") and not set(spec["bases"]) <= bases:
            faults.append(f"{where}: unknown bases {sorted(set(spec['bases']) - bases)}")
    return faults


def _recipe_faults(recipe: dict[str, Any], kinds: set[str], units: set[str]) -> list[str]:
    faults: list[str] = []
    recipe_id = str(recipe.get("id") or "")
    if not _RECIPE_ID_RE.match(recipe_id):
        faults.append(f"recipe id {recipe_id!r} must look like CMP-NAME")
    extra = sorted(set(recipe) - _RECIPE_KEYS - {"pack_id"})
    if extra:
        faults.append(f"recipe {recipe_id}: unexpected keys {extra}")
    if not set(recipe.get("kinds") or []) <= kinds:
        faults.append(f"recipe {recipe_id}: unknown kinds {sorted(set(recipe.get('kinds') or []) - kinds)}")
    names = set(recipe.get("inputs") or []) | set(recipe.get("params") or []) | _RECIPE_VARIABLES
    for output in recipe.get("outputs") or []:
        if output.get("unit") not in units:
            faults.append(f"recipe {recipe_id}.{output.get('name')}: unknown unit {output.get('unit')}")
        try:
            tree = ast.parse(str(output.get("expr") or ""), mode="eval")
        except SyntaxError:
            faults.append(f"recipe {recipe_id}.{output.get('name')}: expression does not parse")
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id not in names and node.id not in {"abs", "min", "max"}:
                faults.append(f"recipe {recipe_id}.{output.get('name')}: unknown name {node.id}")
            if isinstance(node, ast.Constant) and node.value not in _EXPR_CONSTANTS:
                faults.append(f"recipe {recipe_id}.{output.get('name')}: literal {node.value!r}; pass figures as params")
    return faults


def _role_faults(
    role: dict[str, Any],
    policy: dict[str, Any],
    concepts: dict[str, dict[str, Any]],
    dimensions: dict[str, dict[str, Any]],
    bases: set[str],
) -> list[str]:
    faults: list[str] = []
    extra = sorted(set(role) - set(policy.get("role_keys") or []))
    if extra:
        faults.append(f"unexpected role keys {extra}")
    concept = str(role.get("concept") or "")
    if concept not in concepts:
        faults.append(f"unknown concept {concept}")
    raw = role.get("dimension")
    names = raw if isinstance(raw, list) else ([raw] if raw else [])
    allowed = (concepts.get(concept) or {}).get("dimensions_allowed")
    for name in names:
        if name == policy.get("split_dimension_token"):
            continue
        if name not in dimensions:
            faults.append(f"unknown dimension {name}")
        elif allowed is not None and name not in allowed:
            faults.append(f"{concept} is not split by {name}")
    member = role.get("member")
    if member and member != policy.get("largest_member_token"):
        dimension = dimensions.get(str(raw)) if isinstance(raw, str) else None
        if dimension is None or dimension.get("kind") != "closed":
            faults.append(f"member {member} names an open dimension; only closed members may be named")
        elif member not in (dimension.get("members") or []):
            faults.append(f"member {member} is not in {raw}")
    if role.get("bases") and not set(role["bases"]) <= bases:
        faults.append(f"unknown bases {sorted(set(role['bases']) - bases)}")
    return faults
