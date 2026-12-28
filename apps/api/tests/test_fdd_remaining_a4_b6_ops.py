"""Remaining Fail / Miss / Partial: A4 sensitivity label, B6 ADJ-06/07, Ops hygiene."""

from __future__ import annotations

from types import SimpleNamespace

from agetic_cdd_api.fdd_schemas import (
    AdjustmentRow,
    QoeBaselinePeriod,
    QoeWorkbookDoc,
)
from agetic_cdd_api.report_ops_dashboard import (
    _canonical_family,
    _format_display,
    derive_kpi_scorecard,
)
from agetic_cdd_api.services_fdd_chapters import plan_qoe
from agetic_cdd_api.services_fdd_qoe import (
    _refresh_library_candidates,
    recompute_qoe,
)
from agetic_cdd_api.services_fdd_trading import (
    TradingPack,
    _apply_concentration_from_extract,
    concentration_rows,
)
from agetic_cdd_api.services_metric_hygiene import millions_like


def test_a4_sensitivity_label_rewritten_on_recompute() -> None:
    period = "FY2025"
    register = [
        AdjustmentRow(
            adjustment_id="S-02",
            event_key="sensitivity:cost-stepups-oneoff:2025",
            period=period,
            label="Upside: cost step-ups treated as one-off",
            category="sensitivity",
            proposed_by="diligence",
            diligence_amount=0.294,
            amount=0.294,
            treatment="sensitivity",
            evidence_status="pending",
        )
    ]
    doc = QoeWorkbookDoc(
        run_id="r1",
        deal_slug="t",
        updated_at="",
        scale="M",
        period=period,
        baseline=[
            QoeBaselinePeriod(
                period=period,
                management_reported_ebitda=0.561,
                diligence_reported_ebitda=0.561,
                revenue=13.412,
            )
        ],
        candidates=list(register),
        register_rows=list(register),
    )
    out = recompute_qoe(doc)
    labs = [s.label for s in (out.sensitivities or [])]
    assert labs
    assert not any("one-off" in (l or "").lower() for l in labs)
    assert any("add-back" in (l or "").lower() for l in labs)


def test_a4_plan_qoe_sanitizes_stale_sensitivity_label() -> None:
    """Render path must rewrite even if persisted sensitivities still carry free text."""
    period = "FY2025"
    qoe = SimpleNamespace(
        period=period,
        adjusted_ebitda_diligence=0.561,
        adjusted_ebitda_management=0.572,
        sensitivity_low=0.418,
        sensitivity_high=0.855,
        sensitivities=[
            SimpleNamespace(
                sensitivity_id="S-02",
                label="Upside: cost step-ups treated as one-off",
                amount=0.294,
                direction="upside",
            )
        ],
        bridge=[],
        register_rows=[],
        candidates=[],
        cim_ebitda=0.565,
        cim_revenue=13.282,
        accounts_revenue=13.412,
    )
    store = SimpleNamespace(deal_slug="t", exhibits=[])
    slides = plan_qoe(store=store, commentary=None, qoe=qoe, requests=[])
    sens = next((s for s in slides if getattr(s, "slide_id", "") == "ch_qoe_sens"), None)
    assert sens is not None
    blob = " ".join(" | ".join(r) for r in (sens.table.rows if sens.table else []))
    assert "one-off" not in blob.lower()
    assert "add-back" in blob.lower()


def test_b6_refresh_merges_missing_adj06_07(monkeypatch) -> None:
    period = "FY2025"
    existing = QoeWorkbookDoc(
        run_id="r1",
        deal_slug="t",
        updated_at="",
        scale="M",
        period=period,
        baseline=[
            QoeBaselinePeriod(
                period=period,
                management_reported_ebitda=0.561,
                diligence_reported_ebitda=0.561,
                revenue=13.412,
            )
        ],
        register_rows=[
            AdjustmentRow(
                adjustment_id="ADJ-01",
                event_key="bad-debt:2025",
                period=period,
                label="Bad debt reverse",
                category="normalisation",
                proposed_by="diligence",
                diligence_amount=-0.011,
                amount=-0.011,
                treatment="accept",
                evidence_status="supported",
            )
        ],
        candidates=[],
    )

    def _fake_propose(*_a, **_k):
        return (
            [
                AdjustmentRow(
                    adjustment_id="ADJ-01",
                    event_key="bad-debt:2025",
                    period=period,
                    label="Bad debt reverse",
                    category="normalisation",
                    proposed_by="diligence",
                    diligence_amount=-0.011,
                    amount=-0.011,
                    treatment="accept",
                    evidence_status="supported",
                ),
                AdjustmentRow(
                    adjustment_id="ADJ-06",
                    event_key="grant-service-income:2025",
                    period=period,
                    label="Grant / service income trace",
                    category="non_recurring",
                    proposed_by="diligence",
                    diligence_amount=0.0,
                    amount=0.0,
                    treatment="pending",
                    evidence_status="pending",
                ),
                AdjustmentRow(
                    adjustment_id="ADJ-07",
                    event_key="accrual-movements:2025",
                    period=period,
                    label="Accrual movements (payroll / expenses)",
                    category="normalisation",
                    proposed_by="diligence",
                    diligence_amount=0.0,
                    amount=0.0,
                    treatment="pending",
                    evidence_status="pending",
                ),
                AdjustmentRow(
                    adjustment_id="S-02",
                    event_key="sensitivity:cost-stepups-oneoff:2025",
                    period=period,
                    label="Upside: professional fees 0.1858 + business development 0.108 added back",
                    category="sensitivity",
                    proposed_by="diligence",
                    diligence_amount=0.294,
                    amount=0.294,
                    treatment="sensitivity",
                    evidence_status="pending",
                ),
            ],
            {},
            [],
        )

    monkeypatch.setattr(
        "agetic_cdd_api.services_fdd_qoe.propose_register_from_extract",
        _fake_propose,
    )
    out = _refresh_library_candidates(existing, deal_slug="t")
    ids = {r.adjustment_id for r in out.register_rows}
    assert "ADJ-06" in ids
    assert "ADJ-07" in ids


def test_ops_scorecard_formats_ebitda_and_gm() -> None:
    from agetic_cdd_api.report_ops_dashboard import MetricFact

    facts = [
        MetricFact("revenue", "Revenue", 13.412, year=2025, unit="USD M", agent_key="databook"),
        MetricFact("revenue", "Revenue", 11.869, year=2024, unit="USD M", agent_key="databook"),
        MetricFact("ebitda", "EBITDA", 0.571761, year=2025, unit="USD M", agent_key="databook"),
        MetricFact("gross_margin", "GM", 0.304388, year=2025, unit="%", agent_key="databook"),
    ]
    kpis = derive_kpi_scorecard(facts, [])
    by_name = {k.name: str(k.latest) for k in kpis}
    assert "0.571761" not in by_name.get("EBITDA", "")
    assert "30.4388" not in by_name.get("Gross Margin", "")
    assert "30.4%" in by_name.get("Gross Margin", "") or "30.4" in by_name.get("Gross Margin", "")


def test_ops_closing_cash_family_and_quarantine() -> None:
    assert _canonical_family("Closing Cash") == "cash"
    assert not millions_like(116878, family="cash", unit="USD M")
    assert millions_like(2.668, family="cash", unit="USD M")
    assert _format_display(0.571761, "USD M", "ebitda") == "0.572"


def test_a10_dedupes_muni_accounts_for_share() -> None:
    pack = TradingPack(deal_slug="t", scale="M", years=(2025,))
    pack.fy = {"Municipal": {2025: 4.794}, "Revenue": {2025: 13.412}}
    pack.revenue_fy = {2025: 13.412}
    rows = [
        SimpleNamespace(
            caption="Municipal Account 01",
            fiscal_year=2025,
            value=3.0777,
            scale="M",
            source="CC_Investor_Workbook_EXTERNAL.xlsx",
        ),
        SimpleNamespace(
            caption="Municipal Account 02",
            fiscal_year=2025,
            value=0.90,
            scale="M",
            source="CC_Investor_Workbook_EXTERNAL.xlsx",
        ),
        SimpleNamespace(
            caption="Municipal Account 03",
            fiscal_year=2025,
            value=0.8911,
            scale="M",
            source="CC_Investor_Workbook_EXTERNAL.xlsx",
        ),
        # Duplicate MA peer that would push share to ~62% if double-counted.
        SimpleNamespace(
            caption="Municipal Account 01",
            fiscal_year=2025,
            value=3.078,
            scale="M",
            source="Compost Crew Monthly Financials.xlsx",
        ),
    ]
    _apply_concentration_from_extract(pack, rows, year=2025, scale="M")
    assert pack.muni_billings_total is not None
    assert abs(pack.muni_billings_total - 4.8688) < 0.01
    conc = concentration_rows(pack, year=2025)
    share = next(
        v
        for lab, v, _k in conc
        if "share of municipal billings" in lab.lower() and "five" not in lab.lower()
    )
    assert abs(float(share) - 63.2) < 0.3
