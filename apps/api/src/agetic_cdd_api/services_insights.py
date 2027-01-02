"""Insight records: conclusions built from facts and recomputed before render.

An insight is a record of class ``insight`` in the record table. Kinds,
recipes, units, grading and the materiality source come from the ontology
bundle; nothing here names a company, an account or a deal figure.

A sentence binds to a fact with ``{{fact:<fact_id>}}`` and to an insight with
``{{in:<insight_id>.<result>}}`` (or ``{{in:<insight_id>}}`` to bind without
printing a value). A token may end in ``|<modifier>`` to choose how it prints,
for example the absolute value or the name of the fact. Rendering recomputes
every bound insight from its input facts, so a changed input changes the
insight and its sentence.
"""

from __future__ import annotations

import ast
import hashlib
import json
import math
import operator
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable, Iterable, Mapping, Optional, Union

from pydantic import BaseModel, Field, field_validator

from agetic_cdd_api.services_ontology import has_phrase, load_ontology, norm, stamp
from agetic_cdd_api.settings import settings

INSIGHT_CLASS = "insight"
INSIGHT_TOKEN_RE = re.compile(r"\{\{in:([A-Za-z0-9_-]+)(?:\.([A-Za-z0-9_]+))?(?:\|([a-z_]+))?\}\}")
FACT_TOKEN_RE = re.compile(r"\{\{fact:([^{}\s|]+)(?:\|([a-z_]+))?\}\}")
# Token names that are not recipe outputs: the materiality multiple and recipe params.
MATERIALITY_RESULT = "materiality_ratio"
PARAM_PREFIX = "param_"
VALUE_MODIFIERS = {"abs", "pts", "pct", "number", "fine"}
WORD_MODIFIERS = {"name", "name_mid", "member", "member_cap", "when", "period"}

FactRow = dict[str, Any]
Facts = Union[Mapping[str, FactRow], Callable[[str], Optional[FactRow]], None]
Formatter = Callable[[Optional[float], str, Optional[str]], str]

_MEMORY: dict[str, dict[str, "Insight"]] = {}


class InsightError(ValueError):
    """The insight cannot be built from its inputs."""


class InsightResult(BaseModel):
    name: str
    value: Optional[float] = None
    unit_type: str
    currency: Optional[str] = None


class InsightMateriality(BaseModel):
    amount: Optional[float] = None
    threshold: Optional[float] = None
    ratio: Optional[float] = None
    material: Optional[bool] = None


class Insight(BaseModel):
    insight_id: str
    deal_id: str
    schedule_id: str
    kind: str
    input_fact_ids: list[str] = Field(default_factory=list)
    recipe_id: str
    params: dict[str, float] = Field(default_factory=dict)
    comparison_id: Optional[str] = None
    results: list[InsightResult] = Field(default_factory=list)
    materiality: InsightMateriality = Field(default_factory=InsightMateriality)
    grade: str
    grade_requested: Optional[str] = None
    finding_ids: list[str] = Field(default_factory=list)
    request_ids: list[str] = Field(default_factory=list)
    source_location_ids: list[str] = Field(default_factory=list)

    @field_validator("kind")
    @classmethod
    def _closed_kind(cls, value: str) -> str:
        if value not in insight_kinds():
            raise ValueError(f"insight kind {value!r} is not one of {sorted(insight_kinds())}")
        return value

    def result(self, name: str) -> Optional[InsightResult]:
        return next((item for item in self.results if item.name == name), None)


@dataclass
class InsightCheck:
    insight_id: str
    faults: list[str] = field(default_factory=list)
    recomputed: Optional[Insight] = None

    @property
    def ok(self) -> bool:
        return not self.faults


@dataclass
class BoundSentence:
    text: str
    fact_ids: list[str] = field(default_factory=list)
    insight_ids: list[str] = field(default_factory=list)
    values: list[tuple[str, Optional[float], str]] = field(default_factory=list)
    faults: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.faults


# ------------------------------------------------------------------ ontology configuration


def insight_kinds() -> dict[str, dict[str, Any]]:
    return {item["id"]: item for item in load_ontology().b.get("insight_kinds") or []}


def insight_recipes() -> dict[str, dict[str, Any]]:
    """Core recipes from the ontology, then recipes added by sector pack files."""
    from agetic_cdd_api.services_comparisons import sector_pack_recipes

    recipes = {item["id"]: item for item in load_ontology().b.get("insight_recipes") or []}
    for item in sector_pack_recipes():
        recipes.setdefault(item["id"], item)
    return recipes


def _policy() -> dict[str, Any]:
    return dict(load_ontology().b.get("insight_policy") or {})


def _tier_order() -> list[str]:
    return [str(item["id"]) for item in load_ontology().b.get("evidence_tiers") or []]


def _schedule_ids() -> set[str]:
    return {str(item["id"]) for item in load_ontology().b.get("schedules") or [] if item.get("id")}


def insight_token(insight_id: str, result: Optional[str] = None) -> str:
    return f"{{{{in:{insight_id}.{result}}}}}" if result else f"{{{{in:{insight_id}}}}}"


def fact_token(fact_id: str) -> str:
    return f"{{{{fact:{fact_id}}}}}"


def insight_id_for(
    deal_id: str,
    schedule_id: str,
    kind: str,
    recipe_id: str,
    input_fact_ids: Iterable[str],
    params: Optional[Mapping[str, float]] = None,
    comparison_id: Optional[str] = None,
) -> str:
    """Same deal, schedule, comparison, kind, recipe, inputs and params give the same id on every build."""
    parts = [deal_id, schedule_id, str(comparison_id or ""), kind, recipe_id, *input_fact_ids]
    parts += [f"{name}={float(params[name])!r}" for name in sorted(params or {})]
    return "ins-" + hashlib.sha1("|".join(parts).encode()).hexdigest()[:12]


# ------------------------------------------------------------------ build and recompute


def build_insight(
    *,
    deal_id: str,
    schedule_id: str,
    kind: str,
    recipe_id: str,
    input_fact_ids: Iterable[str],
    facts: Facts = None,
    materiality_threshold: Optional[float] = None,
    finding_ids: Iterable[str] = (),
    request_ids: Iterable[str] = (),
    grade: Optional[str] = None,
    insight_id: Optional[str] = None,
    params: Optional[Mapping[str, float]] = None,
    comparison_id: Optional[str] = None,
) -> Insight:
    """Run the recipe on the input facts and return the insight record."""
    recipe = insight_recipes().get(recipe_id)
    if recipe is None:
        raise InsightError(f"unknown recipe {recipe_id}")
    if kind not in insight_kinds():
        raise InsightError(f"insight kind {kind!r} is not one of {sorted(insight_kinds())}")
    if kind not in (recipe.get("kinds") or []):
        raise InsightError(f"recipe {recipe_id} does not produce {kind} insights")
    if schedule_id not in _schedule_ids():
        raise InsightError(f"unknown schedule {schedule_id}")
    ids = [str(item) for item in input_fact_ids]
    requests = [str(item) for item in request_ids if item]
    if kind == "ask" and not requests:
        raise InsightError("an ask insight must link the request it raises")

    values = _recipe_params(recipe, params)
    get = _getter(facts)
    rows = _input_rows(recipe, ids, get)
    results = _evaluate(recipe, rows, values)
    cap = _weakest_tier(rows)
    threshold = materiality_threshold if materiality_threshold is not None else deal_materiality(deal_id, facts)
    return Insight(
        insight_id=insight_id or insight_id_for(deal_id, schedule_id, kind, recipe_id, ids, values, comparison_id),
        deal_id=deal_id,
        schedule_id=schedule_id,
        kind=kind,
        input_fact_ids=ids,
        recipe_id=recipe_id,
        params=values,
        comparison_id=comparison_id,
        results=results,
        materiality=_materiality(results, rows, threshold),
        grade=_capped_grade(grade, cap),
        grade_requested=grade,
        finding_ids=[str(item) for item in finding_ids if item],
        request_ids=requests,
        source_location_ids=_inherited_locations(rows, get),
    )


def recompute_insight(insight: Insight, facts: Facts = None) -> InsightCheck:
    """Rebuild the insight from its inputs and report every difference."""
    check = InsightCheck(insight_id=insight.insight_id)
    try:
        fresh = _rebuild(insight, facts)
    except InsightError as exc:
        check.faults.append(f"{insight.insight_id}: not computable: {exc}")
        return check
    check.recomputed = fresh
    tol = _policy().get("recompute_tolerance") or {}
    abs_tol, rel_tol = float(tol.get("abs_tol", 1e-9)), float(tol.get("rel_tol", 1e-9))
    stored = {item.name: item for item in insight.results}
    for item in fresh.results:
        old = stored.pop(item.name, None)
        if old is None:
            check.faults.append(f"{insight.insight_id}: result {item.name} is missing")
        elif (old.unit_type, old.currency) != (item.unit_type, item.currency):
            check.faults.append(f"{insight.insight_id}: result {item.name} unit changed to {item.unit_type}")
        elif not _same_number(old.value, item.value, abs_tol, rel_tol):
            check.faults.append(
                f"{insight.insight_id}: {item.name} is stored as {old.value} but recomputes to {item.value}"
            )
    for name in stored:
        check.faults.append(f"{insight.insight_id}: result {name} is not produced by {insight.recipe_id}")
    if insight.grade != fresh.grade:
        check.faults.append(f"{insight.insight_id}: grade {insight.grade} but inputs support {fresh.grade}")
    if set(insight.source_location_ids) != set(fresh.source_location_ids):
        check.faults.append(f"{insight.insight_id}: source locations differ from the inputs")
    return check


def check_insights(insights: Iterable[Insight], facts: Facts = None) -> list[str]:
    """Recompute every insight; an empty list means all reproduce."""
    faults: list[str] = []
    for insight in insights:
        faults.extend(recompute_insight(insight, facts).faults)
    return faults


def refresh_insights(insights: Iterable[Insight], facts: Facts = None) -> tuple[list[Insight], list[str]]:
    """Rebuild insights from the current facts. Ones that can no longer be computed are returned as faults."""
    fresh: list[Insight] = []
    faults: list[str] = []
    for insight in insights:
        try:
            fresh.append(_rebuild(insight, facts))
        except InsightError as exc:
            faults.append(f"{insight.insight_id}: not computable: {exc}")
    return fresh, faults


def _rebuild(insight: Insight, facts: Facts) -> Insight:
    return build_insight(
        deal_id=insight.deal_id,
        schedule_id=insight.schedule_id,
        kind=insight.kind,
        recipe_id=insight.recipe_id,
        input_fact_ids=insight.input_fact_ids,
        facts=facts,
        materiality_threshold=insight.materiality.threshold,
        finding_ids=insight.finding_ids,
        request_ids=insight.request_ids,
        grade=insight.grade_requested,
        insight_id=insight.insight_id,
        params=insight.params,
        comparison_id=insight.comparison_id,
    )


def deal_materiality(deal_id: str, facts: Facts = None) -> Optional[float]:
    """The deal's own materiality threshold: its FDD-01 fact, else the deal profile."""
    concept = str((_policy().get("materiality") or {}).get("concept_id") or "")
    usable = set(_usable_statuses()) - {"COMPARATIVE"}
    if isinstance(facts, Mapping):
        rows = list(facts.values())
    else:
        from agetic_cdd_api.services_fact_repository import facts_for

        rows = facts_for(deal_id)
    for row in rows:
        if row.get("concept_id") == concept and row.get("status") in usable and row.get("value") is not None:
            return float(row["value"])
    found = None if isinstance(facts, Mapping) else _db_materiality(deal_id, concept)
    if found is not None:
        return found
    extra = rows
    if not isinstance(facts, Mapping) and deal_id:
        try:
            from agetic_cdd_api.services_comparisons import comparison_facts

            extra = comparison_facts(deal_id) or rows
        except Exception:  # noqa: BLE001 - fall back to the facts already loaded
            extra = rows
    return _fallback_materiality(extra, usable)


def store_materiality(deal_id: str, *, adj_ebitda: Optional[float] = None, revenue: Optional[float] = None) -> Optional[float]:
    """Store one materiality fact from the FDD formula on the latest full year or LTM."""
    from agetic_cdd_api.services_comparisons import comparison_facts
    from agetic_cdd_api.services_fact_repository import save_fact
    from agetic_cdd_api.services_fdd_qoe import compute_materiality_m

    policy = _policy().get("materiality") or {}
    concept = str(policy.get("concept_id") or "")
    rows = comparison_facts(deal_id)
    usable = set(_usable_statuses()) - {"COMPARATIVE"}
    periods = [str(item) for item in policy.get("period_preference") or ["FY", "LTM"]]
    ebitda_row = _latest_amount(rows, str(policy.get("fallback_concept_id") or ""), usable, periods)
    revenue_row = _latest_amount(rows, str(policy.get("revenue_concept_id") or ""), usable, periods)
    ebitda = adj_ebitda if adj_ebitda is not None else (None if ebitda_row is None else float(ebitda_row["value"]))
    rev = revenue if revenue is not None else (None if revenue_row is None else float(revenue_row["value"]))
    if not concept or rev is None or rev == 0:
        return None
    pct = float(policy.get("pct_of_ebitda") or policy.get("fallback_pct_of_ebitda"))
    base = 0.0 if ebitda is None or ebitda <= 0 else float(ebitda)
    amount = compute_materiality_m(adj_ebitda=base, revenue=float(rev), materiality_pct=pct)
    source = ebitda_row or revenue_row
    if source is None:
        return amount
    derived = [str(item["fact_id"]) for item in (ebitda_row, revenue_row) if item and item.get("fact_id")]
    locations = list(dict.fromkeys(loc for item in (ebitda_row, revenue_row) if item for loc in (item.get("source_location_ids") or [])))
    currency = str((source.get("currency") or "USD"))
    period_end = str(source.get("period_end") or "")[:10] or None
    _replace_concept_facts(deal_id, concept)
    row = {
        "deal_id": deal_id,
        "concept_id": concept,
        "value": amount,
        "unit_type": "CURRENCY",
        "currency": currency,
        "period_type": "POINT",
        "period_end": period_end,
        "basis": "ACTUAL",
        "dimensions": {},
        "status": "DERIVED",
        "evidence_tier": str(source.get("evidence_tier") or "B"),
        "source_location_ids": locations,
        "derived_from": derived or [str(source["fact_id"])],
        "formula": "FDD materiality on the latest full year or LTM",
        "mapping": {"source": "materiality"},
    }
    try:
        save_fact(row)
    except (ValueError, RuntimeError):
        return amount
    return amount


def _latest_amount(rows, concept: str, usable: set[str], periods: list[str]):
    views = [str(item) for item in (load_ontology().b.get("comparison_policy") or {}).get("total_view_preference") or []]
    views = list(dict.fromkeys([*views, "DILIGENCE", "REPORTED", "MANAGEMENT"]))
    ranked = []
    for row in rows:
        if row.get("concept_id") != concept or row.get("status") not in usable or row.get("value") is None:
            continue
        if row.get("period_type") not in periods:
            continue
        if str(row.get("basis") or "ACTUAL") != "ACTUAL":
            continue
        dims = row.get("dimensions") or {}
        if dims and dims != {"view": dims.get("view")}:
            continue
        ranked.append(row)
    if not ranked:
        return None
    def rank(row):
        dims = row.get("dimensions") or {}
        view = str(dims.get("view") or "")
        view_rank = views.index(view) if view in views else (0 if not dims else len(views) + 1)
        period_rank = periods.index(row.get("period_type")) if row.get("period_type") in periods else 9
        return (str(row.get("period_end") or ""), -period_rank, -view_rank)
    return max(ranked, key=rank)


def _replace_concept_facts(deal_id: str, concept: str, *, mapping_source: str | None = None) -> None:
    from agetic_cdd_api.services_fact_repository import _MEMORY, _forget
    from agetic_cdd_api.settings import settings

    for fact_id, row in list(_MEMORY.items()):
        if str(row.get("deal_id")) != deal_id or str(row.get("concept_id")) != concept:
            continue
        if mapping_source and str((row.get("mapping") or {}).get("source") or "") != mapping_source:
            continue
        _forget(fact_id)
    url = settings.databook_database_url.strip()
    if not url:
        return
    from agetic_cdd_api.services_databook_migrate import psql

    extra = ""
    if mapping_source:
        extra = " AND mapping->>'source' = " + _sql(mapping_source)
    psql(url, "DELETE FROM fact WHERE deal_id = " + _sql(deal_id) + " AND concept_id = " + _sql(concept) + extra + ";")


def _fallback_materiality(rows: list[FactRow], usable: set[str]) -> Optional[float]:
    """The FDD materiality formula when the deal has no stored threshold."""
    from agetic_cdd_api.services_fdd_qoe import compute_materiality_m

    policy = _policy().get("materiality") or {}
    periods = [str(item) for item in policy.get("period_preference") or ["FY", "LTM"]]
    ebitda_row = _latest_amount(rows, str(policy.get("fallback_concept_id") or ""), usable, periods)
    revenue_row = _latest_amount(rows, str(policy.get("revenue_concept_id") or ""), usable, periods)
    if revenue_row is None or not revenue_row.get("value"):
        pct = policy.get("fallback_pct_of_ebitda")
        if ebitda_row is None or pct is None:
            return None
        return abs(float(ebitda_row["value"])) * float(pct)
    ebitda = 0.0 if ebitda_row is None or float(ebitda_row["value"]) <= 0 else float(ebitda_row["value"])
    pct = float(policy.get("pct_of_ebitda") or policy.get("fallback_pct_of_ebitda"))
    return compute_materiality_m(adj_ebitda=ebitda, revenue=float(revenue_row["value"]), materiality_pct=pct)


def _input_rows(recipe: dict[str, Any], ids: list[str], get: Callable[[str], Optional[FactRow]]) -> list[FactRow]:
    roles = list(recipe.get("inputs") or [])
    if len(ids) != len(roles):
        raise InsightError(f"recipe {recipe['id']} needs {len(roles)} inputs ({', '.join(roles)}), got {len(ids)}")
    usable = _usable_statuses()
    rows: list[FactRow] = []
    for fact_id in ids:
        row = get(fact_id)
        if row is None:
            raise InsightError(f"input fact {fact_id} not found")
        if row.get("status") not in usable:
            raise InsightError(f"input fact {fact_id} is {row.get('status')}, not usable")
        if row.get("value") is None:
            raise InsightError(f"input fact {fact_id} has no value")
        rows.append(row)
    return rows


def _usable_statuses() -> list[str]:
    return list(_policy().get("statuses_usable_as_input") or ["SELECTED", "DERIVED"])


def _recipe_params(recipe: dict[str, Any], params: Optional[Mapping[str, float]]) -> dict[str, float]:
    wanted = [str(item) for item in recipe.get("params") or []]
    given = dict(params or {})
    extra = sorted(set(given) - set(wanted))
    if extra:
        raise InsightError(f"recipe {recipe['id']} takes no param {', '.join(extra)}")
    values: dict[str, float] = {}
    for name in wanted:
        value = given.get(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise InsightError(f"recipe {recipe['id']} needs a numeric param {name}")
        values[name] = float(value)
    return values


def _evaluate(recipe: dict[str, Any], rows: list[FactRow], params: Optional[Mapping[str, float]] = None) -> list[InsightResult]:
    roles = list(recipe.get("inputs") or [])
    names: dict[str, float] = {role: float(row["value"]) for role, row in zip(roles, rows)}
    names.update(params or {})
    outputs = list(recipe.get("outputs") or [])
    used = {node.id for item in outputs for node in ast.walk(ast.parse(str(item.get("expr") or "0"), mode="eval")) if isinstance(node, ast.Name)}
    if "years" in used:
        names["years"] = _years_between(rows[0], rows[-1])
    if used & {"months_elapsed", "months_remaining"}:
        names.update(_months_variables(rows))
    results: list[InsightResult] = []
    for output in outputs:
        unit_type, currency = _output_unit(str(output.get("unit") or ""), rows, recipe["id"])
        try:
            value = _eval_expr(str(output["expr"]), names)
        except ZeroDivisionError:
            raise InsightError(f"{recipe['id']}.{output['name']} divides by zero") from None
        if isinstance(value, complex) or math.isnan(value) or math.isinf(value):
            raise InsightError(f"{recipe['id']}.{output['name']} has no real value")
        results.append(InsightResult(name=str(output["name"]), value=float(value), unit_type=unit_type, currency=currency))
    return results


def _output_unit(unit: str, rows: list[FactRow], recipe_id: str) -> tuple[str, Optional[str]]:
    if unit == "FIRST":
        return str(rows[0].get("unit_type") or ""), rows[0].get("currency")
    if unit == "LAST":
        return str(rows[-1].get("unit_type") or ""), rows[-1].get("currency")
    if unit == "RATE":
        if rows[0].get("unit_type") in {"CURRENCY", "CURRENCY_PER_UNIT"}:
            return "CURRENCY_PER_UNIT", rows[0].get("currency")
        return "RATIO", None
    if unit in ("CURRENCY", "CURRENCY_PER_UNIT"):
        return unit, next((row.get("currency") for row in rows if row.get("currency")), None)
    if unit != "INPUT":
        return unit, None
    units = {(str(row.get("unit_type") or ""), row.get("currency")) for row in rows}
    if len(units) != 1:
        raise InsightError(f"{recipe_id} inputs do not share a unit and currency")
    return next(iter(units))


def _months_variables(rows: list[FactRow]) -> dict[str, float]:
    first, last = rows[0].get("months_covered"), rows[-1].get("months_covered")
    if first is None or last is None:
        raise InsightError("inputs carry no months_covered")
    elapsed, remaining = float(first), float(last) - float(first)
    if elapsed <= 0 or remaining <= 0:
        raise InsightError("no months remain between the first and the last input")
    return {"months_elapsed": elapsed, "months_remaining": remaining}


def _years_between(first: FactRow, last: FactRow) -> float:
    start, end = _as_date(first.get("period_end")), _as_date(last.get("period_end"))
    if start and end:
        months = (end.year - start.year) * 12 + (end.month - start.month)
        years = months / 12.0
    elif first.get("fiscal_year") is not None and last.get("fiscal_year") is not None:
        years = float(int(last["fiscal_year"]) - int(first["fiscal_year"]))
    else:
        raise InsightError("inputs carry no period_end or fiscal_year")
    if years <= 0:
        raise InsightError("the last input does not end after the first")
    return years


def _as_date(value: Any) -> Optional[date]:
    if isinstance(value, date):
        return value
    text = str(value or "").strip()[:10]
    try:
        return date.fromisoformat(text) if text else None
    except ValueError:
        return None


_BINARY = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv, ast.Pow: operator.pow}
_UNARY = {ast.USub: operator.neg, ast.UAdd: operator.pos}
_CALLS = {"abs": abs, "min": min, "max": max}


def _eval_expr(expr: str, names: dict[str, float]) -> float:
    def walk(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return walk(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node, ast.Name):
            if node.id not in names:
                raise InsightError(f"unknown name {node.id} in recipe expression")
            return names[node.id]
        if isinstance(node, ast.BinOp) and type(node.op) in _BINARY:
            return _BINARY[type(node.op)](walk(node.left), walk(node.right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY:
            return _UNARY[type(node.op)](walk(node.operand))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _CALLS and not node.keywords:
            return float(_CALLS[node.func.id](*(walk(arg) for arg in node.args)))
        raise InsightError(f"unsupported recipe expression: {expr}")

    return walk(ast.parse(expr, mode="eval"))


def _weakest_tier(rows: list[FactRow]) -> str:
    order = _tier_order()
    if not rows:
        return order[-1]
    rank = [order.index(row["evidence_tier"]) if row.get("evidence_tier") in order else len(order) - 1 for row in rows]
    return order[max(rank)]


def _capped_grade(requested: Optional[str], cap: str) -> str:
    order = _tier_order()
    if requested is None:
        return cap
    if requested not in order:
        raise InsightError(f"grade {requested!r} is not one of {order}")
    return order[max(order.index(requested), order.index(cap))]


def _inherited_locations(rows: list[FactRow], get: Callable[[str], Optional[FactRow]]) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()

    def visit(row: FactRow, depth: int) -> None:
        own = [str(item) for item in row.get("source_location_ids") or []]
        if own or depth > 8:
            found.extend(own)
            return
        for parent_id in row.get("derived_from") or []:
            if parent_id in seen:
                continue
            seen.add(parent_id)
            parent = get(str(parent_id))
            if parent:
                visit(parent, depth + 1)

    for row in rows:
        visit(row, 0)
    return list(dict.fromkeys(found))


def _materiality(results: list[InsightResult], rows: list[FactRow], threshold: Optional[float]) -> InsightMateriality:
    amounts = [abs(item.value) for item in results if item.unit_type == "CURRENCY" and item.value is not None]
    if not amounts:
        amounts = [abs(float(row["value"])) for row in rows if row.get("unit_type") == "CURRENCY"]
    amount = max(amounts) if amounts else None
    if amount is None or not threshold or threshold <= 0:
        return InsightMateriality(amount=amount, threshold=threshold)
    return InsightMateriality(amount=amount, threshold=threshold, ratio=amount / threshold, material=amount >= threshold)


def _same_number(a: Optional[float], b: Optional[float], abs_tol: float, rel_tol: float) -> bool:
    if a is None or b is None:
        return a is b
    return math.isclose(a, b, abs_tol=abs_tol, rel_tol=rel_tol)


# ------------------------------------------------------------------ sentences


def insight_markers(text: str) -> list[str]:
    """Comparative or causal markers in a sentence, from the ontology's insight kinds."""
    plain = norm(FACT_TOKEN_RE.sub(" ", INSIGHT_TOKEN_RE.sub(" ", text or "")))
    found: list[str] = []
    for kind in insight_kinds().values():
        if not kind.get("binds_sentences"):
            continue
        found.extend(marker for marker in kind.get("markers") or [] if has_phrase(plain, norm(marker)))
    return found


def render_sentence(
    template: str,
    insights: Iterable[Insight],
    facts: Facts = None,
    *,
    formatter: Optional[Formatter] = None,
    require_insight_for_comparisons: bool = True,
) -> BoundSentence:
    """Recompute every bound insight, then write the sentence from the recomputed values."""
    from agetic_cdd_api.services_fdd_tokens import assert_no_raw_numeric_literals

    fmt = formatter or format_value
    by_id = {item.insight_id: item for item in insights}
    get = _getter(facts)
    out = BoundSentence(text=template or "")
    fresh: dict[str, Optional[Insight]] = {}

    def shown(value: Optional[float], unit_type: str, currency: Optional[str], modifier: Optional[str]) -> str:
        if not modifier:
            return fmt(value, unit_type, currency)
        if modifier not in VALUE_MODIFIERS:
            out.faults.append(f"unknown modifier {modifier}")
        return format_modified(value, unit_type, currency, modifier, fmt)

    def insight_value(match: re.Match[str]) -> str:
        insight_id, name, modifier = match.group(1), match.group(2), match.group(3)
        out.insight_ids.append(insight_id)
        if insight_id not in fresh:
            stored = by_id.get(insight_id)
            if stored is None:
                out.faults.append(f"unknown insight {insight_id}")
                fresh[insight_id] = None
            else:
                check = recompute_insight(stored, facts)
                out.faults.extend(check.faults)
                fresh[insight_id] = check.recomputed
        current = fresh[insight_id]
        if not name:
            return ""
        if current is None:
            return match.group(0)
        if name == MATERIALITY_RESULT and current.materiality.ratio is not None:
            ratio = current.materiality.ratio
            display = f"{ratio:.1f}x"
            out.values.append((match.group(0), ratio, display))
            return display
        if name.startswith(PARAM_PREFIX) and name[len(PARAM_PREFIX):] in current.params:
            param = name[len(PARAM_PREFIX):]
            unit_type = _param_unit(param)
            currency = next((row.get("currency") for row in (get(fact_id) for fact_id in current.input_fact_ids) if row and row.get("currency")), None) if unit_type == "CURRENCY" else None
            value = current.params[param]
        elif (result := current.result(name)) is not None:
            value, unit_type, currency = result.value, result.unit_type, result.currency
        else:
            out.faults.append(f"insight {insight_id} has no result {name}")
            return match.group(0)
        display = shown(value, unit_type, currency, modifier)
        out.values.append((match.group(0), value, display))
        return display

    def fact_value(match: re.Match[str]) -> str:
        fact_id, modifier = match.group(1), match.group(2)
        out.fact_ids.append(fact_id)
        row = get(fact_id)
        if row is None or row.get("status") not in _usable_statuses():
            out.faults.append(f"fact {fact_id} is not a usable fact")
            return match.group(0)
        value = None if row.get("value") is None else float(row["value"])
        if modifier in WORD_MODIFIERS:
            from agetic_cdd_api.services_composer import fact_words

            return fact_words(row, modifier)
        display = shown(value, str(row.get("unit_type") or ""), row.get("currency"), modifier)
        out.values.append((match.group(0), value, display))
        return display

    text = INSIGHT_TOKEN_RE.sub(insight_value, out.text)
    text = FACT_TOKEN_RE.sub(fact_value, text)
    out.text = " ".join(text.split())
    out.insight_ids = list(dict.fromkeys(out.insight_ids))
    out.fact_ids = list(dict.fromkeys(out.fact_ids))

    bare = FACT_TOKEN_RE.sub(" ", INSIGHT_TOKEN_RE.sub(" ", template or ""))
    literals = assert_no_raw_numeric_literals(bare)
    if literals:
        out.faults.append("numbers without a fact or insight binding: " + ", ".join(literals[:6]))
    if require_insight_for_comparisons and not out.insight_ids:
        markers = insight_markers(template)
        if markers:
            out.faults.append("comparative or causal sentence without an insight: " + ", ".join(markers[:4]))
    return out


def verify_rendered(
    rendered: str,
    template: str,
    insights: Iterable[Insight],
    facts: Facts = None,
    *,
    formatter: Optional[Formatter] = None,
) -> list[str]:
    """Check that a rendered sentence is what its bindings recompute to now."""
    bound = render_sentence(template, insights, facts, formatter=formatter)
    faults = list(bound.faults)
    if " ".join((rendered or "").split()) != bound.text:
        faults.append(f"rendered sentence differs from recomputation: {bound.text!r}")
    return faults


def format_modified(
    value: Optional[float],
    unit_type: str,
    currency: Optional[str],
    modifier: str,
    formatter: Optional[Formatter] = None,
) -> str:
    """A value under a token modifier: magnitude, points, percent, bare number or one more decimal."""
    fmt = formatter or format_value
    if value is None:
        return fmt(value, unit_type, currency)
    if modifier == "abs":
        return fmt(abs(value), unit_type, currency)
    if modifier == "pts":
        return f"{abs(value) * 100:.1f} points"
    if modifier == "pct":
        return f"{value * 100:.1f}%"
    if modifier == "number":
        return f"{value:,.1f}".removesuffix(".0")
    if modifier == "fine":
        return format_value(value, unit_type, currency, extra=1)
    return fmt(value, unit_type, currency)


def _param_unit(name: str) -> str:
    if name in {"term_years"}:
        return "YEARS"
    if name in {"monthly_rent"}:
        return "CURRENCY"
    if name in {"exception_count", "notice_days", "dilution", "tied", "periods"}:
        return "COUNT"
    return "PERCENT"


def format_value(value: Optional[float], unit_type: str, currency: Optional[str] = None, *, extra: int = 0) -> str:
    if value is None:
        return "n/a"
    if unit_type == "PERCENT":
        return f"{value * 100:.{1 + extra}f}%"
    if unit_type in {"RATIO", "MULTIPLE"}:
        return f"{value:.{2 + extra}f}x"
    if unit_type == "YEARS":
        return f"{value:g} years"
    if unit_type == "COUNT":
        return f"{value:,.{extra}f}"
    if unit_type == "CURRENCY_PER_UNIT" and currency:
        return f"{'-' if value < 0 else ''}{currency} {abs(value):,.{2 + extra}f}"
    if unit_type == "CURRENCY":
        sign = "-" if value < 0 else ""
        prefix = f"{currency} " if currency else ""
        size = abs(value)
        for limit, suffix in ((1e9, "bn"), (1e6, "m"), (1e3, "k")):
            if size >= limit:
                return f"{sign}{prefix}{size / limit:,.{1 + extra}f}{suffix}"
        return f"{sign}{prefix}{size:,.{extra}f}"
    return f"{value:,.{2 + extra}f}"


# ------------------------------------------------------------------ record table


def store_insights(deal_id: str, insights: Iterable[Insight], *, replace: bool = True) -> list[Insight]:
    """Store insights for one deal; with replace, earlier insights not in the set are removed."""
    rows = list(insights)
    for item in rows:
        if item.deal_id != deal_id:
            raise InsightError(f"insight {item.insight_id} belongs to {item.deal_id}, not {deal_id}")
    bucket = {} if replace else dict(_MEMORY.get(deal_id) or {})
    bucket.update({item.insight_id: item for item in rows})
    _MEMORY[deal_id] = bucket
    url = settings.databook_database_url.strip()
    if url and _deal_exists(url, deal_id):
        from agetic_cdd_api.services_databook_migrate import psql

        script = ""
        if replace:
            script += f"DELETE FROM record WHERE deal_id = {_sql(deal_id)} AND record_class = '{INSIGHT_CLASS}'; "
        script += " ".join(_insert_sql(item) for item in rows)
        if script:
            result = psql(url, script)
            if result.returncode != 0:
                raise RuntimeError(result.stderr.strip() or "insight write failed")
    return rows


def load_insights(deal_id: str) -> list[Insight]:
    url = settings.databook_database_url.strip()
    if url and _deal_exists(url, deal_id):
        from agetic_cdd_api.services_databook_migrate import psql

        result = psql(
            url,
            "SELECT coalesce(json_agg(fields ORDER BY record_id), '[]'::json)::text FROM record "
            f"WHERE deal_id = {_sql(deal_id)} AND record_class = '{INSIGHT_CLASS}';",
        )
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or "insight read failed")
        return [Insight.model_validate(item) for item in _json_list(result.stdout)]
    return list((_MEMORY.get(deal_id) or {}).values())


def _insert_sql(item: Insight) -> str:
    row = stamp({"record_id": item.insight_id})
    return (
        "INSERT INTO record (record_id, deal_id, ontology_version, record_class, fields, source_location_ids, evidence_tier, status) "
        f"VALUES ({_sql(item.insight_id)}, {_sql(item.deal_id)}, {_sql(row['ontology_version'])}, '{INSIGHT_CLASS}', "
        f"{_sql(item.model_dump_json())}::jsonb, {_array(item.source_location_ids)}, {_sql(item.grade)}, 'CHECKED') "
        "ON CONFLICT (record_id) DO UPDATE SET fields = EXCLUDED.fields, ontology_version = EXCLUDED.ontology_version, "
        "source_location_ids = EXCLUDED.source_location_ids, evidence_tier = EXCLUDED.evidence_tier, status = EXCLUDED.status;"
    )


# ------------------------------------------------------------------ fact access


def _getter(facts: Facts) -> Callable[[str], Optional[FactRow]]:
    if facts is None:
        return repository_fact
    if isinstance(facts, Mapping):
        return lambda fact_id: facts.get(fact_id)
    return facts


def repository_fact(fact_id: str) -> Optional[FactRow]:
    """A fact from the repository, else from the databook database."""
    from agetic_cdd_api.services_fact_repository import get_fact

    row = get_fact(fact_id)
    if row is not None:
        return row
    url = settings.databook_database_url.strip()
    if not url:
        return None
    from agetic_cdd_api.services_databook_migrate import psql

    result = psql(
        url,
        "SELECT coalesce(json_agg(row_to_json(f)), '[]'::json)::text FROM fact f "
        f"WHERE f.fact_id = {_sql(fact_id)};",
    )
    if result.returncode != 0:
        return None
    rows = _json_list(result.stdout)
    return rows[0] if rows else None


def _db_materiality(deal_id: str, concept: str) -> Optional[float]:
    url = settings.databook_database_url.strip()
    if not url or not deal_id:
        return None
    from agetic_cdd_api.services_databook_migrate import psql

    usable = ", ".join(_sql(item) for item in _usable_statuses() if item != "COMPARATIVE")
    result = psql(
        url,
        "SELECT coalesce(json_agg(x), '[]'::json)::text FROM ("
        f"SELECT value FROM fact WHERE deal_id = {_sql(deal_id)} AND concept_id = {_sql(concept)} "
        f"AND status IN ({usable}) AND value IS NOT NULL "
        f"UNION ALL SELECT materiality FROM deal WHERE deal_id = {_sql(deal_id)} AND materiality IS NOT NULL"
        ") x;",
    )
    if result.returncode != 0:
        return None
    for row in _json_list(result.stdout):
        if isinstance(row, dict) and row.get("value") is not None:
            return float(row["value"])
    return None


def _deal_exists(url: str, deal_id: str) -> bool:
    from agetic_cdd_api.services_databook_migrate import psql

    result = psql(url, f"SELECT deal_id FROM deal WHERE deal_id = {_sql(deal_id)}")
    return result.returncode == 0 and deal_id in result.stdout


def _json_list(stdout: str) -> list[Any]:
    start, end = stdout.find("["), stdout.rfind("]")
    if start < 0 or end < start:
        return []
    payload = json.loads(stdout[start:end + 1])
    return payload if isinstance(payload, list) else []


def _array(values: list[str]) -> str:
    if not values:
        return "ARRAY[]::text[]"
    return "ARRAY[" + ", ".join(_sql(item) for item in values) + "]::text[]"


def _sql(value: object) -> str:
    return "'" + str(value).replace("'", "''") + "'"
