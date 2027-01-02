"""P2 — financial databook locations, materiality, mixed-period calculations and record insights."""

from __future__ import annotations

from agetic_cdd_api.services_fact_repository import Fact
from agetic_cdd_api.services_fdd_qoe import compute_materiality_m
from agetic_cdd_api.services_insights import deal_materiality, store_materiality
from agetic_cdd_api.services_ontology import load_ontology
from agetic_cdd_api.services_period_engine import run_calculations
from agetic_cdd_api.services_record_insights import _facility_insights, _lease_insights
from agetic_cdd_api.services_statement_reader import index_statement_items
from agetic_cdd_api.services_document_readers import _held_errors


def _fact(concept, value, period, end, *, dims=None, locations=None, fact_id=None, unit="CURRENCY"):
    return Fact(
        concept,
        value,
        unit,
        period,
        None if period in {"AS_AT", "POINT"} else end[:8] + "01",
        end,
        0 if period in {"AS_AT", "POINT"} else (12 if period == "FY" else 1),
        "ACTUAL",
        dims or {},
        "doc-p2",
        "B",
        locations or ["loc-p2"],
        status="SELECTED",
        currency="USD" if unit == "CURRENCY" else None,
        fact_id=fact_id or f"f-{concept}-{period}-{end}",
    )


def test_statement_items_are_keyed_by_document_and_row() -> None:
    items = [
        {"rn": 4, "lab": "Revenue", "doc_id": "doc-a"},
        {"rn": 4, "lab": "Cash", "doc_id": "doc-b"},
        {"rn": 10, "lab": "Checking account", "doc_id": "doc-a", "sheet": "Cash"},
        {"rn": 10, "lab": "Accounts receivable, net", "doc_id": "doc-a", "sheet": "BS"},
    ]
    indexed = index_statement_items(items)
    assert indexed[("doc-a", 4)]["lab"] == "Revenue"
    assert indexed[("doc-b", 4)]["lab"] == "Cash"
    assert indexed[("doc-a", "Cash", 10)]["lab"] == "Checking account"
    assert indexed[("doc-a", "BS", 10)]["lab"] == "Accounts receivable, net"
    assert ("doc-a", 10) not in indexed


def test_held_errors_are_counted_per_column() -> None:
    rows = [
        ("Loan", "End Bal", "Rate"),
        ("L-1", "#REF!", 0.05),
        ("L-2", 800, "#DIV/0!"),
    ]
    held = _held_errors("Loans", rows)
    by_column = {item["column"]: item["count"] for item in held}
    assert by_column["End Bal"] == 1
    assert by_column["Rate"] == 1


def test_mixed_period_calculations_derive_working_capital_days_and_net_debt() -> None:
    facts = [
        _fact("fin.bs.accounts_receivable", 120.0, "AS_AT", "2025-12-31"),
        _fact("fin.bs.inventory", 40.0, "AS_AT", "2025-12-31"),
        _fact("fin.bs.accounts_payable", 60.0, "AS_AT", "2025-12-31"),
        _fact("fin.bs.cash", 30.0, "AS_AT", "2025-12-31"),
        _fact("fin.bs.borrowings_current", 20.0, "AS_AT", "2025-12-31"),
        _fact("fin.bs.borrowings_non_current", 80.0, "AS_AT", "2025-12-31"),
        _fact("fin.pl.revenue", 365.0, "LTM", "2025-12-31"),
        _fact("fin.pl.ebitda", 50.0, "LTM", "2025-12-31", dims={"view": "REPORTED"}),
        _fact("fin.pl.net_income", 10.0, "FY", "2025-12-31"),
        _fact("fin.pl.non_operating.preferred_dividend_accrual", 3.0, "FY", "2025-12-31"),
    ]
    facts.append(_fact("fin.pl.revenue", 40.0, "LTM", "2025-12-31", dims={"service_line": "slice"}))
    facts.append(_fact("fin.pl.revenue", 30.0, "FM", "2025-12-31"))
    derived = run_calculations(facts, load_ontology(), {}, {"AS_AT", "LTM", "FY"})
    by_concept = {(item.concept_id, item.period_type): item for item in derived}
    assert by_concept[("drv.trade_working_capital", "AS_AT")].value == 100.0
    assert by_concept[("drv.receivable_days", "AS_AT")].value == 120.0
    assert by_concept[("drv.financial_debt", "AS_AT")].value == 100.0
    assert by_concept[("drv.net_financial_debt", "AS_AT")].value == 70.0
    assert by_concept[("fin.pl.net_income_before_dividend", "FY")].value == 13.0
    twc = by_concept[("drv.trade_working_capital", "AS_AT")]
    assert twc.source_location_ids
    assert twc.derived_from


def test_materiality_falls_back_to_revenue_when_ebitda_is_negative(monkeypatch) -> None:
    from agetic_cdd_api.settings import settings

    monkeypatch.setattr(settings, "databook_database_url", " ")
    deal = "p2-materiality"
    from agetic_cdd_api.services_fact_repository import save_fact

    save_fact({
        "fact_id": "p2-rev",
        "deal_id": deal,
        "concept_id": "fin.pl.revenue",
        "value": 1_000_000.0,
        "unit_type": "CURRENCY",
        "currency": "USD",
        "period_type": "FY",
        "period_end": "2025-12-31",
        "months_covered": 12,
        "basis": "ACTUAL",
        "status": "SELECTED",
        "evidence_tier": "B",
        "source_location_ids": ["loc-rev"],
    })
    save_fact({
        "fact_id": "p2-ebitda",
        "deal_id": deal,
        "concept_id": "fin.pl.ebitda",
        "value": -20_000.0,
        "unit_type": "CURRENCY",
        "currency": "USD",
        "period_type": "FY",
        "period_end": "2025-12-31",
        "months_covered": 12,
        "basis": "ACTUAL",
        "dimensions": {"view": "REPORTED"},
        "status": "SELECTED",
        "evidence_tier": "B",
        "source_location_ids": ["loc-ebitda"],
    })
    amount = store_materiality(deal)
    expected = compute_materiality_m(adj_ebitda=0.0, revenue=1_000_000.0)
    assert amount == expected
    assert deal_materiality(deal) == expected
    save_fact({
        "fact_id": "p2-rev-pf",
        "deal_id": deal,
        "concept_id": "fin.pl.revenue",
        "value": 50_000.0,
        "unit_type": "CURRENCY",
        "currency": "USD",
        "period_type": "FY",
        "period_end": "2025-12-31",
        "months_covered": 12,
        "basis": "PRO_FORMA",
        "status": "SELECTED",
        "evidence_tier": "B",
        "source_location_ids": ["loc-rev-pf"],
    })
    assert store_materiality(deal) == expected


def test_receivable_days_use_full_year_revenue_when_ltm_is_missing() -> None:
    facts = [
        _fact("fin.bs.accounts_receivable", 120.0, "AS_AT", "2025-12-31"),
        _fact("fin.pl.revenue", 365.0, "FY", "2025-12-31"),
        _fact("fin.pl.revenue", 30.0, "FM", "2025-12-31"),
        _fact("fin.pl.revenue", 40.0, "FY", "2025-12-31", dims={"service_line": "slice"}),
    ]
    derived = run_calculations(facts, load_ontology(), {}, {"AS_AT", "FY"})
    days = next(item for item in derived if item.concept_id == "drv.receivable_days")
    assert days.value == 120.0


def test_source_subtotals_are_adopted_when_no_chosen_stock_exists() -> None:
    from agetic_cdd_api.services_period_engine import adopt_source_subtotals

    trade = _fact("fin.bs.accounts_receivable", 120.0, "AS_AT", "2025-12-31")
    trade.status = "COMPARATIVE"
    trade.reason_code = "SOURCE_SUBTOTAL"
    trade.mapping = {"row": 10, "row_label_as_read": "Accounts receivable, net"}
    related = _fact("fin.bs.accounts_receivable", 40.0, "AS_AT", "2025-12-31", fact_id="f-related")
    related.status = "COMPARATIVE"
    related.reason_code = "SOURCE_SUBTOTAL"
    related.mapping = {"row": 13, "row_label_as_read": "Related-party receivables"}
    revenue = _fact("fin.pl.revenue", 365.0, "LTM", "2025-12-31")
    facts = [trade, related, revenue]
    adopt_source_subtotals(facts, {}, load_ontology())
    assert trade.status == "SELECTED"
    assert related.status == "COMPARATIVE"
    derived = run_calculations(facts, load_ontology(), {}, {"AS_AT"})
    days = next(item for item in derived if item.concept_id == "drv.receivable_days")
    assert days.value == 120.0


def test_consolidated_banner_keeps_the_deal_total_undimensioned() -> None:
    from agetic_cdd_api.services_statement_reader import _column_scopes, _scoped_dimensions

    class Cell:
        def __init__(self, letter, value):
            self.column_letter = letter
            self.value = value

    rows = [
        [Cell("C", None), Cell("F", None), Cell("I", None)],
        [Cell("C", "Entity A"), Cell("F", "Entity B"), Cell("I", "Consolidated, Reported")],
    ]
    scopes = _column_scopes(rows, 0, {"C", "D", "F", "G", "I", "J"}, load_ontology())
    cash = load_ontology().concepts["fin.bs.cash"]
    assert scopes["D"]["label"] == "Entity A"
    assert _scoped_dimensions({}, "D", scopes, cash) == {"legal_entity": "Entity A"}
    assert _scoped_dimensions({}, "G", scopes, cash) == {"legal_entity": "Entity B"}
    assert _scoped_dimensions({}, "J", scopes, cash) == {}


def test_year_end_snapshot_columns_are_stored_as_fiscal_years() -> None:
    import datetime as dt
    import openpyxl
    from agetic_cdd_api.services_statement_reader import read_statement_grid

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "PL"
    for index, year in enumerate(range(2019, 2025)):
        sheet.cell(1, 3 + index, dt.datetime(year, 12, 31))
        sheet.cell(2, 3 + index, 100.0 + index)
    sheet.cell(2, 2, "Revenue")
    sheet.cell(3, 2, "Cost of sales")
    sheet.cell(4, 2, "Gross profit")
    for index in range(6):
        sheet.cell(3, 3 + index, 40.0)
        sheet.cell(4, 3 + index, 60.0)
    _stmt, facts, _log, _checks, _items = read_statement_grid(
        sheet, sheet, "doc-snapshot", load_ontology(), "USD", 1, {}, fye_month=12
    )
    revenue = [fact for fact in facts if fact.concept_id == "fin.pl.revenue"]
    assert revenue
    assert {fact.period_type for fact in revenue} == {"FY"}
    assert {fact.months_covered for fact in revenue} == {12}


def test_adjusted_sheet_keeps_its_own_basis() -> None:
    from agetic_cdd_api.services_statement_reader import basis_for_sheet

    assert basis_for_sheet("PL-REP", "ACTUAL") == "ACTUAL"
    assert basis_for_sheet("PL-ADJ", "ACTUAL") == "ADJUSTED"
    assert basis_for_sheet("PL-PF-ADJ", "ACTUAL") == "PRO_FORMA"
    assert basis_for_sheet("2025F", "ACTUAL") == "FORECAST"


def test_source_label_uses_the_sheet_when_row_numbers_repeat() -> None:
    from agetic_cdd_api.services_period_engine import adopt_source_subtotals
    from agetic_cdd_api.services_statement_reader import index_statement_items

    trade = _fact("fin.bs.accounts_receivable", 120.0, "AS_AT", "2025-12-31")
    trade.status = "COMPARATIVE"
    trade.reason_code = "SOURCE_SUBTOTAL"
    trade.mapping = {"row": 10, "sheet_or_page": "BS"}
    related = _fact("fin.bs.accounts_receivable", 40.0, "AS_AT", "2025-12-31", fact_id="f-related")
    related.status = "COMPARATIVE"
    related.reason_code = "SOURCE_SUBTOTAL"
    related.mapping = {"row": 13, "sheet_or_page": "BS"}
    items = index_statement_items([
        {"rn": 10, "lab": "Checking account", "doc_id": "doc-p2", "sheet": "Cash"},
        {"rn": 10, "lab": "Accounts receivable, net", "doc_id": "doc-p2", "sheet": "BS"},
        {"rn": 13, "lab": "Related-party receivables", "doc_id": "doc-p2", "sheet": "BS"},
    ])
    revenue = _fact("fin.pl.revenue", 365.0, "LTM", "2025-12-31")
    facts = [trade, related, revenue]
    adopt_source_subtotals(facts, items, load_ontology())
    assert trade.status == "SELECTED"
    assert related.status == "COMPARATIVE"
    derived = run_calculations(facts, load_ontology(), {}, {"AS_AT"})
    days = next(item for item in derived if item.concept_id == "drv.receivable_days")
    assert days.value == 120.0


def test_statement_authority_prefers_an_audited_file_over_a_mistyped_pack() -> None:
    from agetic_cdd_api.services_statement_reader import authority_type_for

    assert authority_type_for("CONTRACT_CUSTOMER", "Year-end Financial Statements - Signed Audit Report.pdf") == "FIN_AUDITED_FS"
    assert authority_type_for("FIN_MGMT_ACCOUNTS", "Town Hall Event.pdf") == "CIM"
    assert authority_type_for("HR_PAYROLL_EXTRACT", "Income Statement 2024.pdf") == "FIN_MGMT_ACCOUNTS"


def test_single_period_statement_reads_a_year_end_date() -> None:
    import datetime as dt
    import openpyxl
    from agetic_cdd_api.services_statement_reader import read_statement_grid

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "BS"
    sheet.cell(1, 2, "December 31, 2024")
    sheet.cell(2, 1, "Cash")
    sheet.cell(2, 2, 120.0)
    sheet.cell(3, 1, "Accounts receivable")
    sheet.cell(3, 2, 80.0)
    sheet.cell(4, 1, "Inventory")
    sheet.cell(4, 2, 40.0)
    sheet.cell(5, 1, "Accounts payable")
    sheet.cell(5, 2, 30.0)
    sheet.cell(6, 1, "Total assets")
    sheet.cell(6, 2, 240.0)
    sheet.cell(7, 1, "Total liabilities")
    sheet.cell(7, 2, 90.0)
    sheet.cell(8, 1, "Equity")
    sheet.cell(8, 2, 150.0)
    _stmt, facts, _log, _checks, _items = read_statement_grid(
        sheet, sheet, "doc-single", load_ontology(), "USD", 1, {}, fye_month=12
    )
    cash = [fact for fact in facts if fact.concept_id == "fin.bs.cash"]
    assert cash
    assert {fact.period_type for fact in cash} == {"AS_AT"}
    assert {fact.period_end for fact in cash} == {"2024-12-31"}


def test_sheet_scale_applies_when_the_caller_leaves_the_default() -> None:
    import openpyxl
    from agetic_cdd_api.services_statement_reader import read_statement_grid

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "PL"
    sheet.cell(1, 1, "Figures in thousands")
    sheet.cell(2, 2, 2024)
    sheet.cell(2, 3, 2025)
    sheet.cell(3, 1, "Revenue")
    sheet.cell(3, 2, 10.0)
    sheet.cell(3, 3, 12.0)
    sheet.cell(4, 1, "Cost of sales")
    sheet.cell(4, 2, 4.0)
    sheet.cell(4, 3, 5.0)
    sheet.cell(5, 1, "Gross profit")
    sheet.cell(5, 2, 6.0)
    sheet.cell(5, 3, 7.0)
    _stmt, facts, _log, _checks, _items = read_statement_grid(
        sheet, sheet, "doc-scale", load_ontology(), "USD", 1, {}, fye_month=12
    )
    revenue = [fact for fact in facts if fact.concept_id == "fin.pl.revenue"]
    assert sorted(fact.value for fact in revenue) == [10000.0, 12000.0]


def test_forecast_months_do_not_roll_into_actual_ltm() -> None:
    from agetic_cdd_api.services_period_engine import derive_periods

    actual = [
        _fact("fin.pl.revenue", 10.0, "FM", f"2025-{month:02d}-28")
        for month in range(1, 10)
    ]
    forecast = _fact("fin.pl.revenue", 99.0, "FM", "2025-10-31")
    forecast.basis = "FORECAST"
    derived = derive_periods(actual + [forecast], load_ontology(), __import__("datetime").date(2025, 10, 31), 12)
    assert not any(item.period_type == "LTM" for item in derived)


def test_second_calculation_pass_does_not_repeat_average_working_capital() -> None:
    stocks = [
        _fact("drv.operating_working_capital", 100.0 + index, "AS_AT", f"2025-{month:02d}-28")
        for index, month in enumerate(range(1, 13))
    ]
    stocks.append(_fact("fin.pl.revenue", 365.0, "LTM", "2025-12-28"))
    first = run_calculations(stocks, load_ontology(), {}, {"LTM"})
    second = run_calculations(stocks + first, load_ontology(), {}, {"LTM"})
    assert any(item.concept_id == "drv.nwc_average_ltm" for item in first)
    assert not any(item.concept_id == "drv.nwc_average_ltm" for item in second)


def test_lease_term_reads_spelled_years_with_a_digit() -> None:
    from agetic_cdd_api.services_lease_reader import _find_term

    hit = _find_term([
        {
            "page": 1,
            "text": "The initial lease term is two (2) years, commencing on April 15, 2026",
            "bbox": [0.0, 0.0, 1.0, 1.0],
            "method": "OCR",
        }
    ])
    assert hit is not None
    assert hit[3] == 2.0


def test_record_insights_carry_lease_terms_and_exception_counts() -> None:
    facts = {
        "debt.balance": [
            {"fact_id": "b1", "concept_id": "debt.balance", "value": 100.0, "unit_type": "CURRENCY", "currency": "USD", "status": "SELECTED", "evidence_tier": "B", "period_end": "2026-06-30", "dimensions": {}, "source_location_ids": ["l1"]},
        ],
        "lease.rent_contractual": [
            {"fact_id": "r1", "concept_id": "lease.rent_contractual", "value": 18.0, "unit_type": "CURRENCY", "currency": "USD", "status": "SELECTED", "evidence_tier": "B", "period_end": "2026-07-31", "dimensions": {}, "source_location_ids": ["l3"]},
        ],
        "fin.pl.opex.rent": [
            {"fact_id": "r2", "concept_id": "fin.pl.opex.rent", "value": 20.0, "unit_type": "CURRENCY", "currency": "USD", "status": "SELECTED", "evidence_tier": "B", "period_end": "2025-12-31", "dimensions": {}, "source_location_ids": ["l4"]},
        ],
        "lease.term_years": [
            {"fact_id": "t1", "concept_id": "lease.term_years", "value": 2.0, "unit_type": "YEARS", "status": "SELECTED", "evidence_tier": "B", "period_end": "2026-07-31", "dimensions": {}, "source_location_ids": ["l9"]},
        ],
    }
    facility = _facility_insights("deal", facts)
    lease = _lease_insights("deal", facts)
    assert facility and facility[0].params["exception_count"] == 0
    assert lease and lease[0].params["term_years"] == 2.0


def test_facility_insight_recomputes_from_stored_borrowing_facts() -> None:
    from agetic_cdd_api.services_insights import check_insights

    facts = {
        "fin.bs.borrowings_current": [
            {"fact_id": "c1", "concept_id": "fin.bs.borrowings_current", "value": 13.0, "unit_type": "CURRENCY", "currency": "USD", "status": "DERIVED", "evidence_tier": "B", "period_end": "2025-12-31", "dimensions": {}, "source_location_ids": ["l1"]},
        ],
        "fin.bs.borrowings_non_current": [
            {"fact_id": "n1", "concept_id": "fin.bs.borrowings_non_current", "value": 58.0, "unit_type": "CURRENCY", "currency": "USD", "status": "DERIVED", "evidence_tier": "B", "period_end": "2026-03-31", "dimensions": {}, "source_location_ids": ["l2"]},
        ],
        "drv.financial_debt": [
            {"fact_id": "d1", "concept_id": "drv.financial_debt", "value": 58.0, "unit_type": "CURRENCY", "currency": "USD", "status": "DERIVED", "evidence_tier": "B", "period_end": "2026-03-31", "dimensions": {}, "source_location_ids": ["l3"]},
        ],
        "debt.balance": [
            {"fact_id": "b1", "concept_id": "debt.balance", "value": 58.0, "unit_type": "CURRENCY", "currency": "USD", "status": "DERIVED", "evidence_tier": "B", "period_end": "2026-03-31", "dimensions": {}, "source_location_ids": ["l4"]},
        ],
    }
    facility = _facility_insights("deal", facts)
    assert facility
    stored = {row["fact_id"]: row for rows in facts.values() for row in rows}
    assert check_insights(facility, stored) == []
    assert facility[0].results[0].value == 0.0
    assert set(facility[0].input_fact_ids) <= set(stored)


def test_title_date_statement_reads_figures_from_the_value_column() -> None:
    from agetic_cdd_api.services_statement_reader import _Grid, read_statement_grid

    grid = _Grid([
        ["Statement of income", None, None],
        ["For the quarter ended March 31, 2026", None, None],
        ["Revenue", None, 120.0],
        ["Cost of sales", None, 40.0],
        ["Gross profit", None, 80.0],
        ["Operating expenses", None, 20.0],
        ["Net income", None, 60.0],
    ], "PL")
    _stmt, facts, _log, _checks, _items = read_statement_grid(
        grid, grid, "doc-title-date", load_ontology(), "USD", 1, {}, fye_month=12
    )
    revenue = [fact for fact in facts if fact.concept_id == "fin.pl.revenue" and not fact.dimensions]
    assert revenue
    assert revenue[0].value == 120.0
    assert revenue[0].period_end == "2026-03-31"
    assert revenue[0].period_type == "YTD"


def test_year_header_on_a_section_row_is_not_an_amount() -> None:
    from agetic_cdd_api.services_statement_reader import _Grid, read_statement_grid

    grid = _Grid([
        ["Statement of income", None, None],
        ["For the quarter ended March 31, 2026", None, None],
        ["Revenues", None, 2026],
        ["Fuel revenue", None, 80.0],
        ["Store revenue", None, 40.0],
        ["Gross revenues", None, 120.0],
        ["Cost of sales", None, 40.0],
        ["Gross profit", None, 80.0],
    ], "PL")
    _stmt, facts, _log, _checks, _items = read_statement_grid(
        grid, grid, "doc-year-header", load_ontology(), "USD", 1, {}, fye_month=12
    )
    assert not any(fact.value == 2026 for fact in facts)
    slices = [fact.value for fact in facts if fact.concept_id == "fin.pl.revenue" and fact.dimensions]
    assert sorted(slices) == [40.0, 80.0]


def test_other_revenue_inside_a_revenue_section_stays_revenue() -> None:
    from agetic_cdd_api.services_statement_reader import _Grid, read_statement_grid

    grid = _Grid([
        ["Statement of income", None, "December 31, 2024"],
        ["Revenues", None, None],
        ["Fuel revenue", None, 80.0],
        ["Other revenue", None, 20.0],
        ["Gross revenues", None, 100.0],
        ["Cost of sales", None, 40.0],
        ["Gross profit", None, 60.0],
        ["Net income", None, 60.0],
    ], "PL")
    _stmt, facts, _log, _checks, _items = read_statement_grid(
        grid, grid, "doc-other-revenue", load_ontology(), "USD", 1, {}, fye_month=12
    )
    other = [fact for fact in facts if fact.value == 20.0]
    assert other and other[0].concept_id == "fin.pl.revenue"
    assert other[0].dimensions.get("service_line") == "Other revenue"


def test_deferred_revenue_is_not_period_revenue() -> None:
    import openpyxl
    from agetic_cdd_api.services_statement_reader import read_statement_grid

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "PL"
    sheet.cell(1, 2, 2025)
    sheet.cell(2, 1, "Revenue")
    sheet.cell(2, 2, 100.0)
    sheet.cell(3, 1, "Deferred revenue")
    sheet.cell(3, 2, 0.0)
    sheet.cell(4, 1, "Cost of sales")
    sheet.cell(4, 2, 40.0)
    sheet.cell(5, 1, "Gross profit")
    sheet.cell(5, 2, 60.0)
    _stmt, facts, _log, _checks, _items = read_statement_grid(
        sheet, sheet, "doc-deferred", load_ontology(), "USD", 1, {}, fye_month=12
    )
    assert not any("deferred" in str(fact.dimensions).lower() for fact in facts)
    revenue = [fact for fact in facts if fact.concept_id == "fin.pl.revenue" and not fact.dimensions]
    assert [fact.value for fact in revenue] == [100.0]


def test_calculations_use_the_adopted_statement_total() -> None:
    from agetic_cdd_api.services_period_engine import adopt_source_subtotals

    printed = _fact("fin.pl.revenue", 1000.0, "LTM", "2025-12-31", fact_id="rev-printed")
    printed.status = "COMPARATIVE"
    printed.reason_code = "SOURCE_SUBTOTAL"
    printed.mapping = {"file_name": "Signed Audit Report financial statements.pdf", "row_label_as_read": "Revenue"}
    bridge = _fact("fin.pl.revenue", 10.0, "LTM", "2025-12-31", fact_id="rev-bridge")
    bridge.mapping = {"file_name": "QoE model.xlsx", "row_label_as_read": "Revenue"}
    facts = [printed, bridge, _fact("fin.bs.accounts_receivable", 100.0, "AS_AT", "2025-12-31")]
    adopt_source_subtotals(facts, {}, load_ontology())
    derived = run_calculations(facts, load_ontology(), {}, {"LTM", "AS_AT"})
    days = next(item for item in derived if item.concept_id == "drv.receivable_days")
    assert printed.status == "SELECTED"
    assert bridge.status == "COMPARATIVE"
    assert days.value == 36.5


def test_database_null_optional_fields_do_not_block_a_status_update() -> None:
    from agetic_cdd_api.services_fact_repository import save_fact, update_fact

    save_fact({
        "fact_id": "f-null-optional", "deal_id": "deal-null", "entity_id": "CONSOLIDATED",
        "concept_id": "fin.bs.cash", "value": 10.0, "unit_type": "CURRENCY", "currency": "USD",
        "scale_applied": 1, "period_type": "AS_AT", "period_start": None, "period_end": "2025-12-31",
        "months_covered": 0, "basis": "ACTUAL", "dimensions": {}, "status": "COMPARATIVE",
        "reason_code": "SOURCE_SUBTOTAL", "evidence_tier": "B", "doc_id": "doc-null",
        "source_location_ids": ["loc-null"],
    })
    from agetic_cdd_api.services_fact_repository import remember_fact, get_fact
    row = get_fact("f-null-optional")
    row["extraction_run_id"] = None
    remember_fact(row)
    update_fact("f-null-optional", {"status": "SELECTED", "reason_code": None, "reason_detail": None})
    assert get_fact("f-null-optional")["status"] == "SELECTED"


def test_other_receivables_are_not_trade_receivables() -> None:
    import openpyxl
    from agetic_cdd_api.services_statement_reader import read_statement_grid

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "BS"
    sheet.cell(1, 2, "December 31, 2025")
    sheet.cell(2, 1, "Cash")
    sheet.cell(2, 2, 10.0)
    sheet.cell(3, 1, "Accounts receivable")
    sheet.cell(3, 2, 40.0)
    sheet.cell(4, 1, "Other receivables")
    sheet.cell(4, 2, 15.0)
    sheet.cell(5, 1, "Inventory")
    sheet.cell(5, 2, 8.0)
    sheet.cell(6, 1, "Total assets")
    sheet.cell(6, 2, 73.0)
    sheet.cell(7, 1, "Total liabilities")
    sheet.cell(7, 2, 20.0)
    sheet.cell(8, 1, "Equity")
    sheet.cell(8, 2, 53.0)
    _stmt, facts, _log, _checks, _items = read_statement_grid(
        sheet, sheet, "doc-other-ar", load_ontology(), "USD", 1, {}, fye_month=12
    )
    trade = [fact for fact in facts if fact.concept_id == "fin.bs.accounts_receivable" and not fact.dimensions]
    other = [fact for fact in facts if fact.concept_id == "fin.bs.other_current_assets" and not fact.dimensions]
    assert [fact.value for fact in trade] == [40.0]
    assert [fact.value for fact in other] == [15.0]
    assert trade[0].status == "SELECTED"


def test_adopted_source_total_replaces_a_lower_authority_line() -> None:
    from agetic_cdd_api.services_fact_repository import save_fact
    from agetic_cdd_api.services_period_engine import _save_many, adopt_source_subtotals

    printed = _fact("fin.bs.cash", 1200.0, "AS_AT", "2025-12-31", fact_id="cash-printed")
    printed.status = "COMPARATIVE"
    printed.reason_code = "SOURCE_SUBTOTAL"
    printed.doc_id = "doc-workbook"
    printed.mapping = {"row_label_as_read": "Cash", "file_name": "Management accounts.xlsx"}
    slide = _fact("fin.bs.cash", 12.0, "AS_AT", "2025-12-31", fact_id="cash-slide")
    slide.doc_id = "doc-slide"
    slide.mapping = {"row_label_as_read": "Cash", "file_name": "Town Hall Event.pdf"}
    save_fact({
        "fact_id": printed.fact_id, "deal_id": "deal-adopt", "entity_id": "CONSOLIDATED",
        "concept_id": printed.concept_id, "value": printed.value, "unit_type": "CURRENCY",
        "currency": "USD", "scale_applied": 1, "period_type": "AS_AT", "period_start": None,
        "period_end": printed.period_end, "months_covered": 0, "basis": "ACTUAL", "dimensions": {},
        "status": "COMPARATIVE", "reason_code": "SOURCE_SUBTOTAL", "evidence_tier": "B",
        "doc_id": printed.doc_id, "source_location_ids": ["loc-printed"], "mapping": printed.mapping,
        "file_name": printed.mapping["file_name"], "doc_type": "FIN_MGMT_ACCOUNTS",
    })
    save_fact({
        "fact_id": slide.fact_id, "deal_id": "deal-adopt", "entity_id": "CONSOLIDATED",
        "concept_id": slide.concept_id, "value": slide.value, "unit_type": "CURRENCY",
        "currency": "USD", "scale_applied": 1, "period_type": "AS_AT", "period_start": None,
        "period_end": slide.period_end, "months_covered": 0, "basis": "ACTUAL", "dimensions": {},
        "status": "SELECTED", "evidence_tier": "B", "doc_id": slide.doc_id,
        "source_location_ids": ["loc-slide"], "mapping": slide.mapping,
        "file_name": slide.mapping["file_name"], "doc_type": "FIN_MGMT_ACCOUNTS",
    })
    facts = [printed, slide]
    adopt_source_subtotals(facts, {}, load_ontology())
    assert printed.status == "SELECTED"
    assert slide.status == "COMPARATIVE"
    _save_many(facts, "deal-adopt")
    from agetic_cdd_api.services_fact_repository import get_fact
    assert get_fact("cash-printed")["status"] == "SELECTED"
    assert get_fact("cash-slide")["status"] == "COMPARATIVE"


def test_liabilities_and_equity_total_is_the_balance_sheet_plug() -> None:
    from agetic_cdd_api.services_statement_reader import _Grid, read_statement_grid

    grid = _Grid([
        ["Balance sheet", None, "December 31, 2025"],
        ["Cash", None, 40.0],
        ["Total assets", None, 40.0],
        ["Total liabilities", None, 15.0],
        ["Total equity", None, 25.0],
        ["Total liabilities and members' equity", None, 40.0],
    ], "BS")
    _stmt, facts, _log, _checks, _items = read_statement_grid(
        grid, grid, "doc-bs-plug", load_ontology(), "USD", 1, {}, fye_month=12
    )
    by_concept = {fact.concept_id: fact for fact in facts if not fact.dimensions}
    assert by_concept["fin.bs.total_liabilities"].value == 15.0
    assert by_concept["fin.bs.equity"].value == 25.0
    assert by_concept["fin.bs.total_liabilities_and_equity"].value == 40.0


def test_member_equity_total_is_not_a_split_line() -> None:
    from agetic_cdd_api.services_statement_reader import _Grid, read_statement_grid

    grid = _Grid([
        ["Balance sheet", None, "December 31, 2025"],
        ["Cash", None, 40.0],
        ["Total assets", None, 40.0],
        ["Members' equity", None, 25.0],
        ["Total members' equity", None, 25.0],
        ["Total liabilities and equity", None, 40.0],
    ], "BS")
    _stmt, facts, _log, _checks, _items = read_statement_grid(
        grid, grid, "doc-equity-total", load_ontology(), "USD", 1, {}, fye_month=12
    )
    totals = [fact for fact in facts if fact.concept_id == "fin.bs.equity" and not fact.dimensions]
    assert totals
    assert all(fact.reason_code == "SOURCE_SUBTOTAL" or fact.status == "SELECTED" for fact in totals)
    assert any(fact.value == 25.0 and not fact.dimensions for fact in facts if fact.concept_id == "fin.bs.equity")


def test_borrowing_synonyms_stay_split_lines() -> None:
    import openpyxl
    from agetic_cdd_api.services_statement_reader import read_statement_grid

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "BS"
    sheet.cell(1, 2, "December 31, 2025")
    sheet.cell(2, 1, "Cash")
    sheet.cell(2, 2, 10.0)
    sheet.cell(3, 1, "Total assets")
    sheet.cell(3, 2, 10.0)
    sheet.cell(4, 1, "Lines of credit")
    sheet.cell(4, 2, 3.0)
    sheet.cell(5, 1, "Notes payable")
    sheet.cell(5, 2, 7.0)
    sheet.cell(6, 1, "Total liabilities")
    sheet.cell(6, 2, 10.0)
    _stmt, facts, _log, _checks, _items = read_statement_grid(
        sheet, sheet, "doc-borrow", load_ontology(), "USD", 1, {}, fye_month=12
    )
    lines = [fact for fact in facts if fact.concept_id == "fin.bs.borrowings_non_current"]
    assert {fact.value for fact in lines} == {3.0, 7.0}
    assert all(fact.status == "SELECTED" for fact in lines)
    assert all(fact.dimensions.get("debt_class") or fact.dimensions.get("line") for fact in lines)


def test_royalties_inside_operating_expenses_stay_in_that_section() -> None:
    from agetic_cdd_api.services_statement_reader import _Grid, read_statement_grid

    grid = _Grid([
        ["Statement of income", None, "December 31, 2025"],
        ["Revenue", None, 100.0],
        ["Cost of sales", None, 40.0],
        ["Gross profit", None, 60.0],
        ["Operating expenses", None, None],
        ["Salaries and wages", None, 10.0],
        ["Royalties", None, 5.0],
        ["Depreciation and amortization", None, 4.0],
        ["Total operating expenses", None, 19.0],
        ["Net income", None, 41.0],
    ], "PL")
    _stmt, facts, _log, _checks, items = read_statement_grid(
        grid, grid, "doc-opex-royalty", load_ontology(), "USD", 1, {}, fye_month=12
    )
    royalty = next(item for item in items if item["lab"] == "Royalties")
    assert str(royalty["cid"]).startswith("fin.pl.opex")
    total = next(item for item in items if item["lab"] == "Total operating expenses")
    assert total["cid"] == "fin.pl.opex_incl_da"


def test_single_year_figure_survives_a_blank_comparative_column() -> None:
    from agetic_cdd_api.services_statement_reader import _align_year_columns, _Grid, read_statement_grid

    raw = [
        ["Balance sheet", None, None, None],
        [None, None, 2025, 2024],
        ["Cash", None, 10.0, 8.0],
        ["Other current assets", 5.0, None, None],
        ["Total assets", None, 15.0, 8.0],
        ["Total liabilities", None, 4.0, 3.0],
        ["Equity", None, 11.0, 5.0],
    ]
    aligned = _align_year_columns(raw)
    other = next(row for row in aligned if row[0] == "Other current assets")
    assert other[2] == 5.0
    grid = _Grid(aligned, "BS")
    _stmt, facts, _log, _checks, _items = read_statement_grid(
        grid, grid, "doc-blank-year", load_ontology(), "USD", 1, {}, fye_month=12
    )
    current = [fact for fact in facts if fact.concept_id == "fin.bs.other_current_assets"]
    assert current and current[0].value == 5.0
    assert current[0].period_end == "2025-12-31"


def test_lower_authority_lines_do_not_fill_an_audited_period() -> None:
    from agetic_cdd_api.services_period_engine import demote_lower_authority_periods

    audited = _fact("fin.pl.net_income", 100.0, "FY", "2025-12-31", fact_id="ni-audit")
    audited.mapping = {"file_name": "Signed Audit Report financial statements.pdf", "doc_type": "FIN_AUDITED_FS"}
    bridge = _fact("fin.pl.operating_income", 3.0, "FY", "2025-12-31", fact_id="oi-bridge")
    bridge.mapping = {"file_name": "Quality of earnings.pdf", "doc_type": "FIN_QOE_REPORT"}
    facts = [audited, bridge]
    demote_lower_authority_periods(facts)
    assert audited.status == "SELECTED"
    assert bridge.status == "COMPARATIVE"
    assert bridge.reason_code == "LOWER_AUTHORITY"

    monthly = _fact("fin.pl.da", 40.0, "FM", "2025-12-31", fact_id="da-month")
    monthly.mapping = {"file_name": "Quality of earnings.xlsx", "doc_type": "FIN_QOE_REPORT"}
    annual = _fact("fin.pl.revenue", 100.0, "FY", "2025-12-31", fact_id="rev-mgmt")
    annual.mapping = {"file_name": "Management accounts.pdf", "doc_type": "FIN_MGMT_ACCOUNTS"}
    demote_lower_authority_periods([monthly, annual])
    assert monthly.status == "SELECTED"


def test_annual_statements_derive_operating_income_and_profit_before_tax() -> None:
    facts = [
        _fact("fin.pl.gross_profit", 60.0, "FY", "2025-12-31"),
        _fact("fin.pl.opex_incl_da", 19.0, "FY", "2025-12-31"),
        _fact("fin.pl.da", 4.0, "FY", "2025-12-31"),
        _fact("fin.pl.non_operating", 5.0, "FY", "2025-12-31"),
        _fact("fin.pl.net_income", 46.0, "FY", "2025-12-31"),
    ]
    derived = run_calculations(facts, load_ontology(), {}, {"FY"})
    by_concept = {item.concept_id: item for item in derived}
    assert by_concept["fin.pl.opex"].value == 15.0
    assert by_concept["fin.pl.operating_income"].value == 41.0
    assert by_concept["fin.pl.profit_before_tax"].value == 46.0


def test_balance_sheet_totals_do_not_roll_into_the_open_section() -> None:
    from agetic_cdd_api.services_statement_reader import _Grid, read_statement_grid

    grid = _Grid([
        ["Balance sheet", None, "March 31, 2026"],
        ["Current assets", None, None],
        ["Cash", None, 10.0],
        ["Total current assets", None, 10.0],
        ["Noncurrent assets", None, None],
        ["Property and equipment, net", None, 30.0],
        ["Total noncurrent assets", None, 30.0],
        ["Total assets", None, 40.0],
        ["Current liabilities", None, None],
        ["Accounts payable", None, 8.0],
        ["Total current liabilities", None, 8.0],
        ["Noncurrent liabilities", None, None],
        ["Notes payable", None, 7.0],
        ["Members' equity", None, 25.0],
        ["Total members' equity", None, 25.0],
        ["Total liabilities and members' equity", None, 40.0],
    ], "BS")
    _stmt, facts, _log, _checks, items = read_statement_grid(
        grid, grid, "doc-bs-section", load_ontology(), "USD", 1, {}, fye_month=12
    )
    by_label = {item["lab"]: item for item in items}
    assert by_label["Total assets"]["cls"] != "NON_CURRENT_ASSET"
    assert by_label["Members' equity"]["cls"] == "EQUITY"
    assert by_label["Total liabilities and members' equity"]["cls"] != "NON_CURRENT_LIABILITY"
    selected = [fact for fact in facts if fact.status == "SELECTED"]
    derived = run_calculations(selected, load_ontology(), {}, {"AS_AT"})
    chosen = {fact.concept_id: fact.value for fact in selected if not fact.dimensions}
    chosen.update({fact.concept_id: fact.value for fact in derived})
    assert chosen["fin.bs.non_current_assets"] == 30.0
    assert chosen["fin.bs.non_current_liabilities"] == 7.0
    assert chosen["fin.bs.total_liabilities"] == 15.0


def test_gross_ppe_lines_stay_inside_the_fixed_asset_section() -> None:
    import openpyxl
    from agetic_cdd_api.services_statement_reader import read_statement_grid

    workbook = openpyxl.Workbook()
    values = workbook.active
    values.title = "BS"
    formulas = workbook.create_sheet("BSF")
    values.cell(1, 2, "December 31, 2025")
    formulas.cell(1, 2, "December 31, 2025")
    rows = [
        (2, "Fixed Assets", None, None),
        (3, "Autos", 30.0, 30.0),
        (4, "Accumulated Depreciation", 10.0, 10.0),
        (5, "Fixed Assets, net", 20.0, "=B3-B4"),
        (6, "Total assets", 20.0, "=B5"),
        (7, "Total liabilities", 5.0, 5.0),
        (8, "Total equity", 15.0, 15.0),
    ]
    for row, label, amount, formula in rows:
        values.cell(row, 1, label)
        formulas.cell(row, 1, label)
        if amount is not None:
            values.cell(row, 2, amount)
            formulas.cell(row, 2, formula)
    _stmt, facts, _log, _checks, items = read_statement_grid(
        values, formulas, "doc-ppe-section", load_ontology(), "USD", 1, {}, fye_month=12
    )
    autos = next(item for item in items if item["lab"] == "Autos")
    accum = next(item for item in items if item["lab"] == "Accumulated Depreciation")
    assert autos["cls"] == "NON_CURRENT_ASSET"
    assert accum["cls"] == "NON_CURRENT_ASSET"
    selected = [fact for fact in facts if fact.status == "SELECTED"]
    derived = run_calculations(selected, load_ontology(), {}, {"AS_AT"})
    by_concept = {fact.concept_id: fact.value for fact in derived}
    assert by_concept["fin.bs.ppe_net"] == 20.0
    assert by_concept["fin.bs.non_current_assets"] == 20.0


def test_same_date_rule_failures_keep_distinct_period_flags() -> None:
    from agetic_cdd_api.services_rule_checker import check_rules

    facts = [
        _fact("fin.pl.ebitda", 20.0, "FY", "2025-12-31", dims={"view": "MANAGEMENT"}, fact_id="mgmt-fy"),
        _fact("fin.pl.ebitda", 10.0, "FY", "2025-12-31", dims={"view": "REPORTED"}, fact_id="rep-fy"),
        _fact("fin.pl.ebitda", 8.0, "LTM", "2025-12-31", dims={"view": "MANAGEMENT"}, fact_id="mgmt-ltm"),
        _fact("fin.pl.ebitda", 3.0, "LTM", "2025-12-31", dims={"view": "REPORTED"}, fact_id="rep-ltm"),
    ]
    checked = check_rules(facts, "deal-flag-periods")
    ids = [flag["flag_id"] for flag in checked["flags"] if flag["code"] == "R-QOE-01"]
    assert len(ids) == 2
    assert len(set(ids)) == 2


def test_year_header_accepts_a_trailing_fy_label() -> None:
    from agetic_cdd_api.services_statement_reader import parse_year_header

    assert parse_year_header("2024 FY") == 2024
    assert parse_year_header("FY 2024") == 2024


def test_thousands_statement_does_not_fill_a_full_unit_period() -> None:
    from agetic_cdd_api.services_period_engine import demote_scaled_presentations

    full = _fact("fin.bs.total_assets", 15000.0, "AS_AT", "2024-12-31", fact_id="full-assets")
    full.doc_id = "doc-full"
    scaled_total = _fact("fin.bs.total_assets", 15.0, "AS_AT", "2024-12-31", fact_id="scaled-assets")
    scaled_total.doc_id = "doc-scaled"
    full.status = "COMPARATIVE"
    full.reason_code = "SOURCE_SUBTOTAL"
    scaled_nca = _fact("fin.bs.non_current_assets", 5.0, "AS_AT", "2024-12-31", fact_id="scaled-nca")
    scaled_nca.doc_id = "doc-scaled"
    facts = [full, scaled_total, scaled_nca]
    demote_scaled_presentations(facts)
    assert full.status == "COMPARATIVE"
    assert scaled_nca.status == "COMPARATIVE"
    assert scaled_nca.reason_code == "LOWER_AUTHORITY"

    derived = _fact("fin.pl.revenue", 48000.0, "FY", "2024-12-31", fact_id="rev-derived")
    derived.status = "DERIVED"
    derived.doc_id = None
    thousands = _fact("fin.pl.revenue", 48.0, "FY", "2024-12-31", fact_id="rev-thousands")
    thousands.doc_id = "doc-thousands"
    demote_scaled_presentations([derived, thousands])
    assert thousands.status == "COMPARATIVE"
    assert thousands.reason_code == "LOWER_AUTHORITY"

    actual = _fact("fin.pl.revenue", 4200.0, "FM", "2025-01-31", fact_id="rev-actual")
    actual.doc_id = "doc-actual"
    forecast = _fact("fin.pl.revenue", 4_000_000.0, "FM", "2025-01-31", fact_id="rev-forecast")
    forecast.basis = "FORECAST"
    forecast.doc_id = "doc-forecast"
    forecast.scale_applied = 1000
    later = _fact("fin.pl.revenue", 5_000_000.0, "FM", "2025-10-31", fact_id="rev-forecast-later")
    later.basis = "FORECAST"
    later.doc_id = "doc-forecast"
    later.scale_applied = 1000
    demote_scaled_presentations([actual, forecast, later])
    assert actual.status == "SELECTED"
    assert forecast.status == "COMPARATIVE"
    assert later.status == "COMPARATIVE"


def test_reported_sheet_wins_when_printed_totals_disagree() -> None:
    from agetic_cdd_api.services_period_engine import adopt_source_subtotals

    reported = _fact("fin.pl.gross_profit", 70.0, "FY", "2024-12-31", fact_id="gp-rep")
    reported.status = "COMPARATIVE"
    reported.reason_code = "SOURCE_SUBTOTAL"
    reported.mapping = {"sheet_or_page": "PL-REP", "row_label_as_read": "Gross profit", "doc_type": "FIN_QOE_REPORT"}
    adjusted = _fact("fin.pl.gross_profit", 74.0, "FY", "2024-12-31", fact_id="gp-adj")
    adjusted.status = "COMPARATIVE"
    adjusted.reason_code = "SOURCE_SUBTOTAL"
    adjusted.mapping = {"sheet_or_page": "PL-ADJ", "row_label_as_read": "Gross profit", "doc_type": "FIN_QOE_REPORT"}
    facts = [reported, adjusted]
    adopt_source_subtotals(facts, {}, load_ontology())
    assert reported.status == "SELECTED"
    assert adjusted.status == "COMPARATIVE"


def test_ebitda_bridge_uses_the_canonical_view_and_written_adjustments() -> None:
    from agetic_cdd_api.services_rule_checker import ebitda_bridge

    facts = [
        _fact("fin.pl.ebitda", 12.0, "FY", "2025-12-31", dims={"view": "MANAGEMENT"}, fact_id="mgmt"),
        _fact("fin.pl.ebitda", 10.0, "FY", "2025-12-31", dims={"view": "REPORTED"}, fact_id="rep"),
        _fact("fin.pl.ebitda", 99.0, "FY", "2025-12-31", dims={"view": "MANAGEMENT", "line": "Growth"}, fact_id="slice"),
        _fact("qoe.adjustment_amount", 2.0, "FY", "2025-12-31", dims={"view": "MANAGEMENT", "adjustment": "a1"}, fact_id="adj"),
        _fact("fin.pl.ebitda", 8.0, "FM", "2025-12-31", dims={"view": "MANAGEMENT"}, fact_id="mgmt-fm"),
        _fact("fin.pl.ebitda", 3.0, "FM", "2025-12-31", dims={"view": "REPORTED"}, fact_id="rep-fm"),
    ]
    facts[3].basis = "ADJUSTED"
    rows = ebitda_bridge(facts, load_ontology())
    assert len(rows) == 1
    assert rows[0]["passed"] is True
    assert rows[0]["period_type"] == "FY"

    printed = _fact("fin.pl.ebitda", 7.0, "FY", "2025-12-31", dims={"view": "REPORTED"}, fact_id="printed-rep")
    printed.status = "COMPARATIVE"
    printed.reason_code = "SOURCE_SUBTOTAL"
    printed.mapping = {"row_label_as_read": "Reported EBITDA"}
    bridged = [
        _fact("fin.pl.ebitda", 12.0, "FY", "2025-12-31", dims={"view": "MANAGEMENT"}, fact_id="mgmt-printed"),
        _fact("fin.pl.ebitda", 10.0, "FY", "2025-12-31", dims={"view": "REPORTED"}, fact_id="policy-rep"),
        printed,
        _fact("qoe.adjustment_amount", 5.0, "FY", "2025-12-31", dims={"view": "MANAGEMENT", "adjustment": "total"}, fact_id="adj-printed"),
    ]
    bridged[3].basis = "ADJUSTED"
    printed_rows = ebitda_bridge(bridged, load_ontology())
    assert printed_rows and printed_rows[0]["passed"] is True
    assert printed_rows[0]["reported"] == 7.0


def test_monthly_header_wins_over_a_sparse_year_end_date_row() -> None:
    import calendar
    import datetime as dt
    import openpyxl
    from agetic_cdd_api.services_statement_reader import read_statement_grid

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "PL"
    for offset, month in enumerate(range(1, 7)):
        month_end = dt.datetime(2024, month, calendar.monthrange(2024, month)[1])
        sheet.cell(3, 3 + offset, dt.datetime(2024, 12, 31))
        sheet.cell(5, 3 + offset, month_end)
        sheet.cell(6, 3 + offset, 10.0 + offset)
        sheet.cell(7, 3 + offset, 4.0)
        sheet.cell(8, 3 + offset, 6.0 + offset)
    sheet.cell(6, 1, "Revenue")
    sheet.cell(7, 1, "Cost of sales")
    sheet.cell(8, 1, "Gross profit")
    sheet.cell(9, 1, "Net income")
    _stmt, facts, _log, _checks, _items = read_statement_grid(
        sheet, sheet, "doc-month-header", load_ontology(), "USD", 1, {}, fye_month=12
    )
    monthly = [fact for fact in facts if fact.concept_id == "fin.pl.revenue" and fact.period_type == "FM"]
    assert len(monthly) == 6
    assert monthly[0].value == 10.0


def test_pro_forma_banner_keeps_its_own_basis() -> None:
    import datetime as dt
    import openpyxl
    from agetic_cdd_api.services_statement_reader import read_statement_grid

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "MGN"
    sheet.cell(4, 3, "Consolidated, Pro Forma Adjusted")
    import calendar
    for offset, month in enumerate(range(1, 7)):
        sheet.cell(5, 3 + offset, dt.datetime(2024, month, calendar.monthrange(2024, month)[1]))
        sheet.cell(6, 3 + offset, 20.0)
        sheet.cell(7, 3 + offset, 8.0)
        sheet.cell(8, 3 + offset, 12.0)
    sheet.cell(6, 1, "Revenue")
    sheet.cell(7, 1, "Cost of sales")
    sheet.cell(8, 1, "Gross profit")
    sheet.cell(9, 1, "Net income")
    _stmt, facts, _log, _checks, _items = read_statement_grid(
        sheet, sheet, "doc-pf-banner", load_ontology(), "USD", 1, {}, fye_month=12
    )
    revenue = [fact for fact in facts if fact.concept_id == "fin.pl.revenue"]
    assert revenue
    assert {fact.basis for fact in revenue} == {"PRO_FORMA"}


def test_classified_total_ignores_other_legal_entities() -> None:
    facts = [
        _fact("fin.bs.ppe_net", 30.0, "AS_AT", "2024-12-31"),
        _fact("fin.bs.intangibles", 10.0, "AS_AT", "2024-12-31"),
        _fact("fin.bs.ppe_net", 30.0, "AS_AT", "2024-12-31", dims={"legal_entity": "Entity A"}),
        _fact("fin.bs.intangibles", 10.0, "AS_AT", "2024-12-31", dims={"legal_entity": "Entity A"}),
    ]
    for fact in facts:
        fact.mapping = {"classification": "NON_CURRENT_ASSET"}
    derived = run_calculations(facts, load_ontology(), {}, {"AS_AT"})
    total = next(item for item in derived if item.concept_id == "fin.bs.non_current_assets" and not item.dimensions)
    assert total.value == 40.0


def test_printed_net_revenue_beats_a_component_revenue_row() -> None:
    from agetic_cdd_api.services_period_engine import choose_reported_totals

    component = _fact("fin.pl.revenue", 28.0, "FY", "2024-12-31", fact_id="rev-component")
    component.status = "COMPARATIVE"
    component.reason_code = "SOURCE_SUBTOTAL"
    component.mapping = {"sheet_or_page": "PL-REP", "row_label_as_read": "Product revenue"}
    total = _fact("fin.pl.revenue", 48.0, "FY", "2024-12-31", fact_id="rev-total")
    total.status = "COMPARATIVE"
    total.reason_code = "SOURCE_SUBTOTAL"
    total.mapping = {"sheet_or_page": "PL-REP", "row_label_as_read": "Net revenue"}
    facts = [component, total]
    choose_reported_totals(facts, {}, load_ontology())
    assert total.status == "SELECTED"
    assert component.status == "COMPARATIVE"


def test_gross_profit_label_beats_contribution_margin() -> None:
    from agetic_cdd_api.services_period_engine import choose_reported_totals

    margin = _fact("fin.pl.gross_profit", 11.0, "FY", "2024-12-31", fact_id="gp-margin")
    margin.status = "COMPARATIVE"
    margin.reason_code = "SOURCE_SUBTOTAL"
    margin.mapping = {"sheet_or_page": "PL-REP", "row_label_as_read": "Contribution margin"}
    printed = _fact("fin.pl.gross_profit", 7.0, "FY", "2024-12-31", fact_id="gp-printed")
    printed.status = "COMPARATIVE"
    printed.reason_code = "SOURCE_SUBTOTAL"
    printed.mapping = {"sheet_or_page": "PL-REP", "row_label_as_read": "Gross profit"}
    facts = [margin, printed]
    choose_reported_totals(facts, {}, load_ontology())
    assert printed.status == "SELECTED"
    assert margin.status == "COMPARATIVE"


def test_adjustment_total_is_not_defaulted_into_revenue() -> None:
    from agetic_cdd_api.services_statement_reader import _Grid, read_statement_grid

    grid = _Grid([
        ["Revenue", None, "March 31, 2026"],
        ["Service revenue", None, 10.0],
        ["Diligence adjustments", None, None],
        ["Total diligence adjustments", None, 2.0],
        ["Gross profit", None, 4.0],
        ["Net income", None, 1.0],
    ], "PL")
    _stmt, facts, _log, _checks, items = read_statement_grid(
        grid, grid, "doc-adjustments", load_ontology(), "USD", 1, {}, fye_month=3
    )
    adjustment = next(item for item in items if item["lab"] == "Total diligence adjustments")
    assert adjustment["cid"] == "qoe.adjustment_amount"
    assert not any(
        fact.concept_id == "fin.pl.revenue" and fact.mapping.get("row_label_as_read") == "Total diligence adjustments"
        for fact in facts
    )


def test_cost_of_goods_total_above_gross_profit_is_cost_of_sales() -> None:
    from agetic_cdd_api.services_statement_reader import _Grid, read_statement_grid

    grid = _Grid([
        ["Statement of income", None, "December 31, 2025"],
        ["Revenue", None, 100.0],
        ["Products", None, 30.0],
        ["Freight", None, 10.0],
        ["Total cost of goods sold", None, 40.0],
        ["Gross profit", None, 60.0],
        ["Net income", None, 20.0],
    ], "PL")
    _stmt, _facts, _log, _checks, items = read_statement_grid(
        grid, grid, "doc-cogs-total", load_ontology(), "USD", 1, {}, fye_month=12
    )
    total = next(item for item in items if item["lab"] == "Total cost of goods sold")
    assert total["cid"] == "fin.pl.cost_of_sales"


def test_pro_forma_revenue_row_does_not_replace_reported_revenue() -> None:
    from agetic_cdd_api.services_statement_reader import _row_basis

    assert _row_basis("Consolidated Pro Forma Adj. Revenues", "ACTUAL") == "PRO_FORMA"
    assert _row_basis("Net revenue", "ACTUAL") == "ACTUAL"


def test_classified_non_current_assets_use_the_printed_net_total() -> None:
    import openpyxl
    from agetic_cdd_api.services_period_engine import run_period_engine
    from agetic_cdd_api.services_statement_reader import index_statement_items, read_statement_grid
    import datetime as dt

    workbook = openpyxl.Workbook()
    values = workbook.active
    values.title = "BS"
    formulas = workbook.create_sheet("BSF")
    values.cell(1, 2, "January 31, 2024")
    formulas.cell(1, 2, "January 31, 2024")
    rows = [
        (2, "Current Assets", None, None),
        (3, "Cash", 10.0, 10.0),
        (4, "Total Current Assets", 10.0, "=B3"),
        (5, "Fixed Assets", None, None),
        (6, "Autos", 30.0, 30.0),
        (7, "Goodwill", 5.0, 5.0),
        (8, "Accumulated Depreciation", 10.0, 10.0),
        (9, "Fixed Assets, net", 25.0, "=SUM(B6:B8)"),
        (10, "Other Assets", 4.0, 4.0),
        (11, "Total Assets", 39.0, "=B4+B9+B10"),
        (12, "Total liabilities", 9.0, 9.0),
        (13, "Total equity", 30.0, 30.0),
    ]
    for row, label, amount, formula in rows:
        values.cell(row, 1, label)
        formulas.cell(row, 1, label)
        if amount is not None:
            values.cell(row, 2, amount)
            formulas.cell(row, 2, formula)
    _stmt, facts, _log, _checks, items = read_statement_grid(
        values, formulas, "doc-ppe-net", load_ontology(), "USD", 1, {}, fye_month=12
    )
    result = run_period_engine(
        facts,
        deal_id="diag-ppe-net",
        policy={},
        latest_actual=dt.date(2024, 1, 31),
        fye_month=12,
        items_by_stmt=index_statement_items(items),
    )
    chosen = {
        fact.concept_id: fact.value
        for fact in result["working"]
        if fact.period_end == "2024-01-31" and not fact.dimensions and fact.status in {"SELECTED", "DERIVED"}
    }
    # The printed fixed-asset total includes goodwill, so canonical PPE net is cost less depreciation.
    assert chosen["fin.bs.ppe_gross"] == 30.0
    assert chosen["fin.bs.ppe_net"] == 20.0
    assert chosen["fin.bs.goodwill"] == 5.0
    assert chosen["fin.bs.non_current_assets"] == 29.0
    assert chosen["fin.bs.total_assets"] == 39.0


def test_annual_opex_includes_split_marketing_lines() -> None:
    import calendar
    import datetime as dt
    import openpyxl
    from agetic_cdd_api.services_period_engine import run_period_engine
    from agetic_cdd_api.services_statement_reader import index_statement_items, read_statement_grid

    workbook = openpyxl.Workbook()
    values = workbook.active
    values.title = "PL"
    formulas = workbook.create_sheet("PLF")
    for offset, month in enumerate(range(1, 13)):
        month_end = dt.datetime(2025, month, calendar.monthrange(2025, month)[1])
        col = 3 + offset
        values.cell(2, col, month_end)
        formulas.cell(2, col, month_end)
        for row, amount in ((4, 100.0), (5, 40.0), (6, 60.0), (8, 10.0), (9, 3.0), (10, 2.0), (11, 15.0), (12, 45.0)):
            values.cell(row, col, amount)
            formulas.cell(row, col, amount)
        formulas.cell(6, col, f"={values.cell(6, col).column_letter}4-{values.cell(6, col).column_letter}5")
        formulas.cell(11, col, f"=SUM({values.cell(11, col).column_letter}8:{values.cell(11, col).column_letter}10)")
        formulas.cell(12, col, f"={values.cell(12, col).column_letter}6-{values.cell(12, col).column_letter}11")
    values.cell(4, 1, "Revenue")
    values.cell(5, 1, "Cost of sales")
    values.cell(6, 1, "Gross profit")
    values.cell(8, 1, "Rent")
    values.cell(9, 1, "Marketing")
    values.cell(10, 1, "Depreciation Expense")
    values.cell(11, 1, "Total Selling, General & Administrative")
    values.cell(12, 1, "Operating income")
    for row in range(4, 13):
        formulas.cell(row, 1, values.cell(row, 1).value)
    _stmt, facts, _log, _checks, items = read_statement_grid(
        values, formulas, "doc-opex-split", load_ontology(), "USD", 1, {}, fye_month=12
    )
    result = run_period_engine(
        facts,
        deal_id="diag-opex-split",
        policy={},
        latest_actual=dt.date(2025, 12, 31),
        fye_month=12,
        items_by_stmt=index_statement_items(items),
    )
    chosen = {
        fact.concept_id: fact.value
        for fact in result["working"]
        if fact.period_type == "FY" and fact.period_end == "2025-12-31" and not fact.dimensions and fact.status in {"SELECTED", "DERIVED"}
    }
    assert chosen["fin.pl.opex_incl_da"] == 180.0
    assert chosen["fin.pl.da"] == 24.0
    assert chosen["fin.pl.opex"] == 156.0


def test_ebitdar_identity_uses_reported_ebitda_when_printed_ebitda_differs() -> None:
    from agetic_cdd_api.services_rule_checker import run_identities

    facts = [
        _fact("fin.pl.ebitdar", 130.0, "FY", "2025-12-31", fact_id="f-ebitdar"),
        _fact("fin.pl.ebitda", 90.0, "FY", "2025-12-31", fact_id="f-ebitda-printed"),
        _fact(
            "fin.pl.ebitda",
            100.0,
            "FY",
            "2025-12-31",
            dims={"view": "REPORTED"},
            fact_id="f-ebitda-reported",
        ),
        _fact("lease.rent_expense_gaap", 30.0, "FY", "2025-12-31", fact_id="f-rent"),
    ]
    facts[0].status = "DERIVED"
    facts[2].status = "DERIVED"
    facts[3].status = "DERIVED"
    results = run_identities(facts, load_ontology(), ["R-PL-09"])
    assert results and all(row["passed"] for row in results)
    facts[2].value = 80.0
    failed = run_identities(facts, load_ontology(), ["R-PL-09"])
    assert failed and not any(row["passed"] for row in failed)


def test_identity_does_not_mix_actual_and_forecast_bases() -> None:
    from agetic_cdd_api.services_rule_checker import run_identities

    facts = [
        _fact("fin.pl.revenue", 100.0, "FM", "2025-10-31"),
        _fact("fin.pl.cost_of_sales", 40.0, "FM", "2025-10-31"),
        _fact("fin.pl.gross_profit", 60.0, "FM", "2025-10-31"),
        _fact("fin.pl.revenue", 1000.0, "FM", "2025-10-31", fact_id="f-forecast-revenue"),
        _fact("fin.pl.gross_profit", 900.0, "FM", "2025-10-31", fact_id="f-forecast-gross"),
    ]
    facts[3].basis = "FORECAST"
    facts[4].basis = "FORECAST"
    results = run_identities(facts, load_ontology(), ["R-PL-02"])
    assert results and all(row["passed"] for row in results)


def test_balance_sheet_lease_prefers_the_balance_sheet_line() -> None:
    from agetic_cdd_api.services_period_engine import keep_one_selected

    cashflow = _fact("fin.bs.lease_liabilities_non_current", 3.0, "AS_AT", "2024-12-31", fact_id="f-lease-cf")
    cashflow.mapping = {"classification": "OPERATING"}
    statement = _fact("fin.bs.lease_liabilities_non_current", 40.0, "AS_AT", "2024-12-31", fact_id="f-lease-bs")
    statement.mapping = {"classification": "NON_CURRENT_LIABILITY"}
    keep_one_selected([cashflow, statement])
    assert statement.status == "SELECTED"
    assert cashflow.status == "COMPARATIVE"

    cashflow.status = "SELECTED"
    cashflow.reason_code = None
    cashflow.mapping = {"classification": "OPERATING", "row_label_as_read": "Operating lease liabilities"}
    statement.status = "SELECTED"
    statement.reason_code = None
    statement.mapping = {
        "classification": "NON_CURRENT_LIABILITY",
        "row_label_as_read": "Operating lease liabilities, net of current portion",
    }
    from agetic_cdd_api.services_period_engine import choose_reported_totals

    choose_reported_totals([cashflow, statement], {}, load_ontology())
    assert statement.status == "SELECTED"
    assert cashflow.status == "COMPARATIVE"


def test_classified_non_current_assets_do_not_count_gross_ppe_twice() -> None:
    facts = [
        _fact("fin.bs.ppe_gross", 30.0, "AS_AT", "2024-01-31", dims={"asset_class": "Autos"}, fact_id="ppe-autos"),
        _fact("fin.bs.ppe_gross", 10.0, "AS_AT", "2024-01-31", dims={"asset_class": "Equipment"}, fact_id="ppe-equip"),
        _fact("fin.bs.accumulated_depreciation", 10.0, "AS_AT", "2024-01-31", fact_id="ppe-accum"),
        _fact("fin.bs.goodwill", 5.0, "AS_AT", "2024-01-31", fact_id="goodwill"),
        _fact("fin.bs.other_non_current_assets", 4.0, "AS_AT", "2024-01-31", fact_id="other-nca"),
    ]
    for fact in facts:
        fact.mapping = {"classification": "NON_CURRENT_ASSET"}
    derived = run_calculations(facts, load_ontology(), {}, {"AS_AT"})
    total = next(item for item in derived if item.concept_id == "fin.bs.non_current_assets" and not item.dimensions)
    assert total.value == 39.0


def test_cagr_skips_a_non_positive_or_overflowing_base() -> None:
    facts = [
        _fact("fin.pl.revenue", 1.0, "FY", "2025-12-31"),
        _fact("fin.pl.revenue", 100.0, "FY", "2026-01-31"),
    ]
    derived = run_calculations(facts, load_ontology(), {}, {"FY"})
    assert not any(item.concept_id.endswith("cagr") or "cagr" in item.concept_id for item in derived)


def test_printed_ebitda_view_replaces_the_calculated_view() -> None:
    from agetic_cdd_api.services_period_engine import adopt_source_subtotals, index_of, keep_calculated_reported_ebitda

    printed = _fact("fin.pl.ebitda", 30.0, "FM", "2025-01-31", dims={"view": "REPORTED"}, fact_id="printed-reported")
    printed.status = "COMPARATIVE"
    printed.reason_code = "SOURCE_SUBTOTAL"
    printed.mapping = {"sheet_or_page": "QoE (Cons)", "row_label_as_read": "Reported EBITDA"}
    other = _fact("fin.pl.ebitda", 10.0, "FM", "2025-01-31", dims={"view": "REPORTED"}, fact_id="printed-other")
    other.status = "COMPARATIVE"
    other.reason_code = "SOURCE_SUBTOTAL"
    other.mapping = {"sheet_or_page": "QoE (Entity)", "row_label_as_read": "Reported EBITDA"}
    derived = _fact("fin.pl.ebitda", 99.0, "FM", "2025-01-31", dims={"view": "REPORTED"}, fact_id="derived-reported")
    derived.status = "DERIVED"
    derived.formula = "CALC-PL-08: fin.pl.operating_income + fin.pl.da?"
    income = _fact("fin.pl.operating_income", 80.0, "FM", "2025-01-31", fact_id="oi")
    facts = [printed, other, derived, income]
    adopt_source_subtotals(facts, {}, load_ontology())
    keep_calculated_reported_ebitda(facts)
    assert printed.status == "COMPARATIVE"
    assert derived.status == "DERIVED"
    assert index_of(facts)[("fin.pl.ebitda", "FM", "2025-01-31", (("view", "REPORTED"),))].value == 99.0

    entity = _fact("fin.pl.ebitda", 90.0, "FM", "2025-01-31", dims={"view": "MANAGEMENT"}, fact_id="entity-mgmt")
    entity.status = "SELECTED"
    entity.mapping = {"sheet_or_page": "QoE (Entity)", "row_label_as_read": "Management adjusted EBITDA"}
    consolidated = _fact("fin.pl.ebitda", 40.0, "FM", "2025-01-31", dims={"view": "MANAGEMENT"}, fact_id="cons-mgmt")
    consolidated.status = "COMPARATIVE"
    consolidated.reason_code = "SOURCE_SUBTOTAL"
    consolidated.mapping = {"sheet_or_page": "QoE (Cons)", "row_label_as_read": "Management adjusted EBITDA"}
    adopt_source_subtotals([entity, consolidated], {}, load_ontology())
    assert consolidated.status == "SELECTED"
    assert entity.status == "COMPARATIVE"


def test_schedule_concepts_are_taken_from_stored_statement_lines() -> None:
    from agetic_cdd_api.services_period_engine import emit_schedule_concepts

    facts = [
        _fact("fin.pl.opex.rent", 12.0, "FY", "2025-12-31"),
        _fact("fin.bs.lease_liabilities_current", 4.0, "AS_AT", "2025-12-31"),
        _fact("fin.bs.lease_liabilities_non_current", 6.0, "AS_AT", "2025-12-31"),
        _fact("drv.financial_debt", 50.0, "AS_AT", "2025-12-31"),
        _fact("fin.bs.borrowings_current", 8.0, "AS_AT", "2025-12-31"),
        _fact("fin.bs.equity", 20.0, "AS_AT", "2024-12-31", fact_id="eq-open"),
        _fact("fin.bs.equity", 25.0, "AS_AT", "2025-12-31", fact_id="eq-close"),
        _fact("fin.pl.net_income", 5.0, "FY", "2025-12-31"),
        _fact("fin.cf.equity_issued", 2.0, "FY", "2025-12-31"),
        _fact("fin.cf.distributions", 1.0, "FY", "2025-12-31"),
        _fact("fin.bs.dividends_payable", 0.0, "AS_AT", "2025-12-31"),
        _fact("fin.pl.profit_before_tax", 7.0, "FY", "2025-12-31"),
        _fact("fin.bs.inventory", 10.0, "AS_AT", "2025-12-31"),
        _fact("fin.pl.cost_of_sales", 73.0, "FY", "2025-12-31"),
    ]
    derived = emit_schedule_concepts(facts, load_ontology())
    by_concept = {item.concept_id: item for item in derived if item.period_end == "2025-12-31"}
    assert by_concept["lease.rent_expense_gaap"].value == 12.0
    assert by_concept["lease.lease_liability"].value == 10.0
    assert by_concept["debt.balance"].value == 50.0
    assert by_concept["debt.maturity_amount"].value == 8.0
    assert by_concept["fin.eq.closing"].value == 25.0
    assert by_concept["fin.eq.opening"].value == 20.0
    assert by_concept["fin.eq.net_income"].value == 5.0
    assert by_concept["fin.pl.income_tax"].value == 2.0
    assert by_concept["drv.inventory_days"].value == 10.0 / 73.0 * 365
    assert by_concept["fin.eq.opening"].source_location_ids


def test_stored_fact_status_is_updated_only_after_the_row_is_remembered() -> None:
    from agetic_cdd_api.services_fact_repository import get_fact, remember_fact
    from agetic_cdd_api.services_period_engine import _save_many

    row = {
        "fact_id": "stored-ebitda",
        "deal_id": "deal-p2-refresh",
        "entity_id": "CONSOLIDATED",
        "concept_id": "fin.pl.ebitda",
        "value": 30.0,
        "unit_type": "CURRENCY",
        "currency": "USD",
        "period_type": "FY",
        "period_end": "2025-12-31",
        "months_covered": 12,
        "basis": "ACTUAL",
        "dimensions": {"view": "REPORTED"},
        "status": "COMPARATIVE",
        "reason_code": "SOURCE_SUBTOTAL",
        "evidence_tier": "B",
        "source_location_ids": ["loc-p2"],
        "derived_from": [],
        "mapping": {},
    }
    fact = _fact("fin.pl.ebitda", 30.0, "FY", "2025-12-31", dims={"view": "REPORTED"}, fact_id="stored-ebitda")
    fact.status = "SELECTED"
    fact.reason_code = None
    remember_fact(row)
    _save_many([fact], "deal-p2-refresh")
    stored = get_fact("stored-ebitda")
    assert stored is not None
    assert stored["status"] == "SELECTED"


def test_only_printed_adjustment_totals_receive_a_bridge_view() -> None:
    from agetic_cdd_api.services_ontology import load_ontology
    from agetic_cdd_api.services_period_engine import stamp_adjustment_views

    onto = load_ontology()
    assert onto.candidates("Total management adjustments", ("QOE",), "LINE")
    total = _fact("qoe.adjustment_amount", -10.0, "FM", "2025-01-31", fact_id="adj-total")
    total.mapping = {"row_label_as_read": "Total management adjustments"}
    detail = _fact("qoe.adjustment_amount", -4.0, "FM", "2025-01-31", fact_id="adj-detail")
    detail.mapping = {"row_label_as_read": "Payroll accrual adjustments"}
    stamp_adjustment_views([total, detail])
    assert total.dimensions["view"] == "MANAGEMENT"
    assert detail.dimensions == {}
