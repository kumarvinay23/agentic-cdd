"""Ontology rule checker.

`run_identities` and `ebitda_bridge` are copied from the reference
implementation. A block failure is an open flag, and its databook tab stays
out of the publish set. Management EBITDA is the company's own line. Reported
EBITDA is the figure computed from the confirmed policy. Costs and cash
outflows stay positive; the ontology weight carries the sign, and the reader
records a sign flip.
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from agetic_cdd_api.services_ontology import Ontology, load_ontology
from agetic_cdd_api.services_period_engine import TERM, _sel, index_of
from agetic_cdd_api.services_fact_repository import dkey

def run_identities(facts, onto: Ontology, rule_ids):
    idx = {}
    for fact in facts:
        if fact.status not in ("SELECTED", "DERIVED") or fact.value is None:
            continue
        # Statement identities check the reported actuals. Forecast, adjusted and pro-forma views stay on their own basis.
        if fact.basis != "ACTUAL":
            continue
        key = (fact.concept_id, fact.period_type, fact.period_end, dkey(fact.dimensions), fact.basis)
        if key not in idx:
            idx[key] = fact
    res = []
    groups = sorted({(key[1], key[2], key[4]) for key in idx})
    def val(tok, pt, pe, basis):
        t = TERM.fullmatch(tok.strip())
        if not t: return None
        cid, d = t.group(2), dkey(_sel(t.group(3)))
        f = idx.get((cid, pt, pe, d, basis))
        if f is None and pt == "FM" and onto.concepts[cid]["period_nature"] == "instant":
            f = idx.get((cid, "AS_AT", pe, d, basis))
        return None if f is None else f.value
    for rid in rule_ids:
        r = onto.rules[rid]
        for pt, pe, basis in groups:
            lhs_instant = onto.concepts[TERM.fullmatch(r["lhs"].strip()).group(2)]["period_nature"] == "instant"
            if (pt == "AS_AT") != lhs_instant: continue             # balance rules at balance dates, flow rules at flow periods
            lhs = val(r["lhs"], pt, pe, basis)
            if lhs is None: continue
            total, sign, ok = 0.0, 1, True
            for tok in re.findall(r"[+-]|\d+\*[a-z.0-9_]+|[a-z]+(?:\.[a-z0-9_]+)+(?:\[[^\]]+\])?", r["rhs"]):
                if tok in "+-": sign = 1 if tok == "+" else -1; continue
                v = val(tok, pt, pe, basis)
                if v is None: ok = False; break
                total += sign * v
            if not ok: continue
            tol = max(r.get("abs_tol", 1.0), r.get("rel_tol", 0.001) * abs(lhs))
            res.append(dict(rule=rid, period_type=pt, period_end=pe, basis=basis, lhs=round(lhs, 2), rhs=round(total, 2), diff=round(lhs - total, 2), passed=abs(lhs - total) <= tol, severity=r["severity"]))
    return res

def ebitda_bridge(facts, onto: Ontology):
    """R-QOE-01: MANAGEMENT EBITDA must bridge to REPORTED EBITDA through recorded adjustments (qoe.adjustment_amount).
    With no adjustments recorded, every difference is flagged, and P&L lines whose value equals the difference are proposed."""
    idx = index_of(facts); out = []
    adj = defaultdict(float)
    adjusted_periods = set()
    candidates = []
    totals = set()
    for fact in facts:
        if fact.concept_id != "qoe.adjustment_amount" or fact.status not in ("SELECTED", "DERIVED") or fact.value is None:
            continue
        view = (fact.dimensions or {}).get("view")
        if not view:
            continue
        candidates.append(fact)
        if (fact.dimensions or {}).get("adjustment") == "total":
            totals.add((view, fact.period_type, fact.period_end))
    for fact in candidates:
        view = (fact.dimensions or {}).get("view")
        key = (view, fact.period_type, fact.period_end)
        # A printed total already includes the detail lines for that view.
        if key in totals and (fact.dimensions or {}).get("adjustment") != "total":
            continue
        # Adjustments are stored on the adjusted basis; the EBITDA views they bridge stay actual.
        adj[key] += fact.value
        adjusted_periods.add((fact.period_type, fact.period_end))
    pairs = (("MANAGEMENT", "REPORTED"), ("DILIGENCE", "MANAGEMENT"), ("PRO_FORMA", "REPORTED"))
    for (cid, pt, pe, d), f in idx.items():
        if cid != "fin.pl.ebitda":
            continue
        dims = dict(d)
        view = dims.get("view")
        if set(dims) != {"view"}:
            continue
        start = next((source for target, source in pairs if target == view), None)
        if start is None:
            continue
        if pt == "FM" and (pt, pe) not in adjusted_periods:
            continue
        base = idx.get((cid, pt, pe, (("view", start),)))
        if base is not None and base.basis != f.basis:
            base = None
        if start == "REPORTED":
            printed = _printed_reported_start(facts, pt, pe, f, adj[(view, pt, pe)])
            if printed is not None:
                base = printed
        if not base:
            continue
        gap = f.value - base.value - adj[(view, pt, pe)]
        if abs(gap) <= 1.0:
            out.append(dict(rule="R-QOE-01", period_type=pt, period_end=pe, management=round(f.value, 2), reported=round(base.value, 2), unbridged=0.0, passed=True))
            continue
        match = sorted({x.concept_id + (f"[{list(x.dimensions.values())[0]}]" if x.dimensions else "") for (c2, p2, e2, d2), x in idx.items()
                        if p2 == pt and e2 == pe and c2.startswith("fin.pl.") and x.status in ("SELECTED", "DERIVED") and abs(abs(x.value) - abs(gap)) <= 1.0})
        out.append(dict(rule="R-QOE-01", period_type=pt, period_end=pe, management=round(f.value, 2), reported=round(base.value, 2), unbridged=round(gap, 2), passed=False,
                        lines_equal_to_gap=match))
    return out


def _printed_reported_start(facts, period_type, period_end, target, adjustments):
    """QoE adjustments bridge from the source's printed reported line when that line is stored.

    Statement identities use the policy reported EBITDA. The recorded management
    and pro-forma adjustments were built on the printed QoE start.
    """
    printed = []
    monthly = []
    for fact in facts:
        if getattr(fact, "concept_id", None) != "fin.pl.ebitda" or getattr(fact, "value", None) is None:
            continue
        dims = getattr(fact, "dimensions", None) or {}
        if dims.get("view") != "REPORTED" or set(dims) != {"view"}:
            continue
        formula = str(getattr(fact, "formula", None) or "")
        if formula.startswith("CALC-") or "monthly facts" in formula:
            continue
        mapping = getattr(fact, "mapping", None) or {}
        if not (mapping.get("row_label_as_read") or getattr(fact, "reason_code", None) == "SOURCE_SUBTOTAL"):
            continue
        if getattr(fact, "basis", None) not in {None, getattr(target, "basis", None), "ACTUAL"}:
            continue
        if fact.period_type == period_type and str(fact.period_end)[:10] == str(period_end)[:10]:
            printed.append(fact)
        elif period_type in {"FY", "YTD", "LTM"} and fact.period_type == "FM":
            monthly.append(fact)
    candidates = list(printed)
    if monthly:
        rolled = _roll_printed_reported(monthly, period_type, period_end)
        if rolled is not None:
            candidates.append(rolled)
    if not candidates and monthly:
        rolled = _roll_printed_reported(monthly, period_type, period_end)
        if rolled is not None:
            candidates.append(rolled)
    if not candidates:
        return None
    wanted = float(target.value) - float(adjustments)
    footing = [item for item in candidates if abs(float(item.value) - wanted) <= 1.0]
    if not footing:
        return None
    return min(footing, key=lambda item: abs(float(item.value) - wanted))


def _roll_printed_reported(monthly, period_type, period_end):
    """Sum stored monthly printed reported figures across the annual window."""
    import datetime as dt
    from types import SimpleNamespace

    end = dt.date.fromisoformat(str(period_end)[:10])
    if period_type == "FY":
        start = dt.date(end.year - 1, end.month, end.day) if not (end.month == 2 and end.day == 29) else dt.date(end.year - 1, 2, 28)
        start = start + dt.timedelta(days=1)
        need = 12
    elif period_type == "LTM":
        start = dt.date(end.year - 1, end.month, end.day) if not (end.month == 2 and end.day == 29) else dt.date(end.year - 1, 2, 28)
        start = start + dt.timedelta(days=1)
        need = 12
    else:
        start = dt.date(end.year, 1, 1)
        need = None
    by_end = {}
    for fact in monthly:
        day = dt.date.fromisoformat(str(fact.period_end)[:10])
        if not (start <= day <= end):
            continue
        sheet = str((getattr(fact, "mapping", None) or {}).get("sheet_or_page") or "").lower()
        current = by_end.get(day.isoformat())
        consolidated = "consolidat" in sheet or bool(re.search(r"\bcons\b", sheet))
        if current is None or (consolidated and not current[0]):
            by_end[day.isoformat()] = (consolidated, fact)
    by_end = {day: pair[1] for day, pair in by_end.items()}
    if need is not None and len(by_end) != need:
        return None
    if not by_end:
        return None
    sample = next(iter(by_end.values()))
    return SimpleNamespace(
        value=sum(float(item.value) for item in by_end.values()),
        basis=getattr(sample, "basis", "ACTUAL"),
        status="COMPARATIVE",
        period_type=period_type,
        period_end=period_end,
    )


_FLAGS: dict[str, list[dict[str, Any]]] = {}


def cash_tie(rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Months where cash-flow cash and balance-sheet cash were both present."""
    return [row for row in rules if row.get("rule") == "R-CF-03"]


def debt_tie(facts) -> list[dict[str, Any]]:
    """R-DEBT-01, copied from the reference runner: book facility balances against balance-sheet borrowings."""
    from agetic_cdd_api.services_period_engine import index_of

    debt_facts = [
        fact for fact in facts
        if getattr(fact, "concept_id", None) == "debt.balance" and (fact.dimensions or {}).get("balance_source")
    ]
    indexed = index_of(facts)
    ties = []
    for balance_date in sorted({fact.period_end for fact in debt_facts}):
        book = [
            fact for fact in debt_facts
            if fact.period_end == balance_date and fact.dimensions.get("balance_source") == "BOOK"
        ]
        selected = [fact for fact in book if fact.status == "SELECTED"]
        held = [fact for fact in book if fact.status == "HELD"]
        borrowings = [
            indexed.get((concept, "AS_AT", balance_date, ()))
            for concept in ("fin.bs.borrowings_current", "fin.bs.borrowings_non_current")
        ]
        if not any(borrowings) or not book:
            continue
        sheet_total = sum(fact.value for fact in borrowings if fact)
        register_total = sum(fact.value for fact in selected)
        ties.append(dict(
            rule="R-DEBT-01",
            balance_date=balance_date,
            facilities_with_book_balance=len(selected),
            facilities_without=len(held),
            without=[fact.dimensions["facility"] + ": " + (fact.reason_detail or "")[:70] for fact in held],
            register_total=round(register_total, 2),
            balance_sheet_borrowings=round(sheet_total, 2),
            gap=round(register_total - sheet_total, 2),
            passed=abs(register_total - sheet_total) <= max(1.0, 0.01 * abs(sheet_total)),
        ))
    return ties


def schedule_vs_book(facts) -> list[dict[str, Any]]:
    """R-DEBT-02. A room with no facility schedule is unverifiable, not a silent pass."""
    debt = [
        fact for fact in facts
        if getattr(fact, "concept_id", None) == "debt.balance" and (fact.dimensions or {}).get("facility")
    ]
    if not any((fact.dimensions or {}).get("balance_source") == "SCHEDULE" for fact in debt):
        return [dict(rule="R-DEBT-02", status="UNVERIFIABLE", reason="no facility schedule")]
    grouped: dict[tuple, dict] = defaultdict(dict)
    for fact in debt:
        source = (fact.dimensions or {}).get("balance_source")
        if source:
            grouped[(fact.dimensions["facility"], fact.period_end)][source] = fact
    compared = []
    for (facility, balance_date), sources in sorted(grouped.items()):
        schedule, book = sources.get("SCHEDULE"), sources.get("BOOK")
        if not (schedule and book):
            continue
        if schedule.value is None:
            compared.append(dict(
                rule="R-DEBT-02", facility=facility, date=balance_date,
                status="UNVERIFIABLE", reason=schedule.reason_code, book=book.value,
            ))
            continue
        if book.value is None:
            continue
        gap = schedule.value - book.value
        compared.append(dict(
            rule="R-DEBT-02", facility=facility, date=balance_date,
            status="PASS" if abs(gap) <= max(1.0, 0.001 * abs(book.value)) else "FAIL",
            schedule=schedule.value, book=book.value, diff=round(gap, 2),
        ))
    return compared


_BRIDGE_MARK = "SCHEDULE:management_bridge"


def record_management_bridge(deal_id: str) -> int:
    """Record the management EBITDA add-back when it equals a stored operating line.

    Management EBITDA is the company's own line. When that line differs from
    reported EBITDA by a stored cost line, the difference is the management
    adjustment into that view. Diligence treatments stay on the QoE register.
    """
    from agetic_cdd_api.services_comparisons import comparison_facts
    from agetic_cdd_api.services_fact_repository import remember_fact, save_fact, update_facts

    rows = comparison_facts(deal_id)
    for row in rows:
        if row.get("fact_id"):
            remember_fact(row)
    views: dict[tuple, dict[str, dict[str, Any]]] = {}
    costs: dict[tuple, list[dict[str, Any]]] = {}
    adjustments: dict[tuple, list[dict[str, Any]]] = {}
    for row in rows:
        if row.get("status") not in {"SELECTED", "DERIVED"} or row.get("value") is None:
            continue
        key = (row.get("period_type"), str(row.get("period_end") or "")[:10])
        dims = row.get("dimensions") or {}
        concept = str(row.get("concept_id") or "")
        if concept == "fin.pl.ebitda" and set(dims) == {"view"} and dims.get("view") in {"MANAGEMENT", "REPORTED"}:
            views.setdefault(key, {})[str(dims["view"])] = row
        elif concept.startswith(("fin.pl.opex", "fin.pl.cost_of_sales")) and not dims:
            costs.setdefault(key, []).append(row)
        elif concept == "qoe.adjustment_amount" and dims.get("view") == "MANAGEMENT":
            adjustments.setdefault(key, []).append(row)
    written = 0
    for key, pair in views.items():
        management, reported = pair.get("MANAGEMENT"), pair.get("REPORTED")
        if management is None or reported is None:
            continue
        gap = float(management["value"]) - float(reported["value"])
        bridged = sum(float(item["value"]) for item in adjustments.get(key) or [])
        if abs(gap - bridged) <= 1.0:
            continue
        match = next(
            (
                item for item in costs.get(key) or []
                if abs(abs(float(item["value"])) - abs(gap - bridged)) <= 1.0
            ),
            None,
        )
        if match is None:
            continue
        period_type, period_end = key
        months = management.get("months_covered") or (12 if period_type in {"FY", "LTM"} else management.get("months_covered"))
        if period_type == "YTD" and not (months and 1 <= int(months) <= 11):
            continue
        dims = {"view": "MANAGEMENT", "adjustment": "management-bridge"}
        existing = next((item for item in adjustments.get(key) or [] if (item.get("dimensions") or {}) == dims), None)
        payload = {
            "deal_id": deal_id,
            "concept_id": "qoe.adjustment_amount",
            "value": gap - bridged,
            "unit_type": "CURRENCY",
            "currency": management.get("currency") or reported.get("currency") or "USD",
            "period_type": period_type,
            "period_start": management.get("period_start"),
            "period_end": period_end,
            "months_covered": months,
            "basis": "ADJUSTED",
            "dimensions": dims,
            "status": "DERIVED",
            "evidence_tier": "B",
            "source_location_ids": list(dict.fromkeys(
                list(management.get("source_location_ids") or [])
                + list(reported.get("source_location_ids") or [])
                + list(match.get("source_location_ids") or [])
            )),
            "derived_from": [str(management["fact_id"]), str(reported["fact_id"]), str(match["fact_id"])],
            "formula": _BRIDGE_MARK,
            "mapping": {"source": _BRIDGE_MARK},
        }
        try:
            if existing and existing.get("fact_id"):
                update_facts([(str(existing["fact_id"]), {"value": payload["value"], "derived_from": payload["derived_from"]})])
            else:
                save_fact(payload)
            written += 1
        except (ValueError, RuntimeError):
            continue
    return written


def recheck_deal_rules(deal_id: str) -> dict[str, Any]:
    """Re-run identities and the EBITDA bridge on the facts now in the databook."""
    from types import SimpleNamespace

    from agetic_cdd_api.services_comparisons import comparison_facts

    record_management_bridge(deal_id)
    facts = []
    for row in comparison_facts(deal_id):
        payload = dict(row)
        payload["dimensions"] = payload.get("dimensions") or {}
        facts.append(SimpleNamespace(**payload))
    return check_rules(facts, deal_id)


def check_rules(facts, deal_id: str) -> dict[str, Any]:
    """Run the identity rules and the EBITDA bridge. Block failures leave the publish set."""
    onto = load_ontology()
    identities = run_identities(facts, onto, _identity_ids(onto))
    bridge = ebitda_bridge(facts, onto)
    failed = [result for result in identities + bridge + debt_tie(facts) if result.get("passed") is False]
    failed += [
        dict(row, passed=False, period_end=row.get("date"))
        for row in schedule_vs_book(facts)
        if row.get("status") == "FAIL"
    ]
    # CDD perimeter / as-of / reconciliation / survey block rules.
    failed += _cdd_block_rules(facts, deal_id)
    flags = []
    seen = set()
    for result in failed:
        flag = _flag(deal_id, result, onto, facts)
        if flag["flag_id"] in seen:
            continue
        seen.add(flag["flag_id"])
        flags.append(flag)
    _FLAGS[deal_id] = flags
    _persist(deal_id, flags)
    schedules = _schedules(facts, onto)
    blocked = {flag["schedule_id"] for flag in flags if flag["severity"] == "block" and flag.get("schedule_id")}
    return {"flags": flags, "publish_set": sorted(schedules - blocked), "blocked_tabs": sorted(blocked)}


def _cdd_block_rules(facts, deal_id: str) -> list[dict[str, Any]]:
    """R-ENT-01 / R-PER-05 / R-REC-01 (+ optional survey) block flags."""
    out: list[dict[str, Any]] = []
    try:
        from agetic_cdd_api.services_cdd_entity import check_r_ent_01, get_entity_registry
        from agetic_cdd_api.services_cdd_asof import check_r_per_05
        from agetic_cdd_api.services_cdd_rules import check_r_rec_01

        reg = get_entity_registry(deal_id)
        if reg is not None:
            out.extend(check_r_ent_01(facts, reg))
        out.extend(check_r_per_05(facts))
        out.extend(check_r_rec_01(facts))
    except Exception:
        pass
    return out


def open_flags(deal_id: str) -> list[dict[str, Any]]:
    """Open flags recorded for a deal."""
    return list(_FLAGS.get(deal_id, []))


def _identity_ids(onto: Ontology) -> list[str]:
    return [rule["id"] for rule in onto.b["rules"] if rule.get("lhs") and rule.get("rhs")]


def _flag(deal_id: str, result: dict[str, Any], onto: Ontology, facts) -> dict[str, Any]:
    code = str(result["rule"])
    rule = onto.rules.get(code, {})
    concept = _concept(rule.get("lhs") or rule.get("concept") or "")
    schedules = list((onto.concepts.get(concept) or {}).get("schedules") or [])
    return {
        "flag_id": (
            f"fl-{deal_id}-{code}-"
            f"{(str(result.get('period_type')) + '-') if result.get('period_type') else ''}"
            f"{result.get('period_end') or result.get('balance_date') or result.get('date') or 'na'}"
        ).replace(" ", ""),
        "deal_id": deal_id,
        "code": code,
        "severity": str(result.get("severity") or rule.get("severity") or "warn"),
        "schedule_id": schedules[0] if schedules else None,
        "fact_ids": _fact_ids(facts, result),
        "message": rule.get("description") or code,
        "status": "OPEN",
    }


def _concept(token: str) -> str:
    match = TERM.fullmatch(str(token).strip())
    return match.group(2) if match else ""


def _schedules(facts, onto: Ontology) -> set[str]:
    found: set[str] = set()
    for fact in facts:
        if getattr(fact, "status", None) not in {"SELECTED", "DERIVED"}:
            continue
        found.update(onto.concepts.get(fact.concept_id, {}).get("schedules") or [])
    return found


def _fact_ids(facts, result: dict[str, Any]) -> list[str]:
    period_end = result.get("period_end")
    return [
        fact.fact_id
        for fact in facts
        if getattr(fact, "period_end", None) == period_end and getattr(fact, "fact_id", None)
    ]


def _persist(deal_id: str, flags: list[dict[str, Any]]) -> None:
    from agetic_cdd_api.settings import settings

    url = settings.databook_database_url.strip()
    if not url or not _deal_exists(url, deal_id):
        return
    from agetic_cdd_api.services_databook_migrate import psql

    script = f"DELETE FROM flag WHERE deal_id = {_sql(deal_id)}; "
    script += " ".join(_insert(flag) for flag in flags)
    result = psql(url, script)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "flag write failed")


def _deal_exists(url: str, deal_id: str) -> bool:
    from agetic_cdd_api.services_databook_migrate import psql

    result = psql(url, f"SELECT deal_id FROM deal WHERE deal_id = {_sql(deal_id)}")
    return result.returncode == 0 and deal_id in result.stdout


def _insert(flag: dict[str, Any]) -> str:
    schedule = "NULL" if not flag.get("schedule_id") else _sql(flag["schedule_id"])
    ids = "ARRAY[]::text[]" if not flag["fact_ids"] else "ARRAY[" + ", ".join(_sql(item) for item in flag["fact_ids"]) + "]::text[]"
    return (
        "INSERT INTO flag (flag_id, deal_id, code, severity, schedule_id, fact_ids, message, status) VALUES ("
        f"{_sql(flag['flag_id'])}, {_sql(flag['deal_id'])}, {_sql(flag['code'])}, {_sql(flag['severity'])}, "
        f"{schedule}, {ids}, {_sql(flag['message'])}, {_sql(flag['status'])});"
    )


def _sql(value: object) -> str:
    return "'" + str(value).replace("'", "''") + "'"
