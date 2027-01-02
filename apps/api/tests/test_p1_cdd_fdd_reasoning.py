"""P1 — CDD and FDD reasoning: fallback, asks, titles, cause, so-what, review."""

from __future__ import annotations

import test_comparisons_rl2 as rl2
from agetic_cdd_api.fdd_schemas import Finding, FindingSeverity, RequestListDoc, RequestListItem, SlideSpec, SlideTable
from agetic_cdd_api.services_composer import apply_to_cdd_pages, compose_deal, composer_policy
from agetic_cdd_api.services_exhibit_bind import cdd_scope, display_member, fdd_scope, insight_fits
from agetic_cdd_api.services_fdd_chapters import plan_qoe
from agetic_cdd_api.services_fdd_register import attach_cdd_asks, attach_fdd_asks
from agetic_cdd_api.services_review import review_cdd_pages
from agetic_cdd_api.services_schedule_fallback import fallback_page, schedule_for_page


def _facts_ready_for_cdd01() -> list[dict]:
    return [
        {"concept_id": "fin.pl.revenue", "value": 1, "fact_id": "f1", "period_end": "2025-12-31"},
        {"concept_id": "fin.pl.gross_profit", "value": 1, "fact_id": "f2", "period_end": "2025-12-31"},
        {"concept_id": "fin.pl.ebitda", "value": 1, "fact_id": "f3", "period_end": "2025-12-31"},
        {"concept_id": "ops.fte", "value": 1, "fact_id": "f4", "period_end": "2025-12-31"},
        {"concept_id": "ops.sites", "value": 1, "fact_id": "f5", "period_end": "2025-12-31"},
        {"concept_id": "drv.gross_margin_pct", "value": 0.4, "fact_id": "f6", "period_end": "2025-12-31"},
        {"concept_id": "drv.ebitda_margin_pct", "value": 0.1, "fact_id": "f7", "period_end": "2025-12-31"},
    ]


def test_unmapped_highlights_page_does_not_take_the_cdd02_fallback():
    facts = _facts_ready_for_cdd01() + [
        {"concept_id": "drv.revenue_growth_pct", "value": 0.1, "fact_id": "f8", "period_end": "2025-12-31"},
        {"concept_id": "drv.revenue_cagr", "value": 0.2, "fact_id": "f9", "period_end": "2025-12-31"},
    ]
    assert schedule_for_page("S024_h1_other_highlight", "highlights") is None
    assert fallback_page("deal", "S024_h1_other_highlight", section="highlights", facts=facts) is None
    mapped = fallback_page("deal", "S023_h1_growth_drivers", section="highlights", facts=facts)
    assert mapped is not None
    assert mapped["fallback"]["schedule_id"] == "CDD-02"
    split_facts = facts + [
        {"concept_id": "fin.pl.revenue", "value": 163366.48, "fact_id": "split", "period_end": "2025-12-31", "dimensions": {"service_line": "Residential"}, "basis": "ACTUAL"},
        {"concept_id": "fin.pl.revenue", "value": 13411505.67, "fact_id": "total", "period_end": "2025-12-31", "dimensions": {}, "basis": "ACTUAL"},
        {"concept_id": "drv.revenue_growth_pct", "value": 0.13, "fact_id": "g", "period_end": "2025-12-31", "dimensions": {}, "basis": "ACTUAL"},
        {"concept_id": "drv.revenue_cagr", "value": 0.33, "fact_id": "c", "period_end": "2025-12-31", "dimensions": {}, "basis": "ACTUAL"},
    ]
    total_page = fallback_page("deal", "S023_h1_growth_drivers", section="highlights", facts=split_facts)
    assert total_page is not None
    revenue_row = next(row for row in total_page["elements"]["left"]["rows"] if "13,411,505" in row[1] or "13411505" in row[1].replace(",", ""))
    assert revenue_row[0]
    assert "fin.pl.revenue" not in revenue_row[0]
    assert "growth drivers" in mapped["title"]["text"].lower()
    assert "Revenue build by segment" not in mapped["title"]["text"]
    assert mapped["elements"]["right"]["type"] == "bullets"


def test_ask_matching_ignores_a_detail_only_overlap():
    from agetic_cdd_api.services_fdd_register import best_request_for_topic, page_topic_tokens

    topic = page_topic_tokens(
        "S073_l1_new_customers",
        schedule_ids=["CDD-04"],
        title="Commercial new logos were 81 and churned logos were 48",
    )
    items = [
        RequestListItem(
            request_id="div",
            display_id="R04",
            title="Confirm Series preferred dividend policy, arrears, and settlement path",
            detail="Accrued dividends are debt-like for value",
        ),
        RequestListItem(
            request_id="logo",
            display_id="R21",
            title="Explain new logos, churned logos and customer additions",
        ),
    ]
    chosen = best_request_for_topic(items, topic, set())
    assert chosen is not None and chosen.display_id == "R21"


def test_downturn_page_does_not_receive_a_cap_table_request():
    slides = {
        "S048_downturn_resilience": {
            "title": {"text": "Downturn resilience"},
            "elements": {"left": {"type": "bullets", "items": []}},
        }
    }
    requests = [
        RequestListItem(request_id="cap", display_id="R09", title="Provide executed preferred charter and current cap table"),
        RequestListItem(request_id="down", display_id="R20", title="Explain downturn resilience and demand cyclicality"),
    ]
    attach_cdd_asks(slides, deal_slug="deal", requests=requests)
    blob = str(slides["S048_downturn_resilience"])
    assert "R20" in blob or "downturn" in blob.lower()
    assert "cap table" not in blob.lower()


def _insight(recipe, concept, period_end, period_type="FY"):
    from types import SimpleNamespace

    return SimpleNamespace(recipe_id=recipe, input_fact_ids=["f1", "f2"]), {
        "f1": {"concept_id": concept, "period_end": period_end, "period_type": period_type, "fiscal_year": int(period_end[:4])},
        "f2": {"concept_id": concept, "period_end": period_end, "period_type": period_type, "fiscal_year": int(period_end[:4])},
    }


def test_only_insights_about_the_exhibit_subject_and_period_are_eligible():
    retention = cdd_scope({
        "elements": {"chart": {"type": "chart", "categories": ["GRR", "NRR"], "title": "Retention %"}},
    })
    revenue, facts = _insight("CMP-CHANGE", "fin.pl.revenue", "2025-12-31")
    kept, kept_facts = _insight("CMP-CHANGE", "kpi.nrr_pct", "2025-12-31")
    assert "retention" in retention.subjects
    assert not insight_fits(revenue, facts, retention)
    assert insight_fits(kept, kept_facts, retention)
    fy = cdd_scope({"elements": {"chart": {"type": "chart", "categories": ["FY2024", "FY2025"], "series": [{"name": "Revenue"}]}}})
    ytd, ytd_facts = _insight("CMP-CHANGE", "fin.pl.revenue", "2026-07-31", "YTD")
    assert not insight_fits(ytd, ytd_facts, fy)
    logos = cdd_scope({"elements": {"chart": {"type": "chart", "series": [{"name": "New logos"}, {"name": "Churned logos"}]}}})
    assert "customers" in logos.subjects or "retention" in logos.subjects
    assert not insight_fits(revenue, facts, logos)
    market = cdd_scope({"heads": {"chart_head": "TAM by segment, walked down to SAM"}}, "S037_tam_walkdown")
    assert "market" in cdd_scope({}, "S037_tam_walkdown").subjects
    price, price_facts = _insight("CMP-UNIT-RATE", "mkt.price_driver", "2026-07-31", "POINT")
    tam, tam_facts = _insight("CMP-SHARE", "mkt.tam", "2026-07-31", "POINT")
    assert "market" in market.subjects
    assert not insight_fits(price, price_facts, market)
    assert insight_fits(tam, tam_facts, market)
    sized = cdd_scope({
        "subtitle": "TAM, SAM and SOM from the market-volume module. Price drivers sit beside the served market.",
        "elements": {
            "right": {
                "type": "bullets",
                "items": [
                    {"text": "Model price USD 25.00 per month"},
                    {"text": "Billed price USD 29.19 per month"},
                ],
            }
        },
    }, "S021_h1_market_size")
    assert "pricing" in sized.subjects
    assert insight_fits(price, price_facts, sized)
    tam_facts_live = [
        {"concept_id": "mkt.tam", "value": 1_234_567_890.0, "fact_id": "tam", "period_end": "2026-07-31", "unit_type": "CURRENCY", "currency": "USD"},
        {"concept_id": "mkt.sam", "value": 370_370_367.0, "fact_id": "sam", "period_end": "2026-07-31", "unit_type": "CURRENCY", "currency": "USD"},
        {"concept_id": "mkt.som", "value": 111_111_110.1, "fact_id": "som", "period_end": "2026-07-31", "unit_type": "CURRENCY", "currency": "USD"},
        {"concept_id": "mkt.volume_driver", "value": 2000, "fact_id": "vol", "period_end": "2026-07-31", "unit_type": "COUNT"},
        {"concept_id": "mkt.price_driver", "value": 24.0, "fact_id": "price", "period_end": "2026-07-31", "unit_type": "CURRENCY", "currency": "USD"},
        {"concept_id": "mkt.participation_pct", "value": 0.3, "fact_id": "part", "period_end": "2026-07-31", "unit_type": "PERCENT"},
        {"concept_id": "mkt.market_share_pct", "value": 0.3, "fact_id": "share", "period_end": "2026-07-31", "unit_type": "PERCENT"},
    ]
    walkdown = fallback_page("deal", "S037_tam_walkdown", facts=tam_facts_live)
    assert walkdown is not None
    chart = walkdown["elements"]["chart"]
    assert 1_234_567_890.0 in chart["series"][0]["values"]
    assert "Market price driver" not in chart["categories"]
    assert "Total addressable market" in " ".join(chart["categories"])
    from agetic_cdd_api.services_exhibit_bind import exhibit_has

    assert exhibit_has(1_234_567_890.0, chart["series"][0]["values"])
    scope = cdd_scope(walkdown, "S037_tam_walkdown")
    assert "pricing" not in scope.subjects
    cause, cause_facts = _insight("CMP-CHANGE", "mkt.tam", "2026-07-31", "POINT")
    cause_facts["f1"]["value"] = 1_234_567_890.0
    cause_facts["f2"] = {"concept_id": "mkt.tam", "value": 1_800_000_000.0, "period_end": "2026-07-31", "period_type": "POINT"}
    assert insight_fits(cause, cause_facts, scope)
    cost_facts = [
        {"concept_id": "fin.pl.cost_of_sales", "value": 9_000_000.0, "fact_id": "cos", "period_end": "2025-12-31", "unit_type": "CURRENCY", "currency": "USD"},
        {"concept_id": "fin.pl.opex", "value": 3_000_000.0, "fact_id": "opex", "period_end": "2025-12-31", "unit_type": "CURRENCY", "currency": "USD"},
        {"concept_id": "fin.pl.cos.labour", "value": 4_400_000.0, "fact_id": "labour", "period_end": "2025-12-31", "unit_type": "CURRENCY", "currency": "USD"},
    ]
    roadmap = fallback_page("deal", "S017_roadmap", facts=cost_facts)
    assert roadmap is not None
    from agetic_cdd_api.services_composer import _numbers

    assert exhibit_has(4_400_000.0, _numbers(roadmap["elements"]["flow"]))


def test_insight_must_print_a_figure_the_exhibit_shows():
    from types import SimpleNamespace

    from agetic_cdd_api.services_exhibit_bind import ExhibitScope, insight_fits

    scope = ExhibitScope(subjects={"earnings"}, numbers=[561.0, 11.0])
    insight = SimpleNamespace(recipe_id="CMP-CHANGE", input_fact_ids=["ni"], results=[])
    facts = {"ni": {"concept_id": "fin.pl.net_income", "value": -696366.75, "period_end": "2025-12-31", "period_type": "FY"}}
    assert not insight_fits(insight, facts, scope)
    kept = SimpleNamespace(recipe_id="CMP-CHANGE", input_fact_ids=["ebitda"], results=[])
    facts["ebitda"] = {"concept_id": "fin.pl.ebitda", "value": -560900.0, "period_end": "2025-12-31", "period_type": "FY"}
    assert insight_fits(kept, facts, scope)


def test_page_with_driver_facts_prints_a_why_line_and_can_pass_cause():
    deal = rl2._rich_deal("deal-p1-cause")
    composition = compose_deal(
        deal.deal_id,
        deal.rows,
        pages={"S023_h1_growth_drivers": ["CDD-02"]},
        sector_packs=["recurring_collection"],
        materiality_threshold=20.0,
    )
    page = composition.pages["S023_h1_growth_drivers"]
    why = [item for item in page.sentences + page.overflow if item.kind == "cause"]
    assert why
    slides = {
        "S023_h1_growth_drivers": {
            "title": {"text": "Old"},
            "elements": {
                "chart": {"type": "chart", "series": [{"values": [1000, 1150, 1300]}]},
                "right": {"type": "bullets", "items": []},
            },
        }
    }
    apply_to_cdd_pages(slides, composition)
    items = slides["S023_h1_growth_drivers"]["elements"]["right"]["items"]
    assert any((item.get("label") == "Why") or ("driven by" in str(item.get("text") or "").lower()) for item in items)


def test_so_what_names_a_deal_consequence_not_only_the_threshold():
    deal = rl2._rich_deal("deal-p1-sowhat")
    composition = compose_deal(
        deal.deal_id,
        deal.rows,
        pages={"S009_company_snapshot": ["CDD-01"]},
        sector_packs=["recurring_collection"],
        materiality_threshold=20.0,
    )
    page = composition.pages["S009_company_snapshot"]
    so_what = [item.text for item in page.sentences + page.overflow if item.kind == "implication"]
    assert so_what
    text = " ".join(so_what).lower()
    assert "documented explanation" not in text
    assert any(word in text for word in ("earnings", "which means", "deal", "concentration", "plan"))


def test_universe_fixture_keeps_named_peers_and_the_substitute():
    from agetic_cdd_api.report_cdd_skill import competitor_universe_rows

    rows = competitor_universe_rows(
        [{"name": "Customer doing nothing / in-housing", "classification": "substitute"}],
        "Named peer one, Named peer two",
        "Target Co",
    )
    names = [row[0] for row in rows]
    kinds = [row[1] for row in rows]
    assert any("in-housing" in name.lower() for name in names)
    assert "substitute" in kinds
    assert "Named peer one" in names and "Named peer two" in names


def test_review_log_contains_every_cdd_composer_page():
    from agetic_cdd_api.services_deck_pages import primary_pages

    pages = primary_pages("CDD")
    assert pages
    deal = rl2._rich_deal("deal-p1-review")
    composition = compose_deal(
        deal.deal_id, deal.rows, pages=pages, sector_packs=["recurring_collection"], materiality_threshold=20.0,
    )
    slides = {
        page_id: {
            "title": {"text": "Page"},
            "elements": {"right": {"type": "bullets", "items": [{"text": "A finding of 1,300."}]}},
        }
        for page_id in pages
    }
    apply_to_cdd_pages(slides, composition)
    run = review_cdd_pages(slides, deal_key=composition.deal_id, composition=composition, requests=[], log=False)
    assert {item.page_id for item in run.pages} == set(composition.pages)


def test_ytd_trading_slide_receives_the_trading_request_not_the_cap_table():
    slides = [
        SlideSpec(slide_id="ch_intro_1", layout="section_table_obs", chapter="intro", headline="Scope and basis", observations=[]),
        SlideSpec(slide_id="ch_trading_ytd", layout="section_table_obs", chapter="trading", headline="Current trading year to date", observations=[]),
        SlideSpec(slide_id="ch_deal_requests", layout="section_table_obs", chapter="deal", headline="Requests", observations=[]),
    ]
    requests = RequestListDoc(
        run_id="r",
        deal_slug="deal",
        updated_at="",
        items=[
            RequestListItem(request_id="r01", display_id="R01", title="Explain residential and commercial volume drivers"),
            RequestListItem(request_id="r09", display_id="R09", title="Provide executed preferred charter and current cap table"),
        ],
    )
    findings = type("F", (), {"findings": []})()
    out = attach_fdd_asks(slides, deal_id="deal", findings=findings, requests=requests)
    by_id = {slide.slide_id: slide for slide in out}
    trading = " ".join(by_id["ch_trading_ytd"].observations)
    intro = " ".join(by_id["ch_intro_1"].observations)
    assert "R01" in trading
    assert "R09" not in trading
    assert "R01" not in intro


def test_cim_page_observations_use_the_fy_exhibit_amounts():
    slide = SlideSpec(
        slide_id="ch_qoe_cim",
        layout="section_table_obs",
        chapter="qoe",
        headline="EBITDA sources differ by 16 in the YTD",
        table=SlideTable(
            title="FY EBITDA",
            headers=["View", "Amount"],
            rows=[
                ["Management EBITDA", "572"],
                ["Diligence EBITDA", "561"],
                ["CIM / investor workbook EBITDA", "565"],
                ["CIM − diligence", "4"],
            ],
        ),
        observations=[
            "Conflict: EBITDA came to 439.2 in the YTD, 16 below 439.3.",
            "Provide support for CIM EBITDA 565 against diligence 561 ({{req:R15}}; {{slide:ch_deal_requests}}).",
        ],
    )
    scope = fdd_scope(slide)
    ytd, facts = _insight("CMP-SOURCE", "fin.pl.ebitda", "2026-07-31", "YTD")
    fy, fy_facts = _insight("CMP-SOURCE", "fin.pl.ebitda", "2025-12-31")
    assert "year" in {period.kind for period in scope.periods}
    assert not insight_fits(ytd, facts, scope)
    assert insight_fits(fy, fy_facts, scope)


def test_every_figure_in_the_sensitivity_title_appears_on_the_exhibit():
    slide = SlideSpec(
        slide_id="ch_qoe_sens",
        layout="section_table_obs",
        chapter="qoe",
        headline="EBITDA moves to 504.8 under a 10.0% shock from 560.9",
        table=SlideTable(
            title="Sensitivities",
            headers=["Case", "EBITDA", "Direction"],
            rows=[
                ["Diligence EBITDA", "561", "Base"],
                ["Downside case", "418", "downside"],
                ["Upside case", "855", "upside"],
            ],
        ),
        observations=["So what: A 10.0% fall would remove 56.1, leaving 504.8."],
    )
    scope = fdd_scope(slide)
    shock, facts = _insight("CMP-SENS", "fin.pl.ebitda", "2025-12-31")
    revenue, revenue_facts = _insight("CMP-CHANGE", "fin.pl.revenue", "2025-12-31")
    assert insight_fits(shock, facts, scope)
    assert not insight_fits(revenue, revenue_facts, scope)


def test_net_debt_title_has_no_pipe_separators_or_unformatted_balances():
    raw = "112-Verdant | | 189459.28"
    assert "|" not in display_member(raw)
    assert "189459.28" not in display_member(raw)
    assert display_member("CC - 12354 Parking Lease.pdf").endswith("Parking Lease")
    from agetic_cdd_api.services_exhibit_bind import clean_printed_members

    cleaned = clean_printed_members(f"11.1% of facility balance sits in {raw} — 88.9% sits elsewhere")
    assert "|" not in cleaned
    assert "189459.28" not in cleaned
    assert "112-Verdant" in cleaned
    assert "88.9%" in cleaned


def test_a_rise_percent_is_not_named_inside_a_larger_percent():
    from agetic_cdd_api.services_insights import Insight, InsightResult
    from agetic_cdd_api.services_review import _insight_move_named

    insight = Insight(
        insight_id="ytd-rev",
        deal_id="deal",
        schedule_id="FDD-09",
        kind="trend",
        recipe_id="CMP-CHANGE",
        input_fact_ids=["f1"],
        results=[InsightResult(name="change_pct", value=0.03, unit_type="PERCENT")],
        grade="B",
    )
    assert _insight_move_named(insight, "Revenue came to USD 8.1m, 3.0% higher than last year.")
    assert not _insight_move_named(insight, "Gross profit fell from 32.2% to 31.2% of revenue.")


def test_diligence_walk_running_cell_equals_the_diligence_amount():
    from test_fdd_qoe_depth import _compost_style_qoe, _store

    qoe = _compost_style_qoe()
    slides = plan_qoe(commentary=None, store=_store(), qoe=qoe, requests=[])
    walk = next(slide for slide in slides if slide.slide_id == "ch_qoe_walk")
    last = walk.table.rows[-1]
    assert last[0].lower().startswith("diligence")
    assert last[2] == last[1] or "561" in str(last[2])
    assert qoe.management_to_diligence_walk[-1].running_total == qoe.adjusted_ebitda_diligence
