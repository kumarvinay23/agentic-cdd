"""P1 — CDD and FDD reasoning: fallback, asks, titles, cause, so-what, review."""

from __future__ import annotations

import test_comparisons_rl2 as rl2
from agetic_cdd_api.fdd_schemas import Finding, FindingSeverity, RequestListDoc, RequestListItem, SlideSpec, SlideTable
from agetic_cdd_api.services_composer import apply_to_cdd_pages, compose_deal, composer_policy
from agetic_cdd_api.services_exhibit_bind import bind_cdd_title, bind_fdd_slide, display_member, title_fits_exhibit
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
    revenue_row = next(row for row in total_page["elements"]["table"]["rows"] if row[0] == "fin.pl.revenue")
    assert "13,411,505" in revenue_row[1]
    assert "growth drivers" in mapped["title"]["text"].lower()
    assert "Revenue build by segment" not in mapped["title"]["text"]
    assert mapped["elements"]["left"]["type"] == "bullets"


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


def test_retention_exhibit_cannot_keep_a_revenue_cagr_title():
    payload = {
        "title": {"text": "Revenue compounding at 33.2% a year — from 7.6 to 13.4"},
        "elements": {
            "chart": {"type": "chart", "categories": ["GRR", "NRR"], "values": [91.0, 104.0], "title": "Retention %"},
            "left": {"type": "bullets", "items": [{"text": "NRR and GRR on one population."}]},
        },
    }
    assert not title_fits_exhibit(payload["title"]["text"], "GRR NRR Retention %", [91.0, 104.0])
    bind_cdd_title(payload)
    title = payload["title"]["text"]
    assert "cagr" not in title.lower()
    assert "revenue compounding" not in title.lower()
    assert " — " in title
    live = {
        "title": {"text": "Commercial Sales added USD 649.7k to revenue — 42.1% of the movement"},
        "elements": {
            "chart": {"type": "chart", "categories": ["GRR", "NRR"], "values": [91.0, 104.0], "title": "Subscriber retention and revenue retention"},
        },
    }
    assert not title_fits_exhibit(live["title"]["text"], "Subscriber retention and revenue retention", [91.0, 104.0])
    bind_cdd_title(live, page_id="S054_retention_curve")
    assert "649.7" not in live["title"]["text"]
    assert " — " in live["title"]["text"]
    logos = {
        "title": {"text": "Revenue up 13.0% on FY24 — concentration in Commercial Sales"},
        "elements": {
            "chart": {"type": "chart", "series": [{"name": "New logos", "values": [142.0, 171.0]}, {"name": "Churned logos", "values": [35.0, 48.0]}]},
        },
    }
    bind_cdd_title(logos, page_id="S073_l1_new_customers")
    assert "retention" not in logos["title"]["text"].lower()
    assert "13.0%" not in logos["title"]["text"]
    assert "171" in logos["title"]["text"]
    assert " — " in logos["title"]["text"]
    nrr = {
        "title": {"text": "Revenue compounding at 33.2% a year — from 7.6 to 13.4"},
        "elements": {"chart": {"type": "chart", "unit_label": "%", "series": [{"name": "NRR", "values": [196.0, 106.6]}]}},
    }
    bind_cdd_title(nrr, page_id="S079_l3_expand_accounts")
    assert "196%" not in nrr["title"]["text"]
    assert "196" in nrr["title"]["text"]
    assert " — " in nrr["title"]["text"]
    counted = {
        "title": {"text": "The company is reported in 2 segments"},
        "elements": {"table": {"type": "table", "rows": [["Commercial", "42%"], ["Municipal", "58%"]]}},
    }
    bind_cdd_title(counted, page_id="S010_segments")
    assert counted["title"]["text"] == "The company is reported in 2 segments"
    assert "taken from the exhibit" not in logos["title"]["text"].lower()
    assert "on this page is" not in nrr["title"]["text"].lower()
    universe = {
        "title": {"text": "Revenue up 13.0% on FY24 — concentration in Commercial Sales"},
        "elements": {
            "table": {
                "type": "table",
                "rows": [["Named peer one", "Named in the CIM"], ["Substitute in-housing", "substitute"]],
            },
        },
    }
    assert not title_fits_exhibit(
        universe["title"]["text"],
        "Named peer one Named in the CIM Substitute in-housing substitute",
        [],
    )
    bind_cdd_title(universe, page_id="S060_competitor_archetypes")
    assert "13.0%" not in universe["title"]["text"]
    assert "revenue" not in universe["title"]["text"].lower()
    assert "Named peer one" in universe["title"]["text"]
    assert " — " in universe["title"]["text"]
    from agetic_cdd_api.services_exhibit_bind import _figures
    from agetic_cdd_api.services_release import _title_ok

    assert 90526.0 not in _figures("DOC: CC_Teaser_JPC_FINAL_090526.pdf")
    nameless = {
        "title": {"text": "Revenue up 13.0% on FY24 — concentration in Commercial Sales"},
        "elements": {"chart": {"type": "chart", "values": [3.0], "title": "Exhibit"}},
    }
    bind_cdd_title(nameless, page_id="S099_other")
    assert _title_ok(nameless["title"]["text"])
    assert "taken from the exhibit" not in nameless["title"]["text"].lower()
    subject_only = {
        "title": {"text": "Revenue up 13.0% on FY24 — concentration in Commercial Sales"},
        "elements": {"table": {"type": "table", "columns": ["Note"], "rows": [["No named members"]]}},
    }
    bind_cdd_title(subject_only, page_id="S083_l7_ma")
    assert _title_ok(subject_only["title"]["text"])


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
                "left": {"type": "bullets", "items": []},
            },
        }
    }
    apply_to_cdd_pages(slides, composition)
    items = slides["S023_h1_growth_drivers"]["elements"]["left"]["items"]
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
    pages = list(((composer_policy().get("pages") or {}).get("CDD") or {}))
    assert len(pages) == 13
    slides = {
        page_id: {
            "title": {"text": "Page"},
            "elements": {"left": {"type": "bullets", "items": [{"text": "A finding of 1,300."}]}},
        }
        for page_id in pages[:2]
    }
    run = review_cdd_pages(slides, deal_key="deal-p1-review", requests=[], log=False)
    assert {item.page_id for item in run.pages} == set(pages)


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
    bound = bind_fdd_slide(slide)
    blob = bound.headline + " " + " ".join(bound.observations)
    assert "439.2" not in blob
    assert "561" in blob and "565" in blob
    assert "572" in blob
    ask = next(line for line in bound.observations if "Provide support" in line)
    assert (bound.observation_meta or {}).get(ask, {}).get("label") == "Ask"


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
    bound = bind_fdd_slide(slide)
    for figure in ("418", "855", "561"):
        assert figure in bound.headline
    assert "504.8" not in bound.headline
    assert "56.1" not in " ".join(bound.observations)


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
    slide = SlideSpec(
        slide_id="ch_bs_net_debt",
        layout="section_table_obs",
        chapter="bs",
        headline=f"11.1% of facility balance sits in {raw}",
        table=SlideTable(title="Net debt", headers=["Item", "Amount"], rows=[["Facility", "189.5"]]),
        observations=[],
    )
    bound = bind_fdd_slide(slide)
    assert "|" not in bound.headline
    assert "189459.28" not in bound.headline
    assert "112-Verdant" in bound.headline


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
