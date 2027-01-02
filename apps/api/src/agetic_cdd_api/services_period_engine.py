"""Calculation and period engine.

`run_calculations`, `derive_periods`, and `compare_with_source` are copied
from the reference implementation. Totals, ratios, FY, YTD, and LTM come from
stored lines. The period type comes from the months covered and the confirmed
fiscal year end. A source total that differs from the derived total is stored
on reconciliation with a reason.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import math
import re
from collections import defaultdict
from typing import Any

from agetic_cdd_api.services_fact_repository import Fact, dkey, get_fact, save_fact
from agetic_cdd_api.services_ontology import Ontology, load_ontology, norm
from agetic_cdd_api.services_statement_reader import _BS_STATEMENT_TOTALS, fiscal_year

logger = logging.getLogger(__name__)

TERM = re.compile(r"(policy:\w+\s+)?([a-z]+(?:\.[a-z0-9_]+)+)(\[[^\]]+\])?(\?)?")

def _sel(sel):
    return {} if not sel else dict(kv.split("=") for kv in sel.strip("[]").split(","))

def run_calculations(facts, onto: Ontology, policy, period_types):
    """Executes the ontology's calculation linkbase per period. Returns DERIVED facts."""
    calc_policy = dict((onto.b.get("calculation_policy") or {}))
    stored = _prefer_actual([f for f in facts if f.status in ("SELECTED", "DERIVED") and f.value is not None])
    by_end = defaultdict(list)
    for f in stored:
        by_end[f.period_end].append(f)
    ends_for_type = defaultdict(set)
    for f in stored:
        if f.period_type in period_types:
            ends_for_type[f.period_type].add(f.period_end)
    # Instant calculations still run at a duration period end when the stock is dated there.
    if "AS_AT" in period_types:
        for f in stored:
            if f.period_type in set(calc_policy.get("duration_period_types") or ["FY", "YTD", "LTM", "FM"]):
                ends_for_type["AS_AT"].add(f.period_end)
    out = []
    for pt in _period_order(period_types):
        for pe in sorted(end for end in ends_for_type.get(pt, ()) if end):
            fs = [f for f in by_end[pe] if f.period_type == pt]
            pool = by_end[pe]
            pool_index = _index_pool(pool)
            have = {}
            for f in fs:
                key = (f.concept_id, dkey(f.dimensions))
                current = have.get(key)
                if current is None or _basis_rank(f) < _basis_rank(current):
                    have[key] = f
            lines = [f for f in fs if f.status == "SELECTED"]

            def emit(cid, dims, val, src, formula, calc_id, *, period_type=pt, period_end=pe, have=have):
                if cid not in onto.concepts:
                    return None
                c = onto.concepts[cid]
                s0 = src[0] if src else None
                tier = max((x.evidence_tier for x in src), default="B")
                months = _months_for_period(period_type, src)
                if months is None and period_type in {"FY", "YTD"}:
                    return None
                locations = _inherit_locations(src)
                calc_basis = next((x.basis for x in src if x.basis), "ACTUAL")
                if src and all(x.basis == src[0].basis for x in src):
                    calc_basis = src[0].basis
                f = Fact(
                    cid, val, c["unit_type"], period_type, s0.period_start if s0 else None, period_end, months,
                    calc_basis, dims, None, tier, locations, status="DERIVED",
                    currency=next((x.currency for x in src if x.currency), None) if c["unit_type"] == "CURRENCY" else None,
                    derived_from=[x.fact_id for x in src],
                    formula=f"{calc_id}: {formula}", mapping=dict(calculation=calc_id),
                )
                have[(cid, dkey(dims))] = f
                out.append(f)
                return f

            def lookup(cid, dims, selector, *, period_type=pt, period_end=pe, have=have, pool=pool, pool_index=pool_index):
                return _lookup_input(
                    cid, dims, selector, period_type, period_end, have, pool, onto, calc_policy, pool_index=pool_index
                )

            for k in onto.calcs:
                if pt not in k["period_types"]:
                    continue
                expr, target = k["expr"], k["target"]
                special = re.fullmatch(r"(GROWTH|CAGR|AVERAGE_LTM)\(([\w.]+)\)", expr)
                if special:
                    _emit_special(special.group(1), special.group(2), pt, pe, stored, have, emit, k)
                    continue
                if expr == "ROLLUP(*)":
                    grp = defaultdict(list)
                    for f in fs:
                        if f.basis not in {"ACTUAL", "FORECAST", "BUDGET", "MGMT_CASE", "ADJUSTED", "PRO_FORMA"}:
                            continue
                        if _cashflow_line_on_balance_sheet(f):
                            continue
                        dim = onto.concepts[f.concept_id].get("split_dimension", "line")
                        if dim in f.dimensions or "line" in f.dimensions:
                            rest = {a: b for a, b in f.dimensions.items() if a not in (dim, "line")}
                            grp[(f.concept_id, f.basis, dkey(rest))].append(f)
                    for (cid, basis, rest), mem in grp.items():
                        existing = have.get((cid, rest))
                        if existing is None or existing.basis != basis:
                            emit(
                                cid, dict(rest),
                                sum(_split_member_sign(m, cid, onto) * m.value for m in mem),
                                mem, f"sum of {len(mem)} split-dimension members", k["id"],
                            )
                    continue
                matched = re.fullmatch(r"([a-z0-9_.]+)(\[[^\]]+\])?", target)
                if not matched:
                    continue
                tcid, tsel = matched.groups()
                views = [None]
                if tsel and "=*" in tsel:
                    found = TERM.search(expr)
                    num = found.group(2) if found else tcid
                    views = sorted({dict(d).get("view") for (cid, d) in have if cid == num and dict(d).get("view")})
                for v in views:
                    tdims = {a: (v if b == "*" else b) for a, b in _sel(tsel).items()}
                    if (tcid, dkey(tdims)) in have:
                        continue
                    m = re.fullmatch(r"(CLASSIFIED|CHILDREN)\(([\w.]+)\)", expr)
                    if m and m.group(1) == "CLASSIFIED":
                        allowed = onto.composition(tcid)
                        src = []
                        for f in lines:
                            if f.mapping.get("classification") != m.group(2) or f.concept_id == tcid:
                                continue
                            if _cashflow_line_on_balance_sheet(f):
                                continue
                            if dkey(f.dimensions) != dkey(tdims):
                                if dkey(tdims) != () or not f.dimensions:
                                    continue
                                if any(other.concept_id == f.concept_id and not other.dimensions for other in lines):
                                    continue
                            # Statement totals and equity can inherit a section class; they do not roll into that section.
                            # Component subtotals such as gross PPE and accumulated depreciation still do.
                            if f.concept_id in _BS_STATEMENT_TOTALS and f.concept_id not in allowed:
                                continue
                            src.append(f)
                        if tcid == "fin.bs.non_current_assets":
                            src = _with_derived_ppe_gross(src, have, tdims, lines)
                        src = _without_lines_inside_selected_subtotals(src, onto)
                        if not src:
                            continue
                        sgn = lambda f: (-1 if onto.concepts[f.concept_id].get("contra_of") else 1) * (
                            onto.concepts[f.concept_id].get("weight", 1) if not onto.concepts[f.concept_id].get("signed") else 1
                        )
                        emit(
                            tcid, tdims, sum(sgn(f) * f.value for f in src), src,
                            f"signed sum of lines classified {m.group(2)} by the source", k["id"],
                        )
                        continue
                    if m and m.group(1) == "CHILDREN":
                        src = [have[(ch, ())] for ch in onto.children.get(m.group(2), []) if (ch, ()) in have]
                        if not src:
                            continue
                        emit(
                            tcid, tdims,
                            sum(onto.concepts[f.concept_id].get("weight", 1) * f.value for f in src),
                            src, f"sum of child concepts of {m.group(2)}", k["id"],
                        )
                        continue
                    value, src = _eval_calc(expr, lookup, policy, v)
                    if value is None or not src:
                        continue
                    emit(tcid, tdims, value, src, expr.replace("*", v or ""), k["id"])
    return out


def _period_order(period_types):
    """Monthly and instant calculations run before the periods that roll them up."""
    rank = {"FM": 0, "AS_AT": 1, "FY": 2, "YTD": 3, "LTM": 4}
    return sorted(period_types, key=lambda period: rank.get(period, 9))


def _printed_ppe_net_includes_other_assets(fact, facts, amount_index=None) -> bool:
    """True when printed PPE net does not equal PPE cost less accumulated depreciation."""
    gross = _period_amount(facts, "fin.bs.ppe_gross", fact, amount_index)
    accum = _period_amount(facts, "fin.bs.accumulated_depreciation", fact, amount_index)
    if gross is None or accum is None or fact.value is None:
        return False
    expected = float(gross) - float(accum)
    tol = max(1.0, 0.0001 * abs(float(fact.value)))
    return abs(float(fact.value) - expected) > tol


def _amount_index(facts) -> dict[tuple, list]:
    grouped: dict[tuple, list] = defaultdict(list)
    for fact in facts:
        if fact.value is None or fact.status not in {"SELECTED", "DERIVED", "COMPARATIVE"}:
            continue
        if fact.reason_code == "DUPLICATE":
            continue
        grouped[(fact.concept_id, fact.period_end, fact.basis)].append(fact)
    return grouped


def _period_amount(facts, concept_id: str, like, amount_index=None) -> float | None:
    if amount_index is None:
        rows = [
            fact for fact in facts
            if fact.concept_id == concept_id
            and fact.period_end == like.period_end
            and fact.basis == like.basis
            and fact.value is not None
            and fact.status in {"SELECTED", "DERIVED", "COMPARATIVE"}
            and fact.reason_code != "DUPLICATE"
        ]
    else:
        rows = list(amount_index.get((concept_id, like.period_end, like.basis), ()))
    undimensioned = [fact for fact in rows if not fact.dimensions and fact.status in {"SELECTED", "DERIVED"}]
    if undimensioned:
        return float(undimensioned[0].value)
    dimensioned = [fact for fact in rows if fact.dimensions and fact.status == "SELECTED"]
    if dimensioned and not any(not fact.dimensions for fact in rows if fact.status == "SELECTED"):
        return float(sum(fact.value for fact in dimensioned))
    comparative = [fact for fact in rows if not fact.dimensions]
    if len(comparative) == 1:
        return float(comparative[0].value)
    return None


def _with_derived_ppe_gross(src, have, tdims, lines):
    """Use the gross PPE rollup when the printed net total is not the canonical PPE net."""
    wanted = dkey(tdims)
    if any(fact.concept_id == "fin.bs.ppe_net" and dkey(fact.dimensions) == wanted for fact in lines):
        return src
    # Dimensioned PPE cost lines already in the classified sum are the gross rollup.
    if any(fact.concept_id == "fin.bs.ppe_gross" for fact in src):
        return src
    gross = have.get(("fin.bs.ppe_gross", wanted))
    if gross is None or gross.value is None:
        return src
    return [*src, gross]


def _without_lines_inside_selected_subtotals(lines, onto: Ontology):
    """A selected printed subtotal already includes the lines inside its source range."""
    covers = []
    concepts = []
    for fact in lines:
        mapping = fact.mapping or {}
        span = mapping.get("covers_rows")
        if isinstance(span, (list, tuple)) and len(span) == 2:
            covers.append((fact.doc_id, mapping.get("sheet_or_page"), int(span[0]), int(span[1]), fact))
        if onto.concepts.get(fact.concept_id, {}).get("concept_class") == "subtotal" or mapping.get("row_kind") in {"SUM", "ARITH"}:
            concepts.append(fact)
    kept = []
    for fact in lines:
        mapping = fact.mapping or {}
        row = mapping.get("row")
        inside = False
        if row is not None:
            for doc_id, sheet, lo, hi, total in covers:
                if fact is total:
                    continue
                if fact.doc_id == doc_id and mapping.get("sheet_or_page") == sheet and lo <= int(row) <= hi:
                    inside = True
                    break
        if not inside:
            for total in concepts:
                if fact is total or fact.concept_id == total.concept_id:
                    continue
                if fact.concept_id in onto.composition(total.concept_id):
                    inside = True
                    break
        if not inside:
            kept.append(fact)
    return kept


def _inherit_locations(src) -> list:
    seen = []
    for fact in src:
        for loc in fact.source_location_ids or []:
            if loc not in seen:
                seen.append(loc)
    return seen


def _index_pool(pool):
    index: dict[tuple, list] = defaultdict(list)
    for fact in pool:
        index[(fact.concept_id, fact.period_type, dkey(fact.dimensions))].append(fact)
    return index


def _lookup_input(cid, dims, selector, period_type, period_end, have, pool, onto, calc_policy, *, rent_fallback=True, pool_index=None):
    wanted_period = selector.get("period")
    view = selector.get("view")
    rest = {k: v for k, v in selector.items() if k not in {"period", "view"}}
    dims = {**rest, **dims}
    if view:
        dims = {**dims, "view": view}
    index = pool_index if pool_index is not None else _index_pool(pool)

    def pick(rows, period):
        chosen = list(index.get((cid, period, dkey(dims)), ()))
        if not chosen and (view or not dims):
            for fallback in calc_policy.get("view_fallback") or []:
                alt = {**{k: v for k, v in dims.items() if k != "view"}, "view": fallback}
                chosen = list(index.get((cid, period, dkey(alt)), ()))
                if chosen:
                    break
            if not chosen and not dims:
                chosen = list(index.get((cid, period, ()), ()))
        return chosen[0] if chosen else None

    def duration_alts(wanted):
        alts = list(calc_policy.get("pair_duration") or [])
        # A days formula already asks for LTM and multiplies by 365. A month or YTD flow would overstate the days.
        if wanted == "LTM":
            return [period for period in alts if period in {"LTM", "FY"}]
        return alts

    if wanted_period:
        hit = pick(pool, wanted_period)
        if hit:
            return hit
        if wanted_period in set(calc_policy.get("duration_period_types") or []):
            for alt in duration_alts(wanted_period):
                hit = pick(pool, alt)
                if hit:
                    return hit
        return None
    hit = have.get((cid, dkey(dims)))
    if hit:
        return hit
    if not dims:
        hit = have.get((cid, ()))
        if hit:
            return hit
    nature = (onto.concepts.get(cid) or {}).get("period_nature")
    if period_type in set(calc_policy.get("instant_period_types") or ["AS_AT"]) and nature == "duration":
        for alt in calc_policy.get("pair_duration") or []:
            hit = pick(pool, alt)
            if hit:
                return hit
    if period_type in set(calc_policy.get("duration_period_types") or []) and nature == "instant":
        hit = pick(pool, "AS_AT")
        if hit:
            return hit
    if rent_fallback and cid in set(calc_policy.get("rent_fallback") or []):
        for alt in calc_policy.get("rent_fallback") or []:
            if alt == cid:
                continue
            hit = _lookup_input(alt, {}, {}, period_type, period_end, have, pool, onto, calc_policy, rent_fallback=False, pool_index=index)
            if hit:
                return hit
    if view or not dims:
        hit = pick(pool, period_type)
        if hit:
            return hit
    return None


def _eval_calc(expr, lookup, policy, view):
    tokens = _tokenize(expr)
    if not tokens:
        return None, []
    pos = 0
    src: list = []
    missing = False

    def peek():
        return tokens[pos] if pos < len(tokens) else None

    def take():
        nonlocal pos
        tok = tokens[pos]
        pos += 1
        return tok

    def parse_expr():
        value = parse_term()
        while peek() in {"+", "-"}:
            op = take()
            rhs = parse_term()
            if value is None or rhs is None:
                value = None
            else:
                value = value + rhs if op == "+" else value - rhs
        return value

    def parse_term():
        value = parse_factor()
        while peek() in {"*", "/"}:
            op = take()
            rhs = parse_factor()
            if value is None or rhs is None or (op == "/" and rhs == 0):
                value = None
            else:
                value = value * rhs if op == "*" else value / rhs
        return value

    def parse_factor():
        nonlocal missing
        tok = peek()
        if tok == "(":
            take()
            value = parse_expr()
            if peek() == ")":
                take()
            return value
        if tok == "-":
            take()
            value = parse_factor()
            return None if value is None else -value
        if tok is None:
            missing = True
            return None
        take()
        if re.fullmatch(r"\d+(?:\.\d+)?", tok):
            return float(tok)
        policy_name = None
        text = tok
        if text.startswith("policy:"):
            policy_name, _, text = text.partition(" ")
            policy_name = policy_name.split(":", 1)[1]
        optional = text.endswith("?")
        if optional:
            text = text[:-1]
        matched = re.fullmatch(r"([a-z]+(?:\.[a-z0-9_]+)+)(\[[^\]]+\])?", text)
        if not matched:
            missing = True
            return None
        cid, sel = matched.groups()
        selector = _sel(sel)
        if selector.get("view") == "*":
            selector["view"] = view
        if policy_name and not policy.get(policy_name):
            return 0.0 if optional or True else None
        fact = lookup(cid, {k: v for k, v in selector.items() if k != "period"}, selector)
        if fact is None:
            if optional or policy_name:
                return 0.0
            missing = True
            return None
        src.append(fact)
        return float(fact.value)

    value = parse_expr()
    if missing or value is None:
        return None, []
    return value, src


def _tokenize(expr: str) -> list[str]:
    text = expr.strip()
    tokens = []
    i = 0
    while i < len(text):
        if text[i].isspace():
            i += 1
            continue
        if text[i] in "+-*/()":
            tokens.append(text[i]); i += 1; continue
        if text.startswith("policy:", i):
            j = i
            while j < len(text) and text[j] not in "+-*/()":
                j += 1
            tokens.append(text[i:j].strip())
            i = j
            continue
        j = i
        while j < len(text) and text[j] not in "+-*/() \t":
            j += 1
        tokens.append(text[i:j])
        i = j
    return tokens


def _emit_special(kind, concept, period_type, period_end, stored, have, emit, calc):
    if (calc["target"], ()) in have:
        return
    rows = [
        f for f in stored
        if f.concept_id == concept and f.value is not None and f.status in ("SELECTED", "DERIVED") and not f.dimensions
    ]
    if kind == "GROWTH" and period_type == "FY":
        current = next((f for f in rows if f.period_type == "FY" and f.period_end == period_end), None)
        prior_ends = sorted({f.period_end for f in rows if f.period_type == "FY" and f.period_end and f.period_end < period_end})
        prior = next((f for f in rows if f.period_type == "FY" and prior_ends and f.period_end == prior_ends[-1]), None)
        if current and prior and prior.value:
            emit(calc["target"], {}, current.value / prior.value - 1, [prior, current], calc["expr"], calc["id"])
        return
    if kind == "CAGR" and period_type == "FY":
        fy = sorted((f for f in rows if f.period_type == "FY" and f.period_end), key=lambda f: f.period_end)
        if len(fy) < 2 or not fy[0].value or fy[-1].period_end != period_end:
            return
        years = (dt.date.fromisoformat(fy[-1].period_end) - dt.date.fromisoformat(fy[0].period_end)).days / 365.25
        if years < 0.5 or fy[0].value <= 0 or fy[-1].value <= 0:
            return
        try:
            value = (fy[-1].value / fy[0].value) ** (1 / years) - 1
        except OverflowError:
            return
        if not math.isfinite(value):
            return
        emit(calc["target"], {}, value, [fy[0], fy[-1]], calc["expr"], calc["id"])
        return
    if kind == "AVERAGE_LTM" and period_type == "LTM":
        stocks = sorted(
            (f for f in stored if f.concept_id == concept and f.period_type == "AS_AT" and f.period_end and f.period_end <= period_end and not f.dimensions),
            key=lambda f: f.period_end,
        )[-12:]
        if len(stocks) == 12:
            emit(calc["target"], {}, sum(f.value for f in stocks) / 12, stocks, calc["expr"], calc["id"])

def _trailing_months(latest_actual: dt.date, count: int) -> list[str]:
    """Month-end dates for the count months ending on the latest actual month."""
    ends = []
    year, month = latest_actual.year, latest_actual.month
    for _ in range(count):
        ends.append(dt.date(year, month, 1).isoformat())
        month -= 1
        if month == 0:
            month = 12
            year -= 1
    ends.reverse()
    # Month ends, not the first of the month.
    fixed = []
    for start in ends:
        day = dt.date.fromisoformat(start)
        nxt = dt.date(day.year + (day.month == 12), 1 if day.month == 12 else day.month + 1, 1)
        fixed.append((nxt - dt.timedelta(days=1)).isoformat())
    return fixed


def _refresh_period_rollups(facts, onto: Ontology, latest_actual: dt.date, fye_month: int, policy: dict):
    """Rebuild FY, YTD and LTM after the monthly calculations have settled."""
    kept = [
        fact for fact in facts
        if not (
            fact.status == "DERIVED"
            and fact.period_type in {"FY", "YTD", "LTM"}
            and "monthly facts" in str(fact.formula or "")
        )
    ]
    kept += derive_periods(kept, onto, latest_actual, fye_month)
    kept += run_calculations(kept, onto, policy, {"FY", "YTD", "LTM", "AS_AT"})
    return kept


def _recompute_after_selection(facts, onto: Ontology, latest_actual: dt.date, fye_month: int, policy: dict):
    """Rebuild derived periods and calculations after the selected lines have settled."""
    kept = [
        fact for fact in facts
        if not (
            fact.status == "DERIVED"
            and (
                "monthly facts" in str(fact.formula or "")
                or str(fact.formula or "").startswith("CALC-")
            )
        )
    ]
    # Monthly rollups must exist before the annual periods are summed from them.
    kept += run_calculations(kept, onto, policy, {"FM", "AS_AT"})
    kept += derive_periods(kept, onto, latest_actual, fye_month)
    kept += run_calculations(kept, onto, policy, {"FY", "YTD", "LTM", "AS_AT"})
    return kept


def derive_periods(facts, onto: Ontology, latest_actual: dt.date, fye_month: int = 12):
    fm = defaultdict(dict)
    plan_bases = {"BUDGET", "FORECAST", "MGMT_CASE"}
    for f in facts:
        if f.period_type == "FM" and f.basis in {"ACTUAL", *plan_bases} and f.status in ("SELECTED", "DERIVED") and f.value is not None and onto.concepts[f.concept_id].get("aggregation", "sum") in ("sum", "first", "last"):
            key = (f.concept_id, dkey(f.dimensions), f.unit_type, f.currency, f.basis)
            current = fm[key].get(f.period_end)
            if current is None or (f.status == "SELECTED" and current.status != "SELECTED"):
                fm[key][f.period_end] = f
    out, la = [], latest_actual.isoformat()
    for (cid, dims, unit, cur, basis), by_end in fm.items():
        ends = sorted(by_end)
        agg = onto.concepts[cid].get("aggregation", "sum")
        def mk(ptype, sel, pstart, basis=basis):
            fs = [by_end[e] for e in sel]
            v = sum(f.value for f in fs) if agg == "sum" else (fs[0].value if agg == "first" else fs[-1].value)
            out.append(Fact(cid, v, unit, ptype, pstart, sel[-1], len(sel), basis, dict(dims), None, max(f.evidence_tier for f in fs), _inherit_locations(fs), status="DERIVED", currency=cur,
                            derived_from=[f.fact_id for f in fs], formula=(f"sum of {len(sel)} monthly facts" if agg == "sum" else f"{agg} of {len(sel)} monthly facts")))
        fy = lambda e: fiscal_year(dt.date.fromisoformat(e), fye_month)
        ytd_n = (latest_actual.month - fye_month - 1) % 12 + 1          # months from fiscal-year start to the latest actual month
        for y in sorted({fy(e) for e in ends}):
            sel = [e for e in ends if fy(e) == y and (basis in plan_bases or e <= la)]
            if len(sel) == 12:
                mk("FY", sel, sel[0][:8] + "01")
            elif (
                basis == "ACTUAL"
                and sel
                and sel[-1] == la
                and len(sel) == ytd_n
                and 1 <= len(sel) <= 11
            ):
                # YTD must be a partial year (1–11 months); full year is FY above.
                mk("YTD", sel, sel[0][:8] + "01")
        if basis == "ACTUAL":
            prior = [e for e in ends if fy(e) == fiscal_year(latest_actual, fye_month) - 1][:ytd_n]
            if 1 <= ytd_n <= 11 and len(prior) == ytd_n:
                mk("YTD", prior, prior[0][:8] + "01")
            last12 = _trailing_months(latest_actual, 12)
            if last12 and all(end in by_end for end in last12):
                mk("LTM", last12, last12[0][:8] + "01")
    return out

def _prefer_actual(facts):
    actual = {
        (f.concept_id, f.period_type, f.period_end, dkey(f.dimensions))
        for f in facts
        if f.basis == "ACTUAL"
    }
    return [
        f for f in facts
        if f.basis == "ACTUAL" or (f.concept_id, f.period_type, f.period_end, dkey(f.dimensions)) not in actual
    ]


def _basis_rank(fact) -> int:
    """Lower is better. Reported actuals beat adjusted and pro-forma presentations."""
    order = {"ACTUAL": 0, "ADJUSTED": 1, "PRO_FORMA": 2, "FORECAST": 3}
    return order.get(str(getattr(fact, "basis", "") or "ACTUAL"), 4)


def index_of(facts, statuses=("SELECTED", "DERIVED")):
    chosen = {}
    for fact in facts:
        if fact.status not in statuses or fact.value is None:
            continue
        key = (fact.concept_id, fact.period_type, fact.period_end, dkey(fact.dimensions))
        current = chosen.get(key)
        if current is None or _basis_rank(fact) < _basis_rank(current):
            chosen[key] = fact
        elif _basis_rank(fact) == _basis_rank(current) and fact.status == "SELECTED" and current.status == "DERIVED":
            chosen[key] = fact
    return chosen

def _statement_family(concept_id: str) -> str | None:
    parts = str(concept_id or "").split(".")
    if len(parts) >= 2 and parts[0] == "fin" and parts[1] in {"pl", "bs", "cf"}:
        return parts[1]
    return None


def demote_lower_authority_periods(facts) -> None:
    """Keep the highest-authority statement for a period, including omitted lines."""
    best: dict[tuple, int] = {}
    for fact in facts:
        family = _statement_family(fact.concept_id)
        if family is None or fact.value is None or fact.status not in {"SELECTED", "COMPARATIVE"}:
            continue
        # A year-end annual statement must not demote the monthly statement on the same date.
        key = (family, fact.period_type, fact.period_end, fact.basis)
        best[key] = max(best.get(key, -10**9), _authority_rank(fact))
    for fact in facts:
        family = _statement_family(fact.concept_id)
        if family is None or fact.status != "SELECTED" or fact.value is None:
            continue
        if (fact.dimensions or {}).get("view") == "MANAGEMENT":
            continue
        key = (family, fact.period_type, fact.period_end, fact.basis)
        if key in best and _authority_rank(fact) < best[key]:
            fact.status = "COMPARATIVE"
            fact.reason_code = "LOWER_AUTHORITY"
            fact.reason_detail = "a higher-authority statement covers this period"


_SCALE_ANCHORS = {
    "bs": {"fin.bs.total_assets", "fin.bs.total_liabilities_and_equity"},
    "pl": {"fin.pl.revenue"},
}


def demote_scaled_presentations(facts) -> None:
    """Keep a full-unit statement when another source prints the same total in thousands or millions."""
    anchors: dict[tuple, list] = defaultdict(list)
    for fact in facts:
        family = _statement_family(fact.concept_id)
        if family not in _SCALE_ANCHORS or fact.concept_id not in _SCALE_ANCHORS[family]:
            continue
        if fact.value in (None, 0) or fact.status not in {"SELECTED", "COMPARATIVE", "DERIVED"} or fact.dimensions:
            continue
        anchors[(family, fact.period_type, fact.period_end)].append(fact)
    scaled: set[tuple] = set()
    for (family, period_type, period_end), rows in anchors.items():
        for small in rows:
            for large in rows:
                if small.doc_id == large.doc_id or not small.value or not large.value:
                    continue
                small_scale = int(getattr(small, "scale_applied", 1) or 1)
                large_scale = int(getattr(large, "scale_applied", 1) or 1)
                if small.basis != large.basis and small_scale == 1 and large_scale == 1:
                    continue
                if abs(float(large.value)) <= abs(float(small.value)):
                    continue
                ratio = abs(float(large.value)) / abs(float(small.value))
                if 800 <= ratio <= 1200 or 800_000 <= ratio <= 1_200_000:
                    # A thousands marker can inflate a figure that is already in full units.
                    scaled_fact = large if large_scale > 1 and small_scale == 1 else small
                    scaled.add((scaled_fact.doc_id, family, scaled_fact.basis))
    for fact in facts:
        family = _statement_family(fact.concept_id)
        if family is None or fact.status != "SELECTED" or fact.value is None:
            continue
        if (fact.doc_id, family, fact.basis) in scaled:
            fact.status = "COMPARATIVE"
            fact.reason_code = "LOWER_AUTHORITY"
            fact.reason_detail = "a full-unit statement covers this period"


def choose_reported_totals(facts, items_by_stmt, onto: Ontology) -> None:
    """Prefer the reported statement total when several sheets print the same concept."""
    groups: dict[tuple, list] = defaultdict(list)
    for fact in facts:
        if fact.value is None or fact.period_type not in {"FY", "YTD", "LTM", "AS_AT", "FM"}:
            continue
        if fact.status == "SELECTED" or (fact.status == "COMPARATIVE" and fact.reason_code == "SOURCE_SUBTOTAL"):
            groups[(fact.concept_id, fact.period_type, fact.period_end, fact.basis, dkey(fact.dimensions))].append(fact)
    derived = {
        (fact.concept_id, fact.period_type, fact.period_end, fact.basis, dkey(fact.dimensions))
        for fact in facts
        if fact.status == "DERIVED" and fact.value is not None
    }
    for key, rows in groups.items():
        if key in derived or len(rows) < 2:
            continue
        winner = _preferred_source_total(rows, items_by_stmt, onto)
        if winner is None:
            winner = max(rows, key=lambda fact: _source_total_score(fact, items_by_stmt, onto))
        for fact in rows:
            if fact is winner:
                fact.status = "SELECTED"
                fact.reason_code = None
                fact.reason_detail = None
            elif fact.status == "SELECTED":
                fact.status = "COMPARATIVE"
                fact.reason_code = "DUPLICATE"
                fact.reason_detail = "the reported statement total was selected"


def keep_one_selected(facts) -> None:
    """Leave one SELECTED fact for each concept, period and dimension set."""
    groups: dict[tuple, list] = defaultdict(list)
    for fact in facts:
        if fact.status != "SELECTED" or fact.value is None:
            continue
        groups[(fact.concept_id, fact.period_type, fact.period_end, fact.basis, dkey(fact.dimensions))].append(fact)
    for rows in groups.values():
        if len(rows) < 2:
            continue
        winner = max(rows, key=lambda fact: (_authority_rank(fact), -_sheet_rank(fact), -_format_rank(fact), -_statement_class_rank(fact), abs(float(fact.value))))
        for fact in rows:
            if fact is winner:
                continue
            fact.status = "COMPARATIVE"
            fact.reason_code = "DUPLICATE"
            fact.reason_detail = "another source was selected for this period"


_CASHFLOW_CLASSES = {"OPERATING", "INVESTING", "FINANCING"}
_BALANCE_CLASSES = {
    "CURRENT_ASSET",
    "NON_CURRENT_ASSET",
    "CURRENT_LIABILITY",
    "NON_CURRENT_LIABILITY",
    "EQUITY",
}


def _cashflow_line_on_balance_sheet(fact) -> bool:
    """A cash-flow movement must not fill a balance-sheet stock."""
    return _statement_family(fact.concept_id) == "bs" and (fact.mapping or {}).get("classification") in _CASHFLOW_CLASSES


def _statement_class_rank(fact) -> int:
    """Lower is better. A balance-sheet concept prefers a balance-sheet line to a cash-flow movement."""
    family = _statement_family(fact.concept_id)
    klass = (fact.mapping or {}).get("classification")
    if family == "bs" and klass in _CASHFLOW_CLASSES:
        return 1
    if family == "cf" and klass in _BALANCE_CLASSES:
        return 1
    return 0


def _sheet_rank(fact) -> int:
    sheet = str((fact.mapping or {}).get("sheet_or_page") or "").lower()
    tokens = set(sheet.replace("_", "-").split("-"))
    if tokens & {"pf", "proforma"} or "pro forma" in sheet or "pro-forma" in sheet:
        return 2
    if tokens & {"adj", "adjusted"}:
        return 1
    return 0


def adopt_footing_arith_totals(facts, items_by_stmt, onto: Ontology) -> None:
    """Select a printed cross-foot total when it agrees with the lines already chosen.

    A cross-foot that disagrees with those lines stays comparative so the
    calculation can keep the footing figure and the difference stays on reconciliation.
    """
    chosen = {}
    for fact in facts:
        if fact.status in ("SELECTED", "DERIVED") and fact.value is not None:
            chosen[(fact.concept_id, fact.period_type, fact.period_end, fact.basis, dkey(fact.dimensions))] = fact
    groups: dict[tuple, list] = defaultdict(list)
    for fact in facts:
        if fact.status != "COMPARATIVE" or fact.reason_code != "SOURCE_SUBTOTAL" or fact.value is None:
            continue
        if str((fact.mapping or {}).get("row_kind") or "") != "ARITH":
            continue
        key = (fact.concept_id, fact.period_type, fact.period_end, fact.basis, dkey(fact.dimensions))
        if key not in chosen:
            groups[key].append(fact)
    for key, rows in groups.items():
        winner = _preferred_source_total(rows, items_by_stmt, onto)
        if winner is None:
            winner = max(rows, key=lambda fact: _source_total_score(fact, items_by_stmt, onto))
        if _arith_contradicts_chosen(winner, chosen):
            continue
        winner.status = "SELECTED"
        winner.reason_code = None
        winner.reason_detail = None
        chosen[key] = winner


def _arith_contradicts_chosen(fact, chosen) -> bool:
    """True when a printed gross-profit or cost total disagrees with revenue already chosen."""
    def value(concept):
        row = chosen.get((concept, fact.period_type, fact.period_end, fact.basis, dkey(fact.dimensions)))
        return None if row is None else row.value

    revenue = value("fin.pl.revenue")
    cost = value("fin.pl.cost_of_sales")
    gross = value("fin.pl.gross_profit")
    tol = max(1.0, 0.0001 * abs(float(fact.value)))
    if fact.concept_id == "fin.pl.gross_profit" and revenue is not None and cost is not None:
        return abs(float(fact.value) - (float(revenue) - float(cost))) > tol
    if fact.concept_id == "fin.pl.cost_of_sales" and revenue is not None and gross is not None:
        return abs(float(fact.value) - (float(revenue) - float(gross))) > tol
    return False


def adopt_source_subtotals(facts, items_by_stmt, onto: Ontology, *, fill_missing: bool = True, fill_arith: bool = True) -> None:
    """Select one source total when a concept has no chosen fact for that period.

    A printed statement total also replaces a lower-authority line that was
    chosen only because the statement total was still marked comparative.
    """
    chosen = {}
    selected_by_key: dict[tuple, list] = defaultdict(list)
    amount_index = _amount_index(facts)
    for fact in facts:
        if fact.status in ("SELECTED", "DERIVED") and fact.value is not None:
            key = (fact.concept_id, fact.period_type, fact.period_end, fact.basis, dkey(fact.dimensions))
            chosen[key] = fact
            if fact.status == "SELECTED":
                selected_by_key[key].append(fact)
    groups: dict[tuple, list] = defaultdict(list)
    for fact in facts:
        if fact.status != "COMPARATIVE" or fact.reason_code != "SOURCE_SUBTOTAL" or fact.value is None:
            continue
        item = _statement_item(items_by_stmt, fact)
        outside = item.get("composition_outside") or []
        if outside and not _label_matches_concept(fact, onto, items_by_stmt):
            # The printed total includes lines that do not belong to this concept.
            # A total whose own label is the concept is still the statement figure.
            continue
        if fact.concept_id == "fin.bs.ppe_net" and _printed_ppe_net_includes_other_assets(fact, facts, amount_index):
            # The printed net total includes a line that is not PPE cost or depreciation.
            continue
        key = (fact.concept_id, fact.period_type, fact.period_end, fact.basis, dkey(fact.dimensions))
        current = chosen.get(key)
        reported_policy = _reported_ebitda_view(fact)
        if current is None:
            arith = str((fact.mapping or {}).get("row_kind") or "") == "ARITH"
            if reported_policy and _can_compute_reported_ebitda(facts, fact):
                # Reported EBITDA is the policy calculation. The printed line stays comparative.
                continue
            if fill_missing and (fill_arith or not arith):
                groups[key].append(fact)
        elif current.status == "SELECTED" and (_source_beats(fact, current) or _printed_total_beats_selected(fact, current, onto, items_by_stmt)):
            groups[key].append(fact)
        elif (
            current.status == "SELECTED"
            and fact.concept_id == "fin.pl.ebitda"
            and (fact.dimensions or {}).get("view")
            and _consolidated_sheet(fact)
            and not _consolidated_sheet(current)
        ):
            # The consolidated QoE view is the bridge figure when an entity sheet was selected first.
            groups[key].append(fact)
        elif current.status == "DERIVED" and fact.concept_id == "fin.pl.ebitda" and (fact.dimensions or {}).get("view"):
            if reported_policy:
                # Reported EBITDA stays on the policy calculation when that figure exists.
                continue
            # A printed management, diligence or pro-forma view is the company's own line.
            groups[key].append(fact)
    for key, rows in groups.items():
        winner = _preferred_source_total(rows, items_by_stmt, onto)
        if winner is None:
            continue
        for fact in selected_by_key.get(key, []):
            if fact is winner:
                continue
            fact.status = "COMPARATIVE"
            fact.reason_code = "LOWER_AUTHORITY"
            fact.reason_detail = "a higher-authority source was selected"
        winner.status = "SELECTED"
        winner.reason_code = None
        winner.reason_detail = None
        previous = chosen.get(key)
        if previous is not None and previous.status == "DERIVED" and previous is not winner:
            previous.status = "COMPARATIVE"
            previous.reason_code = "COMPUTED_IN_CODE"
            previous.reason_detail = "the printed statement total was selected"
        chosen[key] = winner
        selected_by_key[key] = [winner]


def _split_member_sign(fact, concept_id: str, onto: Ontology) -> int:
    """A contra split member, such as a sales discount on revenue, reduces the total."""
    label = norm((fact.mapping or {}).get("row_label_as_read") or "")
    member = norm(" ".join(str(value) for value in (fact.dimensions or {}).values()))
    text = label or member
    if not text:
        return 1
    for concept in onto.concepts.values():
        contra = concept.get("contra_of")
        if not contra:
            continue
        if contra != concept_id and not (concept_id == "fin.pl.revenue" and contra == "fin.pl.revenue_gross"):
            continue
        names = {norm(concept.get("label") or "")}
        names.update(norm(item) for item in concept.get("synonyms") or [])
        names.discard("")
        if text in names or any(name and name in text for name in names):
            return -1
    return 1


def _reported_ebitda_view(fact) -> bool:
    return fact.concept_id == "fin.pl.ebitda" and (fact.dimensions or {}).get("view") == "REPORTED"


def _printed_reported_ebitda(fact) -> bool:
    if not _reported_ebitda_view(fact) or fact.value is None:
        return False
    formula = str(getattr(fact, "formula", None) or "")
    if formula.startswith("CALC-") or "monthly facts" in formula:
        return False
    mapping = fact.mapping or {}
    return bool(mapping.get("row_label_as_read") or fact.reason_code == "SOURCE_SUBTOTAL" or fact.status == "SELECTED")


def _can_compute_reported_ebitda(facts, fact) -> bool:
    """True when operating income is stored for the same period, so CALC-PL-08 can run."""
    for other in facts:
        if other.concept_id != "fin.pl.operating_income" or other.value is None:
            continue
        if other.status not in {"SELECTED", "DERIVED"}:
            continue
        if other.period_type != fact.period_type or other.period_end != fact.period_end or other.basis != fact.basis:
            continue
        if other.dimensions:
            continue
        return True
    return False


def keep_calculated_reported_ebitda(facts) -> None:
    """Keep reported EBITDA on the policy calculation when operating income is stored.

    A printed reported line stays comparative so the QoE bridge and the source
    check can still read it. The calculated figure occupies the reported view.
    """
    chosen = {}
    calculated = {}
    for fact in facts:
        if not _reported_ebitda_view(fact) or fact.value is None:
            continue
        key = (fact.period_type, fact.period_end, fact.basis, dkey(fact.dimensions))
        formula = str(getattr(fact, "formula", None) or "")
        if formula.startswith("CALC-PL-08") and fact.basis == "ACTUAL":
            calculated[key] = fact
        if fact.status in {"SELECTED", "DERIVED"} and fact.basis == "ACTUAL":
            chosen[key] = fact
    for fact in facts:
        if fact.status != "SELECTED" or not _printed_reported_ebitda(fact):
            continue
        label = str((fact.mapping or {}).get("row_label_as_read") or "").strip().lower()
        if label.startswith(("+", "-", "add", "less")):
            fact.status = "COMPARATIVE"
            fact.reason_code = "SOURCE_SUBTOTAL"
            fact.reason_detail = "a bridge step is not the reported EBITDA total"
            continue
        if fact.basis != "ACTUAL":
            continue
        if not (_can_compute_reported_ebitda(facts, fact) or calculated.get((fact.period_type, fact.period_end, fact.basis, dkey(fact.dimensions)))):
            continue
        fact.status = "COMPARATIVE"
        fact.reason_code = "SOURCE_SUBTOTAL"
        fact.reason_detail = "reported EBITDA is computed from the deal policy"
        key = (fact.period_type, fact.period_end, fact.basis, dkey(fact.dimensions))
        if chosen.get(key) is fact:
            chosen.pop(key, None)
    for key, fact in calculated.items():
        current = chosen.get(key)
        if current is not None and current.status in {"SELECTED", "DERIVED"}:
            continue
        fact.status = "DERIVED"
        fact.reason_code = None
        fact.reason_detail = None
        chosen[key] = fact


def fill_printed_reported_fallback(facts, items_by_stmt, onto: Ontology) -> None:
    """Use a printed reported line only when the policy calculation cannot run."""
    chosen = {
        (fact.concept_id, fact.period_type, fact.period_end, fact.basis, dkey(fact.dimensions))
        for fact in facts
        if fact.status in {"SELECTED", "DERIVED"} and fact.value is not None
    }
    groups: dict[tuple, list] = defaultdict(list)
    for fact in facts:
        if fact.status != "COMPARATIVE" or fact.reason_code != "SOURCE_SUBTOTAL" or not _printed_reported_ebitda(fact):
            continue
        if _can_compute_reported_ebitda(facts, fact):
            continue
        key = (fact.concept_id, fact.period_type, fact.period_end, fact.basis, dkey(fact.dimensions))
        if key not in chosen:
            groups[key].append(fact)
    for key, rows in groups.items():
        winner = _preferred_source_total(rows, items_by_stmt, onto)
        if winner is None:
            continue
        winner.status = "SELECTED"
        winner.reason_code = None
        winner.reason_detail = None
        chosen.add(key)


def _consolidated_sheet(fact) -> bool:
    sheet = str((fact.mapping or {}).get("sheet_or_page") or "").lower()
    return "consolidat" in sheet or bool(re.search(r"\bcons\b", sheet))


def _source_total_score(fact, items_by_stmt, onto: Ontology):
    concept = onto.concepts.get(fact.concept_id) or {}
    label = _source_label(fact, items_by_stmt)
    concept_label = norm(concept.get("label") or "")
    names = {concept_label}
    names.update(norm(item) for item in concept.get("synonyms") or [] if item)
    names.discard("")
    exact = 1 if label and label == concept_label else 0
    matched = 1 if label and label in names else 0
    sheet = str((fact.mapping or {}).get("sheet_or_page") or "")
    sheet_l = sheet.lower()
    consolidated = 1 if "consolidat" in sheet_l or re.search(r"\bcons\b", sheet_l) else 0
    return (-_statement_class_rank(fact), exact, matched, consolidated, -_sheet_rank(fact), _authority_rank(fact), -_format_rank(fact), abs(float(fact.value or 0)))


def _preferred_source_total(rows, items_by_stmt, onto: Ontology):
    ranked = sorted(rows, key=lambda fact: _source_total_score(fact, items_by_stmt, onto), reverse=True)
    best = ranked[0]
    best_score = _source_total_score(best, items_by_stmt, onto)
    rivals = [
        row for row in ranked[1:]
        if _source_total_score(row, items_by_stmt, onto)[:-1] == best_score[:-1]
    ]
    if any(abs(float(row.value) - float(best.value)) > max(1.0, 0.0001 * abs(float(best.value))) for row in rivals):
        return None
    return best


def _source_label(fact, items_by_stmt) -> str:
    mapping = fact.mapping or {}
    label = mapping.get("row_label_as_read") or mapping.get("label")
    if not label:
        item = _statement_item(items_by_stmt, fact)
        label = item.get("lab")
    return norm(label or "")


def _label_matches_concept(fact, onto: Ontology, items_by_stmt) -> bool:
    concept = onto.concepts.get(fact.concept_id) or {}
    names = {norm(concept.get("label") or "")}
    names.update(norm(item) for item in concept.get("synonyms") or [] if item)
    names.discard("")
    label = _source_label(fact, items_by_stmt)
    return bool(label and label in names)


def _printed_total_beats_selected(candidate, current, onto: Ontology, items_by_stmt) -> bool:
    """A printed statement total replaces a selected line that is not that total."""
    return _label_matches_concept(candidate, onto, items_by_stmt) and not _label_matches_concept(current, onto, items_by_stmt)


def _source_beats(candidate, current) -> bool:
    """True when a printed total should replace the fact already chosen."""
    candidate_rank = _authority_rank(candidate)
    current_rank = _authority_rank(current)
    if candidate_rank != current_rank:
        return candidate_rank > current_rank
    return _format_rank(candidate) < _format_rank(current)


def _format_rank(fact) -> int:
    from agetic_cdd_api.services_document_register import document_row

    registered = document_row(str(getattr(fact, "doc_id", None) or "")) or {}
    mapping = fact.mapping or {}
    name = str(registered.get("file_name") or mapping.get("file_name") or "").lower()
    if name.endswith((".xlsx", ".xlsm", ".xls", ".csv")):
        return 0
    if name.endswith(".pdf"):
        return 2
    return 1


def _authority_rank(fact) -> int:
    from agetic_cdd_api.services_document_register import document_row
    from agetic_cdd_api.services_resolver import _rank

    registered = document_row(str(getattr(fact, "doc_id", None) or "")) or {}
    mapping = fact.mapping or {}
    return -_rank({
        "concept_id": fact.concept_id,
        "doc_id": fact.doc_id,
        "doc_type": registered.get("doc_type") or mapping.get("doc_type"),
        "file_name": registered.get("file_name") or mapping.get("file_name"),
        "basis": fact.basis,
        "period_type": fact.period_type,
    })


def compare_with_source(facts, items_by_stmt):
    """R-SRC-02 (subtotals and ratios at FM / AS_AT) and R-SRC-03 (annual columns at FY / YTD)."""
    der = index_of(facts, ("DERIVED", "SELECTED")); res = []
    for f in facts:
        if f.status != "COMPARATIVE" or f.value is None: continue
        d = der.get((f.concept_id, f.period_type, f.period_end, dkey(f.dimensions)))
        rule = "R-SRC-03" if f.reason_code == "DUPLICATE" else "R-SRC-02"
        if not d: res.append(dict(rule=rule, concept=f.concept_id, dims=f.dimensions, period_type=f.period_type, period_end=f.period_end, source=f.value, derived=None, passed=None, note="no derived fact")); continue
        tol = 0.0005 if f.unit_type == "PERCENT" else max(1.0, 0.0001 * abs(f.value))
        diff = f.value - d.value
        r = dict(rule=rule, concept=f.concept_id, dims=f.dimensions, period_type=f.period_type, period_end=f.period_end, source=round(f.value, 4), derived=round(d.value, 4),
                 diff=round(diff, 4), passed=abs(diff) <= tol, explained_by=None)
        if not r["passed"] and f.mapping.get("row") is not None:
            it = _statement_item(items_by_stmt, f)
            outside = it.get("composition_outside") or []
            ex = sum(x["facts"][f.period_end].value * (-1 if x.get("contra") else 1) for x in outside if f.period_end in x.get("facts", {}))
            if outside and abs(diff - ex) <= tol:
                r["explained_by"] = "composition: the source subtotal also holds " + ", ".join(sorted({x["cid"] for x in outside}))
        res.append(r)
    return res


_RECON: dict[str, list[dict[str, Any]]] = {}


def run_period_engine(facts, *, deal_id: str, policy: dict, latest_actual: dt.date, fye_month: int, items_by_stmt=None) -> dict[str, Any]:
    """Derive totals and periods, then keep each source difference on reconciliation."""
    working = _dated(list(facts))
    # A lower-authority pack must not fill a period that a higher-authority
    # statement already covers, even when that statement omitted the line.
    demote_lower_authority_periods(working)
    demote_scaled_presentations(working)
    # Adopt printed totals before ratios, otherwise a lower-authority line can
    # freeze days and margins that the later adoption never recomputes.
    # Cross-foot formulas stay comparative until the calculation either
    # confirms them or records the difference. Printed totals are adopted now.
    adopt_source_subtotals(working, items_by_stmt or {}, load_ontology(), fill_arith=False)
    keep_calculated_reported_ebitda(working)
    adopt_footing_arith_totals(working, items_by_stmt or {}, load_ontology())
    demote_scaled_presentations(working)
    working += run_calculations(working, load_ontology(), policy, {"FM", "AS_AT"})
    working += derive_periods(working, load_ontology(), latest_actual, fye_month)
    working += emit_dividend_evidence(working, load_ontology())
    working += run_calculations(working, load_ontology(), policy, {"FY", "YTD", "LTM", "AS_AT"})
    # A derived total still wins. Adopt again for periods that only printed a total.
    adopt_source_subtotals(working, items_by_stmt or {}, load_ontology())
    keep_calculated_reported_ebitda(working)
    demote_scaled_presentations(working)
    working += run_calculations(working, load_ontology(), policy, {"FM", "AS_AT"})
    working = _refresh_period_rollups(working, load_ontology(), latest_actual, fye_month, policy)
    choose_reported_totals(working, items_by_stmt or {}, load_ontology())
    working = _refresh_period_rollups(working, load_ontology(), latest_actual, fye_month, policy)
    keep_one_selected(working)
    keep_calculated_reported_ebitda(working)
    working = _recompute_after_selection(working, load_ontology(), latest_actual, fye_month, policy)
    keep_one_selected(working)
    keep_calculated_reported_ebitda(working)
    working += run_calculations(working, load_ontology(), policy, {"FM", "AS_AT"})
    working = _refresh_period_rollups(working, load_ontology(), latest_actual, fye_month, policy)
    keep_calculated_reported_ebitda(working)
    fill_printed_reported_fallback(working, items_by_stmt or {}, load_ontology())
    working += emit_schedule_concepts(working, load_ontology())
    comparisons = compare_with_source(working, items_by_stmt or {})
    stored = _save_many(working, deal_id)
    reconciliations = _reconcile(comparisons, working, deal_id)
    return {
        "facts": [row for row in stored if row],
        "comparisons": comparisons,
        "reconciliations": reconciliations,
        "working": working,
    }


def reconciliations_for(deal_id: str) -> list[dict[str, Any]]:
    """Differences stored for a deal."""
    return list(_RECON.get(deal_id, []))


def _dated(facts):
    for fact in facts:
        fact.period_end = _day(fact.period_end)
        fact.period_start = _day(fact.period_start)
    return facts


def _day(value):
    if isinstance(value, str) and len(value) >= 10:
        return value[:10]
    return value


def _months_for_period(period_type: str, src: list) -> int | None:
    """Pick a contract-valid months_covered for derived FY / YTD / other periods."""
    if period_type == "FY":
        return 12
    if period_type == "YTD":
        for fact in src:
            months = getattr(fact, "months_covered", None)
            if isinstance(months, int) and 1 <= months <= 11:
                return months
        return None
    if src:
        return getattr(src[0], "months_covered", None)
    return None


def _statement_item(items_by_stmt, fact):
    mapping = fact.mapping or {}
    row = mapping.get("row")
    if row is None:
        return {}
    doc_id = fact.doc_id
    sheet = mapping.get("sheet_or_page") or mapping.get("sheet")
    if doc_id and sheet and (doc_id, sheet, row) in items_by_stmt:
        return items_by_stmt[(doc_id, sheet, row)]
    if doc_id and (doc_id, row) in items_by_stmt:
        return items_by_stmt[(doc_id, row)]
    return items_by_stmt.get(row, {})


def _save_many(facts, deal_id: str):
    stored = []
    pending = []
    updates: list[tuple[str, dict[str, Any]]] = []
    ordered = sorted(
        facts,
        key=lambda fact: 0 if fact.status == "COMPARATIVE" else 1,
    )
    for fact in ordered:
        existing = get_fact(fact.fact_id)
        if existing:
            changed = (
                existing.get("status") != fact.status
                or existing.get("reason_code") != fact.reason_code
                or existing.get("value") != fact.value
                or list(existing.get("derived_from") or []) != list(fact.derived_from or [])
                or existing.get("formula") != fact.formula
            )
            if changed:
                updates.append(
                    (
                        fact.fact_id,
                        {
                            "status": fact.status,
                            "reason_code": fact.reason_code,
                            "reason_detail": fact.reason_detail,
                            "value": fact.value,
                            "derived_from": list(fact.derived_from or []),
                            "formula": fact.formula,
                            "source_location_ids": list(fact.source_location_ids or []),
                        },
                    )
                )
            stored.append(existing)
            continue
        pending.append(fact)
    if updates:
        from agetic_cdd_api.services_fact_repository import update_facts

        try:
            update_facts(updates)
        except (ValueError, RuntimeError):
            for fact_id, patch in updates:
                try:
                    from agetic_cdd_api.services_fact_repository import update_fact

                    update_fact(fact_id, patch)
                except (ValueError, RuntimeError):
                    continue
        stored = [get_fact(row["fact_id"]) or row for row in stored if row]
    from agetic_cdd_api.services_fact_repository import save_facts
    from agetic_cdd_api.services_resolver import resolve_fact

    rows = []
    for fact in pending:
        try:
            rows.append(resolve_fact(_fact_row(fact, deal_id)))
        except Exception:
            row = _save(fact, deal_id)
            if row:
                stored.append(row)
    if rows:
        try:
            save_facts(rows)
        except (ValueError, RuntimeError):
            for fact in pending:
                _save(fact, deal_id)
        for fact in pending:
            row = get_fact(fact.fact_id)
            if row:
                stored.append(row)
    return stored


def _sync_adopted_status(fact, existing):
    """Write a source-total adoption, or the demotion it caused, onto a stored fact."""
    changed = existing.get("status") != fact.status or existing.get("reason_code") != fact.reason_code
    if not changed:
        return existing
    from agetic_cdd_api.services_fact_repository import update_fact

    try:
        update_fact(
            fact.fact_id,
            {
                "status": fact.status,
                "reason_code": fact.reason_code,
                "reason_detail": fact.reason_detail,
            },
        )
    except (ValueError, RuntimeError):
        return get_fact(fact.fact_id) or existing
    return get_fact(fact.fact_id)


def _save(fact, deal_id: str):
    existing = get_fact(fact.fact_id)
    if existing:
        return _sync_adopted_status(fact, existing)
    row = None
    try:
        from agetic_cdd_api.services_resolver import resolve_fact

        row = resolve_fact(_fact_row(fact, deal_id))
        save_fact(row)
    except (ValueError, RuntimeError) as exc:
        message = str(exc)
        # Duplicate selected keys and invalid period stamps must not abort ingest.
        if "fact_pkey" in message:
            from agetic_cdd_api.services_fact_repository import remember_fact

            remember_fact(row)
            return get_fact(fact.fact_id)
        if "fact_key_selected" in message:
            return get_fact(fact.fact_id)
        if "months_covered" in message or "YTD" in message or "R-PER-02" in message:
            logger.warning(
                "period engine skipped fact %s (%s %s): %s",
                getattr(fact, "fact_id", None),
                getattr(fact, "period_type", None),
                getattr(fact, "months_covered", None),
                message,
            )
            return None
        raise
    return get_fact(fact.fact_id)


def _authority_doc_type(fact) -> str:
    from agetic_cdd_api.services_document_register import document_row
    from agetic_cdd_api.services_statement_reader import authority_type_for

    registered = document_row(str(getattr(fact, "doc_id", None) or "")) or {}
    mapping = fact.mapping or {}
    return authority_type_for(
        registered.get("doc_type"),
        registered.get("file_name") or mapping.get("file_name"),
    )


def _fact_row(fact, deal_id: str) -> dict[str, Any]:
    return {
        "fact_id": fact.fact_id,
        "deal_id": deal_id,
        "entity_id": fact.entity_id,
        "concept_id": fact.concept_id,
        "value": fact.value,
        "unit_type": fact.unit_type,
        "currency": fact.currency,
        "scale_applied": fact.scale_applied or 1,
        "period_type": fact.period_type,
        "period_start": fact.period_start,
        "period_end": fact.period_end,
        "months_covered": fact.months_covered,
        "basis": fact.basis,
        "dimensions": dict(fact.dimensions or {}),
        "doc_id": fact.doc_id,
        "doc_type": _authority_doc_type(fact),
        "evidence_tier": fact.evidence_tier,
        "source_location_ids": list(fact.source_location_ids or []),
        "status": fact.status,
        "reason_code": fact.reason_code,
        "reason_detail": fact.reason_detail,
        "derived_from": list(fact.derived_from or []),
        "formula": fact.formula,
        "mapping": dict(fact.mapping or {}),
    }


def _reconcile(comparisons, facts, deal_id: str) -> list[dict[str, Any]]:
    rows = []
    for result in comparisons:
        if result.get("passed") is not False:
            continue
        chosen = _stored_match(facts, result, ("DERIVED", "SELECTED"))
        source = _stored_match(facts, result, ("COMPARATIVE",))
        if chosen is None or source is None:
            continue
        rows.append(_recon_row(deal_id, chosen, source, result))
    _RECON[deal_id] = rows
    _persist(deal_id, rows)
    return rows


def _stored_match(facts, result, statuses):
    wanted = dkey(result.get("dims") or {})
    period_end = _day(result.get("period_end"))
    for fact in facts:
        if fact.status not in statuses or fact.concept_id != result.get("concept"):
            continue
        if fact.period_type != result.get("period_type") or _day(fact.period_end) != period_end:
            continue
        if dkey(fact.dimensions) != wanted:
            continue
        if get_fact(fact.fact_id):
            return fact
    return None


def _match(facts, result, statuses):
    wanted = dkey(result.get("dims") or {})
    period_end = _day(result.get("period_end"))
    for fact in facts:
        if fact.status not in statuses or fact.concept_id != result.get("concept"):
            continue
        if fact.period_type != result.get("period_type") or _day(fact.period_end) != period_end:
            continue
        if dkey(fact.dimensions) == wanted:
            return fact
    return None


def _recon_row(deal_id: str, chosen, source, result) -> dict[str, Any]:
    variance = float(result["diff"])
    derived = result.get("derived")
    reason = result.get("explained_by") or "source total differs from the derived total"
    return {
        "deal_id": deal_id,
        "selected_fact_id": chosen.fact_id,
        "comparative_fact_id": source.fact_id,
        "variance": variance,
        "variance_pct": None if not derived else variance / float(derived),
        "explanation": reason,
        "status": "EXPLAINED" if result.get("explained_by") else "OPEN",
    }


def _persist(deal_id: str, rows: list[dict[str, Any]]) -> None:
    from agetic_cdd_api.settings import settings

    url = settings.databook_database_url.strip()
    if not url or not _deal_exists(url, deal_id):
        return
    from agetic_cdd_api.services_databook_migrate import psql

    script = f"DELETE FROM reconciliation WHERE deal_id = {_sql(deal_id)}; "
    script += " ".join(_insert(row) for row in rows)
    result = psql(url, script)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "reconciliation write failed")


def _deal_exists(url: str, deal_id: str) -> bool:
    from agetic_cdd_api.services_databook_migrate import psql

    result = psql(url, f"SELECT deal_id FROM deal WHERE deal_id = {_sql(deal_id)}")
    return result.returncode == 0 and deal_id in result.stdout


def _insert(row: dict[str, Any]) -> str:
    pct = "NULL" if row["variance_pct"] is None else str(float(row["variance_pct"]))
    return (
        "INSERT INTO reconciliation ("
        "deal_id, selected_fact_id, comparative_fact_id, variance, variance_pct, explanation, status"
        ") VALUES ("
        f"{_sql(row['deal_id'])}, {_sql(row['selected_fact_id'])}, {_sql(row['comparative_fact_id'])}, "
        f"{float(row['variance'])}, {pct}, {_sql(row['explanation'])}, {_sql(row['status'])});"
    )


def _sql(value: object) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _row_label(fact) -> str:
    return str((getattr(fact, "mapping", None) or {}).get("row_label_as_read") or "").lower()


def _declared_dividend(rows):
    """The declared dividend used for cash paid: the cash-flow line, else the equity movement."""
    ranked = []
    for item in rows:
        label = _row_label(item)
        status_rank = 0 if item.status in {"SELECTED", "DERIVED"} else 1
        if item.concept_id == "fin.cf.financing.other" and ("dividend" in label or "distribution" in label):
            ranked.append((0, status_rank, item))
        elif item.concept_id == "fin.cf.financing.other" and item.status in {"SELECTED", "DERIVED"}:
            ranked.append((1, status_rank, item))
        elif item.concept_id == "fin.eq.distributions":
            ranked.append((2, status_rank, item))
    if not ranked:
        return None
    ranked.sort(key=lambda pair: (pair[0], pair[1]))
    return ranked[0][2]


def emit_dividend_evidence(facts, onto: Ontology):
    """Write dividend accrual and cash distributions already printed on the cash-flow statement."""
    usable = [
        fact for fact in facts
        if fact.status in ("SELECTED", "DERIVED", "COMPARATIVE") and fact.value is not None and not fact.dimensions
    ]
    have = {
        (fact.concept_id, fact.period_type, fact.period_end, dkey(fact.dimensions))
        for fact in facts
        if fact.status in ("SELECTED", "DERIVED") and fact.value is not None
    }
    out = []

    def emit(concept_id, value, src, formula):
        if concept_id not in onto.concepts or not src:
            return None
        sample = src[0]
        key = (concept_id, sample.period_type, sample.period_end, dkey({}))
        if key in have:
            for fact in facts:
                if (
                    fact.concept_id == concept_id
                    and fact.period_type == sample.period_type
                    and fact.period_end == sample.period_end
                    and not fact.dimensions
                    and fact.status == "DERIVED"
                    and (
                        str(fact.formula or "").startswith("SCHEDULE:")
                        or concept_id == "fin.cf.distributions"
                    )
                    and fact.value is not None
                    and abs(float(fact.value) - float(value)) > 0.5
                ):
                    fact.value = value
                    fact.derived_from = [item.fact_id for item in src]
                    fact.formula = formula
                    return fact
            return None
        concept = onto.concepts[concept_id]
        fact = Fact(
            concept_id,
            value,
            concept["unit_type"],
            sample.period_type,
            sample.period_start,
            sample.period_end,
            sample.months_covered,
            "ACTUAL",
            {},
            None,
            max((item.evidence_tier for item in src), default="B"),
            _inherit_locations(src),
            status="DERIVED",
            currency=next((item.currency for item in src if item.currency), None) if concept["unit_type"] == "CURRENCY" else None,
            derived_from=[item.fact_id for item in src],
            formula=formula,
            mapping={"calculation": "SCHEDULE"},
        )
        have.add(key)
        out.append(fact)
        facts.append(fact)
        return fact

    by_period: dict[tuple, list] = defaultdict(list)
    for fact in usable:
        by_period[(fact.period_type, fact.period_end)].append(fact)
    for rows in by_period.values():
        accrual = next(
            (
                item for item in rows
                if item.concept_id in {"fin.cf.operating.other", "fin.cf.financing.other", "fin.pl.non_operating.other"}
                and "dividend" in _row_label(item)
                and "payable" not in _row_label(item)
                and "declared" not in _row_label(item)
            ),
            None,
        )
        if accrual is not None:
            emit(
                "fin.pl.non_operating.preferred_dividend_accrual",
                abs(float(accrual.value)),
                [accrual],
                "SCHEDULE: dividend accrual printed on the cash-flow statement",
            )
        payable = next(
            (
                item for item in rows
                if item.concept_id == "fin.cf.dividends_payable_movement" and item.status in {"SELECTED", "DERIVED"}
            ),
            None,
        ) or next((item for item in rows if item.concept_id == "fin.cf.dividends_payable_movement"), None)
        declared = _declared_dividend(rows)
        if payable is not None and declared is not None:
            declared_value = float(declared.value)
            # Cash-flow declarations are signed outflows; an equity distribution is a positive magnitude.
            if declared.concept_id == "fin.eq.distributions" or declared_value > 0:
                cash = abs(declared_value) - float(payable.value)
            else:
                cash = -(float(payable.value) + declared_value)
            if abs(cash) > 0.5:
                emit("fin.cf.distributions", abs(cash), [payable, declared], "SCHEDULE: cash dividends from payable movement and declared dividends")
    return out


def emit_schedule_concepts(facts, onto: Ontology):
    """Write schedule concepts that are already evidenced by stored statement lines."""
    usable = [
        fact for fact in facts
        if fact.status in ("SELECTED", "DERIVED") and fact.value is not None and fact.basis == "ACTUAL"
    ]
    have = {
        (fact.concept_id, fact.period_type, fact.period_end, dkey(fact.dimensions))
        for fact in usable
    }
    out = []

    def emit(concept_id, value, src, formula, *, dims=None, period_type=None, period_end=None, period_start=None, months_covered=None):
        if concept_id not in onto.concepts or not src:
            return None
        sample = src[0]
        dims = dict(dims or {})
        period_type = period_type or sample.period_type
        period_end = period_end or sample.period_end
        key = (concept_id, period_type, period_end, dkey(dims))
        if key in have:
            return None
        concept = onto.concepts[concept_id]
        fact = Fact(
            concept_id,
            value,
            concept["unit_type"],
            period_type,
            sample.period_start if period_start is None else period_start,
            period_end,
            sample.months_covered if months_covered is None else months_covered,
            "ACTUAL",
            dims,
            None,
            max((item.evidence_tier for item in src), default="B"),
            _inherit_locations(src),
            status="DERIVED",
            currency=next((item.currency for item in src if item.currency), None) if concept["unit_type"] == "CURRENCY" else None,
            derived_from=[item.fact_id for item in src],
            formula=formula,
            mapping={"calculation": "SCHEDULE"},
        )
        have.add(key)
        out.append(fact)
        return fact

    by_concept: dict[str, list] = defaultdict(list)
    for fact in usable:
        if not fact.dimensions:
            by_concept[fact.concept_id].append(fact)

    def undimensioned(concept_id, period_type=None, period_end=None):
        rows = [
            fact for fact in by_concept.get(concept_id, ())
            if (period_type is None or fact.period_type == period_type)
            and (period_end is None or fact.period_end == period_end)
        ]
        rows.sort(key=lambda fact: (0 if fact.status == "SELECTED" else 1, str(fact.period_end or "")))
        return rows

    for rent in undimensioned("fin.pl.opex.rent"):
        emit("lease.rent_expense_gaap", rent.value, [rent], "SCHEDULE: printed rent or lease expense")

    liability_periods = {
        (fact.period_type, fact.period_end)
        for fact in usable
        if fact.concept_id in {"fin.bs.lease_liabilities_current", "fin.bs.lease_liabilities_non_current"}
    }
    for period_type, period_end in liability_periods:
        parts = []
        for concept_id in ("fin.bs.lease_liabilities_current", "fin.bs.lease_liabilities_non_current"):
            rows = undimensioned(concept_id, period_type, period_end)
            if rows:
                parts.append(rows[0])
        if parts:
            emit("lease.lease_liability", sum(float(item.value) for item in parts), parts, "SCHEDULE: current plus non-current lease liabilities")

    for debt in undimensioned("drv.financial_debt"):
        emit("debt.balance", debt.value, [debt], "SCHEDULE: financial debt used as the facility balance")
    current_debt_periods = {(fact.period_type, fact.period_end) for fact in usable if fact.concept_id == "fin.bs.borrowings_current"}
    for period_type, period_end in current_debt_periods:
        rows = undimensioned("fin.bs.borrowings_current", period_type, period_end)
        if not rows:
            members = [
                fact for fact in usable
                if fact.concept_id == "fin.bs.borrowings_current" and fact.period_type == period_type and fact.period_end == period_end
            ]
            if members:
                emit("debt.maturity_amount", sum(float(item.value) for item in members), members, "SCHEDULE: current borrowings due within a year")
        else:
            emit("debt.maturity_amount", rows[0].value, [rows[0]], "SCHEDULE: current borrowings due within a year")

    equity_rows = undimensioned("fin.bs.equity")
    equity_by_end = {}
    for row in equity_rows:
        equity_by_end.setdefault(row.period_end, row)
    for row in equity_rows:
        emit("fin.eq.closing", row.value, [row], "SCHEDULE: closing equity from the balance sheet")
        prior_ends = sorted(end for end in equity_by_end if end and row.period_end and end < row.period_end)
        if prior_ends:
            prior = equity_by_end[prior_ends[-1]]
            emit(
                "fin.eq.opening",
                prior.value,
                [prior],
                "SCHEDULE: opening equity from the prior balance-sheet date",
                period_type=row.period_type,
                period_end=row.period_end,
                period_start=row.period_start,
                months_covered=row.months_covered,
            )

    for income in undimensioned("fin.pl.net_income"):
        emit("fin.eq.net_income", income.value, [income], "SCHEDULE: net income in the equity roll-forward")
    for issued in undimensioned("fin.cf.equity_issued"):
        emit("fin.eq.contributions", issued.value, [issued], "SCHEDULE: equity issued")
    distributions = undimensioned("fin.cf.distributions") or undimensioned("fin.cf.operating.other")
    for item in distributions:
        label = str((item.mapping or {}).get("row_label_as_read") or "").lower()
        if item.concept_id == "fin.cf.operating.other" and "dividend" not in label and "distribution" not in label:
            continue
        emit("fin.eq.distributions", abs(float(item.value)), [item], "SCHEDULE: dividends or distributions")
    for payable in undimensioned("fin.bs.dividends_payable"):
        emit("fin.divpay.closing", payable.value, [payable], "SCHEDULE: closing dividends payable")

    tax_periods = {
        (fact.period_type, fact.period_end)
        for fact in usable
        if fact.concept_id in {"fin.pl.profit_before_tax", "fin.pl.net_income"}
    }
    for period_type, period_end in tax_periods:
        if undimensioned("fin.pl.income_tax", period_type, period_end):
            continue
        pretax = undimensioned("fin.pl.profit_before_tax", period_type, period_end)
        income = undimensioned("fin.pl.net_income", period_type, period_end)
        if pretax and income:
            emit(
                "fin.pl.income_tax",
                float(pretax[0].value) - float(income[0].value),
                [pretax[0], income[0]],
                "SCHEDULE: profit before tax less net income",
            )

    inventory_periods = {(fact.period_type, fact.period_end) for fact in usable if fact.concept_id == "fin.bs.inventory"}
    for period_type, period_end in inventory_periods:
        if undimensioned("drv.inventory_days", period_type, period_end):
            continue
        stock = undimensioned("fin.bs.inventory", period_type, period_end)
        flow = undimensioned("fin.pl.cos.goods", "LTM", period_end) or undimensioned("fin.pl.cost_of_sales", "LTM", period_end) or undimensioned("fin.pl.cost_of_sales", "FY", period_end)
        if stock and flow and flow[0].value:
            emit("drv.inventory_days", float(stock[0].value) / float(flow[0].value) * 365, [stock[0], flow[0]], "SCHEDULE: inventory over cost of sales times 365")

    return out


def facts_from_rows(rows) -> list:
    """Rebuild period-engine facts from stored databook rows."""
    facts = []
    for row in rows:
        facts.append(
            Fact(
                row.get("concept_id"),
                row.get("value"),
                row.get("unit_type") or "CURRENCY",
                row.get("period_type"),
                row.get("period_start"),
                row.get("period_end"),
                row.get("months_covered") or 0,
                row.get("basis") or "ACTUAL",
                dict(row.get("dimensions") or {}),
                row.get("doc_id"),
                row.get("evidence_tier") or "B",
                list(row.get("source_location_ids") or []),
                status=row.get("status") or "CANDIDATE",
                currency=row.get("currency"),
                scale_applied=row.get("scale_applied") or 1,
                reason_code=row.get("reason_code"),
                reason_detail=row.get("reason_detail"),
                derived_from=list(row.get("derived_from") or []),
                formula=row.get("formula"),
                entity_id=row.get("entity_id") or "CONSOLIDATED",
                fact_id=row.get("fact_id"),
                mapping=dict(row.get("mapping") or {}),
            )
        )
    return facts


def stamp_adjustment_views(facts) -> None:
    """Give a printed adjustment total the EBITDA view named on its label.

    Detail lines stay unviewed so the bridge uses the printed total once.
    """
    from agetic_cdd_api.services_statement_reader import _adjustment_view

    for fact in facts:
        if fact.concept_id != "qoe.adjustment_amount":
            continue
        dims = dict(fact.dimensions or {})
        if dims.get("view"):
            continue
        label = str((fact.mapping or {}).get("row_label_as_read") or "")
        text = " ".join(label.lower().split())
        if not text.startswith("total ") or "adjustment" not in text:
            continue
        dims["view"] = _adjustment_view(label)
        dims.setdefault("adjustment", "total")
        fact.dimensions = dims


def _would_overwrite_printed_reported(fact, fact_id: str, by_id: dict) -> bool:
    """A calculated reported figure must not reuse the printed source line's id."""
    stored = by_id.get(str(fact_id)) or {}
    formula = str(getattr(fact, "formula", None) or "")
    if not formula.startswith("CALC-PL-08"):
        return False
    mapping = stored.get("mapping") or {}
    stored_formula = str(stored.get("formula") or "")
    return bool(mapping.get("row_label_as_read")) and not stored_formula.startswith("CALC-")


def refresh_stored_deal(deal_id: str) -> dict[str, Any]:
    """Rebuild derived schedule facts from the databook already stored for the deal."""
    from agetic_cdd_api.services_comparisons import comparison_facts
    from agetic_cdd_api.services_deal_profile import published_databook
    from agetic_cdd_api.services_fact_repository import remember_fact, update_facts
    from agetic_cdd_api.services_rule_checker import recheck_deal_rules

    published = published_databook(deal_id) or {}
    latest = dt.date.fromisoformat(str(published.get("latest_actual_month") or "2025-12-31")[:10])
    fye_month = int(str(published.get("fiscal_year_end") or "12-31").split("-")[0])
    policy = dict(published.get("ebitda_policy") or {})
    from agetic_cdd_api.services_statement_reader import store_printed_adjustment_totals

    store_printed_adjustment_totals(deal_id)
    rows = comparison_facts(deal_id)
    by_id = {str(row.get("fact_id")): row for row in rows if row.get("fact_id")}
    # get_fact is memory-only; stored rows must be remembered or every save is treated as a new insert.
    for row in rows:
        if row.get("fact_id"):
            remember_fact(row)
    facts = facts_from_rows(rows)
    stamp_adjustment_views(facts)
    dimension_updates = []
    for fact in facts:
        stored = by_id.get(str(fact.fact_id))
        if stored is not None and dict(stored.get("dimensions") or {}) != dict(fact.dimensions or {}):
            dimension_updates.append((fact.fact_id, {"dimensions": dict(fact.dimensions or {})}))
    if dimension_updates:
        update_facts(dimension_updates)
    adopt_source_subtotals(facts, {}, load_ontology())
    keep_calculated_reported_ebitda(facts)
    facts += emit_dividend_evidence(facts, load_ontology())
    facts = _recompute_after_selection(facts, load_ontology(), latest, fye_month, policy)
    chosen_ids = {}
    for row in rows:
        if not row.get("fact_id"):
            continue
        formula = str(row.get("formula") or "")
        calculated_reported = (
            row.get("concept_id") == "fin.pl.ebitda"
            and (row.get("dimensions") or {}).get("view") == "REPORTED"
            and formula.startswith("CALC-PL-08")
        )
        if row.get("status") not in {"SELECTED", "DERIVED"} and not calculated_reported:
            continue
        key = (
            row.get("concept_id"),
            row.get("period_type"),
            row.get("period_end"),
            row.get("basis"),
            tuple(sorted((str(k), str(v)) for k, v in (row.get("dimensions") or {}).items())),
        )
        previous = chosen_ids.get(key)
        if previous and calculated_reported:
            chosen_ids[key] = str(row["fact_id"])
        elif previous and row.get("concept_id") == "fin.pl.ebitda" and (row.get("dimensions") or {}).get("view") == "REPORTED":
            continue
        else:
            chosen_ids[key] = str(row["fact_id"])
    for fact in facts:
        if str(fact.fact_id) in by_id or fact.status not in {"SELECTED", "DERIVED"}:
            continue
        key = (
            fact.concept_id,
            fact.period_type,
            fact.period_end,
            fact.basis,
            tuple(sorted((str(k), str(v)) for k, v in (fact.dimensions or {}).items())),
        )
        if key in chosen_ids and not _would_overwrite_printed_reported(fact, chosen_ids[key], by_id):
            fact.fact_id = chosen_ids[key]
    keep_one_selected(facts)
    facts += emit_schedule_concepts(facts, load_ontology())
    facts += emit_dividend_evidence(facts, load_ontology())
    facts = _recompute_after_selection(facts, load_ontology(), latest, fye_month, policy)
    keep_calculated_reported_ebitda(facts)
    facts += run_calculations(facts, load_ontology(), policy, {"FM", "AS_AT"})
    facts = _refresh_period_rollups(facts, load_ontology(), latest, fye_month, policy)
    keep_calculated_reported_ebitda(facts)
    fill_printed_reported_fallback(facts, {}, load_ontology())
    # Roll-ups sum the monthly distribution facts; the cash identity is the annual figure.
    facts += emit_dividend_evidence(facts, load_ontology())
    # The last recompute drops CALC facts and writes new ids; reuse the stored id so the value updates.
    for fact in facts:
        if str(fact.fact_id) in by_id or fact.status not in {"SELECTED", "DERIVED"}:
            continue
        key = (
            fact.concept_id,
            fact.period_type,
            fact.period_end,
            fact.basis,
            tuple(sorted((str(k), str(v)) for k, v in (fact.dimensions or {}).items())),
        )
        if key in chosen_ids and not _would_overwrite_printed_reported(fact, chosen_ids[key], by_id):
            fact.fact_id = chosen_ids[key]
    stored = _save_many(facts, deal_id)
    rules = recheck_deal_rules(deal_id)
    return {"facts": len(stored), "flags": rules.get("flags") or []}
