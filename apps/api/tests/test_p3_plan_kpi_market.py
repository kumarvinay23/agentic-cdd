"""P3 — plan columns, commercial readers, basis-aware roll-ups and deal-scoped KPI storage."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from openpyxl import Workbook

from agetic_cdd_api.services_calculation_library import ask_calculation
from agetic_cdd_api.services_commercial_reader import classify_sheet, read_commercial_workbook
from agetic_cdd_api.services_document_register import _kind, _norm_name
from agetic_cdd_api.services_fact_repository import Fact
from agetic_cdd_api.services_ontology import load_ontology
from agetic_cdd_api.services_period_engine import derive_periods, run_calculations
from agetic_cdd_api.services_statement_reader import basis_for_period_column, parse_year_header


def _book(path: Path) -> Path:
    wb = Workbook()
    plan = wb.active
    plan.title = "Model Inputs"
    plan["A4"] = "Financials ($M)"
    plan["B4"] = "2024"
    plan["C4"] = "2025"
    plan["D4"] = "2026"
    plan["E4"] = "2030"
    plan["A5"] = "Revenue"
    plan["B5"] = 10
    plan["C5"] = 12
    plan["D5"] = 14
    plan["E5"] = 20
    plan["A6"] = "EBITDA"
    plan["B6"] = 1
    plan["C6"] = 1.2
    plan["D6"] = 1.5
    plan["E6"] = 3
    kpi = wb.create_sheet("Unit Economics")
    kpi["A4"] = "Metric"
    kpi["B4"] = "Segment A"
    kpi["C4"] = "Residential"
    kpi["D4"] = "Total"
    kpi["A8"] = "ARPA / ARPU, existing book ($ per month)"
    kpi["B8"] = 40
    kpi["C8"] = 29
    kpi["D8"] = 35
    kpi["A6"] = "Active locations"
    kpi["B6"] = 10
    kpi["C6"] = 20
    kpi["D6"] = 30
    customers = wb.create_sheet("Concentration")
    customers["A4"] = "Rank"
    customers["B4"] = "Account"
    customers["C4"] = "2025 Revenue"
    customers["A5"] = 1
    customers["B5"] = "Account 1"
    customers["C5"] = 1000
    market = wb.create_sheet("TAM-SAM-SOM")
    market["B3"] = "Segment"
    market["C3"] = "Service territory"
    market["E3"] = "TAM ($)"
    market["F3"] = "SAM ($)"
    market["G3"] = "SOM ($)"
    market["B4"] = "Hauling"
    market["C4"] = "Current"
    market["D4"] = "100 homes × $300 ASP; 30% participation; 30% share"
    market["E4"] = 30000
    market["F4"] = 9000
    market["G4"] = 2700
    market["B10"] = "TOTAL"
    market["C10"] = "Current"
    market["E10"] = 30000
    market["F10"] = 9000
    market["G10"] = 2700
    market["B23"] = "TOTAL"
    market["C23"] = "Current"
    market["E23"] = 20000
    market["F23"] = 6000
    market["G23"] = 1800
    head = wb.create_sheet("Headcount")
    head["A1"] = "Employee"
    head["A2"] = "A"
    head["A3"] = "B"
    head["A4"] = "C"
    wb.save(path)
    return path


def test_normalised_investor_workbook_name_classifies(tmp_path: Path) -> None:
    path = tmp_path / "CC_Investor_Workbook_EXTERNAL.xlsx"
    path.write_bytes(b"unused")
    kind = _kind(path, [], "")
    assert _norm_name(path.stem) == "cc investor workbook external"
    assert kind["id"] == "FIN_INVESTOR_WORKBOOK"


def test_forecast_model_beats_payroll_wording(tmp_path: Path) -> None:
    path = tmp_path / "Forecast_Model_2025-2027.xlsx"
    path.write_bytes(b"unused")
    kind = _kind(path, [], "Operating expense detail employee cost")
    assert kind["id"] == "FIN_MGMT_MODEL"


def test_unrelated_sheet_is_not_a_kpi_extract(tmp_path: Path) -> None:
    from openpyxl import Workbook

    path = tmp_path / "notes.xlsx"
    wb = Workbook()
    sheet = wb.active
    sheet.title = "Priority List"
    sheet["A1"] = "Warranty feature"
    sheet["B1"] = "Owner"
    wb.save(path)
    from openpyxl import load_workbook

    loaded = load_workbook(path, data_only=True)
    try:
        assert classify_sheet(loaded.active) is None
    finally:
        loaded.close()


def test_small_counts_are_not_fiscal_years() -> None:
    from agetic_cdd_api.services_commercial_reader import _parse_year_token

    assert _parse_year_token(13) is None
    assert _parse_year_token("13") is None
    assert _parse_year_token("FY25") == (2025, "")
    assert _parse_year_token("2026P") == (2026, "p")


def test_plan_year_headers_and_column_basis() -> None:
    assert parse_year_header("2026P") == 2026
    assert parse_year_header("2027F") == 2027
    assert basis_for_period_column("ACTUAL", "2026", date(2026, 12, 31), date(2026, 7, 31)) == "FORECAST"
    assert basis_for_period_column("ACTUAL", "2025", date(2025, 12, 31), date(2026, 7, 31)) == "ACTUAL"
    assert basis_for_period_column("ACTUAL", "2027P", date(2027, 12, 31), date(2026, 7, 31)) == "FORECAST"


def test_market_assumption_rows_keep_distinct_selected_keys(tmp_path: Path) -> None:
    from openpyxl import Workbook

    path = tmp_path / "sizing.xlsx"
    wb = Workbook()
    market = wb.active
    market.title = "TAM-SAM-SOM"
    market["B3"] = "Segment"
    market["C3"] = "Service territory"
    market["E3"] = "TAM ($)"
    market["F3"] = "SAM ($)"
    market["G3"] = "SOM ($)"
    market["B4"] = "Hauling"
    market["C4"] = "Current"
    market["D4"] = "100 homes × $300 ASP; 30% participation; 30% share"
    market["E4"] = 30000
    market["F4"] = 9000
    market["G4"] = 2700
    market["B5"] = "Recycling"
    market["C5"] = "Current"
    market["D5"] = "40 businesses × $200 ASP; 20% participation; 10% share"
    market["E5"] = 8000
    market["F5"] = 1600
    market["G5"] = 160
    market["B10"] = "TOTAL"
    market["C10"] = "Current"
    market["E10"] = 38000
    market["F10"] = 10600
    market["G10"] = 2860
    market["C11"] = "Expanded"
    market["E11"] = 52000
    market["F11"] = 15000
    market["G11"] = 4000
    wb.save(path)
    result = read_commercial_workbook(
        path,
        {"doc_id": "doc-mkt", "doc_type": "MKT_SIZING_MODEL"},
        currency="USD",
        as_at="2026-07-31",
        fye_month=12,
    )
    volumes = [fact for fact in result.facts if fact.concept_id == "mkt.volume_driver"]
    assert len(volumes) == 2
    assert {fact.dimensions.get("segment") for fact in volumes} == {"Hauling", "Recycling"}
    keys = [fact.key() for fact in volumes]
    assert len(keys) == len(set(keys))
    prices = [fact for fact in result.facts if fact.concept_id == "mkt.price_driver"]
    assert {fact.dimensions.get("driver") for fact in prices} == {"HOME", "BUSINESS"}
    home = next(fact for fact in prices if fact.dimensions.get("driver") == "HOME")
    assert home.value == 300
    scoped = {
        (fact.concept_id, str((fact.dimensions or {}).get("market_scope") or "")): fact.value
        for fact in result.facts
        if fact.concept_id in {"mkt.tam", "mkt.sam", "mkt.som"}
    }
    assert scoped[("mkt.tam", "CURRENT")] == 38000
    assert scoped[("mkt.tam", "EXPANDED")] == 52000
    assert scoped[("mkt.tam", "")] == 38000


def test_reader_reread_can_store_the_same_selected_key(monkeypatch) -> None:
    from agetic_cdd_api.services_document_readers import READER_MARK, ReadResult, store_read_result
    from agetic_cdd_api.services_fact_repository import get_fact
    from agetic_cdd_api.services_statement_reader import SourceLocation
    from agetic_cdd_api.settings import settings

    monkeypatch.setattr(settings, "databook_database_url", "")
    loc = SourceLocation("loc-reread", "doc-reread", "KPI", "B4", "ARR", "FY24", "100", "COMMERCIAL")
    fact = Fact(
        "kpi.arr",
        100.0,
        "CURRENCY",
        "FY",
        "2024-01-01",
        "2024-12-31",
        12,
        "ACTUAL",
        {},
        "doc-reread",
        "B",
        ["loc-reread"],
        status="SELECTED",
        currency="USD",
        fact_id="fact-reread-1",
        mapping={"reader": READER_MARK, "file_name": "model.xlsx"},
    )
    result = ReadResult("doc-reread", "FIN_INVESTOR_WORKBOOK", "READ", facts=[fact], locations={loc.location_id: loc})
    row = {"doc_id": "doc-reread", "file_name": "model.xlsx", "doc_type": "FIN_INVESTOR_WORKBOOK"}
    assert store_read_result("reread-room", row, result) == 1
    again = Fact(
        "kpi.arr",
        110.0,
        "CURRENCY",
        "FY",
        "2024-01-01",
        "2024-12-31",
        12,
        "ACTUAL",
        {},
        "doc-reread",
        "B",
        ["loc-reread"],
        status="SELECTED",
        currency="USD",
        fact_id="fact-reread-2",
        mapping={"reader": READER_MARK, "file_name": "model.xlsx"},
    )
    result.facts = [again]
    assert store_read_result("reread-room", row, result) == 1
    stored = get_fact("fact-reread-2")
    assert stored is not None and stored["value"] == 110.0


def test_commercial_reader_keeps_retention_ratios_above_one(tmp_path: Path) -> None:
    path = tmp_path / "retention.xlsx"
    wb = Workbook()
    sheet = wb.active
    sheet.title = "KPI Summary"
    sheet["A1"] = "Metric"
    sheet["B1"] = "2024"
    sheet["C1"] = "2025"
    sheet["A2"] = "Net revenue retention"
    sheet["B2"] = 0.991
    sheet["C2"] = 1.0656
    sheet["A3"] = "Gross revenue retention"
    sheet["B3"] = 0.873
    sheet["C3"] = 87.3
    wb.save(path)
    result = read_commercial_workbook(
        path,
        {"doc_id": "doc-nrr", "doc_type": "FIN_INVESTOR_WORKBOOK"},
        currency="USD",
        as_at="2025-12-31",
        fye_month=12,
    )
    nrr = {
        fact.period_end: fact.value
        for fact in result.facts
        if fact.concept_id == "kpi.nrr_pct" and not fact.dimensions
    }
    grr = {
        fact.period_end: fact.value
        for fact in result.facts
        if fact.concept_id == "kpi.grr_pct" and not fact.dimensions
    }
    assert abs(nrr["2025-12-31"] - 1.0656) < 1e-9
    assert abs(nrr["2024-12-31"] - 0.991) < 1e-9
    assert abs(grr["2024-12-31"] - 0.873) < 1e-9
    assert abs(grr["2025-12-31"] - 0.873) < 1e-9


def test_percent_format_keeps_a_ratio_above_one(tmp_path: Path) -> None:
    path = tmp_path / "retention_fmt.xlsx"
    wb = Workbook()
    sheet = wb.active
    sheet.title = "KPI Summary"
    sheet["A1"] = "Metric"
    sheet["B1"] = "2024"
    sheet["C1"] = "2025"
    sheet["A2"] = "Net revenue retention"
    sheet["B2"] = 0.991
    sheet["C2"] = 1.0656
    sheet["C2"].number_format = "0.00%"
    wb.save(path)
    result = read_commercial_workbook(
        path,
        {"doc_id": "doc-nrr-fmt", "doc_type": "FIN_INVESTOR_WORKBOOK"},
        currency="USD",
        as_at="2025-12-31",
        fye_month=12,
    )
    nrr = {
        fact.period_end: fact.value
        for fact in result.facts
        if fact.concept_id == "kpi.nrr_pct" and not fact.dimensions
    }
    assert abs(nrr["2025-12-31"] - 1.0656) < 1e-9


def test_commercial_reader_stores_plan_customer_price_and_market(tmp_path: Path) -> None:
    path = _book(tmp_path / "model.xlsx")
    result = read_commercial_workbook(
        path,
        {"doc_id": "doc-p3", "doc_type": "FIN_INVESTOR_WORKBOOK"},
        currency="USD",
        as_at="2026-07-31",
        fye_month=12,
    )
    by_concept = {}
    for fact in result.facts:
        by_concept.setdefault(fact.concept_id, []).append(fact)
    plan = [fact for fact in by_concept["fin.pl.revenue"] if fact.basis == "FORECAST" and not fact.dimensions]
    assert {fact.period_end for fact in plan} >= {"2026-12-31", "2030-12-31"}
    assert all(fact.source_location_ids for fact in plan)
    assert any(abs(fact.value - 14_000_000) < 1 for fact in plan if fact.period_end == "2026-12-31")
    customers = by_concept["kpi.customer_revenue"]
    assert customers and customers[0].dimensions.get("customer")
    prices = [fact for fact in by_concept["kpi.price_per_unit"] if fact.dimensions.get("price_type") == "REALISED"]
    assert prices and prices[0].dimensions == {"price_type": "REALISED"}
    som = [fact for fact in by_concept["mkt.som"] if not fact.dimensions]
    assert som and abs(som[0].value - 4500) < 1e-6
    assert som[0].basis == "MARKET_ESTIMATE"
    assert by_concept["ops.fte"][0].value == 3
    volume = by_concept["mkt.volume_driver"]
    assert volume and volume[0].dimensions.get("line")
    keys = {
        (fact.concept_id, fact.period_end, fact.basis, tuple(sorted((fact.dimensions or {}).items())))
        for fact in result.facts
        if fact.status == "SELECTED"
    }
    assert len(keys) == len([fact for fact in result.facts if fact.status == "SELECTED"])


def test_forecast_months_roll_to_forecast_fy() -> None:
    facts = []
    for month in range(1, 13):
        end = date(2027, month, 28).isoformat()
        facts.append(
            Fact(
                "fin.pl.revenue",
                10.0,
                "CURRENCY",
                "FM",
                end[:8] + "01",
                end,
                1,
                "FORECAST",
                {},
                "doc",
                "B",
                ["loc"],
                status="SELECTED",
                currency="USD",
                fact_id=f"f-{month}",
            )
        )
    rolled = derive_periods(facts, load_ontology(), date(2026, 7, 31), 12)
    fy = [fact for fact in rolled if fact.period_type == "FY" and fact.basis == "FORECAST"]
    assert fy and abs(fy[0].value - 120.0) < 1e-9


def test_forecast_rollup_keeps_basis() -> None:
    members = [
        Fact("fin.pl.revenue", 4.0, "CURRENCY", "FY", "2027-01-01", "2027-12-31", 12, "FORECAST", {"service_line": "A"}, "doc", "B", ["a"], status="SELECTED", currency="USD"),
        Fact("fin.pl.revenue", 6.0, "CURRENCY", "FY", "2027-01-01", "2027-12-31", 12, "FORECAST", {"service_line": "B"}, "doc", "B", ["b"], status="SELECTED", currency="USD"),
    ]
    derived = run_calculations(members, load_ontology(), {}, {"FY"})
    totals = [fact for fact in derived if fact.concept_id == "fin.pl.revenue" and not fact.dimensions]
    assert totals and totals[0].basis == "FORECAST" and abs(totals[0].value - 10.0) < 1e-9


def test_kpi_calculation_store_requires_deal_and_surfaces_failure() -> None:
    published = ask_calculation("CALC-KPI-ANNUALISE", inputs={"monthly": 0.99}, sources=["curve"], scale="percent", rounding=1)
    assert published.get("fact_id") is None
    assert "deal_id" in str(published.get("store_error") or "")
    stored = ask_calculation(
        "CALC-KPI-ANNUALISE",
        inputs={"monthly": 0.99},
        sources=["curve"],
        scale="percent",
        rounding=1,
        deal_id="p3-calc-room",
        period_type="FY",
        period_end="2025-12-31",
        input_fact_ids=["f-input"],
    )
    assert stored.get("store_error") in {None, ""} or stored.get("fact_id")
