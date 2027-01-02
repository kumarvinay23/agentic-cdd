"""Remaining printer defects after the fresh-pack failure-fix pass."""

from __future__ import annotations

from pathlib import Path

from docx import Document
from openpyxl import load_workbook
from pptx import Presentation

from agetic_cdd_api.report_builder_base import (
    BuildContext,
    DealProfile,
    bind_report_print_ctx,
    collapse_pipe_cells,
    collapse_restated_label,
    polish_printed_insight,
    recover_truncated_report_text,
)
from agetic_cdd_api.report_cdd_skill import cap_cost_table_rows
from agetic_cdd_api.report_ic_memo import _clean as ic_clean
from agetic_cdd_api.report_market_deck import (
    MarketDeckBuilder,
    _clean as market_clean,
    _deck_line_ok,
    _key_finding_cards,
)
from agetic_cdd_api.report_ops_dashboard import (
    MetricFact,
    OpsDashboardBuilder,
    build_year_metric_grid,
    collapse_source_facts,
    derive_kpi_scorecard,
)
from agetic_cdd_api.report_storyline import default_storyline
from agetic_cdd_api.report_strategy import (
    StrategyReportBuilder,
    _clean_prose,
    printable_person_name,
)
from agetic_cdd_api.services_metric_hygiene import (
    is_cim_runon_paste,
    is_polluted_insight,
    is_register_dump,
    scrub_insight_text,
)


def _profile(slug: str) -> DealProfile:
    return DealProfile(deal_slug=slug, company="Northwind Organics", sector="waste")


def _slide_blob(slide) -> str:
    parts: list[str] = []
    for shape in slide.shapes:
        if shape.has_text_frame:
            parts.append(shape.text_frame.text)
        if getattr(shape, "has_table", False) and shape.has_table:
            parts.extend(cell.text for row in shape.table.rows for cell in row.cells)
    return "\n".join(parts)


def test_recovery_completes_unclosed_decimal_and_because_clause() -> None:
    full_swot = (
        "Demonstrated operating scale across 18,000+ active locations with high "
        "monthly logo retention (0.9812 commercial, 0.9744 residential)."
    )
    cut_swot = (
        "S: Demonstrated operating scale across 18,000+ active locations with high "
        "monthly logo retention (0.9812 commercial, 0."
    )
    full_because = (
        "The cost map is honest about data-room limits. However, because the "
        "financial files in scope are pointer references, reliance stays blocked."
    )
    cut_because = (
        "Blocked workstream: cost_structure — Signing readiness / price lock; "
        "The cost map is honest about data-room limits. However, because · Owner: Deal team"
    )
    ctx = BuildContext(
        deal_slug="remain-recover",
        report_type="market_deck",
        profile=_profile("remain-recover"),
        storyline=default_storyline("market_deck"),
        agent_outputs={
            "swot_analysis": {"spec": {"strengths": [full_swot]}},
            "cost_structure": {"findings": [full_because], "document": full_because},
        },
    )
    bind_report_print_ctx(ctx)
    recovered_swot = recover_truncated_report_text(cut_swot, ctx)
    recovered_because = recover_truncated_report_text(cut_because, ctx)
    recovered_again = recover_truncated_report_text(recovered_because, ctx)
    assert "0.9744 residential" in recovered_swot
    assert not recovered_swot.rstrip().endswith("0.")
    assert "pointer references" in recovered_because
    assert "because · Owner" not in recovered_because
    assert recovered_again.lower().count("however, because") == recovered_because.lower().count(
        "however, because"
    )


def test_print_hygiene_collapses_restatement_pipes_and_cim_paste() -> None:
    restated = (
        "Localized metro brand focus and municipal relationships — "
        "Competitive moat: Localized metro brand focus and municipal relationships."
    )
    piped = (
        "Company: N/A (data room did not provide complete multi-year statements) "
        "| | Basis | June close ARR across active locations"
    )
    marketing = (
        "Metro Region closed-loop composting leader Long-standing recurring "
        "relationships with municipal commercial and residential locations "
        "Multi-dimensional organic growth strategy provides path to a $40 million business"
    )
    assert collapse_restated_label(restated).startswith("Localized metro brand")
    assert "Competitive moat:" not in collapse_restated_label(restated)
    cleaned_pipe = collapse_pipe_cells(piped)
    assert "| |" not in cleaned_pipe
    assert "Basis:" in cleaned_pipe
    countered = collapse_pipe_cells(
        "Metro expansion: evidenced option [growth opportunities] | Counter: earnings reversed."
    )
    assert "| Counter:" not in countered
    assert "Counter: earnings reversed" in countered
    assert is_cim_runon_paste(marketing)
    assert not _deck_line_ok(marketing)
    assert not _deck_line_ok("1 run-category(ies) mapped")
    assert is_register_dump(
        "[Hypothesis] N/A N/A 0 0 Data Warnings Certificate W001 Shares acquired date is missing"
    )


def test_ic_humanizes_sector_slugs_and_pipe_notes() -> None:
    ctx = BuildContext(
        deal_slug="remain-ic",
        report_type="ic_memo",
        profile=_profile("remain-ic"),
        storyline=default_storyline("ic_memo"),
        agent_outputs={},
    )
    bind_report_print_ctx(ctx)
    cleaned = ic_clean(
        "Market: Multi-year CAGR for the metro waste_organics market is N/A "
        "| | Basis | June close ARR across active locations",
        ctx=ctx,
    )
    assert "waste_organics" not in cleaned
    assert "waste organics" in cleaned
    assert "| |" not in cleaned


def test_market_uses_workbook_mix_and_skips_stub_moat_lines(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "agetic_cdd_api.report_market_deck.report_artifact_dir",
        lambda *_a, **_k: tmp_path,
    )
    ctx = BuildContext(
        deal_slug="remain-market",
        report_type="market_deck",
        profile=_profile("remain-market"),
        storyline=default_storyline("market_deck"),
        agent_outputs={
            "swot_analysis": {
                "findings": [
                    "S: Demonstrated operating scale across 18,000+ active locations "
                    "with high monthly logo retention (0.9812 commercial, 0."
                ],
                "spec": {
                    "strengths": [
                        "Demonstrated operating scale across 18,000+ active locations "
                        "with high monthly logo retention (0.9812 commercial, 0.9744 residential)."
                    ]
                },
            },
            "competitive_differentiation": {
                "spec": {
                    "differentiators": [
                        "Localized metro brand focus and municipal relationships"
                    ],
                    "moat_signals": [
                        "Durable advantage is currently unproven on the stored record."
                    ],
                }
            },
            "synergies": {
                "spec": {
                    "synergy_themes": [
                        "Competitive moat: Localized metro brand focus and municipal relationships"
                    ]
                }
            },
            "customer_segmentation": {
                "spec": {
                    "segments": [
                        {"name": "Collection", "share_pct": None, "use_case": "Routes"},
                        {"name": "Processing", "share_pct": None, "use_case": "Sites"},
                    ]
                }
            },
            "company_background": {
                "spec": {
                    "revenue_by_customer_type": [
                        {"label": "Commercial Accounts", "share": "41.0%"},
                        {"label": "Municipal Partners", "share": "37.0%"},
                        {"label": "Residential Subscribers", "share": "22.0%"},
                    ]
                }
            },
            "ip_and_technology": {"findings": ["1 run-category(ies) mapped"]},
            "strategic_direction": {
                "spec": {
                    "investment_drivers": [
                        "Metro Region closed-loop composting leader Long-standing recurring "
                        "relationships with municipal commercial and residential locations "
                        "Multi-dimensional organic growth strategy provides path to a $40 million business"
                    ]
                },
                "findings": [
                    "The municipal contract is the main evidenced growth lever for route density."
                ],
            },
            "market_definition": {
                "spec": {"market_framing": "Commercial kitchens and municipal routes"}
            },
            "market_volume_and_growth": {
                "spec": {
                    "tam": {"value": 820.0, "unit": "USD", "scale": "million"},
                    "growth_notes": [
                        "Company: N/A (complete multi-year statements were not provided) "
                        "| | Basis | June close ARR across active locations"
                    ],
                }
            },
        },
    )
    bind_report_print_ctx(ctx)
    cards = dict(_key_finding_cards(ctx))
    assert "Competitive moat:" not in cards["RELATIVE STRENGTH"]
    assert "closed-loop" not in cards["ENGAGEMENT RATIONALE"].lower()
    MarketDeckBuilder(ctx.deal_slug).export_artifact(ctx)
    blob = "\n".join(
        _slide_blob(slide) for slide in Presentation(str(next(tmp_path.glob("*.pptx")))).slides
    )
    assert "0.9744 residential" in blob
    assert "1 run-category(ies) mapped" not in blob
    assert "41" in blob and "Commercial Accounts" in blob
    assert "| |" not in blob
    cleaned = market_clean(
        "Localized metro brand focus and municipal relationships",
        ctx=ctx,
    )
    assert "Competitive moat:" not in cleaned


def test_strategy_recovers_blocker_and_skips_register_dumps(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "agetic_cdd_api.report_strategy.report_artifact_dir",
        lambda *_a, **_k: tmp_path,
    )
    full_because = (
        "The cost map is honest about data-room limits. However, because the "
        "financial files in scope are pointer references, reliance stays blocked."
    )
    ctx = BuildContext(
        deal_slug="remain-strategy",
        report_type="strategy_report",
        profile=_profile("remain-strategy"),
        storyline=default_storyline("strategy_report"),
        agent_outputs={
            "ic_synthesis": {
                "spec": {
                    "go_no_go": "Proceed with diligence on stated conditions — not invest",
                    "primary_risks": [
                        {
                            "risk": "Blocked workstream: cost_structure",
                            "impact": "Signing readiness / price lock",
                            "mitigation": (
                                "The cost map is honest about data-room limits. "
                                "However, because · Owner: Deal team"
                            ),
                        }
                    ],
                }
            },
            "cost_structure": {"findings": [full_because], "document": full_because},
            "deal_context_and_objectives": {
                "findings": [
                    "The engagement frames a regional organics collector for diligence.",
                    "Placeholder",
                    "[Hypothesis] N/A N/A 0 0 Data Warnings Certificate W001 Shares acquired date is missing",
                ]
            },
            "internal_risk": {
                "spec": {
                    "tech_components": [
                        {
                            "component": "rating Activities Net income (loss)",
                            "maturity_score": 1,
                            "key_risk": "-143869.55 -140597",
                        }
                    ]
                }
            },
            "appendices": {
                "spec": {
                    "insight_snapshot": "Appendices for Northwind Organics.",
                    "claim_register": [
                        {
                            "claim_id": "DCAO-01",
                            "text": "The engagement frames a regional organics collector for diligence.",
                            "source_category": "VDR_PRIMARY",
                            "locator": "proposal.pptx",
                        },
                        {
                            "claim_id": "DCAO-03",
                            "text": (
                                "[Hypothesis] N/A N/A 0 0 Data Warnings Certificate W001 "
                                "Shares acquired date is missing"
                            ),
                            "source_category": "VDR_PRIMARY",
                            "locator": "ledger.xlsx",
                        },
                    ],
                }
            },
            "company_background": {
                "spec": {"legal_name": "Northwind Organics", "insight_snapshot": "Regional collector."}
            },
        },
    )
    bind_report_print_ctx(ctx)
    recovered = _clean_prose(
        "The cost map is honest about data-room limits. However, because · Owner: Deal team",
        ctx=ctx,
    )
    assert "pointer references" in recovered
    StrategyReportBuilder(ctx.deal_slug).export_artifact(ctx)
    doc = Document(str(next(tmp_path.glob("*.docx"))))
    text = "\n".join(p.text for p in doc.paragraphs)
    for table in doc.tables:
        for row in table.rows:
            text += "\n" + " | ".join(cell.text for cell in row.cells)
    assert "because · Owner" not in text
    assert "pointer references" in text
    assert "Data Warnings" not in text
    assert "Placeholder" not in text
    assert "2.2.3 Technology & scalability" not in text
    assert "DCAO-03" not in text


def test_ops_source_data_formats_retention_and_dividend_units(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "agetic_cdd_api.report_ops_dashboard.report_artifact_dir",
        lambda *_a, **_k: tmp_path,
    )
    facts = [
        MetricFact("grr_commercial", "Grr Commercial", 0.98118, year=2025, unit="%", agent_key="databook"),
        MetricFact(
            "total_dividends_paid",
            "Total Dividends Paid",
            812345.67,
            year=2023,
            unit="count",
            agent_key="cash_flow",
        ),
        MetricFact("ebitda_cim_usd", "EBITDA Cim Usd", -744000, year=2023, unit="USD", agent_key="databook"),
    ]
    collapsed = collapse_source_facts(facts)
    by_family = {fact.family: fact for fact in collapsed}
    assert by_family["dividends"].unit == "USD M"
    assert abs(by_family["dividends"].value - 0.812) < 0.01
    assert by_family["cim_ebitda"].unit == "USD M"
    ctx = BuildContext(
        deal_slug="remain-ops",
        report_type="ops_dashboard",
        profile=_profile("remain-ops"),
        storyline=default_storyline("ops_dashboard"),
        agent_outputs={
            "historical_performance": {
                "spec": {
                    "metrics": {
                        "grr_commercial": 0.98118,
                        "total_dividends_paid": 812345.67,
                    }
                }
            }
        },
    )
    # Direct sheet write uses harvested/collapsed facts from generate; unit-test collapse above
    # and format through a generated workbook when facts are harvested from specs.
    OpsDashboardBuilder(ctx.deal_slug).export_artifact(ctx)
    wb = load_workbook(next(tmp_path.glob("*.xlsx")))
    source = wb["Source Data"]
    values = []
    for row in source.iter_rows(min_row=1, max_col=4, values_only=True):
        values.append(row)
    blob = "\n".join(" | ".join("" if cell is None else str(cell) for cell in row) for row in values)
    assert "0.98118" not in blob
    if "Grr" in blob or "grr" in blob.lower():
        assert "%" in blob


def test_cdd_value_chain_caps_overflow_rows() -> None:
    costs = [
        {"name": f"Cost line {idx}", "amount": f"{idx}.00", "share": f"{idx}.0%", "id": f"C{idx}"}
        for idx in range(1, 24)
    ]
    capped = cap_cost_table_rows(costs, limit=9)
    assert len(capped) == 9
    assert capped[0]["share"] == "23.0%"


def test_polish_strips_qc_chrome_not_provided_and_na_hypothesis() -> None:
    cleaned = polish_printed_insight(
        "Metro expansion: evidenced option (Quality PASS · Reliance LIMITED) "
        "[growth_opportunities] | Counter: earnings reversed after the peak."
    )
    assert "Quality PASS" not in cleaned
    assert "growth_opportunities" not in cleaned
    assert "[growth" not in cleaned
    assert "earnings reversed" in cleaned
    assert polish_printed_insight("NOT_PROVIDED") == "Not provided in VDR"
    assert polish_printed_insight("TRADING_COMPS_NOT_PROVIDED") == (
        "Trading comps not provided in VDR"
    )
    rewritten = polish_printed_insight(
        "The n/a (data room did not provide it) market sustains growth"
    )
    assert rewritten.startswith("Market growth is N/A")
    assert "the n/a" not in rewritten.lower()
    restated = collapse_restated_label(
        "Hypothesis: Competitive moat: Localized metro brand focus — "
        "Competitive moat: Localized metro brand focus — "
        "Competitive moat: Localized metro brand focus."
    )
    assert restated.lower().count("localized metro brand focus") == 1
    assert is_polluted_insight(
        "No representation or warranty, express or implied, is or will be made."
    )
    assert "Quality PASS" not in scrub_insight_text(
        "Lever holds (Quality PASS · Reliance LIMITED) pending retention evidence."
    )


def test_strategy_skips_cim_disclaimer_truncated_names_and_zero_counts(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "agetic_cdd_api.report_strategy.report_artifact_dir",
        lambda *_a, **_k: tmp_path,
    )
    ctx = BuildContext(
        deal_slug="remain-strategy-leftover",
        report_type="strategy_report",
        profile=_profile("remain-strategy-leftover"),
        storyline=default_storyline("strategy_report"),
        agent_outputs={
            "strategic_direction": {
                "spec": {
                    "must_be_true": [
                        "No representation or warranty, express or implied, is or will be made.",
                        "Municipal renewal remains on the current contract term.",
                    ],
                    "deal_breaker_risks": [
                        "This memorandum is for distribution only to persons reasonably believed to be sufficiently expert."
                    ],
                    "investment_drivers": ["Regional route density supports unit economics."],
                }
            },
            "management_quality": {
                "spec": {
                    "org_risk_score": 6,
                    "c_suite": [
                        {"name": "Residential de", "role": "CEO", "criticality": 5},
                        {"name": "Alex Rivera", "role": "CEO", "criticality": 5},
                    ],
                }
            },
            "supply_chain_resilience": {
                "spec": {
                    "metrics": {
                        "metric_count": 0,
                        "milestone_count": 0,
                        "supplier_count": 4,
                    }
                },
                "findings": ["Supplier facts reconciled — no term conflicts"],
            },
            "ic_synthesis": {
                "spec": {
                    "insight_snapshot": "Strategy assessment for Northwind Organics.",
                    "investment_pillars": [
                        "Metro expansion: evidenced option (Quality PASS · Reliance LIMITED) [growth_opportunities]"
                    ],
                }
            },
        },
    )
    bind_report_print_ctx(ctx)
    StrategyReportBuilder(ctx.deal_slug).export_artifact(ctx)
    doc = Document(str(next(tmp_path.glob("*.docx"))))
    text = "\n".join(p.text for p in doc.paragraphs)
    for table in doc.tables:
        for row in table.rows:
            text += "\n" + " | ".join(cell.text for cell in row.cells)
    assert "No representation or warranty" not in text
    assert "This memorandum is for distribution only" not in text
    assert "Residential de" not in text
    assert "Alex Rivera" in text
    assert "metric_count" not in text
    assert "Quality PASS" not in text
    assert printable_person_name("Residential de") is None
    assert printable_person_name("Alex Rivera") == "Alex Rivera"


def test_ops_formats_burn_usd_and_inventory_days() -> None:
    facts = [
        MetricFact(
            "avg_monthly_burn",
            "Avg Monthly Burn",
            48123.45,
            year=2026,
            unit="count",
            agent_key="cash_flow",
        ),
        MetricFact(
            "cost_of_sales",
            "Cost of Sales",
            9465.53,
            year=2023,
            unit="USD",
            agent_key="historical_performance",
        ),
        MetricFact(
            "inventory_days",
            "Inventory Days",
            8.9,
            year=2025,
            unit="USD M",
            agent_key="cash_flow",
        ),
        MetricFact(
            "cost_of_sales",
            "Cost of Sales",
            6.019,
            year=2023,
            unit="M",
            agent_key="databook",
        ),
    ]
    collapsed_rows = collapse_source_facts(facts)
    collapsed = { (fact.family, fact.year): fact for fact in collapsed_rows }
    burn = collapsed[("avg_monthly_burn", 2026)]
    cogs = collapsed[("cost_of_sales", 2023)]
    days = collapsed[("inventory_days", 2025)]
    assert burn.unit == "USD M"
    assert abs(burn.value - 0.048) < 0.001
    assert abs(cogs.value - 6.019) < 0.001
    assert days.unit == "Days"
    assert days.value == 8.9
    cogs_rows = [fact for fact in collapsed_rows if fact.family == "cost_of_sales" and fact.year == 2023]
    assert len(cogs_rows) == 1
    assert abs(cogs_rows[0].value - 6.019) < 0.001


def test_ic_polish_humanizes_missing_kpis_and_qc_pillars() -> None:
    ctx = BuildContext(
        deal_slug="remain-ic-leftover",
        report_type="ic_memo",
        profile=_profile("remain-ic-leftover"),
        storyline=default_storyline("ic_memo"),
        agent_outputs={},
    )
    bind_report_print_ctx(ctx)
    assert ic_clean("NOT_PROVIDED", ctx=ctx) == "Not provided in VDR"
    cleaned = ic_clean(
        "Metro expansion: evidenced option (Quality PASS · Reliance LIMITED) "
        "[growth_opportunities] | Counter: earnings reversed after the peak.",
        ctx=ctx,
    )
    assert "Quality PASS" not in cleaned
    assert "growth_opportunities" not in cleaned
    assert "[growth" not in cleaned
    thesis = ic_clean(
        "The n/a (data room did not provide it) market sustains growth "
        "(Quality PASS · Reliance BLOCKED)",
        ctx=ctx,
    )
    assert "the n/a" not in thesis.lower()
    assert "Quality PASS" not in thesis


def test_recovery_completes_period_terminated_and_midword_cuts() -> None:
    full_thesis = (
        "Northwind Organics is a regional collector operating in the metro "
        "with initial expansion into the Northern Beltway. The target is "
        "anchored by a five-year municipal contract covering 8,400 homes."
    )
    cut_into = (
        "Northwind Organics is a regional collector operating in the metro "
        "with initial expansion into."
    )
    cut_covering = (
        "The target is anchored by a five-year municipal contract covering."
    )
    full_pillar = (
        "Growth target to 18,000 homes ($6.2M revenue by 2030) on the contracted book."
    )
    cut_pillar = "Growth target to 18,000 homes ($6.2M."
    full_consent = (
        "Failure to secure written consent from the grant office could trigger "
        "termination of the award."
    )
    cut_consent = "Failure to secure written consent from could trigger termination of the award."
    full_moat = (
        "Vertically integrated organics management combining collection hauling "
        "and localized processing."
    )
    cut_moat = "Vertically integrated organics management combining colle…"
    ctx = BuildContext(
        deal_slug="p0-period-cuts",
        report_type="strategy_report",
        profile=_profile("p0-period-cuts"),
        storyline=default_storyline("strategy_report"),
        agent_outputs={
            "executive_summary": {
                "findings": [full_thesis, full_pillar, full_consent, full_moat],
                "document": " ".join([full_thesis, full_pillar, full_consent, full_moat]),
            }
        },
    )
    bind_report_print_ctx(ctx)
    recovered_into = recover_truncated_report_text(cut_into, ctx)
    recovered_covering = recover_truncated_report_text(cut_covering, ctx)
    recovered_pillar = recover_truncated_report_text(cut_pillar, ctx)
    recovered_consent = recover_truncated_report_text(cut_consent, ctx)
    recovered_moat = recover_truncated_report_text(cut_moat, ctx)
    assert "Northern Beltway" in recovered_into
    assert not recovered_into.rstrip().endswith("into.")
    assert "8,400 homes" in recovered_covering
    assert "$6.2M revenue" in recovered_pillar
    assert "grant office" in recovered_consent
    assert "collection hauling" in recovered_moat
    assert "…" not in recovered_moat
    assert recover_truncated_report_text(recovered_into, ctx) == recovered_into
    cleaned = _clean_prose(cut_moat, ctx=ctx)
    assert "collection hauling" in cleaned
    assert "colle…" not in cleaned
    assert "colle " not in cleaned


def test_ops_prints_share_percents_and_quarantines_off_scale_peers() -> None:
    from agetic_cdd_api.report_ops_dashboard import _canonical_family, _grid_display

    assert _canonical_family("Commercial Share") == "commercial_share"
    assert _canonical_family("Revenue (doubtful)") == "revenue"
    assert _canonical_family("Rev Actual Usd") == "revenue"
    assert _grid_display(0.423, "commercial_share") == "42.3%"
    facts = [
        MetricFact("revenue", "Revenue", 11.74, year=2024, unit="USD M", agent_key="databook"),
        MetricFact("revenue", "Revenue", 13.27, year=2025, unit="USD M", agent_key="databook"),
        MetricFact("yoy_growth", "YoY Growth", 143.39, year=2025, unit="%", agent_key="historical_performance"),
        MetricFact("ebitda", "EBITDA", 0.572, year=2025, unit="USD M", agent_key="databook"),
        MetricFact(
            "ebitda",
            "EBITDA",
            0.098,
            year=2025,
            unit="USD M",
            agent_key="historical_performance",
        ),
        MetricFact(
            "commercial_share",
            "Commercial Share",
            0.423,
            year=2025,
            unit="count",
            agent_key="revenue_quality",
        ),
    ]
    _years, rows = build_year_metric_grid(facts, closed_fy=2025)
    by_label = {label: series for label, series in rows}
    assert "YoY Growth" in by_label
    assert abs(by_label["YoY Growth"][2025] - 13.03) < 0.2
    margin_facts = [
        MetricFact("rev_actual_usd", "Rev Actual Usd", 11.74, year=2024, unit="USD M", agent_key="databook"),
        MetricFact("rev_actual_usd", "Rev Actual Usd", 13.27, year=2025, unit="USD M", agent_key="databook"),
        MetricFact("ebitda", "EBITDA", 1.115, year=2024, unit="USD M", agent_key="databook"),
        MetricFact("ebitda", "EBITDA", 0.572, year=2025, unit="USD M", agent_key="databook"),
    ]
    _years, margin_rows = build_year_metric_grid(margin_facts, closed_fy=2025)
    margin_by_label = {label: series for label, series in margin_rows}
    assert "EBITDA Margin" in margin_by_label
    assert abs(margin_by_label["EBITDA Margin"][2024] - (1.115 / 11.74 * 100)) < 0.2
    assert abs(margin_by_label["EBITDA Margin"][2025] - (0.572 / 13.27 * 100)) < 0.2
    assert 143.39 not in by_label["YoY Growth"].values()
    collapsed = collapse_source_facts(facts)
    ebitda_peers = [
        fact for fact in collapsed if fact.family == "ebitda" and fact.year == 2025
    ]
    assert all(abs(fact.value - 0.098) > 1e-9 for fact in ebitda_peers)
    share = next(fact for fact in collapsed if "share" in fact.family)
    assert share.unit == "%"


def test_p1_humanizes_status_tokens_kpis_and_bracket_tags() -> None:
    from agetic_cdd_api.report_market_deck import humanize_spec_labels
    from agetic_cdd_api.report_ops_dashboard import humanize_kpi_status
    from agetic_cdd_api.report_strategy import format_cost_metric_value

    assert polish_printed_insight("PRECEDENT_TRANSACTIONS_NOT_PROVIDED") == (
        "Precedent transactions not provided in VDR"
    )
    assert "DCF_GATED" not in polish_printed_insight(
        "DCF_GATED_INCOMPLETE_CASH_FLOW_BRIDGE"
    )
    assert "incomplete cash flow bridge" in polish_printed_insight(
        "DCF_GATED_INCOMPLETE_CASH_FLOW_BRIDGE"
    ).lower()
    assert humanize_kpi_status("missing from vdr") == "Not provided in VDR"
    tagged = humanize_spec_labels(
        "Municipal contract is the evidenced growth option [growth_opportunities]"
    )
    assert "[growth" not in tagged
    assert "growth_opportunities" not in tagged
    assert "Municipal contract is the evidenced growth option" in tagged
    assert "[bu]" not in humanize_spec_labels("Mandate threshold is one ton [bu].")
    assert "DOC: [1]" in humanize_spec_labels("Cited from the teaser (DOC: [1]).")
    assert format_cost_metric_value("ttm_revenue_usd", 2500000.0) == "USD 2.5M"
    assert format_cost_metric_value("revenue_per_location_usd", 540.0) == "USD 540"
    assert format_cost_metric_value("active_locations_count", 25000.0) == "25,000"


def test_p1_cdd_clean_recovers_remaining_ellipsis() -> None:
    from agetic_cdd_api.report_cdd_deck_v4 import _clean as cdd_clean
    from agetic_cdd_api.services_exhibit_bind import cdd_scope

    full = (
        "Anchored by a five-year municipal contract driving revenue growth "
        "toward USD 12.4M by 2030."
    )
    ctx = BuildContext(
        deal_slug="p1-cdd-recover",
        report_type="cdd_deck",
        profile=_profile("p1-cdd-recover"),
        storyline=default_storyline("cdd_deck"),
        agent_outputs={
            "competitive_differentiation": {
                "findings": [full],
                "spec": {"differentiators": [{"claim": full, "evidence": "Contract on file"}]},
            }
        },
    )
    bind_report_print_ctx(ctx)
    recovered = cdd_clean(
        "Anchored by a five-year municipal contract driving revenue growth toward USD 12.4M by…"
    )
    assert "2030" in recovered
    assert "…" not in recovered
    payload = {
        "title": {"text": "Revenue compounding at 18.0% a year — from 4.2 to 6.1"},
        "elements": {
            "chart": {
                "type": "chart",
                "categories": ["GRR", "NRR"],
                "values": [91.0, 104.0],
                "title": "Retention %",
            }
        },
    }
    assert "retention" in cdd_scope(payload).subjects


def test_recovery_completes_unit_and_through_cuts() -> None:
    full_pillar = (
        "Management targets margin expansion by bringing the 12,000 ton/yr "
        "processing facility online in 2028."
    )
    cut_pillar = "Management targets margin expansion by bringing the 12,000 ton/yr."
    full_structure = (
        "Require covenants guaranteeing compliance with grant rules "
        "(Form A, 2 CFR Part 200) through April 2029."
    )
    cut_structure = (
        "Require covenants guaranteeing compliance with grant rules "
        "(Form A, 2 CFR Part 200) through."
    )
    ctx = BuildContext(
        deal_slug="remain-unit-cuts",
        report_type="strategy_report",
        profile=_profile("remain-unit-cuts"),
        storyline=default_storyline("strategy_report"),
        agent_outputs={
            "executive_summary": {
                "findings": [full_pillar, full_structure],
                "document": f"{full_pillar} {full_structure}",
            }
        },
    )
    bind_report_print_ctx(ctx)
    recovered_pillar = recover_truncated_report_text(cut_pillar, ctx)
    recovered_structure = recover_truncated_report_text(cut_structure, ctx)
    assert "processing facility online in 2028" in recovered_pillar
    assert not recovered_pillar.rstrip().endswith("ton/yr.")
    assert "April 2029" in recovered_structure
    assert not recovered_structure.rstrip().endswith("through.")


def test_polish_strips_test_pass_and_empty_parentheses() -> None:
    assert polish_printed_insight("Test PASS: Five-year municipal contract") == (
        "Five-year municipal contract"
    )
    assert "( )" not in polish_printed_insight(
        "Customers across the metro ( ). Historical revenue grew."
    )


def test_ops_source_drops_false_yoy_and_prints_cash_and_total_revenue() -> None:
    from agetic_cdd_api.report_ops_dashboard import (
        _canonical_family,
        cash_liquidity_print_rows,
        revenue_ebitda_summary_rows,
    )

    assert _canonical_family("Total Revenue") == "revenue"
    facts = [
        MetricFact("revenue", "Revenue", 8.2, year=2024, unit="USD M", agent_key="databook"),
        MetricFact("revenue", "Revenue", 9.1, year=2025, unit="USD M", agent_key="databook"),
        MetricFact("revenue", "Revenue", 0.0, year=2024, unit="USD M", agent_key="historical_performance"),
        MetricFact("total_revenue", "Total Revenue", 8_200_000.0, year=2024, unit="count", agent_key="historical_performance"),
        MetricFact("yoy_growth", "YoY Growth", -100.0, year=2024, unit="%", agent_key="historical_performance"),
        MetricFact("yoy_growth", "YoY Growth", 10.98, year=2025, unit="%", agent_key="historical_performance"),
        MetricFact("cash", "Cash", 2.4, year=2025, unit="USD M", agent_key="databook"),
    ]
    collapsed = collapse_source_facts(facts)
    yoy_vals = [fact.value for fact in collapsed if fact.family == "yoy_growth" and fact.year == 2024]
    assert -100.0 not in yoy_vals
    revenue_2024 = [fact.value for fact in collapsed if fact.family == "revenue" and fact.year == 2024]
    assert 0.0 not in revenue_2024
    assert any(abs(value - 8.2) < 0.05 for value in revenue_2024)
    rows, _note = revenue_ebitda_summary_rows(
        pl_lines=[
            {
                "line_item": "Revenue",
                "fy2025_value": None,
                "fy_status": {"2025": "doubtful"},
                "doubtful_years": [2025],
            },
            {"line_item": "EBITDA", "fy2025_value": 0.41, "fy_status": {"2025": "proven"}},
        ],
        fy_cols=[(2025, "fy2025_value")],
        grid_by_family={"total_revenue": {2025: 9_100_000.0}, "ebitda": {2025: 0.41}},
        closed_fy=2025,
    )
    assert str(rows[0][1]) != "-"
    cash_rows = cash_liquidity_print_rows(
        {
            "closing_cash": 118_000.0,
            "closing_cash_dec_2025": 2_400_000.0,
            "closing_cash_dec_2024": 3_100_000.0,
            "runway_months": 18.5,
            "ebitda": 0.41,
        }
    )
    labels = [label for label, _shown in cash_rows]
    shown = {label: value for label, value in cash_rows}
    assert any("Cash" in label for label in labels)
    assert any("2025" in label for label in labels)
    assert any("2024" in label for label in labels)
    assert "Closing Cash" not in shown
    assert all("Ebitda" not in label and "EBITDA" not in label for label in labels)
    assert cash_rows


def test_ic_hides_zero_valuation_placeholders() -> None:
    from agetic_cdd_api.report_ic_memo import (
        _football_ev,
        _valuation_figure_present,
    )

    assert not _valuation_figure_present(0.0)
    assert not _valuation_figure_present(0)
    assert _valuation_figure_present(1.4)
    assert _football_ev({"enterprise_value_usd_b": 0.0}) is None
    assert _football_ev(
        {"enterprise_value_usd_b_low": 0.0, "enterprise_value_usd_b_high": 0.0}
    ) is None
    from agetic_cdd_api.report_ic_memo import _zero_valuation_finding

    assert _zero_valuation_finding("DCF EV USD 0B")
    assert _zero_valuation_finding("DCF base INR 0.0/share")
    assert not _zero_valuation_finding("DCF valuation is withheld until the cash-flow bridge is loaded.")


def test_market_rewrites_stale_swot_mix_from_loaded_shares() -> None:
    from agetic_cdd_api.report_market_deck import rewrite_swot_mix_line

    ctx = BuildContext(
        deal_slug="remain-mix",
        report_type="market_deck",
        profile=_profile("remain-mix"),
        storyline=default_storyline("market_deck"),
        agent_outputs={
            "company_background": {
                "spec": {
                    "revenue_by_customer_type": [
                        {"label": "Commercial", "share_pct": 41.0},
                        {"label": "Municipal", "share_pct": 37.0},
                        {"label": "Residential", "share_pct": 22.0},
                    ]
                }
            },
            "customer_segmentation": {
                "spec": {
                    "segments": [
                        {"name": "Commercial hauling", "share_pct": 40.0},
                        {"name": "Municipal programs", "share_pct": 35.0},
                        {"name": "Product sales", "share_pct": 8.0},
                    ]
                }
            },
        },
    )
    rewritten = rewrite_swot_mix_line(
        "Diversified revenue streams spanning commercial hauling (40.0%), "
        "municipal programs (35.0%), and product sales (8.0%).",
        ctx,
    )
    assert "41.0%" in rewritten
    assert "37.0%" in rewritten
    assert "8.0%" not in rewritten
    assert "product sales" not in rewritten.lower()


def test_market_names_missing_cagr_when_source_has_no_cagr() -> None:
    from agetic_cdd_api.services_pack_basis import MISSING_CAGR_LABEL

    ctx = BuildContext(
        deal_slug="remain-cagr",
        report_type="market_deck",
        profile=_profile("remain-cagr"),
        storyline=default_storyline("market_deck"),
        agent_outputs={"market_volume_and_growth": {"spec": {"cagr_pct": []}}},
    )
    bind_report_print_ctx(ctx)
    cleaned = market_clean("Plan path cites 18.4% CAGR through 2030", ctx=ctx)
    assert cleaned == MISSING_CAGR_LABEL


def test_ops_scorecard_prints_one_revenue_growth_row() -> None:
    facts = [
        MetricFact("revenue", "Revenue", 10.0, year=2024, unit="USD M", agent_key="databook"),
        MetricFact("revenue", "Revenue", 12.0, year=2025, unit="USD M", agent_key="databook"),
        MetricFact("ebitda", "EBITDA", 1.115, year=2024, unit="USD M", agent_key="databook"),
        MetricFact("ebitda", "EBITDA", 0.572, year=2025, unit="USD M", agent_key="databook"),
    ]
    rows = derive_kpi_scorecard(facts, [], closed_fy=2025)
    growth_rows = [row for row in rows if "revenue growth" in row.name.lower()]
    assert len(growth_rows) == 1
    margin = next(row for row in rows if row.name == "EBITDA Margin")
    assert "4.77%" in str(margin.latest)


def test_strategy_rewrites_fy_ebitda_onto_labelled_view(monkeypatch) -> None:
    monkeypatch.setattr(
        "agetic_cdd_api.services_pack_basis.labelled_fy_ebitda_views",
        lambda _slug: {2025: ("reported", 561_000.0, "USD")},
    )
    ctx = BuildContext(
        deal_slug="remain-ebitda",
        report_type="strategy_report",
        profile=_profile("remain-ebitda"),
        storyline=default_storyline("strategy_report"),
        agent_outputs={},
    )
    bind_report_print_ctx(ctx)
    cleaned = _clean_prose("FY25 EBITDA -$0.722M against closing cash.", ctx=ctx)
    assert "-0.722" not in cleaned
    assert "0.561" in cleaned
    assert "reported view" in cleaned


def test_retention_exhibit_scope_names_retention() -> None:
    from agetic_cdd_api.services_exhibit_bind import cdd_scope

    payload = {
        "elements": {
            "chart": {
                "type": "chart",
                "series": [
                    {"name": "base", "values": [0.0, 4.2, 0.0]},
                    {"name": "Subscriber retention", "values": [97.9, 93.1, 89.0]},
                ],
            }
        },
    }
    assert "retention" in cdd_scope(payload).subjects
