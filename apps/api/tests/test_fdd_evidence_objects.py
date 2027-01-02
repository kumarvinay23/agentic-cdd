"""Sprint 2 — plan/funding/share/NWC/debt evidence objects."""

from __future__ import annotations

from openpyxl import Workbook

from agetic_cdd_api.services_fdd_evidence_objects import (
    TRADE_NWC,
    count_closing_balance_ref_errors,
    facility_schedule,
    funding_object,
    plan_delivery,
    share_metric,
    summarize_cap_table,
    trade_nwc,
    DebtFacility,
)


def test_plan_delivery_uses_ebitda_not_loss() -> None:
    d = plan_delivery(full_year_plan=0.859, ytd_actual=0.4393, months_remaining=5)
    assert abs(d.required_to_go - 0.4197) < 1e-3
    assert abs(d.monthly_run_rate_required - 0.08394) < 1e-3


def test_funding_remainder_unknown_without_spend() -> None:
    f = funding_object(commitment=2.907)
    assert f.remainder_status == "unknown"
    assert f.request
    rows = f.as_rows()
    assert any("Unknown" in c for r in rows for c in r)


def test_share_metric_same_population() -> None:
    sm = share_metric(
        label="Account 01 share of municipal billings",
        numerator=3.0777,
        denominator=4.8688,
        rank_set="top_contract_billings",
        denominator_concept="municipal_billings",
        source="investor workbook",
    )
    assert sm is not None
    assert abs(sm.value_pct - 63.2) < 0.1


def test_trade_nwc_and_label() -> None:
    assert abs(trade_nwc(1.223, 0.228, 0.496) - 0.955) < 0.01
    assert "AR + inventory − AP" in TRADE_NWC.label_for_exhibit()


def test_cap_table_gap() -> None:
    cap = summarize_cap_table(
        issued=16_322_473,
        fully_diluted=18_097_622,
        cim_issued=16_222_473,
    )
    assert cap.gap_to_cim == 100_000
    assert cap.status == "ok"


def test_facility_schedule() -> None:
    rows = facility_schedule(
        [
            DebtFacility(
                name="SBA",
                booked_balance=1200,
                reconciled_balance=None,
                exception="#REF! on schedule",
            ),
            DebtFacility(name="Vehicle", booked_balance=707, rate="6.5%"),
        ]
    )
    assert rows[0][0] == "Facility"
    assert any("#REF!" in c for r in rows for c in r)


def test_closing_balance_ref_count_skips_booked_columns(tmp_path) -> None:
    path = tmp_path / "loan_schedule.xlsx"
    wb = Workbook()
    sheet = wb.active
    sheet.title = "Loan Summary"
    sheet["A1"] = "Loan"
    sheet["P1"] = "End Bal (Jun)"
    sheet["Q1"] = "QBO Recon"
    sheet["A2"] = "Vehicle 1"
    sheet["P2"] = "#REF!"
    sheet["Q2"] = 100.25
    sheet["A3"] = "Vehicle 2"
    sheet["P3"] = "#REF!"
    sheet["Q3"] = 200.50
    sheet["A4"] = "SBA"
    sheet["P4"] = 50
    sheet["Q4"] = 50
    sheet["A5"] = "Total"
    sheet["P5"] = "#REF!"
    wb.save(path)
    found = count_closing_balance_ref_errors(path)
    assert found.ref_error_count == 2
    assert found.booked_total == 300.75
