"""Fix 1 — resolve FDD P&L figures from published databook facts only.

Report builders must not take revenue/EBITDA from agent claims. Prefer:

1. Ontology view (``v_databook_fact`` via ``build_databook_view``)
2. Current databook release cells (file-backed publish path)

Both paths yield a ``fact_id`` and a human source cite. Agent-prefixed fact ids
are rejected.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from agetic_cdd_api.services_fdd_claims import AgentExhibitFigureError, assert_fact_id_not_agent_sourced


@dataclass(frozen=True)
class PublishedPlCell:
    """One closed-year P&L figure backed by a published fact id."""

    value: float
    fact_id: str
    source: str
    metric_key: str
    fiscal_year: int
    basis: str | None = None


def resolve_pl_series(
    deal_slug: str,
    *,
    metrics: tuple[str, ...] = ("revenue", "ebitda"),
    years: tuple[int, ...] = (2024, 2025),
    preferred_basis: str | None = None,
) -> dict[str, dict[int, PublishedPlCell]]:
    """Return ``{metric: {year: PublishedPlCell}}`` for published facts only.

    ``preferred_basis`` (B1) keeps cells whose basis matches when set
    (``accounts`` | ``workbook`` | …). Exact matches always win. Unknown-basis
    cells are only used as a last-resort fallback when *no* exact match exists
    for that metric/year — and callers that already have an accounts trading
    pack should still prefer the pack over unknown published peers.
    """
    slug = str(deal_slug or "").strip()
    want_metrics = {m.lower() for m in metrics if m}
    want_years = {int(y) for y in years}
    out: dict[str, dict[int, PublishedPlCell]] = {m: {} for m in want_metrics}
    if not slug or not want_metrics or not want_years:
        return out

    _fill_from_ontology_view(slug, out, want_metrics, want_years)
    _fill_from_release(slug, out, want_metrics, want_years)

    if not preferred_basis:
        return out

    from agetic_cdd_api.services_fdd_basis import normalize_exhibit_basis

    want = normalize_exhibit_basis(preferred_basis)
    matched: dict[str, dict[int, PublishedPlCell]] = {m: {} for m in want_metrics}
    unknown_fallback: dict[str, dict[int, PublishedPlCell]] = {
        m: {} for m in want_metrics
    }
    for metric, by_year in out.items():
        for year, cell in by_year.items():
            nb = normalize_exhibit_basis(cell.basis)
            if nb == want:
                matched[metric][year] = cell
            elif nb == "unknown":
                unknown_fallback[metric][year] = cell
    # Exact basis first; unknown only where that year has no match.
    filtered: dict[str, dict[int, PublishedPlCell]] = {m: {} for m in want_metrics}
    for metric in want_metrics:
        filtered[metric] = dict(matched[metric])
        for year, cell in unknown_fallback[metric].items():
            if year not in filtered[metric]:
                filtered[metric][year] = cell
    return filtered


def source_line_from_cells(cells: Iterable[PublishedPlCell], *, fallback: str) -> str:
    """Join distinct source cites for a slide chrome line."""
    cites: list[str] = []
    seen: set[str] = set()
    for cell in cells:
        cite = (cell.source or "").strip() or cell.fact_id
        if not cite or cite in seen:
            continue
        seen.add(cite)
        cites.append(cite)
        if len(cites) >= 4:
            break
    if not cites:
        return fallback
    return "; ".join(cites) + "; Diligence analysis"


def _plausible_money(value: float | None) -> bool:
    if value is None:
        return False
    try:
        x = abs(float(value))
    except (TypeError, ValueError):
        return False
    # Reject sticky dust and raw-unit leftovers; SME packs sit under $1bn store-M.
    return 0.05 <= x < 1000.0


def _to_store_millions(value: float | None) -> float | None:
    """Normalize ontology/release currency amounts into store-millions for slides.

    Databook facts are often stored in raw reporting currency. CDD/FDD slide
    spines expect store-M (e.g. 47.8). Values already in millions pass through.
    """
    if value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    abs_num = abs(num)
    if abs_num == 0.0:
        return None
    # Raw dollars / large unit leftovers → millions.
    if abs_num >= 100_000:
        return num / 1_000_000.0
    return num


def _accept_fact_id(fact_id: str | None) -> str | None:
    if not fact_id:
        return None
    try:
        assert_fact_id_not_agent_sourced(fact_id)
    except AgentExhibitFigureError:
        return None
    return str(fact_id)


def _put(
    out: dict[str, dict[int, PublishedPlCell]],
    *,
    metric: str,
    year: int,
    value: float,
    fact_id: str,
    source: str,
    basis: str | None = None,
) -> None:
    if metric not in out or year in out[metric]:
        return
    scaled = _to_store_millions(value)
    if scaled is None or not _plausible_money(scaled):
        return
    fid = _accept_fact_id(fact_id)
    if fid is None:
        return
    out[metric][year] = PublishedPlCell(
        value=float(scaled),
        fact_id=fid,
        source=(source or "").strip() or fid,
        metric_key=metric,
        fiscal_year=year,
        basis=basis,
    )


def _fill_from_ontology_view(
    slug: str,
    out: dict[str, dict[int, PublishedPlCell]],
    want_metrics: set[str],
    want_years: set[int],
) -> None:
    try:
        from agetic_cdd_api.services_databook_view import build_databook_view
        from agetic_cdd_api.services_published_pages import _deal_id
        from agetic_cdd_api.settings import settings

        if not settings.databook_database_url.strip():
            return
        view = build_databook_view(_deal_id(slug))
    except Exception:
        return
    if getattr(view, "status", None) != "ready":
        return
    series = getattr(view, "series", None) or {}
    for metric in want_metrics:
        by_year = series.get(metric) or {}
        for year_s, cell in by_year.items():
            try:
                year = int(year_s)
            except (TypeError, ValueError):
                continue
            if year not in want_years:
                continue
            value = getattr(cell, "value", None)
            if value is None:
                continue
            try:
                num = float(value)
            except (TypeError, ValueError):
                continue
            fact_id = getattr(cell, "fact_id", None)
            source = getattr(cell, "source", None) or getattr(cell, "raw", None) or ""
            _put(
                out,
                metric=metric,
                year=year,
                value=num,
                fact_id=str(fact_id) if fact_id else "",
                source=str(source),
                basis="published databook",
            )


def _fill_from_release(
    slug: str,
    out: dict[str, dict[int, PublishedPlCell]],
    want_metrics: set[str],
    want_years: set[int],
) -> None:
    try:
        from agetic_cdd_api.services_databook_consume import (
            load_current_release_metrics_for_slug,
        )
        from agetic_cdd_api.services_fdd_bridge import (
            fact_id_for_cell,
            released_cell_to_fact,
        )
    except Exception:
        return
    try:
        release = load_current_release_metrics_for_slug(slug)
    except Exception:
        release = None
    if release is None:
        return
    for cell in list(getattr(release, "cells", None) or []):
        metric = str(getattr(cell, "metric_key", "") or "").lower()
        if metric not in want_metrics:
            continue
        try:
            year = int(getattr(cell, "fiscal_year"))
        except (TypeError, ValueError):
            continue
        if year not in want_years:
            continue
        try:
            fact = released_cell_to_fact(cell, release, draft_mode=False)
        except Exception:
            continue
        value = getattr(fact, "value", None)
        if value is None:
            continue
        sources = list(getattr(fact, "sources", None) or getattr(cell, "sources", None) or [])
        source = "; ".join(str(s) for s in sources[:3] if s) or (
            f"Databook release {getattr(release, 'release_id', '')}"
        )
        try:
            fid = fact_id_for_cell(cell, release)
        except Exception:
            fid = getattr(fact, "fact_id", None)
        _put(
            out,
            metric=metric,
            year=year,
            value=float(value),
            fact_id=str(fid or getattr(fact, "fact_id", "") or ""),
            source=source,
            basis=str(getattr(getattr(cell, "source_basis", None), "value", None) or "release"),
        )


_QOE_MARK = "qoe_writeback"


def write_qoe_to_databook(doc) -> dict[str, int]:
    """Write QoE adjustments, sensitivities and diligence EBITDA back to the databook."""
    if getattr(doc, "worked_example", False):
        return {"written": 0}
    from agetic_cdd_api.services_comparisons import comparison_facts
    from agetic_cdd_api.services_fact_repository import save_fact
    from agetic_cdd_api.services_fdd_qoe import _management_amount, _scale_factor
    from agetic_cdd_api.services_insights import store_materiality
    from agetic_cdd_api.services_published_pages import _deal_id
    from agetic_cdd_api.settings import settings

    deal_id = _deal_id(str(doc.deal_slug)) or str(doc.deal_slug)
    factor = _scale_factor(getattr(doc, "scale", None))
    rows = comparison_facts(deal_id)
    period = _qoe_period(rows, deal_slug=str(doc.deal_slug))
    if period is None:
        return {"written": 0}
    _release_qoe_facts(deal_id)
    written = 0
    currency = str(getattr(doc, "currency", None) or period.get("currency") or "USD")
    for row in getattr(doc, "register_rows", []) or []:
        amount = row.diligence_amount if row.diligence_amount is not None else row.amount
        if amount is None or row.treatment in {"reject", "pending"}:
            continue
        source_ids = [str(item) for item in (row.source_fact_ids or []) if item]
        derived = source_ids or [str(period["fact_id"])]
        locations = _locations_for(rows, derived) or list(period.get("source_location_ids") or [])
        if not locations:
            derived = [str(period["fact_id"])]
            locations = list(period.get("source_location_ids") or [])
        if _save_derived(
            deal_id,
            "qoe.adjustment_amount",
            float(amount) * factor,
            period,
            currency,
            {"adjustment": str(row.adjustment_id), "view": "DILIGENCE"},
            derived,
            locations,
            "QoE adjustment written back from the FDD run",
        ):
            written += 1
        management_amount = _management_amount(row)
        if row.treatment not in {"sensitivity", "pro_forma"} and management_amount:
            if _save_derived(
                deal_id,
                "qoe.adjustment_amount",
                float(management_amount) * factor,
                period,
                currency,
                {"adjustment": str(row.adjustment_id), "view": "MANAGEMENT"},
                derived,
                locations,
                "Management QoE adjustment written back from the FDD run",
            ):
                written += 1
    for item in getattr(doc, "sensitivities", []) or []:
        derived = [str(period["fact_id"])]
        if _save_derived(
            deal_id,
            "qoe.sensitivity_amount",
            float(item.amount) * factor,
            period,
            currency,
            {"sensitivity": str(item.sensitivity_id)},
            derived,
            _locations_for(rows, derived) or list(period.get("source_location_ids") or []),
            "QoE sensitivity written back from the FDD run",
        ):
            written += 1
    adj = getattr(doc, "adjusted_ebitda_diligence", None)
    if adj is not None:
        derived = [str(period["fact_id"])]
        if _save_derived(
            deal_id,
            "fin.pl.ebitda",
            float(adj) * factor,
            period,
            currency,
            {"view": "DILIGENCE"},
            derived,
            _locations_for(rows, derived) or list(period.get("source_location_ids") or []),
            "Diligence adjusted EBITDA written back from the FDD run",
        ):
            written += 1
    revenue = None
    baseline = (getattr(doc, "baseline", None) or [None])[0]
    if baseline is not None and getattr(baseline, "revenue", None) is not None:
        revenue = float(baseline.revenue) * factor
    store_materiality(
        deal_id,
        adj_ebitda=None if adj is None else float(adj) * factor,
        revenue=revenue,
    )
    return {"written": written, "deal_id": deal_id}


def _qoe_period(rows: list[dict], deal_slug: str | None = None) -> dict | None:
    """Closed-year actual P&L period for QoE write-back. Plan years stay out."""
    usable = [
        row for row in rows
        if row.get("concept_id") in {"fin.pl.ebitda", "fin.pl.revenue"}
        and row.get("status") in {"SELECTED", "DERIVED"}
        and row.get("period_type") in {"FY", "LTM"}
        and row.get("value") is not None
        and str(row.get("basis") or "ACTUAL") in {"ACTUAL", "ADJUSTED"}
    ]
    if not usable:
        return None
    closed_fy = None
    if deal_slug:
        try:
            from agetic_cdd_api.services_cdd_databook import deal_history_cutoff

            _, closed_fy = deal_history_cutoff(deal_slug)
        except Exception:
            closed_fy = None
    if closed_fy is not None:
        closed = [
            row for row in usable
            if row.get("period_type") == "FY" and str(row.get("period_end") or "")[:4] == str(int(closed_fy))
        ]
        if closed:
            usable = closed
    else:
        actual_fy = [
            row for row in usable
            if row.get("period_type") == "FY" and str(row.get("basis") or "") == "ACTUAL"
        ]
        if actual_fy:
            usable = actual_fy
    return max(usable, key=lambda row: (str(row.get("period_end") or ""), row.get("period_type") == "FY"))


def _locations_for(rows: list[dict], fact_ids: list[str]) -> list[str]:
    by_id = {str(row.get("fact_id")): row for row in rows}
    found = []
    for fact_id in fact_ids:
        for loc in (by_id.get(fact_id) or {}).get("source_location_ids") or []:
            if loc not in found:
                found.append(loc)
    return found


def _save_derived(deal_id, concept, value, period, currency, dimensions, derived, locations, formula) -> bool:
    from agetic_cdd_api.services_fact_repository import save_fact

    row = {
        "deal_id": deal_id,
        "concept_id": concept,
        "value": value,
        "unit_type": "CURRENCY",
        "currency": currency,
        "period_type": period.get("period_type") or "FY",
        "period_start": period.get("period_start"),
        "period_end": period.get("period_end"),
        "months_covered": period.get("months_covered") or (12 if period.get("period_type") == "FY" else period.get("months_covered")),
        "basis": "ADJUSTED" if concept.startswith("qoe.") or dimensions.get("view") == "DILIGENCE" else "ACTUAL",
        "dimensions": dimensions,
        "status": "DERIVED",
        "evidence_tier": "B",
        "source_location_ids": locations,
        "derived_from": derived,
        "formula": formula,
        "mapping": {"source": _QOE_MARK},
    }
    try:
        save_fact(row)
        return True
    except (ValueError, RuntimeError):
        return False


def _release_qoe_facts(deal_id: str) -> None:
    from agetic_cdd_api.services_fact_repository import _MEMORY, _forget
    from agetic_cdd_api.settings import settings

    for fact_id, row in list(_MEMORY.items()):
        if str(row.get("deal_id")) == deal_id and str((row.get("mapping") or {}).get("source") or "") == _QOE_MARK:
            _forget(fact_id)
    url = settings.databook_database_url.strip()
    if not url:
        return
    from agetic_cdd_api.services_databook_migrate import psql

    quoted = "'" + deal_id.replace("'", "''") + "'"
    psql(url, f"DELETE FROM fact WHERE deal_id = {quoted} AND mapping->>'source' = '{_QOE_MARK}';")
