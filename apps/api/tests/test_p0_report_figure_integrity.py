"""P0 figure-integrity checks for Ops, IC Memo, and Market Intel printers."""

from __future__ import annotations

from agetic_cdd_api.report_ic_memo import (
    _fmt_optional,
    _is_statement_dump,
    _metric_present,
    _status_for_metric,
)
from agetic_cdd_api.report_market_deck import _plain_or_dash, _share_pct
from agetic_cdd_api.report_ops_dashboard import (
    MetricFact,
    _canonical_family,
    _grid_display,
    build_year_metric_grid,
    derive_kpi_scorecard,
)


def test_ops_scorecard_does_not_use_plan_year_when_closed_pair_is_thin() -> None:
    facts = [
        MetricFact("revenue", "Revenue", 13.4, year=2025, unit="USD M", agent_key="databook"),
        MetricFact("revenue", "Revenue", 50.2, year=2030, unit="USD M", agent_key="databook"),
        MetricFact("revenue", "Revenue", 36.0, year=2029, unit="USD M", agent_key="databook"),
    ]
    kpis = derive_kpi_scorecard(facts, [], closed_fy=2025)
    names = {k.name: k for k in kpis}
    yoy = names.get("Revenue Growth (YoY)")
    if yoy is not None:
        assert "FY2030" not in str(yoy.latest)
        assert "FY2029" not in str(yoy.latest)
        assert "39.3" not in str(yoy.yoy)


def test_ops_scorecard_cash_ignores_net_change_and_later_years() -> None:
    assert _canonical_family("Net Change In Cash") == "net_change_in_cash"
    assert _canonical_family("Closing Cash") == "cash"
    facts = [
        MetricFact("cash", "Cash", 2.668, year=2025, unit="USD M", agent_key="databook"),
        MetricFact("cash", "Net Change In Cash", -0.342, year=2026, unit="USD M", agent_key="databook"),
        MetricFact("net_change_in_cash", "Net Change In Cash", -0.552, year=2025, unit="USD M"),
    ]
    kpis = {k.name: k for k in derive_kpi_scorecard(facts, [], closed_fy=2025)}
    cash = kpis["Cash & Equivalents"]
    assert "2.668" in str(cash.latest) or "2.67" in str(cash.latest)
    assert "-0.342" not in str(cash.latest)
    assert "-0.552" not in str(cash.latest)


def test_ops_rag_marks_earnings_deterioration() -> None:
    facts = [
        MetricFact("revenue", "Revenue", 11.87, year=2024, unit="USD M", agent_key="databook"),
        MetricFact("revenue", "Revenue", 13.41, year=2025, unit="USD M", agent_key="databook"),
        MetricFact("ebitda", "EBITDA", 1.115, year=2024, unit="USD M", agent_key="databook"),
        MetricFact("ebitda", "EBITDA", 0.572, year=2025, unit="USD M", agent_key="databook"),
        MetricFact("gross_margin", "Gross Margin", 0.3178, year=2024, unit="%", agent_key="databook"),
        MetricFact("gross_margin", "Gross Margin", 0.3044, year=2025, unit="%", agent_key="databook"),
    ]
    kpis = {k.name: k for k in derive_kpi_scorecard(facts, [], closed_fy=2025)}
    assert kpis["EBITDA"].rag == "At-Risk"
    assert kpis["Gross Margin"].rag in {"Monitor", "At-Risk"}
    assert kpis["Gross Margin"].rag != "On-Track"
    assert "FY2030" not in str(kpis["Revenue Growth (YoY)"].latest)


def test_ops_grid_collapses_duplicate_families_and_rounds() -> None:
    facts = [
        MetricFact("cost_of_sales", "Cost of Sales", 6.0189878, year=2023, unit="USD M", agent_key="databook"),
        MetricFact("cogs", "Cogs", 8550.25, year=2023, unit="USD", agent_key="historical_performance"),
        MetricFact("cogs", "Cogs", 43742.98, year=2025, unit="", agent_key="historical_performance"),
        MetricFact("revenue", "Revenue", 7.558, year=2023, unit="USD M", agent_key="databook"),
        MetricFact("revenue_usd", "Revenue Usd", 7528009.72, year=2023, unit="USD", agent_key="historical_performance"),
        MetricFact("revenue", "Revenue", 1162.0, year=2023, unit="USD", agent_key="historical_performance"),
        MetricFact("ebitda", "EBITDA", 0.5717606999999999, year=2025, unit="USD M", agent_key="databook"),
        MetricFact("cim_ebitda_usd", "Cim EBITDA Usd", 565000, year=2025, unit="USD", agent_key="historical_performance"),
    ]
    _years, rows = build_year_metric_grid(facts, closed_fy=2025)
    labels = [label for label, _series in rows]
    by_label = {label: series for label, series in rows}
    assert labels.count("Cost of Sales") == 1
    assert "Cogs" not in labels
    assert "Revenue Usd" not in labels
    assert abs(by_label["Cost of Sales"][2023] - 6.0189878) < 1e-9
    assert abs(by_label["Revenue"][2023] - 7.558) < 1e-9
    assert 1162 not in by_label["Revenue"].values()
    ebitda = by_label["EBITDA"]
    assert abs(ebitda[2025] - 0.5717606999999999) < 1e-12
    assert "CIM EBITDA" in by_label
    assert abs(by_label["CIM EBITDA"][2025] - 0.565) < 1e-9
    facts_yoy = facts + [
        MetricFact("revenue", "Revenue", 11.74, year=2024, unit="USD M", agent_key="historical_performance"),
        MetricFact("revenue", "Revenue", 13.27, year=2025, unit="USD M", agent_key="historical_performance"),
        MetricFact("yoy_growth", "YoY Growth", -100.0, year=2025, unit="%", agent_key="historical_performance"),
        MetricFact("revenue_growth_percent", "Revenue Growth Percent", 13.03, year=2025, unit="%", agent_key="historical_performance"),
    ]
    _y2, rows2 = build_year_metric_grid(facts_yoy, closed_fy=2025)
    labels2 = [label for label, _s in rows2]
    assert labels2.count("YoY Growth") == 1
    assert "Revenue Growth Percent" not in labels2
    yoy_series = next(series for label, series in rows2 if label == "YoY Growth")
    assert yoy_series.get(2025) != -100.0
    assert _grid_display(0.5717606999999999, "ebitda") == "0.572"
    assert _grid_display(4.88510664, "current_assets") == 4.885
    assert "87.27%" in str(_grid_display(0.8727, "grr_commercial"))


def test_ops_scorecard_uses_closed_actual_after_usd_gap_fill() -> None:
    facts = [
        MetricFact("revenue", "Revenue", 14.3, year=2026, unit="USD M", agent_key="databook"),
        MetricFact("revenue", "Revenue", 50.168, year=2030, unit="USD M", agent_key="databook"),
        MetricFact("revenue_usd", "Revenue Usd", 11738655.31, year=2024, unit="USD", agent_key="historical_performance"),
        MetricFact("revenue_usd", "Revenue Usd", 13268538.6, year=2025, unit="USD", agent_key="historical_performance"),
        MetricFact("revenue", "Revenue", 1162.0, year=2023, unit="USD", agent_key="historical_performance"),
    ]
    kpis = {k.name: k for k in derive_kpi_scorecard(facts, [], closed_fy=2025)}
    yoy = kpis["Revenue Growth (YoY)"]
    assert "FY2025" in str(yoy.latest)
    assert "FY2030" not in str(yoy.latest)
    assert "FY2026" not in str(yoy.latest)


def test_ic_blank_metrics_are_not_confirmed() -> None:
    assert _metric_present(None) is False
    assert _metric_present("") is False
    assert _metric_present({}) is False
    assert _metric_present({"value": None}) is False
    assert _metric_present(12.5) is True
    assert _status_for_metric(None) == "ASSUMED"
    assert _status_for_metric({"value": 1546.2}) == "CONFIRMED"
    assert _fmt_optional(None, suffix="%") == "—"
    assert _fmt_optional(None, suffix="x") == "—"
    assert "None" not in _fmt_optional(None, suffix="%")
    assert _fmt_optional(4.2, suffix="%") == "4.2%"


def test_ic_statement_dump_rows_are_rejected() -> None:
    assert _is_statement_dump("rating Activities Net income (loss)", "maturity 1.0/5; -143869.55 -140597")
    assert _is_statement_dump("Governance/control: Systems maturity — rating Activities Net income (loss)")
    assert _is_statement_dump("Core ledger", "Key-person dependency on the founder") is False


def test_market_missing_share_prints_dash() -> None:
    assert _share_pct(None) == "—"
    assert _share_pct("None") == "—"
    assert "None" not in _share_pct(None)
    assert _share_pct(42.3) == "42.3%"
    assert _plain_or_dash(None) == "—"
    assert _plain_or_dash("None") == "—"
