"""RL-3 — a composer that writes from insights."""

from __future__ import annotations

import copy
import json
import re

import pytest

import test_comparisons_rl2 as rl2
from agetic_cdd_api.fdd_schemas import SlideSpec, SlideTable
from agetic_cdd_api.services_comparisons import comparison_facts, sector_pack_files
from agetic_cdd_api.services_composer import (
    analysis_schedules,
    apply_to_cdd_pages,
    apply_to_fdd_slides,
    compose_deal,
    composer_policy,
    restates,
    split_legacy,
    template_faults,
)
from agetic_cdd_api.services_insights import check_insights, insight_markers
from agetic_cdd_api.services_method_rules import method_sentences
from agetic_cdd_api.services_ontology import load_ontology

QUESTIONS = ["changed", "why", "against", "so_what"]
_URL = rl2._URL


def _compose(deal=None, packs=("recurring_collection",), threshold=20.0, **kwargs):
    deal = deal or rl2._rich_deal()
    return compose_deal(deal.deal_id, deal.rows, sector_packs=list(packs), materiality_threshold=threshold, **kwargs)


def _line(page, comparison_id):
    found = [s for s in page.sentences + page.overflow if s.comparison_id == comparison_id]
    assert found, (comparison_id, [s.comparison_id for s in page.sentences + page.overflow])
    return found[0]


def _set_value(deal, concept, end, value, **match):
    for row in deal.rows:
        if row["concept_id"] == concept and row["period_end"] == end and all(row.get(k) == v for k, v in match.items()):
            row["value"] = value


# ------------------------------------------------------------------ configuration


def test_templates_name_only_their_recipe_and_carry_no_figures():
    assert template_faults() == []


def test_every_mapped_page_names_a_known_schedule_once():
    pages = composer_policy()["pages"]
    for deck in ("FDD", "CDD"):
        assert set(pages[deck]) <= set(analysis_schedules())
        for schedule, candidates in pages[deck].items():
            assert candidates and len(candidates) == len(set(candidates))
            assert schedule.startswith(deck)


def test_template_check_rejects_figures_and_unknown_names(tmp_path, monkeypatch):
    pack = {
        "pack_id": "recurring_collection_extra",
        "concepts": [{"id": "sec.rc.extra", "unit_type": "COUNT", "period_nature": "duration"}],
        "templates": {"trend": {"CMP-GROW-BY": {"claim": "{Name:nobody} grew 12% to {r:nothing}"}}, "cause": {"CMP-BAD": {"claim": "x"}}},
    }
    (tmp_path / "extra.json").write_text(json.dumps(pack))
    monkeypatch.setenv(rl2.PACK_DIRS_ENV, str(tmp_path))
    faults = "\n".join(template_faults())
    assert "carries a figure" in faults
    assert "unknown input in {Name:nobody}" in faults
    assert "unknown placeholder {r:nothing}" in faults
    assert "unknown recipe CMP-BAD" in faults


# ------------------------------------------------------------------ pages


@pytest.fixture(scope="module")
def rich():
    return _compose()


def test_every_analysis_schedule_gets_a_page(rich):
    assert set(rich.pages) == set(analysis_schedules())
    for page in rich.pages.values():
        assert page.title is not None, page.page_id
        assert page.lines, page.page_id


def test_sentences_answer_the_four_questions_in_order(rich):
    limit = composer_policy()["max_sentences"]
    for page in rich.pages.values():
        order = [QUESTIONS.index(s.question) for s in page.sentences]
        assert order == sorted(order), page.page_id
        assert len(page.lines) <= limit, page.page_id


def test_every_sentence_binds_to_an_insight_and_recomputes(rich):
    assert rich.verify() == []
    assert check_insights(rich.insights, rich.facts) == []
    known = {item.insight_id for item in rich.insights}
    for page in rich.pages.values():
        for item in [page.title, *page.sentences, *page.overflow]:
            assert item.insight_ids and set(item.insight_ids) <= known
            assert "{{" not in item.text and "{" not in item.text


def test_titles_carry_a_claim_and_a_comparison_or_implication(rich):
    from agetic_cdd_api.services_ontology import load_ontology

    tail_kinds = set(
        ((load_ontology().b.get("release_policy") or {}).get("inspection") or {}).get("title_tail_kinds") or []
    )
    for page in rich.pages.values():
        claim, _, tail = page.title.text.partition(" — ")
        assert claim and tail, page.title.text
        assert not page.title.text.endswith(".")
        assert page.title.kind in tail_kinds, (page.page_id, page.title.kind, page.title.text)


def test_no_method_disclaimer_and_no_repeated_sentence(rich):
    for page in rich.pages.values():
        assert method_sentences(page.lines) == []
        assert len(page.lines) == len(set(page.lines)), page.page_id


def test_a_page_without_both_comparison_and_implication_is_marked_partial(rich):
    needs = composer_policy()["complete_needs"]
    for page in rich.pages.values():
        kinds = {s.kind for s in page.sentences + page.overflow}
        complete = all(kinds & set(wanted) for wanted in needs.values())
        assert page.partial is (not complete), page.page_id
        if page.partial:
            assert page.partial_line.startswith("Partial page") and page.partial_line in page.lines


def test_direction_words_follow_the_recipe_sign(rich):
    reported_below = _line(rich.pages["FDD-19"], "FDD-19.management_vs_reported_ebitda").text
    assert "GBP 10 below EBITDA (management view)" in reported_below
    plan = _line(rich.pages["CDD-02"], "CDD-02.revenue_vs_plan").text
    assert "ahead of the budget revenue" in plan


def test_members_periods_and_drivers_are_worded_from_the_facts(rich):
    why = _line(rich.pages["CDD-02"], "CDD-02.segment_drivers").text
    assert "driven by Line one (adding GBP 150)" in why
    change = _line(rich.pages["FDD-02"], "FDD-02.revenue_change").text
    assert change == "Revenue rose GBP 150 (13.0%) to GBP 1.3k in FY24, from GBP 1.1k in FY23."


def test_a_change_across_zero_states_both_values_not_a_percentage():
    deal = rl2._rich_deal("deal-turned")
    _set_value(deal, "fin.pl.revenue", "2023-12-31", -200.0, period_type="FY", basis="ACTUAL", dimensions={}, status="SELECTED")
    composition = _compose(deal)
    text = _line(composition.pages["FDD-02"], "FDD-02.revenue_change").text
    assert text == "Revenue rose by GBP 1.5k, from -GBP 200 in FY23 to GBP 1.3k in FY24."
    assert composition.verify() == []


def test_a_driver_larger_than_the_net_movement_is_not_called_a_share_of_it():
    deal = rl2._rich_deal("deal-offset")
    _set_value(deal, "fin.pl.revenue", "2024-12-31", 1110.0, period_type="FY", basis="ACTUAL", dimensions={}, status="SELECTED")
    composition = _compose(deal)
    titles = [page.title.text for page in composition.pages.values() if page.title]
    for title in titles:
        share = re.search(r"(-?[\d.]+)% of the movement", title)
        assert not share or 0 <= float(share.group(1)) <= 100, title
    lines = [item.text for page in composition.pages.values() for item in [page.title, *page.sentences, *page.overflow] if item]
    assert any("while revenue went from" in line for line in lines) or not any("movement" in line and "Line one" in line for line in titles)
    assert composition.verify() == []


def test_two_different_figures_never_print_the_same():
    deal = rl2._rich_deal("deal-close")
    _set_value(deal, "fin.pl.revenue", "2024-12-31", 1110.0, period_type="FY", basis="ACTUAL", dimensions={}, status="SELECTED")
    lines = [line for page in _compose(deal).pages.values() for line in page.lines]
    assert any("to GBP 1.11k in FY24, from GBP 1.15k in FY23" in line for line in lines)


def test_a_title_does_not_borrow_the_materiality_of_another_movement(rich):
    for page in rich.pages.values():
        if page.title and "sources differ" in page.title.text:
            assert "a movement" not in page.title.text


# ------------------------------------------------------------------ ranking and materiality


def test_materiality_adds_the_so_what_and_ranks_the_title(rich):
    from agetic_cdd_api.services_ontology import load_ontology

    page = rich.pages["FDD-02"]
    tail_kinds = set(
        ((load_ontology().b.get("release_policy") or {}).get("inspection") or {}).get("title_tail_kinds") or []
    )
    assert page.title.kind in tail_kinds
    assert page.title.comparison_id != "FDD-02.earnings_bridge"
    assert any(s.comparison_id == "FDD-02.earnings_bridge" for s in page.sentences)
    so_what = [s for s in page.sentences if s.question == "so_what"]
    assert so_what and "materiality threshold" in so_what[0].text


def test_a_high_threshold_drops_the_materiality_claim():
    page = _compose(threshold=1_000_000.0).pages["FDD-02"]
    assert not any("materiality" in text for text in [page.title.text, *page.lines])
    assert any(sentence.kind == "ask" for sentence in page.sentences)


def test_overflow_is_kept_not_cut(rich):
    page = rich.pages["FDD-12"]
    assert page.overflow
    for item in page.overflow:
        assert item.text.endswith(".")


# ------------------------------------------------------------------ perturbation and other deals


def test_changing_a_fact_changes_the_sentence_and_the_title():
    deal = rl2._rich_deal("deal-perturbed")
    before = _compose(deal).pages["FDD-02"]
    _set_value(deal, "fin.pl.revenue", "2024-12-31", 990.0, period_type="FY", basis="ACTUAL", dimensions={}, status="SELECTED")
    after = _compose(deal).pages["FDD-02"]
    assert "13.0%" in _line(before, "FDD-02.revenue_change").text
    assert "Revenue fell" in _line(after, "FDD-02.revenue_change").text
    assert "13.9%" in _line(after, "FDD-02.revenue_change").text
    assert "GBP 990" in _line(after, "FDD-02.revenue_change").text
    assert _line(before, "FDD-02.revenue_change").text != _line(after, "FDD-02.revenue_change").text


def test_stale_text_fails_verification():
    composition = _compose()
    facts = copy.deepcopy(composition.facts)
    for row in facts.values():
        if row["concept_id"] == "fin.pl.revenue" and row["period_end"] == "2024-12-31":
            row["value"] = row["value"] * 2
    composition.facts = facts
    assert any("recomputes to" in fault for fault in composition.verify())


@pytest.mark.parametrize(
    "deal, packs",
    [(rl2._rich_deal("deal-usd", scale=3.7, currency="USD"), []), (rl2._sparse_deal(), ["payments"]), (rl2._june_deal(), ["healthcare_clinic"])],
    ids=["rich-scaled", "sparse", "june-fy"],
)
def test_other_deals_compose_and_recompute(deal, packs):
    composition = _compose(deal, packs, threshold=100.0)
    assert composition.verify() == []
    for page in composition.pages.values():
        assert page.lines or page.not_compared, page.page_id
        assert page.title or page.partial, page.page_id
        for line in [s.text for s in page.sentences]:
            assert "GBP" not in line or deal.deal_id != "deal-usd", line


def test_sparse_deal_shows_why_a_page_is_partial():
    page = _compose(rl2._sparse_deal(), [], threshold=100.0).pages["CDD-05"]
    assert page.title is None and page.partial
    assert page.partial_line.startswith("Partial page,") and "Not compared" not in page.partial_line
    assert any("no usable fact" in line for line in page.not_compared)


def test_a_deal_with_no_facts_composes_nothing():
    assert compose_deal("deal-empty", []).pages == {}


# ------------------------------------------------------------------ restatement


def test_restatement_is_a_sentence_whose_figures_sit_in_the_exhibit():
    shown = [1100.0, 1300.0, 7558.0]
    assert restates("Revenue was 1,100 in FY23 and 1,300 in FY24.", shown)
    assert restates("Revenue was $7,558k in FY23.", shown)
    assert restates("Revenue was $7.6m in FY23.", shown)
    assert not restates("The lease is 1,500 a month.", shown)
    assert not restates("The lease agreement is not in the data room.", shown)
    assert not restates("Provide the current cap table. (R09; slide 048).", [48.0])


def test_legacy_sentences_keep_only_what_adds_something():
    keep, dropped = split_legacy(
        ["Revenue was 1,300 in FY24.", "Revenue grew strongly.", "The lease agreement is not in the data room."],
        [1300.0],
    )
    assert keep == ["The lease agreement is not in the data room."]
    assert len(dropped) == 2


# ------------------------------------------------------------------ decks


def _slide(slide_id, **kwargs):
    base = dict(
        slide_id=slide_id,
        layout="section_table_obs",
        headline="Old headline",
        table=SlideTable(title="Key figures", headers=["Metric", "FY23", "FY24"], rows=[["Revenue", "1,150", "1,300"]]),
        observations=["Revenue was 1,150 in FY23 and 1,300 in FY24.", "The lease agreement is not in the data room."],
    )
    base.update(kwargs)
    return SlideSpec(**base)


def test_fdd_slide_takes_the_composed_title_and_observations():
    deal = rl2._rich_deal()
    composition = _compose(deal, pages={"ch_es_kpi": ["FDD-02"]})
    untouched = _slide("ch_es_findings")
    slide, other = apply_to_fdd_slides([_slide("ch_es_kpi"), untouched], composition)
    page = composition.pages["ch_es_kpi"]
    assert slide.headline == page.title.text
    assert slide.observations[: len(page.lines)] == page.lines
    assert len(slide.observations) <= composer_policy()["max_page_lines"]
    assert "Revenue was 1,150 in FY23 and 1,300 in FY24." in slide.dropped_observations
    assert slide.narrative_insight_ids and slide.composed_templates
    assert any(note.startswith("Further insight:") for note in slide.notes)
    assert "The lease agreement is not in the data room." not in slide.observations
    assert any("lease agreement" in text for text in slide.notes)
    assert other == untouched


def test_uncomposed_title_strips_currency_figures():
    from agetic_cdd_api.services_composer import _topic_without_figures, mark_uncomposed_cdd

    title = _topic_without_figures("TAM $1,546.2M, SAM $220.0M, SOM $139.2M")
    assert "$" not in title
    assert "1,546.2" not in title
    payload = {
        "title": {"text": "TAM $1,546.2M, SAM $220.0M, SOM $139.2M"},
        "elements": {"chart": {"type": "chart", "title": "TAM $1,546.2M, SAM $220.0M, SOM $139.2M"}},
    }
    mark_uncomposed_cdd("S018", payload)
    assert "$" not in str(payload["title"]["text"])
    leftover = {
        "title": {"text": "From 2023 to 2024, Municipal changed +12.0%. From 2024 to 2025, Commercial changed +8.0%"},
        "elements": {},
    }
    mark_uncomposed_cdd("S040_growth_factors_overview", leftover)
    title = str(leftover["title"]["text"])
    assert "changed +" not in title
    assert "no insight could be composed" in title
    assert "$" not in title


def test_a_slide_with_nothing_composed_is_marked_uncomposed():
    from agetic_cdd_api.services_composer import mark_uncomposed_fdd, page_has_insight

    composition = _compose(rl2._sparse_deal(), [], threshold=100.0, pages={"ch_es_kpi": ["CDD-05"]})
    slide = _slide("ch_es_kpi", observations=["Arrears rank ahead of new money."])
    assert not page_has_insight(composition.pages["ch_es_kpi"])
    kept = apply_to_fdd_slides([slide], composition)[0]
    assert kept.headline == "Old headline"
    out = mark_uncomposed_fdd(slide)
    assert out.headline != "Old headline"
    assert "Arrears rank ahead of new money." not in out.observations
    assert out.partial_reason
    assert any("Arrears rank ahead of new money." in note for note in out.notes)


def test_blocked_slide_is_left_alone():
    composition = _compose(pages={"ch_es_kpi": ["FDD-02"]})
    slide = _slide("ch_es_kpi", completeness_state="blocked")
    assert apply_to_fdd_slides([slide], composition) == [slide]


def test_cdd_page_takes_the_composed_title_bullets_and_takeaway():
    composition = _compose(pages={"S009_company_snapshot": ["CDD-01"], "S011_value_chain": ["CDD-12"], "S999_withheld": ["CDD-05"]})
    slides = {
        "S009_company_snapshot": {
            "title": {"text": "Old title"},
            "elements": {
                "right": {"type": "chart", "series": [{"values": [1150, 1300]}]},
                "left": {"type": "bullets", "items": [{"text": "Revenue was 1,300 in FY24.", "refs": ["A-1"]}]},
            },
        },
        "S011_value_chain": {
            "title": {"text": "Old title"},
            "elements": {"table": {"type": "table", "rows": [["a", "b"]]}, "takeaway": {"type": "text", "text": "Suppliers are many."}},
        },
    }
    report = apply_to_cdd_pages(slides, composition)
    snapshot = slides["S009_company_snapshot"]
    page = composition.pages["S009_company_snapshot"]
    assert snapshot["title"]["text"] == page.title.text and snapshot["title"]["refs"]
    printed = [item["text"] for item in snapshot["elements"]["left"]["items"]]
    assert printed
    assert any(line in printed for line in page.lines)
    assert "Revenue was 1,300 in FY24." in report["pages"]["S009_company_snapshot"]["dropped"]
    panel = slides["S011_value_chain"]["elements"]["right"]
    assert panel["type"] == "bullets" and panel["items"]
    assert panel["items"][0]["insight_ids"] and panel["items"][0]["text"] != "Suppliers are many."
    assert "takeaway" not in slides["S011_value_chain"]["elements"]
    notes = str(slides["S011_value_chain"].get("notes") or "")
    assert "Replaced by composed analysis: Suppliers are many." in notes or "Further insight:" in notes
    assert report["no_page"] == ["CDD-05"]


def test_composed_slide_renders_to_pptx(tmp_path):
    from pptx import Presentation

    from agetic_cdd_api.services_fdd_pptx import write_fdd_presentation

    composition = _compose(pages={"ch_es_kpi": ["FDD-02"]})
    slides = apply_to_fdd_slides([_slide("ch_es_kpi")], composition)
    path = write_fdd_presentation(tmp_path / "deck.pptx", slides)
    text = " ".join(shape.text_frame.text for shape in Presentation(str(path)).slides[0].shapes if shape.has_text_frame)
    assert slides[0].headline in text
    for line in composition.pages["ch_es_kpi"].lines:
        assert line in text


def test_fdd_chapter_build_composes_from_the_databook(monkeypatch):
    """The chapter builder hands the store's deal to the composer."""
    from agetic_cdd_api import services_composer
    from agetic_cdd_api.fdd_schemas import ExhibitStoreDoc
    from agetic_cdd_api.services_fdd_chapters import plan_chapter_slides

    deal = rl2._rich_deal()
    seen: list[str] = []

    def fake(deal_key, deck, **kwargs):
        seen.append(f"{deck}:{deal_key}")
        from agetic_cdd_api.services_deck_pages import assign_schedules

        built = list(kwargs.get("built") or [])
        placed = assign_schedules(deck, built)
        composition = _compose(deal, pages=placed)
        return composition

    monkeypatch.setattr(services_composer, "_compose_for_deck", fake)
    store = ExhibitStoreDoc.model_validate({"deal_slug": "deal-rich", "run_id": "run", "exhibits": [], "updated_at": "2026-12-23T00:00:00Z"})
    slides = plan_chapter_slides(company="Target", store=store)
    assert seen[0] == "FDD:deal-rich"
    assert set(seen) == {"FDD:deal-rich"}
    composed = [s for s in slides if s.composed_templates]
    assert composed
    for slide in composed:
        assert not any(insight_markers(line) and not slide.narrative_insight_ids for line in slide.observations)


# ------------------------------------------------------------------ databook deals


@pytest.mark.skipif(not _URL, reason="AGETIC_CDD_DATABOOK_DATABASE_URL not set")
def test_databook_deals_compose_without_restatement_or_drift():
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
    for deal_id in deals:
        composition = compose_deal(deal_id, comparison_facts(deal_id))
        assert composition.verify() == [], deal_id
        for page in composition.pages.values():
            assert page.title or page.partial, (deal_id, page.page_id)
            assert len(page.lines) == len(set(page.lines)), (deal_id, page.page_id)
            if page.title:
                assert " — " in page.title.text, (deal_id, page.title.text)
            for line in page.lines:
                assert not re.search(r"\{|\bNone\b|\bnan\b|n/a", line), (deal_id, line)


def test_schedule_placeholder_pages_do_not_consume_slide_title_claims():
    deal = rl2._rich_deal()
    composition = _compose(deal, pages={"FDD-02": ["FDD-02"], "ch_es_kpi": ["FDD-02"]})
    assert composition.pages["ch_es_kpi"].title is not None
    assert composition.pages["FDD-02"].title is not None


def test_a_deck_does_not_make_the_same_title_claim_twice():
    composition = _compose(pages={"ch_es_kpi": ["FDD-02"], "ch_trading_margin": ["FDD-02"]})
    first, second = apply_to_fdd_slides([_slide("ch_es_kpi"), _slide("ch_trading_margin")], composition)
    assert first.headline == composition.pages["ch_es_kpi"].title.text
    claims = [
        page.title.text.partition(" — ")[0]
        for page in composition.pages.values()
        if page.title
    ]
    assert len(claims) == len(set(claims))
    if composition.pages["ch_trading_margin"].title:
        assert first.headline.partition(" — ")[0] != second.headline.partition(" — ")[0]
    else:
        assert second.headline == "Old headline"
    assert composition.verify() == []


def test_a_databook_fallback_page_takes_the_composed_title():
    composition = _compose(pages={"S023_h1_growth_drivers": ["FDD-02"]})
    slides = {
        "S023_h1_growth_drivers": {
            "title": {"text": "Revenue build is on the databook", "kind": "fact"},
            "elements": {"table": {"type": "table", "columns": ["Concept"], "rows": [["revenue"]]}},
            "fallback": {"schedule_id": "CDD-02"},
        }
    }
    apply_to_cdd_pages(slides, composition)
    title = slides["S023_h1_growth_drivers"]["title"]["text"]
    assert title == composition.pages["S023_h1_growth_drivers"].title.text
    assert " — " in title


def test_record_lease_insight_stays_on_the_page():
    from agetic_cdd_api.services_composer import _Card, _keep_record
    from agetic_cdd_api.services_insights import Insight

    def card(comparison_id, recipe_id):
        insight = Insight(
            insight_id=comparison_id,
            deal_id="deal-record",
            schedule_id="FDD-14",
            kind="comparison",
            recipe_id=recipe_id,
            comparison_id=comparison_id,
            grade="stated",
        )
        return _Card("against", insight, "", "", "", "", comparison_id, set(), 0)

    required = [card(f"FDD-14.req_{index}", "CMP-CHANGE") for index in range(6)]
    lease = card("FDD-14.lease_terms", "CMP-LEASE-COVER")
    kept = _keep_record(required, required + [lease], [item.insight.comparison_id for item in required], 6)
    assert any(item.insight.comparison_id == "FDD-14.lease_terms" for item in kept)


def test_sensitivity_page_claim_prefers_the_sensitivity_exhibit():
    from agetic_cdd_api.fdd_schemas import SlideSpec, SlideTable
    from agetic_cdd_api.services_composer import compose_deal
    from agetic_cdd_api.services_exhibit_bind import fdd_scope

    deal = rl2._rich_deal("deal-sens-title")
    slide = SlideSpec(
        slide_id="ch_qoe_sens",
        layout="section_table_obs",
        chapter="qoe",
        headline="Sensitivities remain outside diligence EBITDA",
        table=SlideTable(
            title="Sensitivities to diligence EBITDA",
            headers=["Case", "EBITDA", "Direction"],
            rows=[["Diligence EBITDA", "220", "Base"], ["Downside case", "198", "downside"]],
        ),
        observations=["Sensitivities are judgemental."],
    )
    composition = compose_deal(
        deal.deal_id,
        deal.rows,
        sector_packs=["recurring_collection"],
        materiality_threshold=20.0,
        pages={"ch_qoe_sens": ["FDD-04"]},
        scopes={"ch_qoe_sens": fdd_scope(slide)},
    )
    page = composition.pages["ch_qoe_sens"]
    title = page.title.text if page.title is not None else ""
    assert "net debt" not in title.lower()
    assert "leverage" not in title.lower()
    if title:
        assert any(word in title.lower() for word in ("sensitivity", "downside", "upside", "ebitda", "shock", "case"))


def test_drivers_that_do_not_add_up_to_the_movement_are_not_stated():
    deal = rl2._rich_deal("deal-untied")
    _set_value(deal, "fin.pl.cost_of_sales", "2024-12-31", 681.0, period_type="FY")
    composition = _compose(deal)
    page = composition.pages["CDD-12"]
    assert not [s for s in page.sentences + page.overflow if s.comparison_id == "CDD-12.cost_of_sales_drivers"]
    assert any("do not add up" in line for line in page.not_compared)
