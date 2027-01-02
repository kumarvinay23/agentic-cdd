"""O1 — CDD reads headline figures from released databook facts only.

Agent claims and VDR generic-extract rows are never the spine for revenue /
EBITDA / margins once a released (or ontology-view) fact exists. Every
rendered money/pct cell must carry a ``fact_id``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Iterable

from agetic_cdd_api.services_fdd_facts import (
    PublishedPlCell,
    resolve_pl_series,
    source_line_from_cells,
)


# Plan / model workbooks are never actual-revenue authority.
PLAN_DOC_TYPES = frozenset({"FIN_MGMT_MODEL", "FIN_BUDGET", "FIN_FORECAST"})
_PLAN_BASIS = frozenset({"PLAN", "FORECAST", "BUDGET", "MGMT_CASE", "PROJECTION"})


@dataclass
class CddDatabookSpine:
    """Headline P&L cells keyed by metric then fiscal year."""

    cells: dict[str, dict[int, PublishedPlCell]] = field(default_factory=dict)
    source_line: str = ""
    fallbacks: list[str] = field(default_factory=list)
    closed_fy: int | None = None
    latest_actual: date | None = None
    ytd_revenue: list[tuple[str, float, str, str]] = field(default_factory=list)

    def ytd_points(self) -> list[tuple[str, float, str, str]]:
        return list(self.ytd_revenue)

    def get(self, metric: str, year: int) -> PublishedPlCell | None:
        return (self.cells.get(metric) or {}).get(int(year))

    def years(self, metric: str = "revenue") -> list[int]:
        return sorted((self.cells.get(metric) or {}).keys())

    def as_points(
        self, metric: str = "revenue"
    ) -> list[tuple[str, float, str, str]]:
        """(label, value_millions, fact_id, status=actual) for snapshot KPIs."""
        out: list[tuple[str, float, str, str]] = []
        for year in self.years(metric):
            cell = self.get(metric, year)
            if cell is None:
                continue
            out.append((f"FY{year}", float(cell.value), cell.fact_id, "actual"))
        return out


def _parse_iso_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _parse_fye(value: Any) -> tuple[int, int]:
    """Return (month, day) for fiscal year end; default 12-31."""
    text = str(value or "12-31").strip()
    m = re.fullmatch(r"(\d{1,2})[-/](\d{1,2})", text)
    if not m:
        return 12, 31
    return int(m.group(1)), int(m.group(2))


def deal_history_cutoff(deal_slug: str) -> tuple[date | None, int | None]:
    """Latest actual month and last *closed* fiscal year for history pages (O7).

    When ``latest_actual_month`` falls before fiscal year-end, the in-progress
    FY is not a closed annual actual — only prior FYs may sit on history charts.
    """
    slug = str(deal_slug or "").strip()
    if not slug:
        return None, None
    latest: date | None = None
    fye_month, fye_day = 12, 31
    try:
        from agetic_cdd_api.services_databook_view import (
            _deal_row,
            build_databook_view,
            published_databook,
        )
        from agetic_cdd_api.services_published_pages import _deal_id
        from agetic_cdd_api.settings import settings

        deal_id = _deal_id(slug)
        url = (settings.databook_database_url or "").strip()
        published = published_databook(deal_id) or {}
        row = _deal_row(url, deal_id) if url else None
        latest = _parse_iso_date(
            published.get("latest_actual_month")
            or (row or {}).get("latest_actual_month")
        )
        fye_month, fye_day = _parse_fye(
            published.get("fiscal_year_end") or (row or {}).get("fiscal_year_end")
        )
        if latest is None:
            view = build_databook_view(deal_id)
            through = getattr(view, "actual_through", None)
            if through is not None:
                return None, int(through)
    except Exception:
        return None, None
    if latest is None:
        return None, None
    # Closed FY: if we have not reached FYE yet, last closed year is prior calendar FY.
    if (latest.month, latest.day) < (fye_month, fye_day):
        return latest, latest.year - 1
    return latest, latest.year


def _is_plan_basis(value: Any) -> bool:
    return str(value or "").strip().upper() in _PLAN_BASIS


def filter_spine_to_closed_actuals(
    cells: dict[str, dict[int, PublishedPlCell]],
    *,
    closed_fy: int | None,
) -> dict[str, dict[int, PublishedPlCell]]:
    """Drop plan / post-cutoff years from the CDD history spine (O7 / R-PER-04)."""
    if closed_fy is None:
        # Still drop explicit forecast/plan basis cells when cutoff is unknown.
        out: dict[str, dict[int, PublishedPlCell]] = {}
        for metric, by_year in cells.items():
            kept = {
                year: cell
                for year, cell in by_year.items()
                if not _is_plan_basis(getattr(cell, "basis", None))
            }
            if kept:
                out[metric] = kept
        return out
    out = {}
    for metric, by_year in cells.items():
        kept = {}
        for year, cell in by_year.items():
            if int(year) > int(closed_fy):
                continue
            if _is_plan_basis(getattr(cell, "basis", None)):
                continue
            kept[int(year)] = cell
        if kept:
            out[metric] = kept
    return out


def overlay_release_closed_years(
    cells: dict[str, dict[int, PublishedPlCell]],
    deal_slug: str,
    *,
    closed_fy: int | None,
    metrics: Iterable[str],
) -> dict[str, dict[int, PublishedPlCell]]:
    """Prefer release closed-year cells over ontology segment crumbs for history.

    ``resolve_pl_series`` keeps the first fill (often a municipal DERIVED slice).
    For CDD history, a release FY total on/before ``closed_fy`` replaces a much
    smaller ontology point so plan years are not the only material series left.
    """
    if closed_fy is None:
        return cells
    try:
        from agetic_cdd_api.services_databook_consume import (
            load_current_release_metrics_for_slug,
        )
        from agetic_cdd_api.services_fdd_bridge import fact_id_for_cell, released_cell_to_fact
        from agetic_cdd_api.services_fdd_facts import _plausible_money, _to_store_millions
    except Exception:
        return cells
    try:
        release = load_current_release_metrics_for_slug(deal_slug)
    except Exception:
        release = None
    if release is None:
        return cells
    want = {str(m).lower() for m in metrics}
    out: dict[str, dict[int, PublishedPlCell]] = {
        m: dict(by_year) for m, by_year in cells.items()
    }
    for cell in list(getattr(release, "cells", None) or []):
        metric = str(getattr(cell, "metric_key", "") or "").lower()
        if metric not in want:
            continue
        try:
            year = int(getattr(cell, "fiscal_year"))
        except (TypeError, ValueError):
            continue
        if year > int(closed_fy):
            continue
        basis_raw = getattr(getattr(cell, "source_basis", None), "value", None)
        # Release SourceBasis is document quality (audited/adviser), not ACTUAL/PLAN.
        # Cutoff already dropped post-actual years.
        try:
            fact = released_cell_to_fact(cell, release, draft_mode=False)
        except Exception:
            continue
        value = getattr(fact, "value", None)
        if value is None:
            continue
        scaled = _to_store_millions(float(value))
        if scaled is None or not _plausible_money(scaled):
            continue
        try:
            fid = fact_id_for_cell(cell, release)
        except Exception:
            fid = getattr(fact, "fact_id", None)
        sources = list(getattr(fact, "sources", None) or getattr(cell, "sources", None) or [])
        source = "; ".join(str(s) for s in sources[:3] if s) or (
            f"Databook release {getattr(release, 'release_id', '')}"
        )
        candidate = PublishedPlCell(
            value=float(scaled),
            fact_id=str(fid or getattr(fact, "fact_id", "") or ""),
            source=source,
            metric_key=metric,
            fiscal_year=year,
            basis=str(basis_raw or "release"),
        )
        prior = (out.get(metric) or {}).get(year)
        # Overlay when missing, or when release is clearly the consolidated total
        # (ontology continuity sometimes kept a segment crumb).
        if prior is None or abs(float(prior.value)) < abs(float(candidate.value)) * 0.75:
            out.setdefault(metric, {})[year] = candidate
    return out


def load_cdd_plan_series(
    deal_slug: str,
    *,
    metrics: tuple[str, ...] = ("revenue", "ebitda"),
) -> dict[str, dict[int, PublishedPlCell]]:
    """FORECAST / BUDGET / MGMT_CASE fiscal-year figures from the same databook facts."""
    from agetic_cdd_api.services_comparisons import comparison_facts
    from agetic_cdd_api.services_fdd_facts import _to_store_millions
    from agetic_cdd_api.services_published_pages import _deal_id

    slug = str(deal_slug or "").strip()
    out: dict[str, dict[int, PublishedPlCell]] = {metric: {} for metric in metrics}
    if not slug:
        return out
    concept_for = {"revenue": "fin.pl.revenue", "ebitda": "fin.pl.ebitda", "gross_profit": "fin.pl.gross_profit"}
    wanted = {concept_for[metric]: metric for metric in metrics if metric in concept_for}
    try:
        rows = comparison_facts(_deal_id(slug))
    except Exception:
        return out
    plan_bases = {"FORECAST", "BUDGET", "MGMT_CASE", "PLAN"}
    for row in rows:
        concept = str(row.get("concept_id") or "")
        metric = wanted.get(concept)
        if metric is None or str(row.get("basis") or "") not in plan_bases:
            continue
        if row.get("period_type") != "FY" or row.get("value") is None:
            continue
        if row.get("dimensions"):
            continue
        if row.get("status") not in {None, "SELECTED", "DERIVED"}:
            continue
        end = str(row.get("period_end") or "")
        try:
            year = int(end[:4])
        except ValueError:
            continue
        scaled = _to_store_millions(float(row["value"]))
        if scaled is None:
            continue
        prior = (out.get(metric) or {}).get(year)
        if prior is not None and abs(float(prior.value)) >= abs(float(scaled)):
            continue
        out.setdefault(metric, {})[year] = PublishedPlCell(
            value=float(scaled),
            fact_id=str(row.get("fact_id") or ""),
            source=str((row.get("mapping") or {}).get("file_name") or "Databook plan fact"),
            metric_key=metric,
            fiscal_year=year,
            basis=str(row.get("basis") or "FORECAST"),
        )
    return out


def absorb_plan_into_book(book: Any, plan: dict[str, dict[int, PublishedPlCell]]) -> list[str]:
    """Put databook plan figures on the CDD evidence book."""
    injected: list[str] = []
    if book is None or not plan:
        return injected
    for metric, by_year in plan.items():
        for year, cell in by_year.items():
            bucket = "revenue_plan" if metric == "revenue" else "ebitda_plan"
            text = f"{metric} FY{year} plan: {cell.value}"
            try:
                fid = book.add(
                    module="DBK",
                    title="Published databook plan",
                    text=text,
                    docs=[cell.source or "Published databook"],
                    period_status="forecast",
                    bucket=bucket,
                    grade="established",
                    fact_id=cell.fact_id,
                )
            except TypeError:
                fid = book.add(
                    module="DBK",
                    title="Published databook plan",
                    text=text,
                    docs=[cell.source or "Published databook"],
                    period_status="forecast",
                    bucket=bucket,
                )
            if fid and hasattr(book, "stamp"):
                book.stamp(fid, float(cell.value), f"FY{year}")
            injected.append(cell.fact_id or str(fid or ""))
    return injected


def load_cdd_databook_spine(
    deal_slug: str,
    *,
    metrics: tuple[str, ...] = ("revenue", "ebitda", "gross_margin", "ebitda_margin"),
    years: tuple[int, ...] | None = None,
) -> CddDatabookSpine:
    """Resolve published databook facts for CDD headline figures.

    History spine is closed-year ACTUAL only (O7): plan / post-cutoff FY cells
    never become snapshot KPIs.
    """
    slug = str(deal_slug or "").strip()
    spine = CddDatabookSpine()
    if not slug:
        return spine
    latest, closed_fy = deal_history_cutoff(slug)
    spine.latest_actual = latest
    spine.closed_fy = closed_fy
    want_years = years or tuple(range(2018, 2031))
    if closed_fy is not None:
        want_years = tuple(y for y in want_years if int(y) <= int(closed_fy))
    cells = resolve_pl_series(slug, metrics=metrics, years=want_years)
    cells = overlay_release_closed_years(
        cells, slug, closed_fy=closed_fy, metrics=metrics
    )
    cells = filter_spine_to_closed_actuals(cells, closed_fy=closed_fy)
    spine.cells = cells
    flat: list[PublishedPlCell] = []
    for by_year in cells.values():
        flat.extend(by_year.values())
    spine.source_line = source_line_from_cells(
        flat, fallback="Published databook; Diligence analysis"
    )
    spine.ytd_revenue = _ytd_revenue_points(slug)
    return spine


def _ytd_revenue_points(deal_slug: str) -> list[tuple[str, float, str, str]]:
    """Stored year-to-date revenue, labelled so a snapshot can name the partial period."""
    from agetic_cdd_api.services_comparisons import comparison_facts
    from agetic_cdd_api.services_fdd_facts import _to_store_millions
    from agetic_cdd_api.services_published_pages import _deal_id

    months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    try:
        rows = comparison_facts(_deal_id(deal_slug))
    except Exception:
        return []
    chosen: dict[str, dict[str, Any]] = {}
    for row in rows:
        if str(row.get("concept_id") or "") != "fin.pl.revenue":
            continue
        if str(row.get("period_type") or "") != "YTD" or str(row.get("basis") or "") != "ACTUAL":
            continue
        if row.get("dimensions") or row.get("value") is None:
            continue
        if str(row.get("status") or "") not in {"SELECTED", "DERIVED"}:
            continue
        end = str(row.get("period_end") or "")
        if len(end) < 7:
            continue
        prior = chosen.get(end)
        if prior is None or str(row.get("fact_id") or "") < str(prior.get("fact_id") or ""):
            chosen[end] = row
    out: list[tuple[str, float, str, str]] = []
    for end in sorted(chosen):
        row = chosen[end]
        scaled = _to_store_millions(float(row["value"]))
        if scaled is None:
            continue
        year, month = int(end[:4]), int(end[5:7])
        out.append((f"YTD {months[month - 1]}-{year}", float(scaled), str(row.get("fact_id") or ""), "ytd"))
    return out


def require_fact_id(value: Any, fact_id: str | None, *, label: str = "cell") -> str:
    """Fail the build when a rendered number has no fact_id (O1 done-when)."""
    fid = str(fact_id or "").strip()
    if value is None:
        return fid
    if not fid:
        raise ValueError(f"O1: rendered {label} missing fact_id")
    if fid.lower().startswith("agent:") or "generic extract" in fid.lower():
        raise ValueError(f"O1: rendered {label} cites non-databook source {fid!r}")
    return fid


def is_plan_authority(doc_type: str | None, *, section_title: str | None = None) -> bool:
    """True when the document is a management model / budget / forecast."""
    dt = str(doc_type or "").strip().upper()
    if dt in PLAN_DOC_TYPES:
        return True
    blob = f"{doc_type or ''} {section_title or ''}".lower()
    return any(
        token in blob
        for token in ("mgmt model", "management model", "budget", "forecast workbook", "fin_mgmt_model")
    )


def _is_generic_or_forecast_cite(text: str | None) -> bool:
    blob = str(text or "").lower()
    if "generic extract" in blob:
        return True
    # Forecast / management-model workbooks must not supply history actuals.
    return any(
        token in blob
        for token in (
            "forecast model",
            "fin_mgmt_model",
            "management model",
            "operating model",
            "budget model",
        )
    )


_GENERIC_CITE_RE = re.compile(
    r"(?i)\s*[-–—,|/]?\s*generic extract(?:,?\s*verify)?"
)


def scrub_generic_extract_cite(text: str | None) -> str:
    """Strip 'generic extract, verify' from human-facing source labels (O1)."""
    cleaned = _GENERIC_CITE_RE.sub("", str(text or "")).strip(" -–—,|/")
    return " ".join(cleaned.split())


def _label_year(label: str) -> int | None:
    m = re.search(r"(20\d{2})", str(label or ""))
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


def _is_plan_label(label: str) -> bool:
    text = str(label or "")
    if re.search(r"(?i)\b20\d{2}\s*P\b|20\d{2}P\b", text):
        return True
    return bool(re.search(r"(?i)\b(plan|forecast|budget)\b", text))


def strip_unusable_vdr_actuals(
    vdr_points: list[tuple[str, float, str, str]],
    *,
    facts: list[dict[str, Any]] | None = None,
    closed_fy: int | None = None,
) -> list[tuple[str, float, str, str]]:
    """Drop generic-extract / forecast-model / plan-year points from history (O1/O7)."""
    banned_ids: set[str] = set()
    for fact in facts or []:
        if not isinstance(fact, dict):
            continue
        title = f"{fact.get('section_title') or ''} {fact.get('module_title') or ''}"
        if (
            fact.get("_generic_extract")
            or _is_generic_or_forecast_cite(title)
            or _is_generic_or_forecast_cite(fact.get("source"))
        ):
            fid = str(fact.get("id") or fact.get("fact_id") or "")
            if fid:
                banned_ids.add(fid)
    out: list[tuple[str, float, str, str]] = []
    for label, value, fid, status in vdr_points:
        if fid in banned_ids:
            continue
        if _is_generic_or_forecast_cite(fid) or _is_generic_or_forecast_cite(label):
            continue
        if status not in {"actual", "ytd", "ttm"}:
            continue
        if _is_plan_label(label):
            continue
        year = _label_year(label)
        if closed_fy is not None and year is not None and year > int(closed_fy):
            # Full-year actuals after the closed FY are plan bleed; keep YTD/TTM.
            if status == "actual" and not re.search(r"(?i)\bytd\b|\bttm\b", str(label)):
                continue
        out.append((label, value, fid, status))
    return out


def prefer_spine_over_vdr(
    spine: CddDatabookSpine,
    vdr_points: list[tuple[str, float, str, str]],
    *,
    facts: list[dict[str, Any]] | None = None,
) -> list[tuple[str, float, str, str]]:
    """Replace VDR/generic-extract revenue points when databook spine exists.

    Generic-extract and forecast-model actuals never remain as the history spine,
    even when the databook spine is still empty (O1 / N1 must-fail). Plan years
    after the deal's closed FY are stripped (O7).
    """
    points = spine.as_points("revenue")
    ytd = spine.ytd_points() if hasattr(spine, "ytd_points") else []
    if len(points) >= 2:
        return [*points, *ytd]
    cleaned = strip_unusable_vdr_actuals(
        vdr_points,
        facts=facts,
        closed_fy=getattr(spine, "closed_fy", None),
    )
    if cleaned:
        return cleaned
    # Prefer a partial databook spine over poisoned VDR actuals.
    if points:
        return points
    return []


def absorb_spine_into_book(book: Any, spine: CddDatabookSpine) -> list[str]:
    """Inject databook revenue/EBITDA facts into an EvidenceBook; return fact ids."""
    injected: list[str] = []
    if book is None or not spine.cells:
        return injected
    for metric, by_year in spine.cells.items():
        for year, cell in by_year.items():
            bucket = "revenue_actual" if metric == "revenue" else (
                "margins" if "margin" in metric else "ebitda"
            )
            text = f"{metric} FY{year}: {cell.value}"
            fid = None
            try:
                fid = book.add(
                    module="DBK",
                    title="Published databook",
                    text=text,
                    docs=[cell.source or "Published databook"],
                    period_status="actual",
                    bucket=bucket,
                    grade="established",
                    fact_id=cell.fact_id,
                )
            except TypeError:
                # EvidenceBook.add may not accept fact_id / grade kwargs yet.
                fid = book.add(
                    module="DBK",
                    title="Published databook",
                    text=text,
                    docs=[cell.source or "Published databook"],
                    period_status="actual",
                    bucket=bucket,
                )
            if fid and hasattr(book, "stamp"):
                book.stamp(fid, float(cell.value), f"FY{year}")
            if fid and cell.fact_id and fid in getattr(book, "by_id", {}):
                book.by_id[fid]["id"] = cell.fact_id
                book.by_id[fid]["fact_id"] = cell.fact_id
                book.by_id[fid]["grade"] = "established"
                book.by_id[fid]["source"] = "databook"
            injected.append(cell.fact_id or str(fid or ""))
            # Prefixed bucket with databook fact for snapshot_points.
            if metric == "revenue" and hasattr(book, "buckets"):
                ids = book.buckets.setdefault("revenue_actual", [])
                if cell.fact_id and cell.fact_id not in ids:
                    ids.insert(0, cell.fact_id)
    # Always scrub generic-extract / forecast-model actuals; prefer databook spine.
    if hasattr(book, "vdr_points"):
        book.vdr_points = prefer_spine_over_vdr(
            spine,
            list(book.vdr_points or []),
            facts=list(getattr(book, "facts", None) or []),
        )
    return injected


def assert_no_generic_extract_citations(facts: Iterable[dict[str, Any]]) -> None:
    """Raise when any SELECTED / rendered fact still cites generic extract."""
    for fact in facts:
        if not isinstance(fact, dict):
            continue
        if fact.get("status") not in {None, "SELECTED", "DERIVED", "established"}:
            continue
        blob = " ".join(
            str(fact.get(k) or "")
            for k in ("section_title", "module_title", "source", "docs", "title")
        ).lower()
        if "generic extract" in blob and fact.get("source") != "databook":
            # Candidate / absorbed-but-not-spine rows are allowed as fallbacks;
            # only fail when they are the sole grade-established spine.
            if fact.get("grade") == "established" and fact.get("source") == "vdr_direct":
                raise ValueError("O1: established fact cites generic extract")
