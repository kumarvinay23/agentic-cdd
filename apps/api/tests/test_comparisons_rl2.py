"""RL-2 — comparison recipes required by each schedule, run on a multi-deal test set."""

from __future__ import annotations

import importlib.util
import json
import math
import os
from pathlib import Path

import pytest

from agetic_cdd_api.services_comparisons import (
    PACK_DIRS_ENV,
    comparison_config_faults,
    comparison_facts,
    comparison_reason_codes,
    required_comparisons,
    run_comparisons,
    sector_pack_files,
    with_annual_rollups,
)
from agetic_cdd_api.services_insights import check_insights, insight_recipes
from agetic_cdd_api.services_ontology import load_ontology

_URL = os.environ.get("AGETIC_CDD_DATABOOK_DATABASE_URL", "").strip()
_ROOT = Path(__file__).resolve().parents[3]
PRIORITY = ["FDD-02", "FDD-07", "FDD-09", "FDD-15", "CDD-02", "CDD-05", "CDD-09", "CDD-10"]
ANALYSIS = [f"FDD-{n:02d}" for n in range(1, 20)] + [f"CDD-{n:02d}" for n in range(1, 15)]


def _check_script():
    spec = importlib.util.spec_from_file_location("check_recipes_generic", _ROOT / "scripts" / "check_recipes_generic.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Deal:
    """Synthetic deal facts; units come from the ontology concept."""

    def __init__(self, deal_id: str, currency: str) -> None:
        self.deal_id = deal_id
        self.currency = currency
        self.rows: list[dict] = []
        self.units = {item["id"]: item["unit_type"] for item in load_ontology().b["concepts"]}

    def add(self, concept, value, period_type, end, *, basis="ACTUAL", dims=None, months=None, status="SELECTED", tier="B"):
        unit = self.units.get(concept, "OTHER")
        if months is None:
            months = {"FY": 12, "LTM": 12}.get(period_type)
        fact_id = f"{self.deal_id}-f{len(self.rows) + 1}"
        self.rows.append(
            {
                "fact_id": fact_id,
                "deal_id": self.deal_id,
                "entity_id": "CONSOLIDATED",
                "concept_id": concept,
                "value": float(value),
                "unit_type": unit,
                "currency": self.currency if unit in ("CURRENCY", "CURRENCY_PER_UNIT") else None,
                "period_type": period_type,
                "period_end": end,
                "months_covered": months,
                "fiscal_year": int(end[:4]) if end else None,
                "basis": basis,
                "dimensions": dims or {},
                "status": status,
                "evidence_tier": tier,
                "source_location_ids": [f"loc-{fact_id}"],
                "derived_from": [],
            }
        )
        return fact_id

    def by_id(self) -> dict[str, dict]:
        return {row["fact_id"]: row for row in self.rows}

    def rolled_by_id(self) -> dict[str, dict]:
        return {row["fact_id"]: row for row in with_annual_rollups(self.rows)}


def _rich_deal(deal_id: str = "deal-rich", scale: float = 1.0, currency: str = "GBP") -> _Deal:
    deal = _Deal(deal_id, currency)
    s = scale
    ends = ["2022-12-31", "2023-12-31", "2024-12-31"]
    for end, revenue, gp, ebitda, opex, labour, rent in zip(
        ends, [1000, 1150, 1300], [400, 470, 520], [150, 180, 220], [250, 290, 300], [150, 170, 175], [100, 120, 125]
    ):
        deal.add("fin.pl.revenue", revenue * s, "FY", end)
        deal.add("fin.pl.gross_profit", gp * s, "FY", end)
        deal.add("fin.pl.ebitda", ebitda * s, "FY", end)
        deal.add("fin.pl.opex", opex * s, "FY", end)
        deal.add("fin.pl.opex.labour", labour * s, "FY", end)
        deal.add("fin.pl.opex.rent", rent * s, "FY", end)
    for end, a, b in zip(ends, [600, 700, 850], [400, 450, 450]):
        deal.add("fin.pl.revenue", a * s, "FY", end, dims={"service_line": "Line one"})
        deal.add("fin.pl.revenue", b * s, "FY", end, dims={"service_line": "Line two"})
    deal.add("fin.pl.revenue", 250 * s, "FY", ends[1], dims={"customer": "Customer one"})
    deal.add("fin.pl.revenue", 300 * s, "FY", ends[2], dims={"customer": "Customer one"})
    deal.add("fin.pl.revenue", 200 * s, "FY", ends[2], dims={"customer": "Customer two"})
    deal.add("fin.pl.revenue", 1290 * s, "FY", ends[2], status="COMPARATIVE")
    deal.add("fin.cf.operating", 180 * s, "FY", ends[2])
    deal.add("fin.pl.revenue", 1400 * s, "LTM", "2025-06-30")
    for end, revenue, gp, ebitda in (("2024-06-30", 620, 250, 100), ("2025-06-30", 700, 280, 120)):
        deal.add("fin.pl.revenue", revenue * s, "YTD", end, months=6)
        deal.add("fin.pl.gross_profit", gp * s, "YTD", end, months=6)
        deal.add("fin.pl.ebitda", ebitda * s, "YTD", end, months=6)
    deal.add("fin.pl.revenue", 1250 * s, "FY", ends[2], basis="BUDGET")
    deal.add("fin.pl.revenue", 1500 * s, "FY", "2025-12-31", basis="BUDGET")
    deal.add("fin.pl.ebitda", 260 * s, "FY", "2025-12-31", basis="BUDGET")
    deal.add("fin.pl.revenue", 2000 * s, "FY", "2027-12-31", basis="BUDGET")
    deal.add("fin.pl.revenue", 720 * s, "YTD", "2025-06-30", basis="BUDGET", months=6)
    for end, twc in (("2023-12-31", 200), ("2024-06-30", 210), ("2024-12-31", 230), ("2025-06-30", 260)):
        deal.add("drv.trade_working_capital", twc * s, "AS_AT", end, status="DERIVED")
    for concept, earlier, later in (("drv.receivable_days", 45, 50), ("drv.payable_days", 30, 32), ("drv.inventory_days", 20, 18)):
        deal.add(concept, earlier, "AS_AT", ends[1], status="DERIVED")
        deal.add(concept, later, "AS_AT", ends[2], status="DERIVED")
    deal.add("drv.nwc_average_ltm", 240 * s, "AS_AT", "2025-06-30", status="DERIVED")
    deal.add("drv.operating_working_capital", 255 * s, "AS_AT", "2025-06-30", status="DERIVED")
    deal.add("fin.bs.accounts_receivable", 140 * s, "AS_AT", "2024-06-30")
    deal.add("fin.bs.accounts_receivable", 160 * s, "AS_AT", "2025-06-30")
    deal.add("fin.bs.accounts_receivable", 60 * s, "AS_AT", "2025-06-30", dims={"customer": "Customer one"})
    deal.add("fin.bs.accounts_receivable", 40 * s, "AS_AT", "2025-06-30", dims={"customer": "Customer two"})
    for end, total, payables, accrued in ((ends[1], 300, 150, 150), (ends[2], 340, 170, 170)):
        deal.add("fin.bs.current_liabilities", total * s, "AS_AT", end)
        deal.add("fin.bs.accounts_payable", payables * s, "AS_AT", end)
        deal.add("fin.bs.accrued_expenses", accrued * s, "AS_AT", end)
    market = "MARKET_ESTIMATE"
    deal.add("mkt.tam", 50000 * s, "FY", ends[2], basis=market)
    deal.add("mkt.sam", 20000 * s, "FY", ends[2], basis=market)
    deal.add("mkt.som", 5000 * s, "FY", ends[2], basis=market)
    deal.add("mkt.sam", 20000 * s, "FY", ends[2], basis=market, dims={"source_basis": "MANAGEMENT"})
    deal.add("mkt.sam", 17000 * s, "FY", ends[2], basis=market, dims={"source_basis": "THIRD_PARTY"})
    deal.add("mkt.tam", 50000 * s, "FY", ends[2], basis=market, dims={"market_scope": "CURRENT"})
    deal.add("mkt.tam", 65000 * s, "FY", ends[2], basis=market, dims={"market_scope": "EXPANDED"})
    deal.add("mkt.market_size", 40000 * s, "FY", ends[0], basis=market)
    deal.add("mkt.market_size", 50000 * s, "FY", ends[2], basis=market)
    for member, price, basis in (("LIST", 100, "ACTUAL"), ("REALISED", 92, "ACTUAL"), ("PLAN", 95, "MGMT_CASE"), ("COMPETITOR", 88, market)):
        deal.add("kpi.price_per_unit", price * s, "POINT", ends[2], basis=basis, dims={"price_type": member})
    deal.add("mkt.price_driver", 90 * s, "POINT", ends[2], basis=market)
    deal.add("kpi.arpu", 50 * s, "FY", ends[1])
    deal.add("kpi.arpu", 55 * s, "FY", ends[2])
    deal.add("kpi.price_uplift_pct", 0.03, "FY", ends[1])
    deal.add("kpi.price_uplift_pct", 0.04, "FY", ends[2])
    deal.add("kpi.pipeline", 600 * s, "AS_AT", ends[2])
    deal.add("ops.sales_reps", 8, "AS_AT", ends[1])
    deal.add("ops.sales_reps", 10, "AS_AT", ends[2])
    deal.add("sec.rc.households_served", 1000, "AS_AT", ends[1])
    deal.add("sec.rc.households_served", 1100, "AS_AT", ends[2])
    deal.add("sec.rc.tons_collected", 500, "FY", ends[1])
    deal.add("sec.rc.tons_collected", 520, "FY", ends[2])
    deal.add("sec.rc.cost_per_ton", 40 * s, "FY", ends[1])
    deal.add("sec.rc.cost_per_ton", 42 * s, "FY", ends[2])
    _add_full_scope(deal, s)
    return deal


def _add_full_scope(deal: _Deal, s: float) -> None:
    """Facts for the schedules beyond the eight priority ones."""
    y23, y24, h24, h25 = "2023-12-31", "2024-12-31", "2024-06-30", "2025-06-30"
    deal.add("qoe.materiality_threshold", 20 * s, "POINT", y24)
    deal.add("fin.pl.ebitda", 220 * s, "FY", y24, dims={"view": "REPORTED"})
    deal.add("fin.pl.ebitda", 240 * s, "FY", y24, basis="ADJUSTED", dims={"view": "DILIGENCE"})
    deal.add("fin.pl.ebitda", 230 * s, "FY", y24, dims={"view": "MANAGEMENT"})
    deal.add("fin.pl.ebitda", 240 * s, "FY", y24, basis="ADJUSTED")
    deal.add("fin.pl.ebitda", 215 * s, "FY", y24, status="COMPARATIVE")
    deal.add("qoe.adjustment_amount", 20 * s, "FY", y24, basis="ADJUSTED")
    deal.add("qoe.adjustment_amount", 15 * s, "FY", y24, basis="ADJUSTED", dims={"adjustment": "Adjustment one"})
    deal.add("qoe.adjustment_amount", 5 * s, "FY", y24, basis="ADJUSTED", dims={"adjustment": "Adjustment two"})
    deal.add("fin.pl.ebitda", 260 * s, "FY", "2025-12-31", basis="MGMT_CASE", dims={"scenario": "BASE"})
    deal.add("fin.pl.ebitda", 210 * s, "FY", "2025-12-31", basis="MGMT_CASE", dims={"scenario": "DOWNSIDE"})
    deal.add("qoe.sensitivity_amount", -30 * s, "FY", y24, basis="ADJUSTED", dims={"sensitivity": "Sensitivity one"})
    deal.add("qoe.sensitivity_amount", -20 * s, "FY", y24, basis="ADJUSTED", dims={"sensitivity": "Sensitivity two"})
    deal.add("fin.pl.ebitda", 250 * s, "FY", y24, basis="PRO_FORMA")
    deal.add("fin.pl.revenue", 1350 * s, "FY", y24, basis="PRO_FORMA")
    for end, oi, ni, cos, goods, labour, gross, disc in ((y23, 120, 90, 680, 500, 180, 1170, 20), (y24, 150, 110, 780, 560, 220, 1325, 25)):
        deal.add("fin.pl.operating_income", oi * s, "FY", end)
        deal.add("fin.pl.net_income", ni * s, "FY", end)
        deal.add("fin.pl.cost_of_sales", cos * s, "FY", end)
        deal.add("fin.pl.cos.goods", goods * s, "FY", end)
        deal.add("fin.pl.cos.labour", labour * s, "FY", end)
        deal.add("fin.pl.revenue_gross", gross * s, "FY", end)
        deal.add("fin.pl.sales_discounts", disc * s, "FY", end)
        deal.add("fin.pl.non_operating", (oi - ni) * s, "FY", end)
    deal.add("fin.pl.net_income", 50 * s, "YTD", h24, months=6)
    deal.add("fin.pl.net_income", 60 * s, "YTD", h25, months=6)
    for end, fte, sites, ppe, rou in ((y23, 20, 10, 380, 100), (y24, 22, 12, 400, 90)):
        deal.add("ops.fte", fte, "AS_AT", end)
        deal.add("ops.sites", sites, "AS_AT", end)
        deal.add("fin.bs.ppe_net", ppe * s, "AS_AT", end)
        deal.add("fin.bs.rou_assets", rou * s, "AS_AT", end)
    months = ["2024-06-30", "2024-07-31", "2024-08-31", "2024-09-30", "2024-10-31", "2024-11-30", "2024-12-31",
              "2025-01-31", "2025-02-28", "2025-03-31", "2025-04-30", "2025-05-31", "2025-06-30"]
    for index, end in enumerate(months):
        deal.add("fin.pl.revenue", (100 + 5 * index) * s, "FM", end, months=1)
        deal.add("fin.pl.ebitda", (15 + index) * s, "FM", end, months=1)
    for end, capex, da, ocf_ni, ocf_wc, cash in ((y23, 40, 40, 150, -10, 200), (y24, 50, 45, 170, 10, 260)):
        deal.add("fin.cf.capex", capex * s, "FY", end)
        deal.add("fin.cf.investing", -capex * s, "FY", end)
        deal.add("fin.pl.da", da * s, "FY", end)
        deal.add("fin.cf.operating.net_income", ocf_ni * s, "FY", end)
        deal.add("fin.cf.operating.working_capital", ocf_wc * s, "FY", end)
        deal.add("fin.bs.cash", cash * s, "AS_AT", end)
    deal.add("fin.cf.operating", 140 * s, "FY", y23)
    deal.add("drv.free_cash_flow", 100 * s, "FY", y23, status="DERIVED")
    deal.add("drv.free_cash_flow", 130 * s, "FY", y24, status="DERIVED")
    deal.add("fin.cf.operating", 70 * s, "YTD", h24, months=6)
    deal.add("fin.cf.operating", 90 * s, "YTD", h25, months=6)
    for end, ca, ar, ta, eq, re in ((y23, 500, 150, 900, 400, 300), (y24, 600, 170, 1000, 450, 350)):
        deal.add("fin.bs.current_assets", ca * s, "AS_AT", end)
        deal.add("fin.bs.accounts_receivable", ar * s, "AS_AT", end)
        deal.add("fin.bs.total_assets", ta * s, "AS_AT", end)
        deal.add("fin.bs.equity", eq * s, "AS_AT", end)
        deal.add("fin.bs.equity.retained_earnings", re * s, "AS_AT", end)
        deal.add("fin.bs.equity.share_capital", 100 * s, "AS_AT", end)
        deal.add("fin.bs.non_current_assets", (ta - ca) * s, "AS_AT", end)
    for end, cash, nca, debt, due in ((h24, 180, 200, 290, 10), (h25, 230, 260, 270, 12)):
        deal.add("fin.bs.cash", cash * s, "AS_AT", end)
        deal.add("fin.bs.net_current_assets", nca * s, "AS_AT", end)
        deal.add("drv.net_financial_debt", debt * s, "AS_AT", end, status="DERIVED")
        deal.add("fin.bs.due_from_related_parties", due * s, "AS_AT", end)
    for end, debt, due_to, liability, cover in ((y23, 300, 5, 500, 3.5), (y24, 280, 8, 480, 3.75)):
        deal.add("drv.net_financial_debt", debt * s, "AS_AT", end, status="DERIVED")
        deal.add("fin.bs.due_to_related_parties", due_to * s, "AS_AT", end)
        deal.add("lease.lease_liability", liability * s, "AS_AT", end)
        deal.add("drv.rent_cover", cover, "FY", end, status="DERIVED")
    for end, leverage in ((y23, 1.7), (y24, 1.3)):
        deal.add("drv.leverage", leverage, "AS_AT", end, status="DERIVED")
    deal.add("debt.balance", 300 * s, "AS_AT", y24)
    deal.add("debt.balance", 200 * s, "AS_AT", y24, dims={"facility": "Facility one"})
    deal.add("debt.balance", 100 * s, "AS_AT", y24, dims={"facility": "Facility two"})
    deal.add("debt.balance", 300 * s, "AS_AT", y24, dims={"balance_source": "BOOK"})
    deal.add("debt.balance", 305 * s, "AS_AT", y24, dims={"balance_source": "LENDER_STATEMENT"})
    deal.add("debt.interest_expense", 20 * s, "FY", y24)
    deal.add("fin.cf.interest_paid", 18 * s, "FY", y24)
    deal.add("drv.debt_like_items", 40 * s, "AS_AT", y24, status="DERIVED")
    deal.add("drv.net_debt_incl_debt_like", 320 * s, "AS_AT", y24, status="DERIVED")
    deal.add("fin.pl.ebitdar", 300 * s, "FY", y24, status="DERIVED")
    deal.add("lease.rent_cash", 80 * s, "FY", y24)
    deal.add("lease.rent_expense_gaap", 85 * s, "FY", y24)
    deal.add("lease.rent_contractual", 82 * s, "FY", y24)
    deal.add("lease.escalator", 0.03, "POINT", y24)
    deal.add("fin.cf.distributions", 30 * s, "FY", y23)
    deal.add("fin.cf.distributions", 40 * s, "FY", y24)
    deal.add("fin.pl.da.depreciation", 40 * s, "FY", y24)
    deal.add("fin.bs.accumulated_depreciation", 300 * s, "AS_AT", y24)
    deal.add("fin.bs.ppe_gross", 700 * s, "AS_AT", y24)
    deal.add("fin.bs.ppe_net", 250 * s, "AS_AT", y24, dims={"asset_class": "Class one"})
    deal.add("fin.bs.ppe_net", 150 * s, "AS_AT", y24, dims={"asset_class": "Class two"})
    for concept, value in (("deal.enterprise_value", 2000 * s), ("deal.ev_ebitda_multiple", 9.5), ("deal.ev_revenue_multiple", 1.5),
                           ("deal.appraised_value", 2100 * s), ("deal.purchase_price", 2000 * s), ("deal.cap_rate", 0.07), ("deal.exit_cap_rate", 0.075)):
        deal.add(concept, value, "POINT", y24)
    for concept, base, downside in (("deal.irr", 0.22, 0.15), ("deal.moic", 2.5, 1.8)):
        deal.add(concept, base, "POINT", y24, dims={"scenario": "BASE"})
        deal.add(concept, downside, "POINT", y24, dims={"scenario": "DOWNSIDE"})
    deal.add("drv.equity_value", 1700 * s, "AS_AT", y24, status="DERIVED")
    deal.add("fin.pl.ebitda", 225 * s, "FY", y24, dims={"view": "CIM"})
    deal.add("fin.pl.net_income", 112 * s, "FY", y24, status="COMPARATIVE")
    for end, customers in ((y23, 500), (h24, 520), (y24, 560), (h25, 600)):
        deal.add("kpi.customers_active", customers, "AS_AT", end)
    for concept, earlier, later in (("kpi.nrr_pct", 1.05, 1.08), ("kpi.grr_pct", 0.92, 0.93), ("kpi.logo_churn_pct", 0.10, 0.09),
                                    ("kpi.concentration_top_n_pct", 0.30, 0.28), ("kpi.service_level_pct", 0.95, 0.96)):
        deal.add(concept, earlier, "FY", y23)
        deal.add(concept, later, "FY", y24)
    deal.add("kpi.arr", 900 * s, "AS_AT", y23)
    deal.add("kpi.arr", 1000 * s, "AS_AT", y24)
    deal.add("kpi.customers_new", 120, "FY", y24)
    deal.add("kpi.customers_churned", 60, "FY", y24)
    deal.add("kpi.ltv", 600 * s, "POINT", y24)
    deal.add("kpi.cac", 100 * s, "FY", y23)
    deal.add("kpi.cac", 110 * s, "FY", y24)
    market = "MARKET_ESTIMATE"
    deal.add("mkt.growth_rate_pct", 0.06, "FY", y24, basis=market)
    deal.add("mkt.growth_rate_pct", 0.06, "FY", y24, basis=market, dims={"scenario": "BASE"})
    deal.add("mkt.growth_rate_pct", 0.03, "FY", y24, basis=market, dims={"scenario": "DOWNSIDE"})
    deal.add("drv.revenue_growth_pct", 0.13, "FY", y24, status="DERIVED")
    deal.add("mkt.market_share_pct", 0.05, "FY", y23, basis=market)
    deal.add("mkt.market_share_pct", 0.055, "FY", y24, basis=market)
    deal.add("mkt.market_share_pct", 0.18, "FY", y23, basis=market, dims={"competitor": "Rival one"})
    deal.add("mkt.market_share_pct", 0.20, "FY", y24, basis=market, dims={"competitor": "Rival one"})
    deal.add("mkt.market_share_pct", 0.10, "FY", y24, basis=market, dims={"competitor": "Rival two"})
    deal.add("svy.nps", 40, "POINT", y24, basis="SURVEY")
    deal.add("svy.nps", 55, "POINT", y24, basis="SURVEY", dims={"provider": "Provider one"})
    deal.add("svy.nps", 30, "POINT", y24, basis="SURVEY", dims={"provider": "Provider two"})
    deal.add("kpi.nps_company", 45, "POINT", y24)
    deal.add("svy.switching_intent_pct", 0.12, "POINT", y24, basis="SURVEY")
    deal.add("svy.willingness_to_pay_pct", 0.25, "POINT", y24, basis="SURVEY")
    deal.add("fin.pl.revenue", 700 * s, "FY", y24, dims={"site": "Site one"})
    deal.add("fin.pl.revenue", 600 * s, "FY", y24, dims={"site": "Site two"})


def _sparse_deal() -> _Deal:
    deal = _Deal("deal-sparse", "USD")
    deal.add("fin.pl.revenue", 870, "FY", "2024-06-30")
    deal.add("fin.pl.ebitda", 90, "FY", "2024-06-30")
    return deal


def _june_deal() -> _Deal:
    deal = _Deal("deal-june", "EUR")
    ends = ["2023-06-30", "2024-06-30"]
    for end, revenue, visits, new in zip(ends, [3000, 3300], [20000, 21000], [900, 1000]):
        deal.add("fin.pl.revenue", revenue, "FY", end)
        deal.add("sec.hc.patient_visits", visits, "FY", end)
        deal.add("sec.hc.new_patients", new, "FY", end)
    for end, one, two in zip(ends, [1200, 1400], [800, 850]):
        deal.add("fin.pl.revenue", one, "FY", end, dims={"practitioner": "Practitioner one"})
        deal.add("fin.pl.revenue", two, "FY", end, dims={"practitioner": "Practitioner two"})
    for end, public, private in zip(ends, [0.55, 0.6], [0.45, 0.4]):
        deal.add("sec.hc.payer_mix_pct", public, "FY", end, dims={"payer": "Payer one"})
        deal.add("sec.hc.payer_mix_pct", private, "FY", end, dims={"payer": "Payer two"})
    deal.add("fin.pl.revenue", 1500, "YTD", "2023-12-31", months=6)
    deal.add("fin.pl.revenue", 1700, "YTD", "2024-12-31", months=6)
    deal.add("fin.pl.revenue", 3600, "FY", "2025-06-30", basis="FORECAST")
    deal.add("drv.trade_working_capital", 310, "AS_AT", ends[0], status="DERIVED")
    deal.add("drv.trade_working_capital", 290, "AS_AT", ends[1], status="DERIVED")
    deal.add("drv.receivable_days", 41, "AS_AT", ends[0], status="DERIVED")
    deal.add("drv.receivable_days", 39, "AS_AT", ends[1], status="DERIVED")
    return deal


def _run(deal: _Deal, packs=()):
    return run_comparisons(deal.deal_id, deal.rows, sector_packs=list(packs), materiality_threshold=100.0)


def _one(run, comparison_id):
    found = [item for item in run.insights if item.comparison_id == comparison_id]
    assert found, f"{comparison_id} built no insight; reasons: {[r for r in run.not_computable if r.comparison_id == comparison_id]}"
    return found[0]


def _value(insight, name):
    return insight.result(name).value


# ------------------------------------------------------------------ configuration


def test_config_has_no_faults():
    assert comparison_config_faults() == []


def test_instant_kpis_stored_as_fy_still_compare():
    deal = _Deal("deal-kpi-fy", "USD")
    deal.add("kpi.customers_active", 500, "FY", "2023-12-31")
    deal.add("kpi.customers_active", 560, "FY", "2024-12-31")
    insight = _one(_run(deal), "CDD-03.customers_change")
    assert math.isclose(_value(insight, "change"), 60)


def test_a_single_adjustment_member_is_its_own_total():
    deal = _Deal("deal-one-adj", "USD")
    deal.add("qoe.adjustment_amount", 40, "FY", "2023-12-31", basis="ADJUSTED", dims={"view": "MANAGEMENT", "adjustment": "Bridge"})
    deal.add("qoe.adjustment_amount", 55, "FY", "2024-12-31", basis="ADJUSTED", dims={"view": "MANAGEMENT", "adjustment": "Bridge"})
    deal.add("fin.pl.ebitda", 200, "FY", "2024-12-31")
    insight = _one(_run(deal), "FDD-05.largest_adjustment")
    assert insight.kind == "comparison"


def test_adjustment_members_with_a_view_still_make_a_total():
    deal = _Deal("deal-adj", "USD")
    deal.add("qoe.adjustment_amount", 40, "FY", "2023-12-31", basis="ADJUSTED", dims={"view": "DILIGENCE", "adjustment": "One"})
    deal.add("qoe.adjustment_amount", 10, "FY", "2023-12-31", basis="ADJUSTED", dims={"view": "DILIGENCE", "adjustment": "Two"})
    deal.add("qoe.adjustment_amount", 55, "FY", "2024-12-31", basis="ADJUSTED", dims={"view": "DILIGENCE", "adjustment": "One"})
    deal.add("qoe.adjustment_amount", 15, "FY", "2024-12-31", basis="ADJUSTED", dims={"view": "DILIGENCE", "adjustment": "Two"})
    deal.add("fin.pl.ebitda", 200, "FY", "2024-12-31")
    run = _run(deal)
    insight = _one(run, "FDD-05.largest_adjustment")
    assert insight.kind == "comparison"
    assert check_insights(run.insights, deal.rolled_by_id()) == []


def test_build_check_finds_nothing():
    assert _check_script().faults() == []


def test_every_analysis_schedule_names_required_comparisons():
    schedules = {item["id"]: item for item in load_ontology().b["schedules"]}
    recipes = insight_recipes()
    for schedule_id in ANALYSIS:
        specs = schedules[schedule_id].get("required_comparisons") or []
        assert specs, schedule_id
        for spec in specs:
            assert spec["recipe"] in recipes
            assert spec["kind"] in recipes[spec["recipe"]]["kinds"]
            assert spec["concept"] if "concept" in spec else spec["concepts"]


def test_library_covers_the_comparison_operations():
    recipes = insight_recipes()
    for recipe_id in (
        "CMP-CHANGE", "CMP-DRIVER", "CMP-TREE-DRIVER", "CMP-PLAN", "CMP-RTG", "CMP-SOURCE",
        "CMP-ASSUME", "CMP-RATIO-TREND", "CMP-MOMENTUM", "CMP-SENS", "CMP-CONC", "CMP-EX-LARGEST",
        "CMP-PRICE-VOLUME", "CMP-MULTIPLE-TREND", "CMP-GROW-BY", "CMP-IMPLIED-MULTIPLE",
        "CMP-GROWTH-VS-MARKET", "CMP-EXPOSURE",
    ):
        assert recipe_id in recipes
    selectors = {item["id"] for item in load_ontology().b["comparison_selectors"]}
    assert {
        "YTD_VS_PRIOR_YTD", "LTM_VS_FY", "YTD_VS_PLAN_FY", "MOMENTUM", "SOURCE_COMPARATIVE_LATEST", "BASIS_VS_ACTUAL",
        "FM_LATEST_VS_YEAR_AGO", "FM_LATEST_VS_PRIOR", "MONTHLY_RANGE_LTM", "PAIR_FY_FIRST_LAST", "TREE_LARGEST_CHILD_LATEST",
    } <= selectors


# ------------------------------------------------------------------ multi-deal acceptance


@pytest.mark.parametrize(
    "deal, packs",
    [
        (_rich_deal(), ["recurring_collection"]),
        (_rich_deal("deal-rich-usd", scale=3.7, currency="USD"), []),
        (_sparse_deal(), ["payments"]),
        (_june_deal(), ["healthcare_clinic"]),
    ],
    ids=["rich", "rich-scaled", "sparse", "june-fy"],
)
def test_every_schedule_gets_an_insight_or_a_logged_reason(deal, packs):
    run = _run(deal, packs)
    coverage = run.coverage()
    assert set(ANALYSIS) <= set(coverage)
    for schedule_id, item in coverage.items():
        assert item["covered"], schedule_id
    codes = set(comparison_reason_codes())
    assert {item.reason_code for item in run.not_computable} <= codes
    assert check_insights(run.insights, deal.rolled_by_id()) == []
    for spec in required_comparisons(sector_packs=packs):
        built = any(item.comparison_id == spec["id"] for item in run.insights)
        logged = any(item.comparison_id == spec["id"] for item in run.not_computable)
        assert built or logged, spec["id"]


def test_rich_deal_builds_an_insight_on_every_analysis_schedule():
    coverage = _run(_rich_deal(), ["recurring_collection"]).coverage()
    for schedule_id in ANALYSIS:
        assert coverage[schedule_id]["insights"] >= 1, (schedule_id, coverage[schedule_id]["reasons"])


def test_same_config_gives_same_comparisons_on_differently_sized_deals():
    small, large = _run(_rich_deal()), _run(_rich_deal("deal-large", scale=9.0, currency="USD"))
    assert {item.comparison_id for item in small.insights} == {item.comparison_id for item in large.insights}
    def percents(run):
        out: dict[tuple[str, str], list[float]] = {}
        for item in run.insights:
            for result in item.results:
                if result.unit_type == "PERCENT":
                    out.setdefault((item.comparison_id, result.name), []).append(result.value)
        return {key: sorted(values) for key, values in out.items()}

    left, right = percents(small), percents(large)
    assert left.keys() == right.keys()
    for key, values in left.items():
        assert all(math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-12) for a, b in zip(values, right[key])), key


def test_homes_price_stands_when_current_segment_prices_differ():
    deal = _Deal("deal-homes-price", "USD")
    market = "MARKET_ESTIMATE"
    deal.add(
        "mkt.price_driver",
        300,
        "AS_AT",
        "2026-07-31",
        basis=market,
        dims={"segment": "Hauling", "market_scope": "CURRENT", "driver": "HOME", "line": "B4"},
    )
    deal.add(
        "mkt.price_driver",
        90,
        "AS_AT",
        "2026-07-31",
        basis=market,
        dims={"segment": "Recycling", "market_scope": "CURRENT", "driver": "VOLUME_UNIT", "line": "B5"},
    )
    deal.add("kpi.price_per_unit", 29, "AS_AT", "2026-07-31", dims={"price_type": "REALISED"})
    run = run_comparisons(deal.deal_id, deal.rows, schedule_ids=["CDD-05"], sector_packs=[], materiality_threshold=20.0)
    insight = _one(run, "CDD-05.monthly_price")
    assert math.isclose(_value(insight, "assumed_rate"), 25.0)

    run09 = run_comparisons(deal.deal_id, deal.rows, schedule_ids=["CDD-09"], sector_packs=[], materiality_threshold=20.0)
    pricing = _one(run09, "CDD-09.market_price_vs_realised")
    assert math.isclose(_value(pricing, "assumed_rate"), 25.0)
    assert math.isclose(_value(pricing, "gap"), 4.0)


def test_sparse_deal_returns_reason_codes():
    run = _run(_sparse_deal())
    reasons = {item.comparison_id: item.reason_code for item in run.not_computable}
    assert reasons["FDD-07.revenue_change"] == "ONE_PERIOD"
    assert reasons["FDD-09.revenue_required_to_go"] == "NO_INPUT"
    assert reasons["CDD-02.revenue_vs_plan"] == "NO_PLAN"
    assert reasons["FDD-07.segment_drivers"] == "ONE_PERIOD"
    assert reasons["CDD-05.sam_share_of_tam"] == "NO_INPUT"
    assert all(item.detail for item in run.not_computable)


# ------------------------------------------------------------------ recipe values


def test_period_policies_and_plan():
    run = _run(_rich_deal())
    ytd = _one(run, "FDD-09.revenue_ytd")
    assert math.isclose(_value(ytd, "change"), 80)
    ltm = _one(run, "FDD-02.ltm_vs_fy")
    assert math.isclose(_value(ltm, "change"), 100)
    rtg = _one(run, "FDD-09.revenue_required_to_go")
    assert math.isclose(_value(rtg, "required_to_go"), 800)
    assert math.isclose(_value(rtg, "required_per_month"), 800 / 6)
    assert math.isclose(_value(rtg, "required_uplift"), (800 / 6) / (700 / 6) - 1)
    budget = _one(run, "FDD-09.revenue_vs_budget_ytd")
    assert math.isclose(_value(budget, "variance"), -20)
    vs_plan = _one(run, "CDD-02.revenue_vs_plan")
    assert math.isclose(_value(vs_plan, "variance"), 50)
    plan_cagr = _one(run, "CDD-02.plan_cagr")
    assert math.isclose(_value(plan_cagr, "years"), 3)
    assert math.isclose(_value(plan_cagr, "cagr"), (2000 / 1300) ** (1 / 3) - 1)


def test_momentum_case():
    momentum = _one(_run(_rich_deal()), "FDD-09.revenue_momentum")
    assert math.isclose(_value(momentum, "ytd_growth"), 700 / 620 - 1)
    assert math.isclose(_value(momentum, "plan_growth"), 1500 / 1300 - 1)
    assert math.isclose(_value(momentum, "momentum_full"), 1300 * 700 / 620)
    assert math.isclose(_value(momentum, "momentum_vs_plan"), 1300 * 700 / 620 - 1500)


def test_drivers_share_of_change_and_tree():
    run = _run(_rich_deal())
    drivers = [item for item in run.insights if item.comparison_id == "FDD-07.segment_drivers"]
    assert len(drivers) == 1, "a member that did not move is not a driver"
    assert math.isclose(_value(drivers[0], "driver_change"), 150)
    assert math.isclose(_value(drivers[0], "share_of_change"), 1.0)
    tree = [item for item in run.insights if item.comparison_id == "FDD-02.opex_drivers"]
    assert {item.params["weight"] for item in tree} == {1.0}
    assert math.isclose(sum(_value(item, "contribution") for item in tree), 10)


def test_concentration_with_and_without_largest():
    run = _run(_rich_deal())
    conc = _one(run, "FDD-07.customer_concentration")
    assert math.isclose(_value(conc, "largest_share"), 300 / 1300)
    assert math.isclose(_value(conc, "rest"), 1000)
    ex = _one(run, "FDD-07.growth_without_largest")
    assert math.isclose(_value(ex, "growth"), 1300 / 1150 - 1)
    assert math.isclose(_value(ex, "growth_without_largest"), 1000 / 900 - 1)


def test_member_source_tie_follows_the_named_total_not_the_largest_ledger_line():
    deal = _Deal("deal-member-tie", "USD")
    deal.add("kpi.customer_revenue", 80, "FY", "2025-12-31", dims={"customer": "Channel A 01"})
    deal.add("kpi.customer_revenue", 20, "FY", "2025-12-31", dims={"customer": "Channel B 01"})
    deal.add("kpi.customer_revenue", 100, "FY", "2025-12-31", dims={"customer": "Channel A TOTAL"})
    deal.add("fin.pl.revenue", 95, "FY", "2025-12-31", dims={"service_line": "Channel A sales"})
    deal.add("fin.pl.revenue", 140, "FY", "2025-12-31", dims={"service_line": "Channel B sales"})
    run = _run(deal)
    tie = _one(run, "FDD-07.member_source_tie")
    facts = deal.by_id()
    ledger = next(facts[fid] for fid in tie.input_fact_ids if facts[fid]["concept_id"] == "fin.pl.revenue")
    source = next(facts[fid] for fid in tie.input_fact_ids if facts[fid]["concept_id"] == "kpi.customer_revenue")
    assert ledger["dimensions"]["service_line"] == "Channel A sales"
    assert source["dimensions"]["customer"] == "Channel A TOTAL"
    assert math.isclose(abs(_value(tie, "difference")), 5)


def test_source_assumption_ratio_and_sensitivity():
    run = _run(_rich_deal())
    source = _one(run, "FDD-07.second_source")
    assert math.isclose(_value(source, "difference"), -10)
    assume = _one(run, "CDD-09.plan_vs_realised")
    assert math.isclose(_value(assume, "gap"), 92 - 95)
    sizing = _one(run, "CDD-05.sizing_sources")
    assert math.isclose(_value(sizing, "difference"), -3000)
    margin = _one(run, "FDD-02.gross_margin_trend")
    assert math.isclose(_value(margin, "change"), 520 / 1300 - 470 / 1150)
    sens = _one(run, "CDD-05.som_price_sensitivity")
    assert sens.params == {"shock": -0.1}
    assert math.isclose(_value(sens, "impact"), -500)
    wc = _one(run, "FDD-15.wc_to_revenue")
    assert math.isclose(_value(wc, "ratio"), 260 / 1400), "latest balance against the LTM ending the same day"
    yoy = _one(run, "FDD-15.trade_wc_yoy")
    assert math.isclose(_value(yoy, "change"), 50)


def test_june_fiscal_year_uses_june_year_ends():
    run = _run(_june_deal(), ["healthcare_clinic"])
    wc = _one(run, "FDD-15.trade_wc_change")
    assert math.isclose(_value(wc, "change"), -20)
    rtg = _one(run, "FDD-09.revenue_required_to_go")
    assert math.isclose(_value(rtg, "required_to_go"), 1900)
    assert rtg.result("required_to_go").currency == "EUR"


def test_changed_input_changes_the_insight():
    deal = _rich_deal()
    before = _one(_run(deal), "FDD-02.revenue_change")
    for row in deal.rows:
        if row["concept_id"] == "fin.pl.revenue" and row["period_type"] == "FY" and row["period_end"] == "2024-12-31" and not row["dimensions"] and row["basis"] == "ACTUAL" and row["status"] == "SELECTED":
            row["value"] = 1400.0
    assert check_insights([before], deal.by_id())
    after = _one(_run(deal), "FDD-02.revenue_change")
    assert after.insight_id == before.insight_id
    assert math.isclose(_value(after, "change"), 250)


# ------------------------------------------------------------------ sector packs


def test_sector_pack_recipes_run_only_for_the_deal_pack():
    with_pack = _run(_rich_deal(), ["recurring_collection"])
    without = _run(_rich_deal())
    price = _one(with_pack, "CDD-09.rc_price_vs_model")
    assert math.isclose(_value(price, "realised_price"), 1300 / 1100 / 12)
    assert price.result("realised_price").unit_type == "CURRENCY_PER_UNIT"
    bridge = _one(with_pack, "CDD-02.rc_revenue_per_location")
    assert math.isclose(_value(bridge, "volume_effect") + _value(bridge, "rate_effect"), 150)
    assert not any(item.comparison_id.split(".")[1].startswith("rc_") for item in without.insights + without.not_computable)


def test_healthcare_pack_payer_mix():
    run = _run(_june_deal(), ["healthcare_clinic"])
    exposure = _one(run, "FDD-07.hc_payer_exposure")
    assert math.isclose(_value(exposure, "exposed_revenue"), 0.6 * 3300)
    shift = _one(run, "FDD-07.hc_payer_shift")
    assert math.isclose(_value(shift, "change"), 0.05)


def test_new_sector_is_supported_by_a_pack_file_alone(tmp_path, monkeypatch):
    pack = {
        "pack_id": "vessel_charter",
        "concepts": [{"id": "sec.vc.vessel_days", "unit_type": "COUNT", "period_nature": "duration", "concept_class": "kpi"}],
        "recipes": [
            {
                "id": "CMP-VC-DAY-RATE",
                "kinds": ["comparison", "trend"],
                "inputs": ["revenue_base", "days_base", "revenue_current", "days_current"],
                "outputs": [
                    {"name": "day_rate_current", "expr": "revenue_current / days_current", "unit": "RATE"},
                    {"name": "day_rate_change_pct", "expr": "(revenue_current / days_current) / (revenue_base / days_base) - 1", "unit": "PERCENT"},
                ],
                "note": "Revenue per chartered day against the prior year.",
            }
        ],
        "comparisons": [
            {"schedule_id": "FDD-07", "id": "FDD-07.vc_day_rate", "recipe": "CMP-VC-DAY-RATE", "kind": "trend", "select": "RATIO_FY_LAST_TWO", "concepts": ["fin.pl.revenue", "sec.vc.vessel_days"]},
            {"schedule_id": "CDD-10", "id": "CDD-10.vc_days", "recipe": "CMP-CHANGE", "kind": "trend", "select": "FY_LAST_TWO", "concept": "sec.vc.vessel_days"},
        ],
    }
    (tmp_path / "vessel_charter.json").write_text(json.dumps(pack))
    monkeypatch.setenv(PACK_DIRS_ENV, str(tmp_path))
    assert "vessel_charter" in sector_pack_files()
    assert comparison_config_faults() == []

    deal = _Deal("deal-vessel", "USD")
    for end, revenue, days in (("2023-12-31", 900, 300), ("2024-12-31", 1100, 330)):
        deal.add("fin.pl.revenue", revenue, "FY", end)
        deal.add("sec.vc.vessel_days", days, "FY", end)
    run = _run(deal, ["vessel_charter"])
    rate = _one(run, "FDD-07.vc_day_rate")
    assert math.isclose(_value(rate, "day_rate_change_pct"), (1100 / 330) / (900 / 300) - 1)
    assert math.isclose(_value(_one(run, "CDD-10.vc_days"), "change"), 30)
    assert check_insights(run.insights, deal.rolled_by_id()) == []


def test_monthly_comparisons():
    run = _run(_rich_deal())
    assert math.isclose(_value(_one(run, "FDD-10.revenue_month_yoy"), "change_pct"), 160 / 100 - 1)
    assert math.isclose(_value(_one(run, "FDD-10.revenue_month_change"), "change"), 5)
    seasonality = _one(run, "FDD-10.revenue_seasonality")
    assert math.isclose(_value(seasonality, "change"), 160 - 105)
    assert math.isclose(_value(seasonality, "change_pct"), 55 / 105)


def test_basis_view_and_scenario_comparisons():
    run = _run(_rich_deal())
    assert math.isclose(_value(_one(run, "FDD-03.adjusted_vs_actual"), "change"), 20)
    assert math.isclose(_value(_one(run, "FDD-03.management_vs_diligence"), "difference"), 10)
    assert math.isclose(_value(_one(run, "FDD-03.largest_adjustment"), "largest_share"), 0.75)
    assert math.isclose(_value(_one(run, "FDD-04.downside_case"), "change"), -50)
    assert math.isclose(_value(_one(run, "FDD-05.pro_forma_ebitda"), "change"), 30)
    assert math.isclose(_value(_one(run, "FDD-13.book_vs_lender"), "difference"), 5)
    assert math.isclose(_value(_one(run, "FDD-18.downside_irr"), "change"), 0.15 - 0.22)
    reasons = {item.comparison_id: item.reason_code for item in run.not_computable}
    assert reasons["FDD-04.upside_case"] == "NO_MEMBERS"


def test_tree_drivers_and_largest_child():
    run = _run(_rich_deal())
    investing = _one(run, "FDD-11.investing_drivers")
    assert investing.params == {"weight": -1.0}
    assert math.isclose(_value(investing, "contribution"), -10)
    assert math.isclose(_value(_one(run, "CDD-12.largest_cost_of_sales_line"), "largest_share"), 560 / 780)
    equity = [item for item in run.insights if item.comparison_id == "FDD-16.equity_drivers"]
    assert {round(_value(item, "contribution"), 9) for item in equity} == {50.0}


def test_market_valuation_and_exposure_recipes():
    run = _run(_rich_deal())
    versus = _one(run, "CDD-06.company_vs_market")
    assert math.isclose(_value(versus, "years"), 2)
    assert math.isclose(_value(versus, "outperformance"), _value(versus, "company_cagr") - _value(versus, "market_cagr"))
    implied = _one(run, "FDD-18.implied_ev_ebitda")
    assert math.isclose(_value(implied, "implied"), 2000 / 220)
    assert math.isclose(_value(implied, "gap"), 2000 / 220 - 9.5)
    assert math.isclose(_value(_one(run, "FDD-14.rent_escalation"), "grown"), 82 * 1.03)
    exposure = _one(run, "CDD-08.revenue_at_risk")
    assert math.isclose(_value(exposure, "exposed"), 0.12 * 1300)
    assert math.isclose(_value(exposure, "rest_share"), 0.88)
    assert math.isclose(_value(_one(run, "CDD-08.nps_vs_best_provider"), "change"), 40 - 55)
    assert math.isclose(_value(_one(run, "CDD-07.largest_competitor_trend"), "change"), 0.02)
    assert math.isclose(_value(_one(run, "CDD-04.arpu_to_cac_trend"), "multiple_current"), 55 / 110)


def test_ratio_refuses_incompatible_units_and_keeps_covers():
    from agetic_cdd_api.services_comparisons import ratio_units_compatible

    assert not ratio_units_compatible("CURRENCY_PER_UNIT", "CURRENCY")
    assert ratio_units_compatible("CURRENCY", "CURRENCY")
    assert ratio_units_compatible("CURRENCY", "CURRENCY_PER_UNIT")
    deal = _rich_deal("deal-ratio-units")
    run = _run(deal)
    assert "CDD-04.arpu_to_revenue" not in {item.comparison_id for item in run.insights}
    assert math.isclose(_value(_one(run, "CDD-04.ltv_to_cac"), "ratio"), 600 / 110)
    assert math.isclose(_value(_one(run, "CDD-04.cac_payback"), "ratio"), 110 / 55)
    leverage = _one(run, "FDD-13.leverage")
    assert _value(leverage, "ratio") is not None
    mixed = _Deal("deal-arpu-revenue", "USD")
    mixed.add("kpi.arpu", 50, "FY", "2024-12-31")
    mixed.add("fin.pl.revenue", 1300, "FY", "2024-12-31")
    mixed_run = _run(mixed)
    assert all(item.recipe_id != "CMP-RATIO" or item.comparison_id != "CDD-04.arpu_to_revenue" for item in mixed_run.insights)
    facts = mixed.by_id()
    assert all(
        item.recipe_id != "CMP-RATIO"
        or ratio_units_compatible(
            (facts.get(item.input_fact_ids[0]) or {}).get("unit_type"),
            (facts.get(item.input_fact_ids[1]) or {}).get("unit_type"),
        )
        for item in mixed_run.insights
        if len(item.input_fact_ids) >= 2
    )


def test_config_check_rejects_account_labels_and_figures(tmp_path, monkeypatch):
    pack = {
        "pack_id": "recurring_collection_extra",
        "concepts": [{"id": "sec.rc.extra", "unit_type": "COUNT", "period_nature": "duration"}],
        "recipes": [
            {"id": "CMP-BAD", "kinds": ["comparison"], "inputs": ["a"], "outputs": [{"name": "x", "expr": "a * 1250000", "unit": "INPUT"}]}
        ],
        "comparisons": [
            {"schedule_id": "FDD-07", "id": "FDD-07.bad_label", "recipe": "CMP-CHANGE", "kind": "comparison", "select": "MEMBER_VS_MEMBER", "concept": "fin.pl.revenue", "dimension": "service_line", "members": ["Product revenue", "Service revenue"]},
            {"schedule_id": "FDD-07", "id": "FDD-07.bad_note", "recipe": "CMP-CHANGE", "kind": "trend", "select": "FY_LAST_TWO", "concept": "fin.pl.revenue", "note": "free text"},
            {"schedule_id": "FDD-07", "id": "FDD-07.bad_split", "recipe": "CMP-CONC", "kind": "comparison", "select": "LARGEST_MEMBER_LATEST", "concept": "fin.pl.revenue", "dimension": "facility"},
        ],
    }
    (tmp_path / "extra.json").write_text(json.dumps(pack))
    monkeypatch.setenv(PACK_DIRS_ENV, str(tmp_path))
    faults = "\n".join(comparison_config_faults())
    assert "literal 1250000" in faults
    assert "names an open dimension" in faults
    assert "unexpected keys ['note']" in faults
    assert "fin.pl.revenue is not split by facility" in faults


def test_code_check_rejects_concepts_and_figures(tmp_path):
    module = tmp_path / "recipe_module.py"
    module.write_text("def pick(rows):\n    return [r for r in rows if r['concept_id'] == 'fin.pl.revenue' and r['value'] > 48981390.06]\n")
    script = _check_script()
    found = "\n".join(script._code_faults(module, ["fin", "kpi"], {"fin.pl.revenue"}))
    assert "hard-codes concept 'fin.pl.revenue'" in found
    assert "number 48981390.06" in found


# ------------------------------------------------------------------ databook deals


@pytest.mark.skipif(not _URL, reason="AGETIC_CDD_DATABOOK_DATABASE_URL not set")
def test_databook_deals_cover_every_analysis_schedule():
    from agetic_cdd_api.services_databook_migrate import psql

    result = psql(
        _URL,
        "SELECT coalesce(json_agg(deal_id), '[]'::json)::text FROM (SELECT deal_id FROM fact "
        "WHERE status IN ('SELECTED','DERIVED') GROUP BY deal_id HAVING count(*) >= 50 ORDER BY count(*) DESC LIMIT 6) x;",
    )
    text = result.stdout
    deals = json.loads(text[text.find("["): text.rfind("]") + 1]) if "[" in text else []
    if not deals:
        pytest.skip("no databook deal with facts")
    codes = set(comparison_reason_codes())
    for deal_id in deals:
        from agetic_cdd_api.services_comparisons import with_annual_rollups

        rows = with_annual_rollups(comparison_facts(deal_id))
        run = run_comparisons(deal_id, rows, schedule_ids=ANALYSIS, materiality_threshold=None)
        coverage = run.coverage()
        assert set(ANALYSIS) <= set(coverage), deal_id
        assert all(item["covered"] for item in coverage.values()), deal_id
        assert {item.reason_code for item in run.not_computable} <= codes
        assert check_insights(run.insights, {row["fact_id"]: row for row in rows}) == []
