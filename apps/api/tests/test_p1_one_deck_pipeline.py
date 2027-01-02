"""P1 — one ordered deck pipeline, candidate slides, and a frozen composed sentence."""

from __future__ import annotations

from dataclasses import FrozenInstanceError, replace

import pytest

import test_comparisons_rl2 as rl2
from agetic_cdd_api.fdd_schemas import SlideSpec, SlideTable
from agetic_cdd_api.services_composer import Sentence, compose_deal, composer_policy
from agetic_cdd_api.services_deck_pages import (
    ANALYSIS,
    REFERENCE,
    assign_schedules,
    cdd_slide_class,
    compose_order,
    fdd_slide_class,
    schedule_candidates,
    unplaced_schedules,
)
from agetic_cdd_api.services_deck_pipeline import STEPS
from agetic_cdd_api.services_insight_fill import fill_missing_insights


def test_previously_unmapped_schedules_now_name_candidate_slides():
    pages = composer_policy()["pages"]
    for schedule in ("FDD-08", "FDD-10", "FDD-17"):
        assert pages["FDD"][schedule]
    for schedule in ("CDD-05", "CDD-09", "CDD-13"):
        assert pages["CDD"][schedule]


def test_a_schedule_takes_the_first_built_candidate_slide():
    placed = assign_schedules("FDD", ["ch_trading_bridge", "ch_trading_margin"])
    assert "FDD-08" in placed["ch_trading_bridge"]
    debt_pages = assign_schedules("FDD", ["ch_bs_net_debt", "ch_bs_facilities"])
    assert "FDD-13" in debt_pages["ch_bs_net_debt"]
    assert "FDD-13" in debt_pages["ch_bs_facilities"]
    assert unplaced_schedules("FDD", placed) != []
    only_later = assign_schedules("CDD", ["S064_price_benchmarking"])
    assert only_later == {"S064_price_benchmarking": ["CDD-09"]}
    both_prices = assign_schedules("CDD", ["S080_l4_pricing", "S064_price_benchmarking"])
    assert "CDD-09" in both_prices["S080_l4_pricing"]
    assert "CDD-09" in both_prices["S064_price_benchmarking"]
    both_tam = assign_schedules("CDD", ["S037_tam_walkdown", "S021_h1_market_size"])
    assert "CDD-05" in both_tam["S037_tam_walkdown"]
    assert "CDD-05" in both_tam["S021_h1_market_size"]
    from types import SimpleNamespace

    from agetic_cdd_api.services_exhibit_bind import cdd_scope

    logos = cdd_scope({
        "elements": {"chart": {"type": "chart", "categories": ["2025"], "series": [{"name": "New logos", "values": [81]}, {"name": "Churned logos", "values": [48]}]}},
    }, "S073_l1_new_customers")
    shared = assign_schedules(
        "CDD",
        ["S073_l1_new_customers", "S079_l3_expand_accounts"],
        scopes={"S073_l1_new_customers": logos, "S079_l3_expand_accounts": logos},
        insights=[
            SimpleNamespace(schedule_id="CDD-04", kind="cause", recipe_id="CMP-PRICE-VOLUME", input_fact_ids=["rev", "cust"], results=[]),
            SimpleNamespace(schedule_id="CDD-03", kind="comparison", recipe_id="CMP-RATIO", input_fact_ids=["new", "churn"], results=[]),
        ],
        facts={
            "rev": {"concept_id": "fin.pl.revenue", "value": 13400000, "period_end": "2025-12-31", "period_type": "FY"},
            "cust": {"concept_id": "kpi.customers_active", "value": 81, "period_end": "2025-12-31", "period_type": "FY"},
            "new": {"concept_id": "kpi.customers_new", "value": 81, "period_end": "2025-12-31", "period_type": "FY"},
            "churn": {"concept_id": "kpi.customers_churned", "value": 48, "period_end": "2025-12-31", "period_type": "FY"},
        },
    )
    assert "CDD-04" in shared["S073_l1_new_customers"]
    assert "CDD-03" in shared["S073_l1_new_customers"]
    ordered = list(compose_order("CDD", both_tam))
    assert ordered[0] == "S037_tam_walkdown"
    from agetic_cdd_api.services_exhibit_bind import ExhibitScope, Period

    insight = SimpleNamespace(schedule_id="FDD-02", recipe_id="CMP-CHANGE", input_fact_ids=["a", "b"])
    facts = {
        "a": {"concept_id": "fin.pl.revenue", "period_end": "2026-12-31", "period_type": "FY", "fiscal_year": 2026},
        "b": {"concept_id": "fin.pl.revenue", "period_end": "2027-12-31", "period_type": "FY", "fiscal_year": 2027},
    }
    scopes = {
        "ch_es_kpi": ExhibitScope(subjects={"revenue"}, periods={Period("year", 2025)}),
        "ch_trading_mix": ExhibitScope(subjects={"revenue"}),
    }
    placed = assign_schedules(
        "FDD", ["ch_es_kpi", "ch_trading_mix"], scopes=scopes, insights=[insight], facts=facts,
    )
    assert "FDD-02" in placed["ch_trading_mix"]
    assert unplaced_schedules("CDD", only_later) == [
        schedule for schedule in schedule_candidates("CDD") if schedule != "CDD-09"
    ]


def test_every_slide_is_analysis_or_reference():
    analysis = SlideSpec(
        slide_id="ch_es_kpi",
        layout="section_table_obs",
        chapter="es",
        headline="Key figures",
        table=SlideTable(title="Key figures", headers=["Metric"], rows=[["Revenue"]]),
    )
    cover = SlideSpec(slide_id="cover", layout="cover", chapter="cover", headline="Cover")
    assert fdd_slide_class(analysis) == ANALYSIS
    assert fdd_slide_class(cover) == REFERENCE
    assert cdd_slide_class("S009_company_snapshot") == ANALYSIS
    assert cdd_slide_class("S001_cover") == REFERENCE


def test_a_composed_sentence_cannot_be_edited_in_place():
    deal = rl2._rich_deal()
    composition = compose_deal(
        deal.deal_id, deal.rows, pages={"ch_es_kpi": ["FDD-02"]},
        sector_packs=["recurring_collection"], materiality_threshold=20.0,
    )
    sentence = composition.pages["ch_es_kpi"].sentences[0]
    assert isinstance(sentence, Sentence)
    with pytest.raises(FrozenInstanceError):
        sentence.text = "edited"
    replaced = replace(sentence, text=sentence.text)
    assert replaced.text == sentence.text


def test_filler_insights_are_retired():
    from agetic_cdd_api.services_comparisons import ComparisonRun

    assert fill_missing_insights("deal", [], ComparisonRun(deal_id="deal")) == []


def test_cdd_slide_links_use_the_numbered_page():
    from agetic_cdd_api.fdd_schemas import RequestListItem
    from agetic_cdd_api.services_fdd_register import resolve_cdd_links

    slides = {
        "S009_company_snapshot": {
            "page_no": 4,
            "title": {"text": "See {{slide:S023_h1_growth_drivers}}"},
            "elements": {},
        },
        "S023_h1_growth_drivers": {"page_no": 11, "title": {"text": "Drivers"}, "elements": {}},
    }
    resolve_cdd_links(slides, [RequestListItem(request_id="r01", display_id="R01", title="Support")])
    assert "11" in slides["S009_company_snapshot"]["title"]["text"]
    assert "{{slide:" not in slides["S009_company_snapshot"]["title"]["text"]


def test_cdd_slide_tokens_wait_for_the_rendered_order():
    from agetic_cdd_api.fdd_schemas import RequestListItem
    from agetic_cdd_api.services_fdd_register import resolve_cdd_links

    slides = {
        "S009_company_snapshot": {
            "page_no": 34,
            "title": {"text": "See {{slide:S101_exceptions}}"},
            "elements": {},
        },
        "S101_exceptions": {"page_no": 34, "title": {"text": "Gaps"}, "elements": {}},
    }
    resolve_cdd_links(
        slides,
        [RequestListItem(request_id="r01", display_id="R01", title="Support")],
        resolve_slides=False,
    )
    assert "{{slide:S101_exceptions}}" in slides["S009_company_snapshot"]["title"]["text"]


def test_review_keeps_insight_ids_on_a_takeaway_only_slide():
    from agetic_cdd_api.services_composer import apply_to_cdd_pages, compose_deal
    from agetic_cdd_api.services_review import review_cdd_pages

    deal = rl2._rich_deal()
    composition = compose_deal(
        deal.deal_id, deal.rows, pages={"S011_value_chain": ["CDD-12"]},
        sector_packs=["recurring_collection"], materiality_threshold=20.0,
    )
    slides = {
        "S011_value_chain": {
            "title": {"text": "Old"},
            "elements": {
                "table": {"type": "table", "rows": [["Supplier", "Role"]]},
                "takeaway": {"type": "text", "text": "Suppliers are many."},
            },
        }
    }
    apply_to_cdd_pages(slides, composition)
    review_cdd_pages(slides, deal_key=composition.deal_id, composition=composition, requests=[], log=False)
    page = slides["S011_value_chain"]
    cited = []
    for element in (page.get("elements") or {}).values():
        if not isinstance(element, dict):
            continue
        if element.get("text") and not str(element["text"]).startswith("Partial page"):
            cited.append(element.get("insight_ids") or [])
        for item in element.get("items") or []:
            if isinstance(item, dict) and item.get("text") and not str(item["text"]).startswith("Partial page"):
                cited.append(item.get("insight_ids") or [])
    assert cited and all(cited)


def test_stored_composition_round_trips_for_a_later_inspect(tmp_path, monkeypatch):
    from agetic_cdd_api.services_composer import (
        Composition,
        PageDraft,
        Sentence,
        composition_from_dict,
        dump_composition,
        load_stored_composition,
        store_composition,
    )
    from agetic_cdd_api.services_exhibit_bind import ExhibitScope, Period
    from agetic_cdd_api.services_insights import Insight

    insight = Insight(
        insight_id="ins-1",
        deal_id="deal-store",
        schedule_id="CDD-02",
        kind="trend",
        recipe_id="CMP-CHANGE",
        grade="B",
    )
    page = PageDraft(
        page_id="S011_value_chain",
        schedule_ids=["CDD-02"],
        title=Sentence("what", "trend", "{Name}", "Revenue rose.", insight_ids=["ins-1"]),
        sentences=(Sentence("why", "cause", "{Name}", "Volume drove the change.", insight_ids=["ins-1"]),),
    )
    composition = Composition(
        deal_id="deal-store",
        pages={page.page_id: page},
        insights=[insight],
        facts={"f1": {"fact_id": "f1", "concept_id": "fin.pl.revenue", "value": 10.0}},
        scopes={page.page_id: ExhibitScope(subjects={"revenue"}, periods={Period("year", 2025)}, numbers=[10.0])},
    )
    restored = composition_from_dict(dump_composition(composition))
    assert restored.pages[page.page_id].title is not None
    assert restored.pages[page.page_id].title.text == "Revenue rose."
    assert restored.insights[0].insight_id == "ins-1"
    monkeypatch.setattr("agetic_cdd_api.services_deals.deals_root", lambda: tmp_path)
    (tmp_path / "sample-deal" / "outputs").mkdir(parents=True)
    store_composition("sample-deal", "CDD", composition)
    loaded = load_stored_composition("sample-deal", "CDD")
    assert loaded is not None
    assert loaded.pages[page.page_id].sentences[0].text == "Volume drove the change."
    assert 10.0 in loaded.scopes[page.page_id].numbers


def test_fdd_source_prints_land_on_bound_schedule_slides(monkeypatch, tmp_path):
    from openpyxl import Workbook

    from agetic_cdd_api.services_fdd_chapters import pin_fdd_source_prints
    from agetic_cdd_api.services_figures import parse_figures, find_figure, Expected

    monkeypatch.setattr(
        "agetic_cdd_api.services_fdd_chapters._fy_concept_values",
        lambda _slug, _concept: {2024: 498871.14, 2025: -197495.61},
    )
    docs = tmp_path / "sample-deal" / "documents"
    docs.mkdir(parents=True)
    path = docs / "loan_schedule.xlsx"
    wb = Workbook()
    sheet = wb.active
    sheet.title = "Loan Summary"
    sheet["A1"] = "Loan"
    sheet["P1"] = "End Bal (Jun)"
    sheet["Q1"] = "QBO Recon"
    for index in range(2, 34):
        sheet[f"A{index}"] = f"Vehicle {index}"
        sheet[f"P{index}"] = "#REF!"
        sheet[f"Q{index}"] = 45249.385
    wb.save(path)
    monkeypatch.setattr("agetic_cdd_api.services_deals.deals_root", lambda: tmp_path)
    qoe = SlideSpec(
        slide_id="ch_qoe_bridge",
        layout="section_table_obs",
        chapter="qoe",
        headline="QoE bridge",
        observations=["Reported EBITDA held."],
        schedule_ids=["FDD-03"],
    )
    debt = SlideSpec(
        slide_id="ch_bs_net_debt",
        layout="section_table_obs",
        chapter="bs",
        headline="Net debt",
        observations=["Booked debt held."],
        schedule_ids=["FDD-13"],
    )
    pinned = pin_fdd_source_prints([qoe, debt], "sample-deal")
    ni_text = " ".join(pinned[0].observations)
    loan_text = " ".join(pinned[1].observations)
    assert find_figure(parse_figures(ni_text), Expected(-197495.61, "CURRENCY", "USD"))
    assert find_figure(parse_figures(ni_text), Expected(498871.14, "CURRENCY", "USD"))
    assert find_figure(parse_figures(loan_text), Expected(32, "COUNT"))
    assert "vehicle closing balances" in loan_text
    from agetic_cdd_api.services_insights import insight_markers
    assert insight_markers(pinned[0].observations[0])
    assert insight_markers(pinned[1].observations[0])
    already = SlideSpec(
        slide_id="ch_bs_net_debt",
        layout="section_table_obs",
        chapter="bs",
        headline="Net debt",
        observations=["32 facilities have a held or unmatched balance."],
        schedule_ids=["FDD-13"],
        observation_meta={"32 facilities have a held or unmatched balance.": {"rank": 4}},
    )
    kept = pin_fdd_source_prints([already], "sample-deal")[0]
    assert kept.observation_meta["32 facilities have a held or unmatched balance."]["pin"] is True
    assert kept.observations == already.observations


def test_qoe_writeback_uses_the_closed_actual_year_not_a_plan_year(monkeypatch):
    from agetic_cdd_api.services_fdd_facts import _qoe_period

    monkeypatch.setattr(
        "agetic_cdd_api.services_cdd_databook.deal_history_cutoff",
        lambda _slug: (None, 2025),
    )
    period = _qoe_period(
        [
            {
                "concept_id": "fin.pl.ebitda",
                "status": "SELECTED",
                "period_type": "FY",
                "basis": "ACTUAL",
                "period_end": "2025-12-31",
                "value": 560870.0,
                "fact_id": "fy25",
            },
            {
                "concept_id": "fin.pl.ebitda",
                "status": "SELECTED",
                "period_type": "FY",
                "basis": "FORECAST",
                "period_end": "2030-12-31",
                "value": 7557000.0,
                "fact_id": "fy30",
            },
        ],
        deal_slug="sample-deal",
    )
    assert period is not None
    assert str(period.get("period_end") or "").startswith("2025")


def test_both_decks_run_the_same_pipeline_steps():
    assert STEPS == (
        "apply_fallback", "compose", "place_method_rules", "attach_asks",
        "review", "number_slides", "resolve_links",
    )
