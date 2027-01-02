"""RL-8 — an independent review pass over analysis pages."""

from __future__ import annotations

import json
from pathlib import Path

import test_comparisons_rl2 as rl2
from agetic_cdd_api.fdd_schemas import KpiTile, RequestListItem, SlideSpec, SlideTable
from agetic_cdd_api.services_composer import apply_to_cdd_pages, apply_to_fdd_slides, compose_deal, rework_page
from agetic_cdd_api.services_review import (
    PageView,
    log_scores,
    max_reworks,
    pass_rates,
    required_tests,
    review_cdd_pages,
    review_composition,
    review_fdd_slides,
    review_page,
    review_policy,
    score_page,
    view_from_draft,
)


def _compose(deal=None, **kwargs):
    deal = deal or rl2._rich_deal()
    return compose_deal(deal.deal_id, deal.rows, sector_packs=["recurring_collection"], materiality_threshold=20.0, **kwargs)


def _requests(n: int = 40) -> list[RequestListItem]:
    return [
        RequestListItem(request_id=f"req_{i}", display_id=f"R{i:02d}", title=f"Provide support for item {i}")
        for i in range(1, n + 1)
    ]


def test_rubric_is_configuration_and_lists_the_six_tests():
    policy = review_policy()
    ids = [item["id"] for item in policy["tests"]]
    assert ids == ["finding", "cause", "comparison", "implication", "ask", "exhibit"]
    assert [item["id"] for item in required_tests("FDD")] == ids
    assert [item["id"] for item in required_tests("CDD")] == ids
    assert max_reworks() == 2
    assert policy["by_report"]["FDD"]["required"]
    assert policy["by_report"]["CDD"]["required"]
    assert policy["pass_rate_target"] == 0.8


def test_rubric_can_be_tuned_by_report_type(monkeypatch):
    policy = review_policy()
    policy = {**policy, "by_report": {**policy["by_report"], "CDD": {"required": ["finding", "exhibit"]}}}
    monkeypatch.setattr("agetic_cdd_api.services_review.review_policy", lambda: policy)
    assert [item["id"] for item in required_tests("CDD")] == ["finding", "exhibit"]
    assert [item["id"] for item in required_tests("FDD")] == [
        "finding", "cause", "comparison", "implication", "ask", "exhibit"
    ]


def test_reviewer_scores_only_the_page_exhibit_and_insights():
    composition = _compose()
    view = view_from_draft(composition.pages["FDD-02"], composition, report_type="FDD")
    scores = {item.test_id: item for item in score_page(view)}
    assert scores["finding"].passed
    assert scores["cause"].passed
    assert scores["comparison"].passed
    assert scores["implication"].passed
    assert scores["exhibit"].passed
    assert not scores["ask"].passed


def test_a_thin_page_fails_the_reasoning_tests():
    view = PageView(
        page_id="thin",
        schedule_ids=["FDD-02"],
        title="Summary",
        lines=["Revenue was 1,150 in FY23 and 1,300 in FY24."],
        exhibit_numbers=[1150.0, 1300.0],
        report_type="FDD",
    )
    failed = [item.test_id for item in score_page(view) if not item.passed]
    assert "finding" in failed
    assert "cause" in failed
    assert "comparison" in failed
    assert "implication" in failed
    assert "ask" in failed


def test_a_page_that_contradicts_its_insight_fails_the_exhibit_test():
    composition = _compose()
    view = view_from_draft(composition.pages["FDD-02"], composition, report_type="FDD")
    view.title = "Revenue fell to GBP 9.9k"
    view.lines = ["Revenue fell."]
    exhibit = next(item for item in score_page(view) if item.test_id == "exhibit")
    assert not exhibit.passed
    assert "fell" in exhibit.detail or "not on the exhibit" in exhibit.detail


def test_rework_replaces_an_ask_that_does_not_cite_a_request():
    composition = _compose()
    page = composition.pages["FDD-08"]
    from agetic_cdd_api.services_composer import Sentence

    unbound = Sentence(
        question="so_what",
        kind="ask",
        template="Ask management to support this figure.",
        text="Ask management to support this figure.",
        insight_ids=[page.sentences[0].insight_ids[0]] if page.sentences and page.sentences[0].insight_ids else [],
        label="Ask",
        rank=0,
    )
    page.sentences = tuple([item for item in page.sentences if item.kind != "ask"] + [unbound])
    updated = rework_page(page, need_kinds=["ask"], ask_text="Provide support for item 1 ({{req:R01}}).", ask_insight_id="R01")
    asks = [item.text for item in updated.sentences if item.kind == "ask"]
    assert asks == ["Provide support for item 1 ({{req:R01}})."]
    assert len(updated.sentences) <= 6
    if any(item.kind == "implication" for item in page.sentences):
        assert any(item.kind == "implication" for item in updated.sentences)


def test_exhibit_does_not_read_another_sentence_direction_into_a_cited_title():
    composition = _compose(pages={"ch_es_kpi": ["FDD-02"]})
    view = view_from_draft(composition.pages["ch_es_kpi"], composition, report_type="FDD")
    exhibit = next(item for item in score_page(view) if item.test_id == "exhibit")
    assert exhibit.passed, exhibit.detail


def test_rework_adds_the_ask_and_a_passing_page_is_not_marked_partial():
    composition = _compose()
    run = review_composition(composition, requests=_requests(), log=False)
    page = next(item for item in run.pages if item.page_id == "FDD-02")
    assert page.passed
    assert page.reworks <= 2
    assert not page.partial
    draft = composition.pages["FDD-02"]
    assert any("{{req:" in line or line.startswith("Provide") for line in draft.lines)


def test_a_page_that_still_fails_after_two_reworks_is_marked_partial_with_the_failed_test():
    composition = _compose()
    run = review_composition(composition, requests=_requests(), log=False)
    page = next(item for item in run.pages if item.partial)
    assert page.reworks == 2
    assert page.failed_tests
    assert page.partial_line.startswith("Partial page, failed review:")
    assert page.failed_tests[0] in page.partial_line
    draft = composition.pages[page.page_id]
    assert draft.partial
    assert "failed review" in draft.partial_reason
    assert any(page.partial_line in line for line in draft.lines)


def test_every_analysis_page_passes_or_is_marked_partial_with_its_failed_test():
    composition = _compose()
    run = review_composition(composition, requests=_requests(), log=False)
    assert {item.page_id for item in run.pages} == set(composition.pages)
    for item in run.pages:
        assert item.passed or (item.partial and item.failed_tests and item.partial_line)
        assert item.reworks <= 2


def test_pass_rates_are_tracked_by_deal_and_by_schedule():
    composition = _compose()
    run = review_composition(composition, requests=_requests(), log=False)
    rates = pass_rates(run)
    assert rates["deal_id"] == composition.deal_id
    assert rates["pages"] == len(run.pages)
    assert "FDD-02" in rates["by_schedule"]
    assert rates["by_schedule"]["FDD-02"]["rate"] == 1.0
    assert 0.0 <= rates["rate"] <= 1.0
    assert rates["target"] == 0.8
    assert "meets_target" in rates
    assert rates["by_schedule"]["FDD-02"]["target"] == 0.8


def test_scores_are_logged_per_run(tmp_path: Path):
    composition = _compose()
    run = review_composition(composition, requests=_requests(), log=False)
    payload = log_scores(run, deal_key="deal-rich", root=tmp_path)
    path = tmp_path / "deal-rich" / "outputs" / "review_scores.jsonl"
    assert path.is_file()
    logged = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])
    assert logged["deal_id"] == composition.deal_id
    assert logged["pages"]
    assert logged["pass_rates"]["by_schedule"]
    assert payload["logged_at"]


def test_review_sends_a_failing_page_back_at_most_twice():
    calls = {"n": 0}

    def rework(view, failed, attempt):
        calls["n"] += 1
        return view

    view = PageView(page_id="thin", schedule_ids=["CDD-02"], title="Page", lines=["None."], report_type="CDD")
    _view, scored = review_page(view, rework=rework)
    assert calls["n"] == 2
    assert scored.partial
    assert scored.failed_tests


def _fdd_slide(slide_id: str) -> SlideSpec:
    return SlideSpec(
        slide_id=slide_id,
        layout="section_table_obs",
        headline="Old headline",
        table=SlideTable(title="Key figures", headers=["Metric", "FY23", "FY24"], rows=[["Revenue", "1,150", "1,300"]]),
        kpis=[KpiTile(label="Revenue", value="1,300")],
        observations=["Revenue was 1,150."],
    )


def test_fdd_slide_review_marks_partial_or_pass_and_shows_the_failed_test():
    composition = _compose(pages={"ch_es_kpi": ["FDD-02"], "ch_intro_1": ["FDD-01"]})
    slides = apply_to_fdd_slides([_fdd_slide("ch_es_kpi"), _fdd_slide("ch_intro_1")], composition)
    reviewed, run = review_fdd_slides(
        slides, deal_key=composition.deal_id, composition=composition, requests=_requests(), log=False
    )
    by_id = {slide.slide_id: slide for slide in reviewed}
    assert by_id["ch_es_kpi"].review_passed is True
    assert by_id["ch_intro_1"].review_passed is False
    assert by_id["ch_intro_1"].review_failed_tests
    assert any(line.startswith("Partial page, failed review:") for line in by_id["ch_intro_1"].observations)
    assert all(item.passed or item.partial for item in run.pages)
    from agetic_cdd_api.services_insights import insight_markers

    for slide in reviewed:
        meta = slide.observation_meta or {}
        for line in slide.observations or []:
            if str(line).lower().startswith("partial page"):
                continue
            if insight_markers(line):
                assert (meta.get(line) or {}).get("insight_ids"), (slide.slide_id, line)


def test_cdd_page_review_marks_partial_or_pass():
    composition = _compose(pages={"S023_h1_growth_drivers": ["CDD-02"], "S037_tam_walkdown": ["CDD-05"]})
    slides = {
        "S023_h1_growth_drivers": {
            "title": {"text": "Old"},
            "elements": {
                "chart": {"type": "chart", "series": [{"values": [1150, 1300]}]},
                "left": {"type": "bullets", "items": [{"text": "Revenue was 1,300."}]},
            },
        },
        "S037_tam_walkdown": {
            "title": {"text": "Old"},
            "elements": {
                "table": {"type": "table", "rows": [["TAM", "50,000"]]},
                "left": {"type": "bullets", "items": [{"text": "The market is large."}]},
            },
        },
    }
    apply_to_cdd_pages(slides, composition)
    run = review_cdd_pages(
        slides, deal_key=composition.deal_id, composition=composition, requests=_requests(), log=False
    )
    assert slides["S023_h1_growth_drivers"]["review_passed"] is True
    tam = slides["S037_tam_walkdown"]
    assert tam["review_passed"] is True or tam["review_failed_tests"]
    if not tam["review_passed"]:
        items = [item["text"] for item in tam["elements"]["left"]["items"]]
        assert any(text.startswith("Partial page, failed review:") for text in items)
    assert all(item.passed or item.partial for item in run.pages)
