"""Operations Dashboard builder — 5-sheet Excel workbook from Deep Dive stores.

Sheets:
  1. Executive Dashboard — KPI scorecard + RAG + figure validation + workflow findings
  2. Customer Analysis — segments, concentration, stickiness, satisfaction
  3. Operational & Risk — supplier landscape, ops risk register, cost breakdown
  4. Financial Analysis — multi-year metric grid, P&L, capital structure
  5. Source Data — provenance fact rows (metric × year × value × agent)

KPI selection, RAG status, figure validation, and year columns are derived from
agent-output shapes (keys, units, overlapping values) — not hardcoded deal values.
Headline Revenue / EBITDA / Gross Margin prefer the released databook when present.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from agetic_cdd_api.report_builder_base import (
    BuildContext,
    ReportBuilder,
    _evt,
    bind_report_print_ctx,
    recover_truncated_report_text,
    sanitize_report_prose,
)
from agetic_cdd_api.report_store import report_artifact_dir
from agetic_cdd_api.routers_reports import register_builder
from agetic_cdd_api.services_deals import deals_root

# ---------------------------------------------------------------------------
# Style constants
# ---------------------------------------------------------------------------
_HEADER_FONT = Font(bold=True, color="FFFFFF", size=11)
_HEADER_FILL = PatternFill(start_color="1F3864", end_color="1F3864", fill_type="solid")
_SUBHEADER_FONT = Font(bold=True, size=11)
_WARN_FILL = PatternFill(start_color="FFC000", end_color="FFC000", fill_type="solid")
_ONTRACK_FILL = PatternFill(start_color="70AD47", end_color="70AD47", fill_type="solid")
_ATRISK_FILL = PatternFill(start_color="FF4444", end_color="FF4444", fill_type="solid")
_THIN_BORDER = Border(
    left=Side(style="thin"), right=Side(style="thin"),
    top=Side(style="thin"), bottom=Side(style="thin"),
)

_FY_KEY_RE = re.compile(r"^fy(\d{4})_value$", re.I)
_FY_IN_NAME_RE = re.compile(r"(?:^|_)(?:fy)?(\d{4})(?:_|$)", re.I)
_SKIP_SPEC_KEYS = frozenset({
    "document", "dd_code", "sources", "empty", "slug", "track", "coverage",
    "extractor", "extract_source", "vdr_backed", "llm_refined", "metrics",
    "raw", "as_of", "scale", "unit", "label", "note", "notes",
})


def _rag_fill(status: str) -> PatternFill | None:
    s = (status or "").lower()
    if s in ("on-track", "on track", "green"):
        return _ONTRACK_FILL
    if s in ("at-risk", "at risk", "red", "below target", "critical", "high"):
        return _ATRISK_FILL
    if s in ("monitor", "warn", "amber", "medium", "gap"):
        return _WARN_FILL
    return None


def _safe_num(v: Any) -> Any:
    if v is None:
        return "-"
    if isinstance(v, (int, float)):
        return v
    try:
        return float(v)
    except (ValueError, TypeError):
        return v


def _grid_display(value: Any, family: str) -> Any:
    """Print a grid cell with unit-aware rounding so raw floats do not ship."""
    if value is None:
        return "-"
    try:
        num = float(value)
    except (TypeError, ValueError):
        return value
    return _format_display(num, "", family)


def _approx_equal(a: float, b: float, *, rel: float = 0.001, abs_tol: float = 0.005) -> bool:
    """True when databook and Full Metric Grid agree within a tight band.

    QBO-vs-model gaps like 7.528 vs 7.558 (~40 bps) must flag as disagreement.
    """
    if a == b:
        return True
    scale = max(abs(a), abs(b), 1.0)
    return abs(a - b) <= max(abs_tol, rel * scale)


def _write_header_row(ws, row: int, headers: list[str]) -> None:
    for ci, h in enumerate(headers, 1):
        cell = ws.cell(row=row, column=ci, value=h)
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
        cell.border = _THIN_BORDER
        cell.alignment = Alignment(horizontal="center", wrap_text=True)


def _write_row(ws, row: int, values: list, bold: bool = False) -> None:
    for ci, v in enumerate(values, 1):
        cell = ws.cell(row=row, column=ci, value=v)
        cell.border = _THIN_BORDER
        if bold:
            cell.font = Font(bold=True)


def _auto_width(ws, min_width: int = 10, max_width: int = 50) -> None:
    for col in ws.columns:
        mx = min_width
        for cell in col:
            if cell.value:
                mx = max(mx, min(len(str(cell.value)), max_width))
        ws.column_dimensions[get_column_letter(col[0].column)].width = mx + 2


def _get_agent(ctx: BuildContext, key: str) -> dict:
    return ctx.agent_outputs.get(key, {})


def _get_spec(ctx: BuildContext, key: str) -> dict:
    agent = _get_agent(ctx, key)
    return agent.get("spec", {}) if isinstance(agent, dict) else {}


def _humanize(key: str) -> str:
    """Turn snake/camel metric keys into readable labels with unit hints."""
    k = key.strip()
    suffix = ""
    if k.endswith("_pct"):
        k, suffix = k[:-4], " (%)"
    elif k.endswith("_inr_cr"):
        k, suffix = k[:-7], " (INR Cr)"
    elif k.endswith("_usd_m"):
        k, suffix = k[:-6], " (USD M)"
    elif k.endswith("_inr"):
        k, suffix = k[:-4], " (INR)"
    elif k.endswith("_days"):
        k, suffix = k[:-5], " (Days)"
    elif k.endswith("_ratio"):
        k, suffix = k[:-6], " (x)"
    k = _FY_IN_NAME_RE.sub("_", k)
    k = re.sub(r"_+", " ", k).strip()
    label = k.replace("_", " ").title()
    for acro in ("Ebitda", "Ebit", "Nps", "Grr", "Nrr", "Cac", "Ltv", "Wacc", "Asp", "Bom", "Capex", "Fcf"):
        label = label.replace(acro, acro.upper())
    return label + suffix


_OPS_COUNT_STUB_RE = re.compile(
    r"(?i)^(?:"
    r"\d+\s+.+\([^)]*s\)"
    r"|\d+\s+(?:evidenced|hypothesis|additional vs plan)"
    r"|fact ledger:"
    r"|.+:\s*\d+\s+file\(s\)"
    r"|quality\s+pass"
    r"|qa\s+\d"
    r"|placeholder"
    r"|databook promoted"
    r")"
)
_OPS_HYPOTHESIS_DUMP_RE = re.compile(
    r"(?i)(?:^\[?hypothesis\]|\bdata warnings\b).{0,80}(?:n/?a\s+n/?a|\b0\s+0\s+0\b)"
)
_OPS_PASTE_RE = re.compile(
    r"(?i)("
    r"contract potential:"
    r"|revenue today\*"
    r"|monthly retention"
    r"|consistency\s+--"
    r"|;\s*;"
    r")"
)


def ops_finding_unusable(text: str) -> bool:
    """True when a workflow finding is a count stub, dump, or empty label."""
    raw = re.sub(r"\s+", " ", str(text or "")).strip()
    if not raw:
        return True
    if _OPS_COUNT_STUB_RE.search(raw):
        return True
    if _OPS_HYPOTHESIS_DUMP_RE.search(raw):
        return True
    if re.match(r"(?i)^\[hypothesis\]", raw) and raw.lower().count("n/a") >= 2:
        return True
    if re.match(r"(?i)^target:\s*", raw):
        return True
    if _OPS_PASTE_RE.search(raw):
        return True
    if len(raw) > 280 and raw.count("$") >= 3 and raw.count(".") < 2:
        return True
    words = re.findall(r"[A-Za-z]{3,}", raw)
    if len(words) < 3 and not re.search(r"\d", raw):
        return True
    return False


def ops_spec_finding_lines(agent: dict[str, Any] | None) -> list[str]:
    """Named risk / weakness lines already stored on the agent spec."""
    if not isinstance(agent, dict):
        return []
    spec = agent.get("spec") if isinstance(agent.get("spec"), dict) else {}
    out: list[str] = []
    for key in ("risk_items", "risk_register", "observed_weaknesses", "key_person_exposure"):
        rows = spec.get(key)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            title = (
                row.get("risk")
                or row.get("weakness")
                or row.get("person")
                or row.get("name")
                or ""
            )
            detail = (
                row.get("evidence")
                or row.get("root_cause")
                or row.get("what_depends")
                or row.get("exposure")
                or ""
            )
            line = str(title or "").strip()
            if detail:
                line = f"{line}: {detail}".strip(": ")
            if line and not ops_finding_unusable(line):
                out.append(line)
    insight = spec.get("insight_snapshot")
    if isinstance(insight, str) and insight.strip() and not ops_finding_unusable(insight):
        out.append(insight.strip())
    return out


def ops_print_findings(agent: dict[str, Any] | None, *, limit: int = 2) -> list[str]:
    """Prefer readable agent findings; fall back to named spec rows, never dumps."""
    from agetic_cdd_api.services_metric_hygiene import filter_insight_lines

    if not isinstance(agent, dict):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for text in filter_insight_lines(agent.get("findings") or []):
        if ops_finding_unusable(text):
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
        if len(out) >= limit:
            return out
    if out:
        return out
    for text in ops_spec_finding_lines(agent):
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
        if len(out) >= limit:
            break
    return out


def _pl_year_number(line: dict[str, Any] | None, year: int, col: str) -> float | None:
    if not isinstance(line, dict):
        return None
    status = line.get("fy_status") if isinstance(line.get("fy_status"), dict) else {}
    if status.get(str(year)) in {"doubtful", "missing"}:
        return None
    if year in (line.get("doubtful_years") or []) or year in (line.get("missing_years") or []):
        return None
    return _as_float(line.get(col))


def revenue_ebitda_summary_rows(
    *,
    pl_lines: list[Any] | None,
    fy_cols: list[tuple[int, str]],
    grid_by_family: dict[str, dict[int, float]],
    closed_fy: int | None = None,
    deal_slug: str | None = None,
) -> tuple[list[list[Any]], str]:
    """Closed-year Revenue & EBITDA summary.

    Prefer a released P&L figure. When that cell is doubtful or missing, use the
    Full Metric Grid figure already printed above and label the revenue basis.
    """
    rev = next(
        (
            line for line in (pl_lines or [])
            if isinstance(line, dict) and _canonical_family(str(line.get("line_item", ""))) == "revenue"
        ),
        None,
    )
    ebitda = next(
        (
            line for line in (pl_lines or [])
            if isinstance(line, dict)
            and _canonical_family(str(line.get("line_item", ""))) == "ebitda"
            and "%" not in str(line.get("line_item", ""))
        ),
        None,
    )
    years = sorted({int(yr) for yr, _col in fy_cols})
    years.extend(
        year for year in sorted((grid_by_family.get("revenue") or {}))
        if year not in years
    )
    years.extend(
        year for year in sorted((grid_by_family.get("ebitda") or {}))
        if year not in years
    )
    years = sorted(set(years))
    if closed_fy is not None:
        years = [year for year in years if int(year) <= int(closed_fy)]
    col_for = {int(yr): col for yr, col in fy_cols}
    used_grid_revenue = False
    rows: list[list[Any]] = []
    prev_rev: float | None = None
    for year in years:
        col = col_for.get(year, f"fy{year}_value")
        rv = _pl_year_number(rev, year, col)
        ev = _pl_year_number(ebitda, year, col)
        if rv is None:
            grid_rv = (grid_by_family.get("revenue") or grid_by_family.get("total_revenue") or {}).get(year)
            if isinstance(grid_rv, (int, float)):
                rv = float(grid_rv)
                if abs(rv) >= 1_000:
                    rv = rv / 1_000_000.0
                used_grid_revenue = True
        if ev is None:
            grid_ev = (grid_by_family.get("ebitda") or {}).get(year)
            if isinstance(grid_ev, (int, float)):
                ev = float(grid_ev)
        try:
            from agetic_cdd_api.services_pack_basis import labelled_fy_ebitda_views

            labelled = labelled_fy_ebitda_views(deal_slug).get(int(year))
            if labelled is not None:
                _view, value, _currency = labelled
                ev = value / 1_000_000.0 if abs(value) >= 1000 else value
        except Exception:
            pass
        growth: Any = "-"
        if isinstance(rv, float) and isinstance(prev_rev, float) and prev_rev != 0:
            growth = f"{round((rv - prev_rev) / abs(prev_rev) * 100, 1)}%"
        margin: Any = "-"
        if isinstance(rv, float) and isinstance(ev, float) and rv != 0:
            margin = f"{round(ev / rv * 100, 2)}%"
        rows.append([
            f"FY{year}",
            _grid_display(rv, "revenue") if isinstance(rv, float) else "-",
            _grid_display(ev, "ebitda") if isinstance(ev, float) else "-",
            growth,
            margin,
        ])
        if isinstance(rv, float):
            prev_rev = rv
    note = ""
    if used_grid_revenue:
        note = (
            "Revenue in this summary uses the Full Metric Grid when the databook "
            "release marks the revenue cell doubtful or missing."
        )
    return rows, note


def _ops_finding_prose(
    text: str,
    ctx: BuildContext,
    *,
    company: str | None,
    sources: list[Any] | None,
) -> str:
    """Recover a truncated workflow finding and strip leftover ellipsis marks."""
    cleaned = recover_truncated_report_text(str(text or ""), ctx)
    cleaned = sanitize_report_prose(
        cleaned,
        company=company if isinstance(company, str) else None,
        sources=sources if isinstance(sources, list) else None,
    )
    cleaned = recover_truncated_report_text(cleaned, ctx)
    if "…" in cleaned or "..." in cleaned or "\u2026" in cleaned:
        cleaned = recover_truncated_report_text(cleaned, ctx)
    return cleaned


def _deal_closed_fy(deal_slug: str | None) -> int | None:
    """Last closed fiscal year for history grids / KPIs (O7)."""
    slug = str(deal_slug or "").strip()
    if not slug:
        return None
    try:
        from agetic_cdd_api.services_cdd_databook import deal_history_cutoff

        _latest, closed_fy = deal_history_cutoff(slug)
        return closed_fy
    except Exception:
        return None


_MONEY_FAMILIES = frozenset({
    "revenue",
    "ebitda",
    "ebit",
    "gross_profit",
    "net_income",
    "cash",
    "liquidity",
    "cost_of_sales",
    "cogs",
    "opex",
    "capex",
    "labor_cost",
    "sga",
    "nwc",
    "cim_ebitda",
    "accounts_payable",
    "accounts_receivable",
    "inventory",
    "current_assets",
    "current_liabilities",
    "total_assets",
    "total_liabilities",
    "total_equity",
    "net_change_in_cash",
    "operating_cash_flow",
    "dividends",
    "burn",
    "avg_monthly_burn",
    "net_burn",
})

_FAMILY_LABELS = {
    "revenue": "Revenue",
    "cost_of_sales": "Cost of Sales",
    "ebitda": "EBITDA",
    "cash": "Cash",
    "gross_profit": "Gross Profit",
    "net_income": "Net Income",
    "cim_ebitda": "CIM EBITDA",
    "yoy_growth": "YoY Growth",
}

_RAW_USD_FLOOR = 100_000.0


def _scale_family(family: str) -> str:
    """Map ops families onto metric-hygiene money families."""
    if family in {"cost_of_sales", "cogs"}:
        return "cogs"
    if family.endswith("_usd"):
        return family[: -len("_usd")]
    return family


def _canonical_family(name: str) -> str:
    """Collapse metric names into comparable families for conflict detection."""
    s = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    s = re.sub(r"_(doubtful|missing|mixed|proven)$", "", s)
    s = _FY_IN_NAME_RE.sub("_", s)
    s = re.sub(r"_+", "_", s).strip("_")
    for suf in ("_pct", "_inr_cr", "_usd_m", "_inr", "_value"):
        if s.endswith(suf):
            s = s[: -len(suf)]
    aliases = {
        "net_revenue": "revenue",
        "revenue_usd": "revenue",
        "rev_actual_usd": "revenue",
        "rev_actual": "revenue",
        "total_revenue": "revenue",
        "total_revenues": "revenue",
        "gross_margin": "gross_margin",
        "adj_ebitda": "ebitda",
        "adjusted_ebitda": "ebitda",
        "ebitda_usd": "ebitda",
        "cogs": "cost_of_sales",
        "cost_of_goods_sold": "cost_of_sales",
        "net_income_usd": "net_income",
        "cim_ebitda_usd": "cim_ebitda",
        "ebitda_cim_usd": "cim_ebitda",
        "ebitda_cim": "cim_ebitda",
        "revenue_growth_percent": "yoy_growth",
        "revenue_growth": "yoy_growth",
        "liquidity": "cash",
        "cash_equivalents": "cash",
        "cash_and_equivalents": "cash",
        "closing_cash": "cash",
        "ending_cash": "cash",
        "cash_balance": "cash",
        "cash_at_bank": "cash",
        "net_change_in_cash": "net_change_in_cash",
        "change_in_cash": "net_change_in_cash",
        "avg_selling_price": "asp",
        "selling_price": "asp",
        "grr": "grr",
        "nrr": "nrr",
        "gross_revenue_retention": "grr",
        "net_revenue_retention": "nrr",
        "customer_acquisition_cost": "cac",
        "cac_inr": "cac",
        "ltv_inr": "ltv",
        "estimated_3_year_ltv": "ltv",
        "ltv_cac_ratio": "ltv_cac",
        "wacc_pct": "wacc",
    }
    if s in aliases:
        return aliases[s]
    if "dividend" in s:
        return "dividends"
    if "burn" in s:
        return "burn" if "avg" not in s and "monthly" not in s else "avg_monthly_burn"
    if "ebitda" in s and "cim" in s:
        return "cim_ebitda"
    # Cash-flow movements are not closing cash.
    if "net_change" in s or "change_in_cash" in s:
        return "net_change_in_cash"
    if "cash_flow" in s or s.startswith("operating_cash") or s.startswith("free_cash"):
        return s
    # Closing Cash / Ending Cash Balance → cash family for quarantine.
    if s == "cash" or s.endswith("_cash") or s.startswith("cash_"):
        return "cash"
    return s


@dataclass
class MetricFact:
    family: str
    label: str
    value: float
    year: int | None = None
    unit: str = ""
    agent_key: str = ""
    agent_name: str = ""
    sources: list[str] = field(default_factory=list)


@dataclass
class KpiRow:
    name: str
    latest: Any
    yoy: Any
    rag: str
    period: str = ""


def _period_tag(year: int, period_type: str | None) -> str:
    """FY2025A / FY2030P — never leave plan years looking like current run-rate."""
    pt = (period_type or "").strip().lower()
    if pt in {"actual", "ltm", "last twelve months"}:
        suffix = "A"
    elif pt in {"forecast", "plan", "budget", "projected", "estimate"}:
        suffix = "P"
    elif "e" in pt:
        suffix = "E"
    else:
        suffix = ""
    return f"FY{year}{suffix}" if year else ""


def _as_float(v: Any) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v.replace(",", "").strip())
        except ValueError:
            return None
    return None


def _year_from_key(key: str) -> int | None:
    m = _FY_IN_NAME_RE.search(key)
    return int(m.group(1)) if m else None


def _unit_from_path(path: tuple[str, ...], explicit: str = "") -> str:
    if explicit:
        return explicit
    joined = "_".join(path).lower()
    if joined.endswith("_pct") or ("margin" in joined and "pct" in joined):
        return "%"
    if "inr_cr" in joined:
        return "INR Cr"
    if "usd_m" in joined:
        return "USD M"
    if joined.endswith("_inr") or "_inr" in joined:
        return "INR"
    if joined.endswith("_days"):
        return "Days"
    return ""


def _normalize_metric_fact(fact: MetricFact) -> MetricFact:
    """Canonicalize family and convert raw USD money facts into millions."""
    family = _canonical_family(fact.family or fact.label)
    if not fact.family:
        family = _canonical_family(fact.label or family)
    value = float(fact.value)
    unit = fact.unit or ""
    unit_l = unit.lower()
    label_l = (fact.label or "").lower()
    if "day" in label_l or family.endswith("_days") or family.endswith(" days"):
        return MetricFact(
            family=family,
            label=fact.label,
            value=value,
            year=fact.year,
            unit="Days",
            agent_key=fact.agent_key,
            agent_name=fact.agent_name,
            sources=list(fact.sources),
        )
    raw_usd = (
        ("usd" in unit_l and "m" not in unit_l and "million" not in unit_l)
        or (fact.family or "").endswith("_usd")
        or label_l.endswith(" usd")
        or label_l.endswith("_usd")
        or unit_l in {"", "count", "usd"}
    )
    money_family = family in _MONEY_FAMILIES or "burn" in family
    if money_family and raw_usd and abs(value) >= _RAW_USD_FLOOR:
        value = value / 1_000_000.0
        unit = "USD M"
    return MetricFact(
        family=family,
        label=_FAMILY_LABELS.get(family, fact.label),
        value=value,
        year=fact.year,
        unit=unit,
        agent_key=fact.agent_key,
        agent_name=fact.agent_name,
        sources=list(fact.sources),
    )


def harvest_metric_facts(ctx: BuildContext) -> list[MetricFact]:
    """Collect numeric facts across all agent specs for scorecard / validation / grid."""
    facts: list[MetricFact] = []

    # Prefer Databook *released* metrics first (canonical FY history — P0).
    try:
        from agetic_cdd_api.services_databook_consume import (
            load_current_release_metrics_for_slug,
            released_as_metric_fact_dicts,
        )

        release = load_current_release_metrics_for_slug(ctx.deal_slug)
        if release is not None:
            for d in released_as_metric_fact_dicts(release):
                status = str(d.get("databook_status") or "proven")
                label = str(d["label"])
                if status == "doubtful":
                    label = f"{label} (doubtful)"
                facts.append(
                    MetricFact(
                        family=_canonical_family(str(d.get("family") or label)),
                        label=label,
                        value=float(d["value"]),
                        year=d.get("year"),
                        unit=str(d.get("unit") or ""),
                        agent_key="databook",
                        agent_name="Databook",
                        sources=list(d.get("sources") or []),
                    )
                )
    except Exception:
        pass

    for agent_key, agent in ctx.agent_outputs.items():
        if not isinstance(agent, dict):
            continue
        spec = agent.get("spec")
        if not isinstance(spec, dict):
            continue
        agent_name = agent.get("agentName") or agent_key.replace("_", " ").title()
        sources = list(agent.get("sources") or spec.get("sources") or [])

        for list_key in ("pl_lines", "segments", "price_points", "kpi_gaps", "bom_components"):
            rows = spec.get(list_key)
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                name = (
                    row.get("line_item")
                    or row.get("name")
                    or row.get("label")
                    or row.get("kpi")
                    or row.get("category")
                    or ""
                )
                if not name:
                    continue
                unit = str(row.get("unit") or "")
                year_vals: dict[int, float] = {}
                for rk, rv in row.items():
                    m = _FY_KEY_RE.match(str(rk))
                    if m:
                        num = _as_float(rv)
                        if num is not None:
                            year_vals[int(m.group(1))] = num
                if year_vals:
                    for yr, num in year_vals.items():
                        facts.append(MetricFact(
                            family=_canonical_family(str(name)),
                            label=str(name),
                            value=num,
                            year=yr,
                            unit=unit,
                            agent_key=agent_key,
                            agent_name=agent_name,
                            sources=sources,
                        ))
                for vk in ("value", "share_pct"):
                    if vk not in row:
                        continue
                    num = _as_float(row.get(vk))
                    if num is None:
                        continue
                    label = str(name)
                    if label.lower() == "asp":
                        label = "Avg Selling Price"
                    facts.append(MetricFact(
                        family=_canonical_family(str(name)),
                        label=label,
                        value=num,
                        year=None,
                        unit=unit or _unit_from_path((str(name), vk)),
                        agent_key=agent_key,
                        agent_name=agent_name,
                        sources=sources,
                    ))

        metric_dict_keys = (
            "retention_metrics", "cost_metrics", "cash_metrics", "buying_metrics",
            "leverage_ratios", "dcf_metrics", "performance_metrics", "revenue_mix",
        )
        for sk, sv in spec.items():
            if sk in _SKIP_SPEC_KEYS or not isinstance(sv, dict):
                continue
            is_metric_dict = sk.endswith("_metrics") or sk.endswith("_ratios") or sk in metric_dict_keys
            if not is_metric_dict:
                if not all(v is None or isinstance(v, (int, float)) for v in sv.values()):
                    continue
            for mk, mv in sv.items():
                num = _as_float(mv)
                if num is None:
                    continue
                facts.append(MetricFact(
                    family=_canonical_family(str(mk)),
                    label=_humanize(str(mk)),
                    value=num,
                    year=_year_from_key(str(mk)),
                    unit=_unit_from_path((str(mk),)),
                    agent_key=agent_key,
                    agent_name=agent_name,
                    sources=sources,
                ))

        for sk, sv in spec.items():
            if sk in _SKIP_SPEC_KEYS or isinstance(sv, (dict, list)):
                continue
            num = _as_float(sv)
            if num is None:
                continue
            facts.append(MetricFact(
                family=_canonical_family(str(sk)),
                label=_humanize(str(sk)),
                value=num,
                year=_year_from_key(str(sk)),
                unit=_unit_from_path((str(sk),)),
                agent_key=agent_key,
                agent_name=agent_name,
                sources=sources,
            ))

    return [_normalize_metric_fact(f) for f in facts]


def _is_percent_family(family: str) -> bool:
    f = (family or "").lower()
    return (
        "margin" in f
        or "growth" in f
        or f.endswith("_percent")
        or "grr" in f
        or "nrr" in f
        or "share" in f
        or f in {"wacc", "yoy_growth", "retention"}
    )


def _format_display(value: float, unit: str = "", family: str = "") -> Any:
    if unit == "%" or _is_percent_family(family):
        from agetic_cdd_api.report_builder_base import coerce_percent_points

        pct_family = family
        if "nrr" in (family or "").lower():
            pct_family = "nrr"
        elif "grr" in (family or "").lower():
            pct_family = "grr"
        pp = coerce_percent_points(float(value), family=pct_family, unit=unit or "%")
        return f"{pp:.2f}".rstrip("0").rstrip(".") + "%"
    if unit == "INR Cr":
        return f"{value:g} INR Cr"
    if unit == "INR" or family in ("cac", "ltv", "asp"):
        return f"INR {value:,.0f}"
    if family == "ltv_cac" or unit == "x":
        return f"{value:g}x"
    if abs(value) >= 1_000_000:
        return f"{value:,.0f}"
    # Money in store millions — round to 2–3 dp so 0.571761 does not ship raw.
    if family in {
        "revenue",
        "ebitda",
        "ebit",
        "gross_profit",
        "net_income",
        "cash",
        "liquidity",
        "nwc",
        "capex",
        "opex",
        "cost_of_sales",
        "cogs",
        "labor_cost",
        "sga",
        "gross_profit",
        "cim_ebitda",
        "net_change_in_cash",
        "operating_cash_flow",
        "accounts_payable",
        "accounts_receivable",
        "dividends",
        "burn",
        "avg_monthly_burn",
        "net_burn",
    } or (unit or "").upper() in {"USD M", "M", "$M"}:
        return f"{float(value):.3f}".rstrip("0").rstrip(".")
    if isinstance(value, float):
        if abs(value - round(value)) < 1e-9 and abs(value) >= 20:
            return int(round(value))
        return float(f"{value:.3f}")
    return value


def _rag_for_metric(
    family: str,
    value: float,
    *,
    yoy: float | None = None,
    prior: float | None = None,
) -> str:
    """Family-based RAG rules (thresholds are rule families, not deal-specific values)."""
    f = family.lower()
    declined = prior is not None and value < prior
    if yoy is not None and ("growth" in f or f == "revenue"):
        return "On-Track" if yoy > 0 else "At-Risk"
    if "margin" in f or f in ("gross_margin", "ebitda_margin"):
        if value < 0:
            return "At-Risk"
        if value < 15:
            return "At-Risk"
        if declined:
            drop = (prior - value) / max(abs(prior), 1e-9)
            return "At-Risk" if drop >= 0.15 else "Monitor"
        return "On-Track"
    if f in ("ebitda", "ebit", "net_income", "ufcf"):
        if value < 0:
            return "At-Risk"
        if declined:
            drop = (prior - value) / max(abs(prior), 1e-9)
            return "At-Risk" if drop >= 0.15 else "Monitor"
        return "On-Track"
    if "churn" in f:
        return "At-Risk" if value > 20 else "Monitor"
    if f in ("nrr", "grr", "retention"):
        return "At-Risk" if value < 90 else "On-Track"
    if f == "ltv_cac" or "ltv_cac" in f:
        return "On-Track" if value >= 3 else "At-Risk"
    if f in ("cac", "wacc", "asp", "cash", "liquidity"):
        return "Monitor"
    if "burn" in f:
        burn_m = value if abs(value) < 1_000 else value / 1_000_000.0
        return "At-Risk" if burn_m > 0.05 else "Monitor"
    return "Monitor"


def _overlay_period_types(
    preferred: list[dict[str, Any]],
    agent_lines: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Copy fy*_period_type tags from agent P&L onto released lines (by family).

    Released databook values are SoT for amounts; agent tags keep actual vs
    forecast discrimination for YoY "Latest" selection.
    """
    agent_by_fam: dict[str, dict[str, Any]] = {}
    for line in agent_lines:
        if not isinstance(line, dict):
            continue
        fam = _canonical_family(str(line.get("line_item") or line.get("metric_key") or ""))
        if fam:
            agent_by_fam[fam] = line
    out: list[dict[str, Any]] = []
    for line in preferred:
        if not isinstance(line, dict):
            continue
        row = dict(line)
        fam = _canonical_family(str(row.get("line_item") or row.get("metric_key") or ""))
        src = agent_by_fam.get(fam)
        if src:
            for k, v in src.items():
                if str(k).endswith("_period_type") and isinstance(v, str) and v.strip():
                    row[k] = v.strip().lower()
        out.append(row)
    return out


def ops_cash_pack_check(
    facts: list[MetricFact],
    pl_lines: list[dict],
    *,
    closed_fy: int | None = None,
) -> bool:
    """True when scorecard cash equals latest closed-year cash on the financial grid."""
    from agetic_cdd_api.services_pack_basis import ops_cash_matches_series

    kpis = {k.name: k for k in derive_kpi_scorecard(facts, pl_lines, closed_fy=closed_fy)}
    cash = kpis.get("Cash & Equivalents")
    _years, grid_rows = build_year_metric_grid(facts, closed_fy=closed_fy)
    grid_by_family = {
        _canonical_family(str(label)): dict(by_year) for label, by_year in grid_rows
    }
    if cash is None:
        return False
    return ops_cash_matches_series(cash.latest, grid_by_family, closed_fy=closed_fy)


def overlay_labelled_ebitda_facts(
    facts: list[MetricFact],
    deal_slug: str | None,
) -> list[MetricFact]:
    """Use the labelled databook EBITDA view on scorecard and financial rows."""
    from agetic_cdd_api.services_pack_basis import labelled_fy_ebitda_views

    views = labelled_fy_ebitda_views(deal_slug)
    if not views:
        return facts
    out: list[MetricFact] = []
    seen: set[int] = set()
    for fact in facts:
        family = _canonical_family(fact.family or fact.label)
        if family == "ebitda" and fact.year in views:
            view, value, _currency = views[int(fact.year)]
            printed = value / 1_000_000.0 if abs(value) >= 1000 else value
            out.append(
                MetricFact(
                    family="ebitda",
                    label=f"EBITDA ({view} view)",
                    value=printed,
                    year=fact.year,
                    unit=fact.unit or "USD M",
                    agent_key="databook",
                    agent_name=fact.agent_name or "Databook",
                    sources=list(fact.sources),
                )
            )
            seen.add(int(fact.year))
            continue
        out.append(fact)
    for year, (view, value, _currency) in views.items():
        if year in seen:
            continue
        printed = value / 1_000_000.0 if abs(value) >= 1000 else value
        out.append(
            MetricFact(
                family="ebitda",
                label=f"EBITDA ({view} view)",
                value=printed,
                year=year,
                unit="USD M",
                agent_key="databook",
                agent_name="Databook",
                sources=[],
            )
        )
    return out


def derive_kpi_scorecard(
    facts: list[MetricFact],
    pl_lines: list[dict],
    *,
    closed_fy: int | None = None,
    deal_slug: str | None = None,
) -> list[KpiRow]:
    """Build scorecard from P&L YoY logic + latest facts by family priority.

    Headline Revenue / EBITDA / Gross Margin prefer **released databook** year
    series when present, then agent facts / P&L lines to fill gaps. Tagged
    actuals beat plan years — never the terminal plan year when earlier
    actuals exist.
    """
    from datetime import date

    from agetic_cdd_api.report_builder_base import coerce_percent_points

    kpis: list[KpiRow] = []
    seen: set[str] = set()
    facts = overlay_labelled_ebitda_facts(sanitize_metric_facts_scale(facts), deal_slug)

    rev_by_year: dict[int, float] = {}
    ebitda_by_year: dict[int, float] = {}
    gm_by_year: dict[int, float] = {}
    type_by_year: dict[int, str] = {}

    # 1) Released databook first (canonical FY history).
    databook_rev_years: set[int] = set()
    databook_ebitda_years: set[int] = set()
    databook_gm_years: set[int] = set()
    for fact in facts:
        if fact.year is None or fact.agent_key != "databook":
            continue
        family = _canonical_family(fact.family or fact.label)
        if family == "revenue":
            rev_by_year[fact.year] = fact.value
            databook_rev_years.add(fact.year)
        elif family == "ebitda":
            ebitda_by_year[fact.year] = fact.value
            databook_ebitda_years.add(fact.year)
        elif family == "gross_margin":
            gm_by_year[fact.year] = fact.value
            databook_gm_years.add(fact.year)

    # 2) Agent facts fill gaps only — never overwrite released cells.
    agent_rev_years: set[int] = set()
    for fact in facts:
        if fact.year is None or fact.agent_key == "databook":
            continue
        family = _canonical_family(fact.family or fact.label)
        if family == "revenue":
            if fact.year not in rev_by_year:
                rev_by_year[fact.year] = fact.value
            agent_rev_years.add(fact.year)
        elif family == "ebitda":
            ebitda_by_year.setdefault(fact.year, fact.value)
        elif family == "gross_margin":
            gm_by_year.setdefault(fact.year, fact.value)

    # Prefer released coverage for lock/cluster; else agent revenue years.
    lock_rev_years = databook_rev_years or agent_rev_years

    for line in pl_lines:
        if not isinstance(line, dict):
            continue
        item = str(line.get("line_item") or line.get("metric_key") or "")
        years: dict[int, float] = {}
        for k, v in line.items():
            m = _FY_KEY_RE.match(str(k))
            if m:
                num = _as_float(v)
                if num is not None:
                    yr = int(m.group(1))
                    years[yr] = num
                    pt = line.get(f"fy{yr}_period_type")
                    if isinstance(pt, str) and pt.strip():
                        type_by_year.setdefault(yr, pt.strip().lower())
        fam = _canonical_family(item)
        # Fill gaps only. When a released/agent revenue history exists, do not
        # extend the headline with later plan-only years from the other source.
        if fam == "revenue":
            for yr, val in years.items():
                if lock_rev_years and yr not in lock_rev_years and yr > max(lock_rev_years):
                    continue
                rev_by_year.setdefault(yr, val)
        elif fam == "ebitda" and "%" not in item:
            for yr, val in years.items():
                ebitda_by_year.setdefault(yr, val)
        elif fam == "gross_margin" or "gross margin" in item.lower():
            for yr, val in years.items():
                gm_by_year.setdefault(yr, val)

    # Quarantine raw-$ spills that arrived via pl_lines after fact sanitize.
    from agetic_cdd_api.services_metric_hygiene import (
        dominant_scale_reference,
        millions_like,
        value_fits_scale,
    )

    def _scale_filter_years(by_year: dict[int, float], family: str) -> dict[int, float]:
        if len(by_year) < 1:
            return by_year
        ref = dominant_scale_reference(by_year.values(), family=family)
        return {
            y: v
            for y, v in by_year.items()
            if value_fits_scale(v, ref, family=family)
        }

    rev_by_year = _scale_filter_years(rev_by_year, "revenue")
    ebitda_by_year = _scale_filter_years(ebitda_by_year, "ebitda")
    gm_by_year = _scale_filter_years(gm_by_year, "gross_margin")

    def _prefer_actual_years(by_year: dict[int, float], *, lock_years: set[int] | None = None) -> list[int]:
        """Prefer tagged actuals over plan/forecast — never terminal plan year as 'Latest'.

        Hard-cap at the latest closed calendar FY so Full Metric Grid plan years
        (FY2026–FY2030) cannot flip the headline YoY even when mis-tagged actual
        or when period_type tags were stripped by databook release overlays.
        """
        closed = int(closed_fy) if closed_fy is not None else (date.today().year - 1)
        forecastish = {"forecast", "plan", "budget", "projected", "estimate"}
        actualish = {"actual", "ltm", "last twelve months", "year to date", "ytd"}

        def _is_forecast(y: int) -> bool:
            return type_by_year.get(y) in forecastish

        eligible = [y for y in by_year if not _is_forecast(y)]
        # Prefer history through closed FY; only admit current calendar year if
        # explicitly tagged actual/YTD (never bare untagged future plan years).
        capped = [y for y in eligible if y <= closed]
        if len(capped) < 2:
            cur = date.today().year
            capped = [
                y for y in eligible
                if y <= closed or (y == cur and type_by_year.get(y) in actualish)
            ]
        # Never fall back to untagged plan years after the closed FY.
        pool = capped if capped else [y for y in eligible if y <= closed]

        actuals = sorted(y for y in pool if type_by_year.get(y) in actualish)
        if len(actuals) >= 2:
            return actuals
        if len(actuals) == 1:
            prior = sorted(y for y in pool if y < actuals[0])
            if prior:
                return [prior[-1], actuals[0]]
            return actuals

        if lock_years:
            near = sorted(y for y in pool if y in lock_years)
            if len(near) >= 2:
                return near
        near = sorted(pool)
        if len(near) >= 2:
            if near[-1] - near[0] > 4:
                cluster_end = near[0] + 3
                cluster = [y for y in near if y <= cluster_end]
                if len(cluster) >= 2:
                    return cluster
            return near
        return sorted(pool)

    closed_cap = int(closed_fy) if closed_fy is not None else (date.today().year - 1)

    def _closed_pair(by_year: dict[int, float], prefer: list[int]) -> tuple[int, int] | None:
        years = [y for y in prefer if y <= closed_cap]
        if len(years) < 2:
            years = sorted(y for y in by_year if y <= closed_cap)
        if len(years) < 2:
            return None
        return years[-2], years[-1]

    if len(rev_by_year) >= 2:
        prefer = _prefer_actual_years(rev_by_year, lock_years=lock_rev_years or None)
        pair = _closed_pair(rev_by_year, prefer)
        if pair is None:
            y0 = y1 = None
        else:
            y0, y1 = pair
        if y0 is not None and y1 is not None and rev_by_year[y0] != 0:
            yoy = round((rev_by_year[y1] - rev_by_year[y0]) / abs(rev_by_year[y0]) * 100, 1)
            period = _period_tag(y1, type_by_year.get(y1))
            kpis.append(KpiRow(
                "Revenue Growth (YoY)",
                f"{yoy}% ({period})" if period else f"{yoy}%",
                f"{yoy}%",
                _rag_for_metric("revenue_growth", yoy, yoy=yoy),
                period=period,
            ))
            seen.add("revenue_growth")

    if gm_by_year and "gross_margin" not in seen:
        prefer = _prefer_actual_years(gm_by_year, lock_years=databook_gm_years or None)
        closed_gm = [y for y in prefer if y <= closed_cap] or sorted(y for y in gm_by_year if y <= closed_cap)
        yr = closed_gm[-1] if closed_gm else None
        if yr is not None:
            val = coerce_percent_points(gm_by_year[yr], family="gross_margin", unit="%")
            prior_years = [y for y in closed_gm if y < yr]
            prior_val = (
                coerce_percent_points(gm_by_year[prior_years[-1]], family="gross_margin", unit="%")
                if prior_years
                else None
            )
            period = _period_tag(yr, type_by_year.get(yr))
            display = _format_display(val, "%", "gross_margin")
            kpis.append(KpiRow(
                "Gross Margin",
                f"{display} ({period})" if period else display,
                "-",
                _rag_for_metric("gross_margin", val, prior=prior_val),
                period=period,
            ))
            seen.add("gross_margin")
    if ebitda_by_year:
        prefer = _prefer_actual_years(
            ebitda_by_year, lock_years=databook_ebitda_years or None
        )
        closed_ebitda = [y for y in prefer if y <= closed_cap] or sorted(
            y for y in ebitda_by_year if y <= closed_cap
        )
        yr = closed_ebitda[-1] if closed_ebitda else None
        if yr is not None:
            ebitda = ebitda_by_year[yr]
            prior_years = [y for y in closed_ebitda if y < yr]
            prior_ebitda = ebitda_by_year[prior_years[-1]] if prior_years else None
            period = _period_tag(yr, type_by_year.get(yr))
            ebitda_disp = _format_display(ebitda, "USD M", "ebitda")
            view_label = ""
            try:
                from agetic_cdd_api.services_pack_basis import labelled_fy_ebitda_views

                labelled = labelled_fy_ebitda_views(deal_slug).get(int(yr))
                if labelled:
                    view_label = f"{labelled[0]} view"
            except Exception:
                view_label = ""
            shown = f"{ebitda_disp} ({view_label})" if view_label else ebitda_disp
            kpis.append(KpiRow(
                "EBITDA",
                f"{shown} ({period})" if period else shown,
                "-",
                _rag_for_metric("ebitda", ebitda, prior=prior_ebitda),
                period=period,
            ))
            seen.add("ebitda")
            if yr in rev_by_year and rev_by_year[yr] != 0:
                margin = round(ebitda / rev_by_year[yr] * 100, 2)
                prior_margin = None
                if prior_years and prior_years[-1] in rev_by_year and rev_by_year[prior_years[-1]] != 0:
                    prior_margin = round(
                        ebitda_by_year[prior_years[-1]] / rev_by_year[prior_years[-1]] * 100, 2
                    )
                margin_disp = _format_display(margin, "%", "ebitda_margin")
                kpis.append(KpiRow(
                    "EBITDA Margin",
                    f"{margin_disp} ({period})" if period else margin_disp,
                    "-",
                    _rag_for_metric("ebitda_margin", margin, prior=prior_margin),
                    period=period,
                ))
                seen.add("ebitda_margin")
            prior_rev_years = [y for y in sorted(rev_by_year) if y < yr]
            if (
                "revenue_growth" not in seen
                and prior_rev_years
                and rev_by_year.get(prior_rev_years[-1]) not in (None, 0)
                and yr in rev_by_year
            ):
                growth = round(
                    (rev_by_year[yr] - rev_by_year[prior_rev_years[-1]]) / abs(rev_by_year[prior_rev_years[-1]]) * 100,
                    1,
                )
                growth_disp = _format_display(growth, "%", "yoy_growth")
                kpis.append(KpiRow(
                    "Revenue Growth",
                    f"{growth_disp} ({period})" if period else growth_disp,
                    "-",
                    _rag_for_metric("yoy_growth", growth),
                    period=period,
                ))
                seen.add("yoy_growth")
                seen.add("revenue_growth")

    latest_by_family: dict[str, MetricFact] = {}
    for fact in facts:
        family = _canonical_family(fact.family or fact.label)
        # Skip raw-$ cash / liquidity spills on the scorecard.
        if family in {"cash", "liquidity"} and not millions_like(
            fact.value, family="cash", unit=fact.unit
        ):
            continue
        if family in {"cash", "liquidity"}:
            label = (fact.label or "").lower()
            if any(tok in label for tok in ("net change", "change in cash", "cash flow")):
                continue
            if fact.year is not None and fact.year > closed_cap:
                continue
        prev = latest_by_family.get(family)
        if prev is None:
            latest_by_family[family] = fact
            continue
        if fact.year and (prev.year is None or fact.year > prev.year):
            if family in {"cash", "liquidity"} and fact.year > closed_cap:
                continue
            latest_by_family[family] = fact

    # Order only — presence is data-driven from harvested facts
    priority = [
        "gross_margin", "asp", "cash", "liquidity", "ltv", "cac", "ltv_cac", "wacc", "nrr", "grr",
    ]
    label_overrides = {
        "asp": "Avg Selling Price",
        "cash": "Cash & Equivalents",
        "liquidity": "Cash & Equivalents",
        "ltv": "Estimated 3-Year LTV",
        "cac": "Customer Acquisition Cost (CAC)",
        "ltv_cac": "LTV / CAC Ratio",
        "wacc": "WACC",
        "nrr": "Net Revenue Retention",
        "grr": "Gross Revenue Retention",
        "gross_margin": "Gross Margin",
    }

    for fam in priority:
        display_fam = "cash" if fam == "liquidity" else fam
        if display_fam in seen or fam in seen:
            continue
        fact = latest_by_family.get(fam)
        if not fact:
            continue
        name = label_overrides.get(fam, fact.label)
        display = _format_display(fact.value, fact.unit or ("USD M" if fam == "cash" else ""), fam)
        if fam == "cash" and fact.year:
            display = f"{display} ({_period_tag(fact.year, None)})"
        if fam == "ltv_cac":
            display = f"{fact.value:g}x"
        from agetic_cdd_api.report_builder_base import coerce_percent_points

        rag_val = (
            coerce_percent_points(float(fact.value), family=fam, unit=fact.unit or "%")
            if fam in {"gross_margin", "ebitda_margin", "grr", "nrr", "wacc"}
            else fact.value
        )
        kpis.append(KpiRow(name, display, "-", _rag_for_metric(fam, float(rag_val))))
        seen.add(display_fam)

    return kpis


# Families too generic to treat as figure conflicts (valuation bands, booleans, etc.)
_CONFLICT_SKIP_FAMILIES = frozenset({
    "high", "low", "mid", "base", "empty", "slug", "count", "true", "false",
    "order", "idx", "id", "score",
})


def detect_figure_conflicts(facts: list[MetricFact], *, rel_tol: float = 0.05) -> list[tuple[str, str, str]]:
    """Compare same-family facts across agents; emit WARN rows when values disagree.

    When Databook has promoted a (family, year), skip agent WARNs for that key —
    the promoted figure is authoritative.
    """
    by_key: dict[tuple[str, int | None], list[MetricFact]] = defaultdict(list)
    for f in facts:
        if f.family in _CONFLICT_SKIP_FAMILIES or len(f.family) < 3:
            continue
        by_key[(f.family, f.year)].append(f)

    warnings: list[tuple[str, str, str]] = []
    for (family, year), group in sorted(by_key.items(), key=lambda x: (x[0][0], x[0][1] or 0)):
        databook_facts = [f for f in group if f.agent_key == "databook"]
        if databook_facts:
            # Canonical value present — do not surface cross-agent WARN noise.
            continue
        by_agent: dict[str, MetricFact] = {}
        for f in group:
            by_agent.setdefault(f.agent_key, f)
        if len(by_agent) < 2:
            continue
        values = list(by_agent.values())
        base = values[0].value
        has_conflict = False
        for other in values[1:]:
            denom = max(abs(base), abs(other.value), 1e-9)
            if abs(base - other.value) / denom > rel_tol:
                has_conflict = True
                break
        if not has_conflict:
            continue
        scale_note = ""
        nums = [v.value for v in values]
        nonzero = [abs(n) for n in nums if n != 0]
        if nonzero and max(nonzero) / min(nonzero) >= 100:
            scale_note = f" Possible unit/scale mismatch (ratio ~{max(nonzero) / min(nonzero):,.0f}x)."
        year_bit = f" for FY{year}" if year else ""
        detail_parts = [
            f"{f.value:g} ({f.agent_name}" + (f"; {f.sources[0]}" if f.sources else "") + ")"
            for f in values
        ]
        finding = (
            f"Agents disagree on {family}{year_bit}: "
            + "; ".join(detail_parts)
            + "."
            + scale_note
            + " Confirm which figure is authoritative."
        )
        warnings.append(("WARN", "source conflict", finding))
    return warnings


def _yoy_points(value: float) -> float:
    raw = float(value)
    if abs(raw) <= 2.5:
        return raw * 100.0
    return raw


def _revenue_by_year(facts: list[MetricFact]) -> dict[int, float]:
    by_year: dict[int, float] = {}
    ordered = sorted(facts, key=lambda f: 0 if f.agent_key == "databook" else 1)
    for fact in ordered:
        family = _canonical_family(fact.family or fact.label)
        if family != "revenue" or fact.year is None:
            continue
        year = int(fact.year)
        value = float(fact.value)
        current = by_year.get(year)
        if current is None or (abs(current) < 1e-9 and abs(value) > 1e-9):
            by_year[year] = value
        elif fact.agent_key == "databook" and abs(value) > 1e-9:
            by_year[year] = value
    return by_year


def _implied_yoy(revenue: dict[int, float], year: int | None) -> float | None:
    if year is None:
        return None
    prior = revenue.get(int(year) - 1)
    latest = revenue.get(int(year))
    if latest is None or prior in (None, 0):
        return None
    return (latest - prior) / abs(prior) * 100.0


def _yoy_off_scale(value: float, implied: float | None) -> bool:
    if implied is None:
        return False
    points = _yoy_points(value)
    return abs(points - implied) > 25 and abs(points) > 50


def sanitize_metric_facts_scale(facts: list[MetricFact]) -> list[MetricFact]:
    """Quarantine raw-$ spills even when they sit in the released databook.

    Builds a dominant USD-M / ratio reference per family across *all* sources,
    then drops year-stamped cells (databook or agent) that do not fit that
    scale. Zero-vs-material stubs are also dropped. This stops released
    EBITDA=98097 / Revenue=53876 from poisoning the Ops scorecard and grid.
    """
    from agetic_cdd_api.services_fdd_claims import is_zero_claim_false_gap
    from agetic_cdd_api.services_metric_hygiene import (
        dominant_scale_reference,
        millions_like,
        value_fits_scale,
    )

    by_family: dict[str, list[MetricFact]] = defaultdict(list)
    for f in facts:
        by_family[_normalize_metric_fact(f).family].append(_normalize_metric_fact(f))
    revenue_years = _revenue_by_year([item for group in by_family.values() for item in group])

    kept: list[MetricFact] = []
    for family, group in by_family.items():
        scale_fam = _scale_family(family)
        year_vals = [f.value for f in group if f.year is not None]
        ref = dominant_scale_reference(year_vals, family=scale_fam)
        # Prefer a millions-like databook median when available. A mixed
        # raw-$ / USD M cluster must not keep the raw median as reference.
        db_year_vals = [
            f.value
            for f in group
            if f.agent_key == "databook"
            and f.year is not None
            and millions_like(f.value, family=scale_fam, unit=f.unit)
        ]
        db_ref = dominant_scale_reference(db_year_vals, family=scale_fam)
        if db_ref is not None:
            ref = db_ref

        family_kept: list[MetricFact] = []
        for f in group:
            if f.year is None:
                family_kept.append(f)
                continue
            if family in {"yoy_growth", "revenue_growth", "revenue_growth_percent"} and abs(f.value) > 200:
                continue
            if family in {"yoy_growth", "revenue_growth", "revenue_growth_percent"} and _yoy_off_scale(
                f.value, _implied_yoy(revenue_years, f.year)
            ):
                continue
            if ref is not None and not value_fits_scale(f.value, ref, family=scale_fam, unit=f.unit):
                continue
            if (
                ref is not None
                and family in _MONEY_FAMILIES
                and abs(ref) < 100
                and abs(f.value) >= 200
                and abs(f.value) / max(abs(ref), 1e-9) >= 15
            ):
                continue
            if ref is not None and is_zero_claim_false_gap(f.value, ref):
                continue
            family_kept.append(f)
        kept.extend(family_kept)
    return kept


def build_year_metric_grid(
    facts: list[MetricFact],
    *,
    closed_fy: int | None = None,
) -> tuple[list[int], list[tuple[str, dict[int, float]]]]:
    """Pivot year-stamped facts into Metric × Year grid.

    After scale hygiene, prefer released databook values that survived quarantine;
    scale-consistent agent values fill remaining gaps. When ``closed_fy`` is set
    (O7), plan / post-cutoff years are omitted from the history grid.
    """
    clean = sanitize_metric_facts_scale(facts)
    years = sorted(
        {
            f.year
            for f in clean
            if f.year is not None and (closed_fy is None or int(f.year) <= int(closed_fy))
        }
    )
    series: dict[str, dict[int, float]] = defaultdict(dict)
    labels: dict[str, str] = {}
    # Databook first among survivors, then others (setdefault).
    ordered = sorted(clean, key=lambda f: 0 if f.agent_key == "databook" else 1)
    for f in ordered:
        if f.year is None:
            continue
        if closed_fy is not None and int(f.year) > int(closed_fy):
            continue
        family = _canonical_family(f.family or f.label)
        if family == "yoy_growth" and f.value <= -99:
            continue
        label = _FAMILY_LABELS.get(family, f.label or _humanize(family))
        if f.year not in series[family]:
            series[family][f.year] = f.value
            labels[family] = label
        elif f.agent_key == "databook":
            series[family][f.year] = f.value
            labels[family] = label
    rev = series.get("revenue") or {}
    yoy = series.get("yoy_growth") or {}
    for yr, val in list(yoy.items()):
        prior = rev.get(yr - 1)
        latest = rev.get(yr)
        if latest is None or prior in (None, 0):
            if val <= -99:
                yoy.pop(yr, None)
            continue
        implied = (latest - prior) / abs(prior) * 100
        if val <= -99 and latest > 0:
            yoy.pop(yr, None)
        elif abs(_yoy_points(val) - implied) > 25 and abs(_yoy_points(val)) > 50:
            yoy.pop(yr, None)
    for yr, latest in rev.items():
        prior = rev.get(yr - 1)
        if latest is None or prior in (None, 0) or yr in yoy:
            continue
        yoy[yr] = (latest - prior) / abs(prior) * 100.0
        series["yoy_growth"] = yoy
        labels["yoy_growth"] = "YoY Growth"
    if "yoy_growth" in series and not series["yoy_growth"]:
        series.pop("yoy_growth", None)
        labels.pop("yoy_growth", None)
    ebitda = series.get("ebitda") or {}
    margin = dict(series.get("ebitda_margin") or {})
    for yr, ebitda_val in ebitda.items():
        revenue_val = rev.get(yr)
        if yr in margin or revenue_val in (None, 0) or ebitda_val is None:
            continue
        margin[yr] = float(ebitda_val) / float(revenue_val) * 100.0
    if margin:
        series["ebitda_margin"] = margin
        labels["ebitda_margin"] = "EBITDA Margin"
    rows = [(labels[k], series[k]) for k in sorted(series.keys())]
    return years, rows


_MISSING_KPI_RE = re.compile(
    r"(?i)not[_\s-]*provided|information request|n/?a\b|missing|unprovided|not stated"
)
MISSING_SHARE_LABEL = "Not provided in VDR"
MISSING_KPI_LABEL = "Not provided in VDR"


def humanize_kpi_status(status: Any) -> str:
    text = str(status or "").strip()
    if not text or _MISSING_KPI_RE.search(text) or re.fullmatch(r"(?i)not[_\s-]*provided", text):
        return MISSING_KPI_LABEL
    return text.replace("_", " ")


def printed_cost_share(value: Any) -> Any:
    """Print a sourced cost share. A missing or seeded-zero share stays unnamed."""
    share = share_pct_number(value)
    if share is None or share == 0:
        return MISSING_KPI_LABEL
    return share


def share_pct_number(value: Any) -> float | None:
    num = _as_float(value)
    if num is not None:
        return num
    if isinstance(value, str):
        match = re.search(r"(\d+(?:\.\d+)?)", value.replace(",", ""))
        if match:
            try:
                return float(match.group(1))
            except ValueError:
                return None
    return None


def _background_revenue_rows(ctx: BuildContext) -> list[dict[str, Any]]:
    spec = _get_spec(ctx, "company_background")
    for key, source in (
        ("revenue_by_customer_type", "workbook revenue by customer type"),
        ("revenue_by_service_line", "workbook revenue by service line"),
    ):
        rows = spec.get(key)
        if not isinstance(rows, list):
            continue
        printed: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            name = str(row.get("label") or row.get("name") or "").strip()
            share = share_pct_number(row.get("share") or row.get("share_pct"))
            if not name or share is None:
                continue
            printed.append(
                {
                    "name": name,
                    "share_pct": share,
                    "use_case": row.get("period") or "",
                    "key_driver": "",
                    "_source": str(row.get("source") or source),
                }
            )
        if printed:
            return printed
    return []


def ops_segment_print_rows(ctx: BuildContext) -> list[dict[str, Any]]:
    """Print stored segment shares, falling back to workbook revenue mix when shares are blank."""
    spec = _get_spec(ctx, "customer_segmentation")
    segments = spec.get("segments", []) if isinstance(spec.get("segments"), list) else []
    rows = [dict(seg) for seg in segments if isinstance(seg, dict)]
    if any(share_pct_number(row.get("share_pct")) is not None for row in rows):
        for row in rows:
            share = share_pct_number(row.get("share_pct"))
            row["share_pct"] = share
            row["_source"] = "VDR segment rows"
        return rows
    fallback = _background_revenue_rows(ctx)
    if fallback:
        return fallback
    for row in rows:
        row["share_pct"] = None
        row["_source"] = "VDR segment rows"
    return rows


def _operating_kpi_rows(ctx: BuildContext) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split operational KPI rows into filled metrics and labelled gaps."""
    filled: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    kpi_gaps = _get_spec(ctx, "operational_risk").get("kpi_gaps", [])
    if not isinstance(kpi_gaps, list):
        return filled, gaps
    for gap in kpi_gaps:
        if not isinstance(gap, dict):
            continue
        kpi = str(gap.get("kpi") or gap.get("name") or gap.get("label") or "").strip()
        if not kpi:
            continue
        status = str(gap.get("status") or gap.get("value") or "").strip()
        numeric = _as_float(gap.get("value"))
        missing = (not status and numeric is None) or bool(_MISSING_KPI_RE.search(status))
        if missing:
            labelled = dict(gap)
            labelled["status"] = humanize_kpi_status(status or MISSING_KPI_LABEL)
            gaps.append(labelled)
        else:
            filled.append(gap)
    return filled, gaps


def section_coverage(ctx: BuildContext) -> list[tuple[str, str, str]]:
    """Covered requires grounded agents; Operational Covered also needs an operating KPI."""
    groups = [
        ("01 — Customer Analysis", ["customer_segmentation", "customer_stickiness", "customer_satisfaction"]),
        ("02 — Operational & Risk", ["operational_risk", "supplier_dependence", "supply_chain_resilience", "cost_structure"]),
        ("03 — Financial Analysis", ["historical_performance", "revenue_quality", "cost_structure", "capital_structure"]),
    ]
    rows = []
    filled_kpis, gap_kpis = _operating_kpi_rows(ctx)
    for title, agents in groups:
        present = []
        for ak in agents:
            agent = _get_agent(ctx, ak)
            if isinstance(agent, dict) and (agent.get("findings") or agent.get("spec")):
                present.append(ak.replace("_", " "))
        if title.startswith("02"):
            if filled_kpis:
                rows.append((title, "grounded in: " + ", ".join(present or ["operational risk"]), "Covered"))
            elif gap_kpis:
                labels = [
                    str(g.get("kpi") or g.get("name") or "").strip()
                    for g in gap_kpis
                    if str(g.get("kpi") or g.get("name") or "").strip()
                ]
                note = "operating KPIs labelled Not provided"
                if labels:
                    note += ": " + "; ".join(labels[:4])
                rows.append((title, note, "Gap"))
            else:
                rows.append((title, "no operating KPI in the data room", "Gap"))
            continue
        if present:
            rows.append((title, "grounded in: " + ", ".join(present), "Covered"))
        else:
            rows.append((title, "no workflow agent analysed this area", "Not covered"))
    return rows


def _finding_rag(text: str) -> str:
    t = (text or "").lower()
    if any(w in t for w in ("below target", "at risk", "high risk", "critical", "negative", "fail")):
        return "At-Risk"
    if any(w in t for w in ("monitor", "medium", "warn")):
        return "Monitor"
    if any(w in t for w in ("on-track", "on track", "strong", "ready")):
        return "On-Track"
    return "Monitor"


# ---------------------------------------------------------------------------
# Sheet builders
# ---------------------------------------------------------------------------

def _build_exec_dashboard(wb: Workbook, ctx: BuildContext, facts: list[MetricFact]) -> None:
    ws = wb.active
    ws.title = "Executive Dashboard"

    r = 1
    ws.cell(row=r, column=1, value="Operations Dashboard").font = Font(bold=True, size=14)
    r += 1
    company = ctx.profile.company if ctx.profile else ctx.deal_slug
    ws.cell(row=r, column=1, value=f"{company} · Executive Dashboard · Strictly Private & Confidential")
    r += 1
    ws.cell(row=r, column=1, value="Prepared by DiligenceIQ")
    r += 2

    pl_lines = _get_spec(ctx, "historical_performance").get("pl_lines", [])
    if not isinstance(pl_lines, list):
        pl_lines = []
    # Released databook amounts are SoT for headline KPIs. Overlay agent
    # period_type tags so actual vs forecast discrimination still works
    # (release overlays strip those tags).
    agent_pl_for_kpi = [dict(l) for l in pl_lines if isinstance(l, dict)]
    try:
        from agetic_cdd_api.services_databook_consume import prefer_released_pl_lines

        released_pl = prefer_released_pl_lines(ctx.deal_slug, pl_lines)
        pl_lines = (
            _overlay_period_types(released_pl, agent_pl_for_kpi)
            if released_pl
            else agent_pl_for_kpi
        )
    except Exception:
        pl_lines = agent_pl_for_kpi

    ws.cell(row=r, column=1, value="Executive Scorecard — Key Performance Indicators").font = _SUBHEADER_FONT
    r += 1
    _write_header_row(ws, r, ["KPI", "Latest (period)", "YoY", "RAG Status"])
    r += 1

    closed_fy = _deal_closed_fy(ctx.deal_slug)
    kpis = derive_kpi_scorecard(facts, pl_lines, closed_fy=closed_fy, deal_slug=ctx.deal_slug)
    years_grid, grid_rows = build_year_metric_grid(facts, closed_fy=closed_fy)
    grid_by_family = {
        _canonical_family(str(label)): dict(by_year) for label, by_year in grid_rows
    }
    cash_kpi = next((k for k in kpis if "cash" in k.name.lower()), None)
    try:
        from agetic_cdd_api.services_pack_basis import ops_cash_matches_series

        if cash_kpi is not None and not ops_cash_matches_series(
            cash_kpi.latest, grid_by_family, closed_fy=closed_fy
        ):
            ws.cell(
                row=r,
                column=1,
                value="Pack check: scorecard cash does not match latest closed-year cash on Financial Analysis",
            ).fill = _WARN_FILL
            r += 1
    except Exception:
        pass
    for kpi in kpis:
        _write_row(ws, r, [kpi.name, kpi.latest, kpi.yoy, kpi.rag])
        fill = _rag_fill(kpi.rag)
        if fill:
            ws.cell(row=r, column=4).fill = fill
            ws.cell(row=r, column=4).font = Font(bold=True, color="FFFFFF")
        r += 1

    r += 1
    ws.cell(row=r, column=1, value="Workbook Contents").font = _SUBHEADER_FONT
    r += 1
    _write_header_row(ws, r, ["Section", "Coverage", "Status"])
    r += 1
    for name, coverage, status in section_coverage(ctx):
        _write_row(ws, r, [name, coverage, status])
        r += 1

    warnings = detect_figure_conflicts(facts)
    if warnings:
        r += 1
        ws.cell(row=r, column=1, value="Figure Validation — what was contested, corrected or qualified").font = _SUBHEADER_FONT
        r += 1
        _write_header_row(ws, r, ["Level", "Check", "Finding"])
        r += 1
        for level, check, finding in warnings[:25]:
            _write_row(ws, r, [level, check, finding])
            ws.cell(row=r, column=1).fill = _WARN_FILL
            r += 1

    r += 1
    ws.cell(row=r, column=1, value="Diligence Workflow Analysis — findings from this deal's agents").font = _SUBHEADER_FONT
    r += 1
    _write_header_row(ws, r, ["Agent", "Finding", "Source document(s)", "Status"])
    r += 1

    preferred = [
        "historical_performance", "operational_risk", "internal_risk",
        "management_quality", "deal_context_and_objectives",
        "capital_structure", "cash_flow",
    ]
    agent_keys = [k for k in preferred if k in ctx.agent_outputs] or sorted(ctx.agent_outputs.keys())
    for agent_key in agent_keys:
        agent = _get_agent(ctx, agent_key)
        if not isinstance(agent, dict):
            continue
        findings = agent.get("findings") or []
        if not findings:
            continue
        sources = agent.get("sources") or []
        src_str = ", ".join(sources[:3]) if sources else "-"
        name = agent.get("agentName", agent_key.replace("_", " ").title())
        from agetic_cdd_api.services_metric_hygiene import is_polluted_insight

        printed = ops_print_findings(agent, limit=2)
        if not printed:
            _write_row(
                ws,
                r,
                [name, "No usable workflow finding on this agent — labelled gap.", src_str, "Monitor"],
            )
            r += 1
            continue
        for text in printed:
            rag = _finding_rag(text)
            cleaned = _ops_finding_prose(
                text,
                ctx,
                company=company if isinstance(company, str) else None,
                sources=sources if isinstance(sources, list) else None,
            )
            if not cleaned or is_polluted_insight(cleaned) or ops_finding_unusable(cleaned):
                continue
            _write_row(ws, r, [name, cleaned, src_str, rag])
            fill = _rag_fill(rag)
            if fill:
                ws.cell(row=r, column=4).fill = fill
                ws.cell(row=r, column=4).font = Font(bold=True, color="FFFFFF")
            r += 1

    _auto_width(ws)


def _build_customer_analysis(wb: Workbook, ctx: BuildContext) -> None:
    ws = wb.create_sheet("Customer Analysis")

    r = 1
    ws.cell(row=r, column=1, value="Operations Dashboard").font = Font(bold=True, size=14)
    r += 1
    company = ctx.profile.company if ctx.profile else ctx.deal_slug
    ws.cell(row=r, column=1, value=f"{company} · Customer Analysis · Strictly Private & Confidential")
    r += 2

    segments = ops_segment_print_rows(ctx)

    if segments:
        col_map = [("name", "Segment")]
        has_shares = any(share_pct_number(s.get("share_pct")) is not None for s in segments)
        if has_shares:
            col_map.append(("share_pct", "Share (%)"))
        for key, label in (
            ("avg_age", "Avg Age"),
            ("use_case", "Use Case"),
            ("key_driver", "Key Driver"),
        ):
            if any(s.get(key) not in (None, "") for s in segments):
                col_map.append((key, label))
        col_map.append(("_source", "Source"))

        ws.cell(row=r, column=1, value="Revenue by Segment").font = _SUBHEADER_FONT
        r += 1
        _write_header_row(ws, r, [c[1] for c in col_map])
        r += 1
        for seg in segments:
            vals = []
            for key, _ in col_map:
                if key == "_source":
                    vals.append(seg.get("_source") or "VDR segment rows")
                elif key == "share_pct":
                    share = share_pct_number(seg.get("share_pct"))
                    vals.append(share if share is not None else MISSING_SHARE_LABEL)
                elif key.endswith("_pct"):
                    vals.append(_safe_num(seg.get(key)))
                else:
                    vals.append(seg.get(key) or "-")
            _write_row(ws, r, vals)
            r += 1

        shares = [
            share_pct_number(s.get("share_pct"))
            for s in segments
            if share_pct_number(s.get("share_pct")) is not None
        ]
        if shares:
            total = sum(shares)
            if abs(total - 100) > 5:
                r += 1
                ws.cell(
                    row=r, column=1,
                    value=f"⚠ Segment shares sum to {total:g}% (expected ~100%) — confirm segmental note",
                )
                ws.cell(row=r, column=1).fill = _WARN_FILL
                r += 1
        elif segments:
            r += 1
            ws.cell(row=r, column=1, value=f"Segment shares: {MISSING_SHARE_LABEL}")
            r += 1
        r += 1

        ws.cell(row=r, column=1, value="Customer / Segment Concentration").font = _SUBHEADER_FONT
        r += 1
        _write_header_row(ws, r, ["Segment", "Share (%)", "Source"])
        r += 1
        for seg in sorted(
            segments,
            key=lambda s: share_pct_number(s.get("share_pct")) or 0,
            reverse=True,
        ):
            share = share_pct_number(seg.get("share_pct"))
            _write_row(
                ws,
                r,
                [
                    seg.get("name", ""),
                    share if share is not None else MISSING_SHARE_LABEL,
                    seg.get("_source") or "VDR segment rows",
                ],
            )
            r += 1
        r += 1

    try:
        from agetic_cdd_api.services_pack_basis import concentration_pack, concentration_print_rows

        conc = concentration_pack(ctx.deal_slug)
        conc_rows = concentration_print_rows(conc)
        if conc_rows:
            ws.cell(row=r, column=1, value="Largest account concentration").font = _SUBHEADER_FONT
            r += 1
            _write_header_row(ws, r, ["Account", "Share", "Basis", "Numerator / denominator"])
            r += 1
            for row in conc_rows:
                _write_row(ws, r, row)
                r += 1
            r += 1
    except Exception:
        pass

    stick_spec = _get_spec(ctx, "customer_stickiness")
    retention_rows: list[tuple[str, float, str]] = []
    retention = stick_spec.get("retention_metrics")
    if isinstance(retention, dict) and retention:
        for mk, mv in retention.items():
            num = _as_float(mv)
            if num is None and isinstance(mv, dict):
                num = _as_float(mv.get("value") or mv.get("pct") or mv.get("rate"))
            if num is None:
                continue
            retention_rows.append((str(mk), float(num), "customer stickiness"))
    # Fall back to same-population GRR/NRR and databook retention facts when the
    # stickiness agent only left null placeholders (Test6 Customer Analysis).
    if not retention_rows:
        same_pop = stick_spec.get("retention_on_same_population")
        if isinstance(same_pop, dict):
            for mk, mv in same_pop.items():
                num = _as_float(mv)
                if num is None and isinstance(mv, dict):
                    num = _as_float(mv.get("value") or mv.get("pct") or mv.get("rate"))
                if num is None:
                    continue
                fam = _canonical_family(str(mk))
                if fam not in {"grr", "nrr", "retention"} and "retention" not in str(mk).lower():
                    continue
                retention_rows.append((str(mk), float(num), "retention on same population"))
    if not retention_rows:
        try:
            facts = harvest_metric_facts(ctx)
        except Exception:
            facts = []
        seen_fam: set[str] = set()
        for fact in facts:
            fam = str(fact.family or "")
            if fam not in {"grr", "nrr"} or fam in seen_fam:
                continue
            if fact.value is None:
                continue
            seen_fam.add(fam)
            retention_rows.append(
                (
                    fact.label or _humanize(fam),
                    float(fact.value),
                    "published databook",
                )
            )
    if retention_rows:
        ws.cell(row=r, column=1, value="Retention & Stickiness Metrics").font = _SUBHEADER_FONT
        r += 1
        _write_header_row(ws, r, ["Metric", "Value", "Source"])
        r += 1
        for mk, num, src in retention_rows:
            fam = _canonical_family(str(mk))
            _write_row(
                ws,
                r,
                [
                    _humanize(str(mk)),
                    _format_display(num, "%", fam),
                    src,
                ],
            )
            r += 1
        r += 1

    cohorts = stick_spec.get("cohorts")
    if isinstance(cohorts, list) and cohorts:
        keys: list[str] = []
        for c in cohorts:
            if isinstance(c, dict):
                for k in c.keys():
                    if k not in keys:
                        keys.append(k)
        ws.cell(row=r, column=1, value="Cohort Retention Analysis").font = _SUBHEADER_FONT
        r += 1
        _write_header_row(ws, r, [_humanize(k) for k in keys])
        r += 1
        for c in cohorts:
            if not isinstance(c, dict):
                continue
            _write_row(
                ws, r,
                [
                    _safe_num(c.get(k)) if isinstance(c.get(k), (int, float)) else (c.get(k) or "-")
                    for k in keys
                ],
            )
            r += 1
        r += 1

    sat_spec = _get_spec(ctx, "customer_satisfaction")
    sat_nums = [(k, v) for k, v in sat_spec.items() if k not in _SKIP_SPEC_KEYS and _as_float(v) is not None]
    if sat_nums:
        ws.cell(row=r, column=1, value="Satisfaction Metrics").font = _SUBHEADER_FONT
        r += 1
        for k, v in sat_nums:
            _write_row(ws, r, [_humanize(str(k)), _safe_num(v)])
            r += 1
        r += 1

    churn = sat_spec.get("churn_drivers")
    if isinstance(churn, list) and churn:
        ws.cell(row=r, column=1, value="Churn Drivers").font = _SUBHEADER_FONT
        r += 1
        _write_header_row(ws, r, ["Driver", "Contribution (%)", "Severity"])
        r += 1
        for cd in churn:
            if not isinstance(cd, dict):
                continue
            sev = str(cd.get("severity") or "")
            _write_row(ws, r, [cd.get("driver", ""), _safe_num(cd.get("contribution_pct")), sev])
            fill = _rag_fill(sev)
            if fill:
                ws.cell(row=r, column=3).fill = fill
                ws.cell(row=r, column=3).font = Font(bold=True, color="FFFFFF")
            r += 1

    _auto_width(ws)


def cash_liquidity_print_rows(
    cash_metrics: Any,
    *,
    facts: list[MetricFact] | None = None,
) -> list[tuple[str, Any]]:
    """Print cash-flow metrics on a USD M scale, including raw ledger cash."""
    from agetic_cdd_api.services_metric_hygiene import millions_like

    rows: list[tuple[str, Any]] = []
    seen: set[str] = set()
    items = list(cash_metrics.items()) if isinstance(cash_metrics, dict) else []
    dated_cash = []
    for mk, mv in items:
        key_l = str(mk).lower()
        num = _as_float(mv)
        if num is None or "cash" not in key_l or _year_from_key(str(mk)) is None:
            continue
        dated_cash.append(abs(float(num)))
    for mk, mv in items:
        num = _as_float(mv)
        if num is None:
            continue
        key = str(mk)
        key_l = key.lower()
        fam = _canonical_family(key)
        cash_like = (
            fam in {"cash", "liquidity", "operating_cash_flow", "avg_monthly_burn", "burn"}
            or "cash" in key_l
            or "liquid" in key_l
            or "runway" in key_l
            or key_l.endswith("_days")
            or "dso" in key_l
            or "dio" in key_l
            or "burn" in key_l
            or key_l.startswith("ocf")
        )
        if not cash_like or "ebitda" in key_l:
            continue
        if key_l in {"closing_cash", "cash", "ending_cash"} and dated_cash:
            undated = abs(float(num))
            undated_m = undated / 1_000_000.0 if undated >= _RAW_USD_FLOOR else undated
            peers_m = [
                peer / 1_000_000.0 if peer >= _RAW_USD_FLOOR else peer
                for peer in dated_cash
            ]
            if all(abs(undated_m - peer) / max(peer, 1e-9) > 0.5 for peer in peers_m):
                continue
        value = float(num)
        unit = _unit_from_path((key,))
        if "runway" in key_l:
            shown: Any = f"{value:.2f}".rstrip("0").rstrip(".") + " months"
        elif key_l.endswith("_days") or "dso" in key_l or "dio" in key_l:
            shown = f"{value:.2f}".rstrip("0").rstrip(".") + " days"
        else:
            money_fam = fam if fam in _MONEY_FAMILIES else "cash"
            if not millions_like(value, family=money_fam, unit="USD M") or abs(value) >= _RAW_USD_FLOOR:
                value = value / 1_000_000.0
                unit = "USD M"
            shown = _format_display(value, unit or "USD M", money_fam)
        label = _humanize(key)
        year = _year_from_key(key)
        if year is not None and str(year) not in label:
            label = f"{label} {year}"
        if label in seen:
            continue
        seen.add(label)
        rows.append((label, shown))
    if rows:
        return rows
    latest_cash = None
    latest_ocf = None
    for fact in facts or []:
        family = _canonical_family(fact.family or fact.label)
        if family == "cash" and (latest_cash is None or (fact.year or 0) >= (latest_cash.year or 0)):
            latest_cash = fact
        if family == "operating_cash_flow" and (
            latest_ocf is None or (fact.year or 0) >= (latest_ocf.year or 0)
        ):
            latest_ocf = fact
    if latest_cash is not None:
        rows.append(("Cash", _format_display(float(latest_cash.value), latest_cash.unit or "USD M", "cash")))
    if latest_ocf is not None:
        rows.append(
            (
                "Operating Cash Flow",
                _format_display(float(latest_ocf.value), latest_ocf.unit or "USD M", "operating_cash_flow"),
            )
        )
    return rows


def _build_ops_risk(wb: Workbook, ctx: BuildContext, facts: list[MetricFact] | None = None) -> None:
    ws = wb.create_sheet("Operational & Risk")

    r = 1
    ws.cell(row=r, column=1, value="Operations Dashboard").font = Font(bold=True, size=14)
    r += 1
    company = ctx.profile.company if ctx.profile else ctx.deal_slug
    ws.cell(row=r, column=1, value=f"{company} · Operational & Risk · Strictly Private & Confidential")
    r += 2

    vendors = _get_spec(ctx, "supplier_dependence").get("vendors", [])
    if isinstance(vendors, list) and vendors:
        sample = next((v for v in vendors if isinstance(v, dict)), {})
        preferred = [
            ("name", "Vendor"), ("component", "Component"), ("country", "Country"),
            ("annual_value_inr_cr", "Annual Value (INR Cr)"), ("risk_level", "Risk Level"),
        ]
        cols = [
            (k, lab) for k, lab in preferred
            if k in sample or any(isinstance(v, dict) and k in v for v in vendors)
        ]
        if not cols and isinstance(sample, dict):
            cols = [(k, _humanize(k)) for k in sample.keys()]
        ws.cell(row=r, column=1, value="Primary Supplier Landscape").font = _SUBHEADER_FONT
        r += 1
        _write_header_row(ws, r, [c[1] for c in cols])
        r += 1
        risk_col = next((i for i, (k, _) in enumerate(cols, 1) if k == "risk_level"), None)
        for v in vendors:
            if not isinstance(v, dict):
                continue
            _write_row(
                ws, r,
                [
                    _safe_num(v.get(k)) if isinstance(v.get(k), (int, float)) else (v.get(k) or "")
                    for k, _ in cols
                ],
            )
            if risk_col:
                fill = _rag_fill(str(v.get("risk_level") or ""))
                if fill:
                    ws.cell(row=r, column=risk_col).fill = fill
                    ws.cell(row=r, column=risk_col).font = Font(bold=True, color="FFFFFF")
            r += 1
        r += 1

    kpi_gaps = _get_spec(ctx, "operational_risk").get("kpi_gaps", [])
    if isinstance(kpi_gaps, list) and kpi_gaps:
        ws.cell(row=r, column=1, value="Operational Risk Register").font = _SUBHEADER_FONT
        r += 1
        _write_header_row(ws, r, ["KPI", "Status", "RAG"])
        r += 1
        for gap in kpi_gaps:
            if not isinstance(gap, dict):
                continue
            status = humanize_kpi_status(gap.get("status") or gap.get("value") or "")
            rag = "Gap" if status == MISSING_KPI_LABEL else status
            _write_row(ws, r, [gap.get("kpi", ""), status, rag])
            fill = _rag_fill(rag)
            if fill:
                ws.cell(row=r, column=3).fill = fill
                ws.cell(row=r, column=3).font = Font(bold=True, color="FFFFFF")
            r += 1
        r += 1

    bom = _get_spec(ctx, "cost_structure").get("bom_components", [])
    if isinstance(bom, list) and bom:
        ws.cell(row=r, column=1, value="Cost Component Breakdown").font = _SUBHEADER_FONT
        r += 1
        _write_header_row(ws, r, ["Category", "% of Revenue"])
        r += 1
        for comp in bom:
            if not isinstance(comp, dict):
                continue
            _write_row(ws, r, [comp.get("category", ""), printed_cost_share(comp.get("share_pct"))])
            r += 1
        r += 1

    cash_rows = cash_liquidity_print_rows(
        _get_spec(ctx, "cash_flow").get("cash_metrics"),
        facts=facts,
    )
    if cash_rows:
        ws.cell(row=r, column=1, value="Cash Flow & Liquidity").font = _SUBHEADER_FONT
        r += 1
        _write_header_row(ws, r, ["Metric", "Value"])
        r += 1
        for label, shown in cash_rows:
            _write_row(ws, r, [label, shown])
            r += 1
        r += 1

    ws.cell(row=r, column=1, value="Diligence Workflow Analysis — findings from this deal's agents").font = _SUBHEADER_FONT
    r += 1
    _write_header_row(ws, r, ["Agent", "Finding", "Source document(s)", "Status"])
    r += 1
    for agent_key in [
        "internal_risk", "operational_risk", "supplier_dependence",
        "supply_chain_resilience", "capital_structure",
    ]:
        agent = _get_agent(ctx, agent_key)
        if not isinstance(agent, dict):
            continue
        findings = agent.get("findings") or []
        sources = agent.get("sources") or []
        src_str = ", ".join(sources[:3]) if sources else "-"
        name = agent.get("agentName", agent_key.replace("_", " ").title())
        from agetic_cdd_api.services_metric_hygiene import is_polluted_insight

        printed = ops_print_findings(agent, limit=2)
        if not printed:
            _write_row(
                ws,
                r,
                [name, "No usable workflow finding on this agent — labelled gap.", src_str, "Monitor"],
            )
            r += 1
            continue
        for text in printed:
            rag = _finding_rag(text)
            cleaned = _ops_finding_prose(
                text,
                ctx,
                company=company if isinstance(company, str) else None,
                sources=sources if isinstance(sources, list) else None,
            )
            if not cleaned or is_polluted_insight(cleaned) or ops_finding_unusable(cleaned):
                continue
            _write_row(ws, r, [name, cleaned, src_str, rag])
            fill = _rag_fill(rag)
            if fill:
                ws.cell(row=r, column=4).fill = fill
                ws.cell(row=r, column=4).font = Font(bold=True, color="FFFFFF")
            r += 1

    _auto_width(ws)


def _build_financial(wb: Workbook, ctx: BuildContext, facts: list[MetricFact]) -> None:
    ws = wb.create_sheet("Financial Analysis")

    r = 1
    ws.cell(row=r, column=1, value="Operations Dashboard").font = Font(bold=True, size=14)
    r += 1
    company = ctx.profile.company if ctx.profile else ctx.deal_slug
    ws.cell(row=r, column=1, value=f"{company} · Financial Analysis · Strictly Private & Confidential")
    r += 2

    closed_fy = _deal_closed_fy(ctx.deal_slug)
    years, grid_rows = build_year_metric_grid(facts, closed_fy=closed_fy)
    grid_by_family: dict[str, dict[int, float]] = {}
    if years and grid_rows:
        ws.cell(row=r, column=1, value="Financial Series — Full Metric Grid").font = _SUBHEADER_FONT
        r += 1
        _write_header_row(ws, r, ["Metric", *[str(y) for y in years]])
        r += 1
        for label, by_year in grid_rows:
            fam = _canonical_family(str(label))
            grid_by_family[fam] = dict(by_year)
            shown = label
            if fam == "ebitda":
                try:
                    from agetic_cdd_api.services_pack_basis import labelled_fy_ebitda_views

                    labelled = labelled_fy_ebitda_views(ctx.deal_slug)
                    if labelled:
                        view = labelled[max(labelled)][0]
                        shown = f"{label} ({view} view)"
                except Exception:
                    shown = label
            if fam == "revenue":
                try:
                    from agetic_cdd_api.services_pack_basis import (
                        load_revenue_bases,
                        match_revenue_basis,
                    )

                    closed = closed_fy or (max(by_year) if by_year else None)
                    amount = by_year.get(closed) if closed is not None else None
                    basis = match_revenue_basis(float(amount), load_revenue_bases(ctx.deal_slug, year=closed)) if amount is not None else None
                    if basis:
                        shown = f"{label} ({basis} basis)"
                except Exception:
                    shown = label
            _write_row(
                ws,
                r,
                [shown, *[_grid_display(by_year.get(y), fam) for y in years]],
            )
            r += 1
        r += 1

    pl_lines = _get_spec(ctx, "historical_performance").get("pl_lines", [])
    if not isinstance(pl_lines, list):
        pl_lines = []
    try:
        from agetic_cdd_api.services_databook_consume import prefer_released_pl_lines

        pl_lines = prefer_released_pl_lines(ctx.deal_slug, pl_lines)
    except Exception:
        pass
    if isinstance(pl_lines, list) and pl_lines:
        fy_cols: list[tuple[int, str]] = []
        seen_cols: set[tuple[int, str]] = set()
        for line in pl_lines:
            if not isinstance(line, dict):
                continue
            for k in line.keys():
                m = _FY_KEY_RE.match(str(k))
                if m:
                    yr = int(m.group(1))
                    key = (yr, str(k))
                    if key not in seen_cols:
                        seen_cols.add(key)
                        fy_cols.append(key)
        if closed_fy is not None:
            fy_cols = [c for c in fy_cols if int(c[0]) <= int(closed_fy)]
        fy_cols = sorted(fy_cols, key=lambda x: x[0], reverse=True)
        headers = ["Line Item", *[f"FY{y}" for y, _ in fy_cols], "Unit", "Status"]
        ws.cell(row=r, column=1, value="Financial Series — Databook release (P0)").font = _SUBHEADER_FONT
        r += 1
        _write_header_row(ws, r, headers)
        r += 1
        for line in pl_lines:
            if not isinstance(line, dict):
                continue
            label = str(line.get("line_item", ""))
            fam = _canonical_family(label)
            fy_status = line.get("fy_status") if isinstance(line.get("fy_status"), dict) else {}
            if fam == "ebitda" and "%" not in label:
                try:
                    from agetic_cdd_api.services_pack_basis import labelled_fy_ebitda_views

                    labelled_views = labelled_fy_ebitda_views(ctx.deal_slug)
                    if labelled_views:
                        label = f"EBITDA ({labelled_views[max(labelled_views)][0]} view)"
                except Exception:
                    labelled_views = {}
            else:
                labelled_views = {}
            vals: list[Any] = [label]
            for yr, col in fy_cols:
                raw = line.get(col)
                if raw is None and fy_status.get(str(yr)) == "missing":
                    vals.append("missing")
                    continue
                if raw is None and (
                    fy_status.get(str(yr)) == "doubtful" or yr in (line.get("doubtful_years") or [])
                ):
                    vals.append("doubtful †")
                    continue
                num = _safe_num(raw)
                if fam == "ebitda" and "%" not in str(line.get("line_item", "")) and yr in labelled_views:
                    _view, value, _currency = labelled_views[int(yr)]
                    num = value / 1_000_000.0 if abs(value) >= 1000 else value
                shown = (
                    _format_display(float(num), str(line.get("unit") or ""), fam)
                    if isinstance(num, (int, float))
                    else num
                )
                grid_val = (grid_by_family.get(fam) or {}).get(yr)
                disagrees = (
                    isinstance(num, (int, float))
                    and isinstance(grid_val, (int, float))
                    and not _approx_equal(float(num), float(grid_val))
                )
                if (
                    fy_status.get(str(yr)) == "doubtful"
                    or yr in (line.get("doubtful_years") or [])
                    or disagrees
                ):
                    vals.append(f"{shown} †" if shown not in (None, "") else "doubtful †")
                else:
                    vals.append(shown)
            vals.append(line.get("unit", ""))
            vals.append(str(line.get("databook_status") or ("doubtful" if line.get("databook_provisional") else "proven")))
            _write_row(ws, r, vals)
            r += 1
        r += 1
        ws.cell(
            row=r,
            column=1,
            value=(
                "† Doubtful — provisional, missing, or disagrees with Full Metric Grid. "
                "Trust Financial Series — Full Metric Grid for confirmed figures. "
                "Missing = no releasable evidence."
            ),
        ).font = Font(name="Calibri", size=9, italic=True, color="666666")
        r += 2

        summary_rows, summary_note = revenue_ebitda_summary_rows(
            pl_lines=pl_lines,
            fy_cols=fy_cols,
            grid_by_family=grid_by_family,
            closed_fy=closed_fy,
            deal_slug=ctx.deal_slug,
        )
        if summary_rows:
            ws.cell(row=r, column=1, value="Revenue & EBITDA Summary").font = _SUBHEADER_FONT
            r += 1
            ebitda_head = "EBITDA"
            try:
                from agetic_cdd_api.services_pack_basis import labelled_fy_ebitda_views

                labelled = labelled_fy_ebitda_views(ctx.deal_slug)
                if labelled:
                    ebitda_head = f"EBITDA ({labelled[max(labelled)][0]} view)"
            except Exception:
                ebitda_head = "EBITDA"
            _write_header_row(ws, r, ["Period", "Revenue", ebitda_head, "Rev Growth", "EBITDA Margin"])
            r += 1
            for row in summary_rows:
                _write_row(ws, r, row)
                r += 1
            if summary_note:
                ws.cell(row=r, column=1, value=summary_note).font = Font(
                    name="Calibri", size=9, italic=True, color="666666"
                )
                r += 1
            r += 1

    cs_spec = _get_spec(ctx, "capital_structure")
    cap_blocks = []
    for key in ("leverage_ratios", "dcf_metrics"):
        block = cs_spec.get(key)
        if isinstance(block, dict) and block:
            cap_blocks.append(block)
    if cap_blocks:
        ws.cell(row=r, column=1, value="Capital Structure & Valuation Metrics").font = _SUBHEADER_FONT
        r += 1
        _write_header_row(ws, r, ["Metric", "Value"])
        r += 1
        for block in cap_blocks:
            for mk, mv in block.items():
                num = _as_float(mv)
                if num is None:
                    continue
                _write_row(
                    ws, r,
                    [
                        _humanize(str(mk)),
                        _format_display(num, _unit_from_path((str(mk),)), _canonical_family(str(mk))),
                    ],
                )
                r += 1
        r += 1

    flags = _get_spec(ctx, "revenue_quality").get("quality_flags", [])
    if isinstance(flags, list) and flags:
        ws.cell(row=r, column=1, value="Revenue Quality Flags").font = _SUBHEADER_FONT
        r += 1
        for flag in flags:
            text = flag if isinstance(flag, str) else str(flag)
            try:
                from agetic_cdd_api.services_pack_basis import apply_pack_print_text

                text = apply_pack_print_text(text, deal_slug=ctx.deal_slug)
            except Exception:
                pass
            ws.cell(row=r, column=1, value=text)
            ws.cell(row=r, column=1).fill = _WARN_FILL
            r += 1

    _auto_width(ws)


def _required_unit(fact: MetricFact) -> str:
    unit = str(fact.unit or "").strip()
    family = fact.family or _canonical_family(fact.label)
    label_l = (fact.label or "").lower()
    if "day" in label_l or str(family).endswith("_days"):
        return "Days"
    money_family = family in _MONEY_FAMILIES or "burn" in str(family)
    share_family = _is_percent_family(family) or "share" in label_l
    if unit.lower() in {"count", "-", "none", "n/a"} and (
        share_family or money_family
    ):
        unit = ""
    if unit and unit not in {"-", "none", "None", "n/a"}:
        return unit
    if share_family:
        return "%"
    if money_family:
        return "USD M" if abs(float(fact.value)) < 10_000 else "USD"
    inferred = _unit_from_path((fact.label or "", family or ""))
    if inferred:
        return inferred
    if "count" in label_l or "location" in label_l:
        return "count"
    return "count"


def _scale_source_money(fact: MetricFact) -> MetricFact:
    """Print remaining raw-dollar source rows on the same USD M scale as peers."""
    family = fact.family or _canonical_family(fact.label)
    unit_l = str(fact.unit or "").lower()
    label_l = (fact.label or "").lower()
    if "day" in label_l or str(family).endswith("_days"):
        return fact
    money_family = family in _MONEY_FAMILIES or "burn" in str(family)
    raw_usd = unit_l in {"", "count", "usd", "$"} or (
        "usd" in unit_l and "m" not in unit_l and "million" not in unit_l
    )
    if money_family and raw_usd and abs(float(fact.value)) >= 1_000:
        return MetricFact(
            family=family,
            label=fact.label,
            value=float(fact.value) / 1_000_000.0,
            year=fact.year,
            unit="USD M",
            agent_key=fact.agent_key,
            agent_name=fact.agent_name,
            sources=list(fact.sources),
        )
    return fact


def collapse_source_facts(facts: list[MetricFact]) -> list[MetricFact]:
    """One provenance row per metric, year, and value. Unit is required."""
    ranked: dict[tuple[str, int | None, float], MetricFact] = {}
    order: list[tuple[str, int | None, float]] = []

    def score(fact: MetricFact) -> tuple[int, int]:
        has_unit = 1 if str(fact.unit or "").strip() not in {"", "-", "none", "None"} else 0
        databook = 1 if fact.agent_key == "databook" else 0
        return (has_unit, databook)

    scaled: list[MetricFact] = []
    databook_ref: dict[tuple[str, int], float] = {}
    for raw in facts:
        if raw.year is None:
            continue
        fact = _scale_source_money(_normalize_metric_fact(raw))
        scaled.append(fact)
        family = fact.family or _canonical_family(fact.label)
        if fact.agent_key == "databook" and fact.year is not None:
            databook_ref[(family, int(fact.year))] = float(fact.value)

    material_money = {
        (fact.family or _canonical_family(fact.label), int(fact.year))
        for fact in scaled
        if fact.year is not None
        and (fact.family or _canonical_family(fact.label)) in _MONEY_FAMILIES
        and abs(float(fact.value)) > 1e-9
    }

    from agetic_cdd_api.services_metric_hygiene import value_fits_scale

    for fact in scaled:
        family = fact.family or _canonical_family(fact.label)
        ref = databook_ref.get((family, int(fact.year))) if fact.year is not None else None
        money_family = family in _MONEY_FAMILIES or "burn" in str(family)
        ratio_off = False
        if ref is not None and abs(float(ref)) > 1e-9 and abs(float(fact.value)) > 1e-9:
            ratio_off = (
                max(abs(float(fact.value)), abs(float(ref)))
                / min(abs(float(fact.value)), abs(float(ref)))
                >= 3
            )
        if family in _MONEY_FAMILIES and fact.year is not None and abs(float(fact.value)) < 1e-9:
            if (family, int(fact.year)) in material_money:
                continue
        if family in {"yoy_growth", "revenue_growth", "revenue_growth_percent"}:
            if float(fact.value) <= -99:
                continue
            yoy_ref = {
                int(item.year): float(item.value)
                for item in scaled
                if item.year is not None
                and _canonical_family(item.family or item.label) == "revenue"
            }
            # Prefer databook revenue when both sources exist.
            for item in scaled:
                if (
                    item.year is not None
                    and item.agent_key == "databook"
                    and _canonical_family(item.family or item.label) == "revenue"
                ):
                    yoy_ref[int(item.year)] = float(item.value)
            if _yoy_off_scale(fact.value, _implied_yoy(yoy_ref, fact.year)):
                continue
        if (
            ref is not None
            and fact.agent_key != "databook"
            and (
                not value_fits_scale(fact.value, ref, family=_scale_family(family), unit=fact.unit)
                or (money_family and ratio_off)
            )
        ):
            continue
        key = (family, fact.year, round(float(fact.value), 6))
        current = ranked.get(key)
        if current is None:
            ranked[key] = fact
            order.append(key)
            continue
        if score(fact) > score(current):
            ranked[key] = fact
    out: list[MetricFact] = []
    for key in order:
        fact = ranked[key]
        unit = _required_unit(fact)
        out.append(
            MetricFact(
                family=fact.family,
                label=fact.label,
                value=fact.value,
                year=fact.year,
                unit=unit,
                agent_key=fact.agent_key,
                agent_name=fact.agent_name,
                sources=list(fact.sources),
            )
        )
    return out


def _build_source_data(wb: Workbook, ctx: BuildContext, facts: list[MetricFact]) -> None:
    ws = wb.create_sheet("Source Data")

    r = 1
    ws.cell(row=r, column=1, value="Operations Dashboard").font = Font(bold=True, size=14)
    r += 1
    company = ctx.profile.company if ctx.profile else ctx.deal_slug
    ws.cell(row=r, column=1, value=f"{company} · Source Data · Strictly Private & Confidential")
    r += 2

    year_facts = collapse_source_facts(facts)
    if year_facts:
        ws.cell(row=r, column=1, value="Underlying Reference Data — provenance fact rows").font = _SUBHEADER_FONT
        r += 1
        _write_header_row(ws, r, ["Metric", "Fiscal Year", "Value", "Unit", "Agent", "Source"])
        r += 1
        for f in sorted(year_facts, key=lambda x: (x.family, x.year or 0, x.agent_key)):
            unit = _required_unit(f)
            family = f.family or _canonical_family(f.label)
            shown = _format_display(float(f.value), unit, family)
            _write_row(ws, r, [
                f.label,
                f.year,
                shown,
                unit,
                f.agent_name,
                (f.sources[0] if f.sources else "-"),
            ])
            r += 1
        r += 1

    ws.cell(row=r, column=1, value="Agent Catalog").font = _SUBHEADER_FONT
    r += 1
    _write_header_row(ws, r, ["Agent", "DD Code", "Document", "Sources", "Coverage", "Fact Count"])
    r += 1
    for agent_key, agent_data in sorted(ctx.agent_outputs.items()):
        if not isinstance(agent_data, dict):
            continue
        spec = agent_data.get("spec", {})
        if not isinstance(spec, dict):
            continue
        sources = agent_data.get("sources", [])
        findings = agent_data.get("findings", [])
        _write_row(ws, r, [
            agent_data.get("agentName", agent_key.replace("_", " ").title()),
            spec.get("dd_code", "-"),
            spec.get("document", "-"),
            ", ".join(sources[:3]) if sources else "-",
            agent_data.get("source_coverage", "-"),
            len(findings),
        ])
        r += 1

    _auto_width(ws)


class OpsDashboardBuilder(ReportBuilder):
    report_type = "ops_dashboard"

    def build_sections(self, ctx: BuildContext) -> Iterator[dict[str, Any]]:
        facts = overlay_labelled_ebitda_facts(harvest_metric_facts(ctx), ctx.deal_slug)
        warnings = detect_figure_conflicts(facts)
        pl = _get_spec(ctx, "historical_performance").get("pl_lines", []) or []
        if not isinstance(pl, list):
            pl = []
        agent_pl = [dict(l) for l in pl if isinstance(l, dict)]
        try:
            from agetic_cdd_api.services_databook_consume import prefer_released_pl_lines

            released_pl = prefer_released_pl_lines(ctx.deal_slug, pl)
            pl_for_kpi = (
                _overlay_period_types(released_pl, agent_pl) if released_pl else agent_pl
            )
        except Exception:
            pl_for_kpi = agent_pl
        closed_fy = _deal_closed_fy(ctx.deal_slug)
        kpis = derive_kpi_scorecard(facts, pl_for_kpi, closed_fy=closed_fy, deal_slug=ctx.deal_slug)
        yield _evt("section", f"Building Executive Dashboard ({len(kpis)} KPIs, {len(warnings)} validation warnings)")
        yield _evt("section", "Building Customer Analysis sheet")
        yield _evt("section", "Building Operational & Risk sheet")
        years, grid = build_year_metric_grid(facts, closed_fy=closed_fy)
        yield _evt("section", f"Building Financial Analysis ({len(grid)} metrics × {len(years)} years)")
        yield _evt("section", "Building Source Data sheet")
        yield _evt("validation", f"{len(warnings)} warning(s) from cross-agent figure checks", warnings=len(warnings))

    def export_artifact(self, ctx: BuildContext) -> str:
        bind_report_print_ctx(ctx)
        facts = overlay_labelled_ebitda_facts(harvest_metric_facts(ctx), ctx.deal_slug)
        wb = Workbook()

        _build_exec_dashboard(wb, ctx, facts)
        _build_customer_analysis(wb, ctx)
        _build_ops_risk(wb, ctx, facts)
        _build_financial(wb, ctx, facts)
        _build_source_data(wb, ctx, facts)

        out_dir = report_artifact_dir(ctx.deal_slug, "ops_dashboard")
        raw_company = ctx.profile.company if ctx.profile else ctx.deal_slug
        company = re.sub(r"[^\w\s-]", "", raw_company).strip().replace(" ", "_") or ctx.deal_slug
        filename = f"{company}_Operations_Dashboard.xlsx"
        path = out_dir / filename
        wb.save(str(path))
        deal_root = deals_root() / ctx.deal_slug
        try:
            return str(path.relative_to(deal_root))
        except ValueError:
            return str(path)


register_builder("ops_dashboard", OpsDashboardBuilder)
