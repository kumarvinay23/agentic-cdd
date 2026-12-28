"""CDD spine feed: FY over FM view selection + raw-$ → store-M normalize."""

from __future__ import annotations

from agetic_cdd_api.services_databook_view import _build_series
from agetic_cdd_api.services_fdd_facts import _to_store_millions, resolve_pl_series


def test_view_series_prefers_derived_fy_over_selected_fm() -> None:
    selected_fm = {
        "concept_id": "fin.pl.revenue",
        "value": 3_113_176.22,
        "currency": "USD",
        "status": "SELECTED",
        "period_type": "FM",
        "period_end": "2024-08-31",
        "fact_id": "f-fm",
        "sheet_or_page": "QoE (Cons)",
        "concept_label": "Revenue",
        "file_name": "qoe.xlsx",
    }
    derived_dust = {
        "concept_id": "fin.pl.revenue",
        "value": 0.17,
        "currency": "USD",
        "status": "DERIVED",
        "period_type": "FY",
        "period_end": "2024-12-31",
        "fact_id": "f-dust",
        "sheet_or_page": "derived",
        "concept_label": "Revenue",
        "file_name": "noise.xlsx",
    }
    derived_fy = {
        "concept_id": "fin.pl.revenue",
        "value": 42_763_366.31,
        "currency": "USD",
        "status": "DERIVED",
        "period_type": "FY",
        "period_end": "2024-12-31",
        "fact_id": "f-fy",
        "sheet_or_page": "derived",
        "concept_label": "Revenue",
        "file_name": "accounts.xlsx",
    }
    series, _dq = _build_series([selected_fm, derived_dust, derived_fy], [], {}, "USD")
    cell = series["revenue"]["2024"]
    assert cell.fact_id == "f-fy"
    assert cell.value == 42_763_366.31


def test_view_series_continuity_prefers_total_over_segment() -> None:
    """After a consolidated prior, do not lock onto a municipal-sized crumb."""
    fy23 = {
        "concept_id": "fin.pl.revenue",
        "value": 7_558_308.72,
        "currency": "USD",
        "status": "DERIVED",
        "period_type": "FY",
        "period_end": "2023-12-31",
        "fact_id": "f-23",
        "concept_label": "Revenue",
    }
    fy24_segment = {
        "concept_id": "fin.pl.revenue",
        "value": 4_966_306.56,
        "currency": "USD",
        "status": "DERIVED",
        "period_type": "FY",
        "period_end": "2024-12-31",
        "fact_id": "f-24-seg",
        "concept_label": "Revenue",
    }
    fy24_total = {
        "concept_id": "fin.pl.revenue",
        "value": 11_869_000.0,
        "currency": "USD",
        "status": "DERIVED",
        "period_type": "FY",
        "period_end": "2024-12-31",
        "fact_id": "f-24-tot",
        "concept_label": "Revenue",
    }
    series, _dq = _build_series([fy23, fy24_segment, fy24_total], [], {}, "USD")
    assert series["revenue"]["2024"].fact_id == "f-24-tot"


def test_view_series_prefers_continuity_over_inflated_max() -> None:
    """Equal DERIVED FY: stay near prior year instead of an inflated twin."""
    fy23 = {
        "concept_id": "fin.pl.revenue",
        "value": 48_981_390.06,
        "currency": "USD",
        "status": "DERIVED",
        "period_type": "FY",
        "period_end": "2023-12-31",
        "fact_id": "f-23",
        "concept_label": "Revenue",
    }
    fy24 = {
        "concept_id": "fin.pl.revenue",
        "value": 42_763_366.31,
        "currency": "USD",
        "status": "DERIVED",
        "period_type": "FY",
        "period_end": "2024-12-31",
        "fact_id": "f-24",
        "concept_label": "Revenue",
    }
    fy25_inflated = {
        "concept_id": "fin.pl.revenue",
        "value": 73_267_133.69,
        "currency": "USD",
        "status": "DERIVED",
        "period_type": "FY",
        "period_end": "2025-12-31",
        "fact_id": "f-25-hi",
        "concept_label": "Revenue",
    }
    fy25_coherent = {
        "concept_id": "fin.pl.revenue",
        "value": 44_773_300.48,
        "currency": "USD",
        "status": "DERIVED",
        "period_type": "FY",
        "period_end": "2025-12-31",
        "fact_id": "f-25-ok",
        "concept_label": "Revenue",
    }
    series, _dq = _build_series(
        [fy23, fy24, fy25_inflated, fy25_coherent], [], {}, "USD"
    )
    assert series["revenue"]["2025"].fact_id == "f-25-ok"
    assert abs(float(series["revenue"]["2025"].value) - 44_773_300.48) < 1.0


def test_view_series_omits_fm_only_year() -> None:
    fm_only = {
        "concept_id": "fin.pl.revenue",
        "value": 226_450.0,
        "currency": "USD",
        "status": "SELECTED",
        "period_type": "FM",
        "period_end": "2022-12-31",
        "fact_id": "f-fm-22",
        "concept_label": "Revenue",
    }
    fy23 = {
        "concept_id": "fin.pl.revenue",
        "value": 48_981_390.06,
        "currency": "USD",
        "status": "DERIVED",
        "period_type": "FY",
        "period_end": "2023-12-31",
        "fact_id": "f-23",
        "concept_label": "Revenue",
    }
    series, _dq = _build_series([fm_only, fy23], [], {}, "USD")
    assert "2022" not in series["revenue"]
    assert series["revenue"]["2023"].fact_id == "f-23"


def test_cdd_spine_drops_plan_years_after_closed_fy(monkeypatch) -> None:
    """O7 — FY2027+ plan cells must not enter the CDD history spine."""
    from agetic_cdd_api.services_cdd_databook import load_cdd_databook_spine
    from agetic_cdd_api.services_fdd_facts import PublishedPlCell
    from datetime import date

    cells = {
        "revenue": {
            2023: PublishedPlCell(7.56, "f-23", "accounts", "revenue", 2023),
            2024: PublishedPlCell(11.87, "f-24", "accounts", "revenue", 2024),
            2025: PublishedPlCell(13.41, "f-25", "accounts", "revenue", 2025),
            2027: PublishedPlCell(18.07, "f-27", "plan", "revenue", 2027, basis="forecast"),
            2030: PublishedPlCell(50.17, "f-30", "plan", "revenue", 2030, basis="forecast"),
        }
    }

    monkeypatch.setattr(
        "agetic_cdd_api.services_cdd_databook.resolve_pl_series",
        lambda *_a, **_k: {m: dict(by) for m, by in cells.items()},
    )
    monkeypatch.setattr(
        "agetic_cdd_api.services_cdd_databook.deal_history_cutoff",
        lambda *_a, **_k: (date(2026, 7, 31), 2025),
    )
    monkeypatch.setattr(
        "agetic_cdd_api.services_cdd_databook.overlay_release_closed_years",
        lambda cells, *_a, **_k: cells,
    )
    spine = load_cdd_databook_spine("test6")
    years = spine.years("revenue")
    assert years == [2023, 2024, 2025]
    assert spine.closed_fy == 2025
    labels = [p[0] for p in spine.as_points("revenue")]
    assert labels == ["FY2023", "FY2024", "FY2025"]


def test_strip_vdr_drops_plan_year_labels() -> None:
    from agetic_cdd_api.services_cdd_databook import strip_unusable_vdr_actuals

    points = [
        ("FY2025", 13.41, "f-25", "actual"),
        ("FY2027", 18.07, "f-27", "actual"),
        ("2030P", 50.17, "f-30", "actual"),
        ("2026 YTD", 8.05, "f-ytd", "ytd"),
    ]
    cleaned = strip_unusable_vdr_actuals(points, closed_fy=2025)
    assert [p[0] for p in cleaned] == ["FY2025", "2026 YTD"]


def test_to_store_millions_normalizes_raw_dollars() -> None:
    assert _to_store_millions(42_763_366.31) == 42.76336631
    assert _to_store_millions(47.8) == 47.8
    assert _to_store_millions(0.0) is None


def test_resolve_pl_series_accepts_raw_dollar_view(monkeypatch) -> None:
    class _Cell:
        def __init__(self, value, fact_id, source):
            self.value = value
            self.fact_id = fact_id
            self.source = source
            self.raw = source

    class _View:
        status = "ready"
        series = {
            "revenue": {
                "2023": _Cell(48_981_390.06, "f-23", "accounts.xlsx"),
                "2024": _Cell(42_763_366.31, "f-24", "accounts.xlsx"),
            }
        }

    monkeypatch.setattr(
        "agetic_cdd_api.settings.settings",
        type("S", (), {"databook_database_url": "postgresql://example"})(),
        raising=False,
    )
    monkeypatch.setattr(
        "agetic_cdd_api.services_published_pages._deal_id",
        lambda slug: slug,
    )
    monkeypatch.setattr(
        "agetic_cdd_api.services_databook_view.build_databook_view",
        lambda *_a, **_k: _View(),
    )
    monkeypatch.setattr(
        "agetic_cdd_api.services_databook_consume.load_current_release_metrics_for_slug",
        lambda *_a, **_k: None,
    )
    out = resolve_pl_series("deal", metrics=("revenue",), years=(2023, 2024))
    assert out["revenue"][2023].value == 48.98139006
    assert out["revenue"][2024].value == 42.76336631
