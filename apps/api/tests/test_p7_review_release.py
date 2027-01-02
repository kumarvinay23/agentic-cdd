"""P7 — bound-insight review, blocking inspection, five-room proof and a held-out build."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml

import test_comparisons_rl2 as rl2
from agetic_cdd_api.fdd_schemas import SlideSpec, SlideTable
from agetic_cdd_api.services_comparisons import comparison_facts, with_annual_rollups
from agetic_cdd_api.services_composer import analysis_schedules, compose_deal
from agetic_cdd_api.services_deck_pages import primary_pages
from agetic_cdd_api.services_fdd_pptx import write_fdd_presentation
from agetic_cdd_api.services_release import (
    deck_faults,
    load_answer_key,
    recall_threshold,
    rendered_deck_text,
    rendered_leakage_faults,
    score_deal,
    strict_checks_enforced,
)
from agetic_cdd_api.services_review import PageView, pass_rate_target, review_composition, score_page, view_from_fdd_slide

_URL = os.environ.get("AGETIC_CDD_DATABOOK_DATABASE_URL", "").strip() or os.environ.get("DATABOOK_URL", "").strip()
_KEYS = Path(__file__).resolve().parent / "fixtures" / "release"
_DEALS = Path(__file__).resolve().parents[1] / "data" / "deals"


def _pages():
    pages = {schedule: [schedule] for schedule in analysis_schedules()}
    pages.update(primary_pages("FDD"))
    pages.update(primary_pages("CDD"))
    return pages


def _rooms():
    payload = yaml.safe_load((_KEYS / "rooms.yaml").read_text()) or {}
    return list(payload.get("rooms") or []), dict(payload.get("held_out") or {})


def test_review_scores_bound_insights_not_labels_or_keywords():
    view = PageView(
        page_id="labelled",
        schedule_ids=["FDD-02"],
        title="Revenue overview",
        lines=["Against what: revenue rose versus last year.", "So what: this matters."],
        labels={
            "Against what: revenue rose versus last year.": "Against what",
            "So what: this matters.": "So what",
            "Ask: Provide the missing support.": "Ask",
        },
        exhibit_numbers=[1150.0, 1300.0],
        report_type="FDD",
    )
    view.lines.append("Ask: Provide the missing support.")
    failed = {item.test_id for item in score_page(view) if not item.passed}
    assert {"finding", "cause", "comparison", "implication", "ask"} <= failed


def test_exhibit_direction_uses_the_line_that_cites_the_insight():
    from agetic_cdd_api.services_insights import Insight, InsightResult
    from agetic_cdd_api.services_review import _agrees_with_exhibit

    fall = Insight(
        insight_id="ins-fall",
        deal_id="deal-rich",
        schedule_id="FDD-02",
        recipe_id="TREND",
        kind="trend",
        grade="high",
        results=[InsightResult(name="change", value=-554.2, unit_type="CURRENCY", currency="USD")],
    )
    rise = Insight(
        insight_id="ins-rise",
        deal_id="deal-rich",
        schedule_id="FDD-02",
        recipe_id="TREND",
        kind="trend",
        grade="high",
        results=[InsightResult(name="change", value=1543.0, unit_type="CURRENCY", currency="USD")],
    )
    view = PageView(
        page_id="mixed",
        schedule_ids=["FDD-02"],
        title="Earnings fell — revenue rose",
        lines=["Revenue rose.", "EBITDA fell, as revenue rose."],
        insight_ids=["ins-fall", "ins-rise"],
        insights=[fall, rise],
        bound_insights=[fall, rise],
        line_insights={
            "Revenue rose.": ["ins-rise"],
            "EBITDA fell, as revenue rose.": ["ins-fall"],
        },
        report_type="FDD",
    )
    ok, detail = _agrees_with_exhibit(view)
    assert ok, detail


def test_review_attributes_a_page_to_its_own_schedule():
    deal = rl2._rich_deal()
    composition = compose_deal(deal.deal_id, deal.rows, sector_packs=["recurring_collection"], materiality_threshold=20.0)
    slide = SlideSpec(
        slide_id="ch_es_kpi",
        layout="section_table_obs",
        headline="Old",
        table=SlideTable(title="Key figures", headers=["Metric", "FY24"], rows=[["Revenue", "1,300"]]),
        observations=["Revenue was 1,300."],
        schedule_ids=["FDD-02"],
    )
    view = view_from_fdd_slide(slide, composition)
    assert view.schedule_ids == ["FDD-02"]
    other = slide.model_copy(update={"schedule_ids": ["FDD-07"]})
    attributed = view_from_fdd_slide(other, composition)
    assert attributed.schedule_ids == ["FDD-07"]
    assert all(item.schedule_id == "FDD-07" for item in attributed.insights)


def test_pass_rate_target_is_configuration():
    assert pass_rate_target() == 0.8
    assert strict_checks_enforced()


def test_review_reports_pass_rate_against_the_target():
    deal = rl2._rich_deal()
    composition = compose_deal(deal.deal_id, deal.rows, sector_packs=["recurring_collection"], materiality_threshold=20.0)
    run = review_composition(composition, requests=[], log=False)
    rates = run.as_dict()["pass_rates"]
    assert rates["target"] == 0.8
    assert rates["by_schedule"]
    assert all("meets_target" in row for row in rates["by_schedule"].values())


@pytest.mark.skipif(not _URL, reason="databook URL not set")
def test_held_out_room_builds_end_to_end(tmp_path: Path):
    _scored, held = _rooms()
    assert held.get("deal_id")
    rows = with_annual_rollups(comparison_facts(held["deal_id"]))
    assert rows
    composition = compose_deal(held["deal_id"], rows, pages=_pages(), sector_packs=held.get("sector_packs") or None)
    key = load_answer_key(_KEYS / held["key"])
    scored = score_deal(composition, key)
    assert not scored.golden_fact_faults, scored.golden_fact_faults
    assert scored.recall >= recall_threshold(), [hit for hit in scored.hits if not hit.found]
    review_composition(composition, log=False)
    gate = deck_faults(composition)
    assert gate.passed, gate.as_dict()
    slides = []
    for page in composition.pages.values():
        if not page.title:
            continue
        slides.append(
            SlideSpec(
                slide_id=page.page_id,
                layout="section_table_obs",
                chapter="analysis",
                headline=page.title.text,
                table=SlideTable(title="Key figures", headers=["Line", "Value"], rows=[["Exhibit", "—"]]),
                observations=[sentence.text for sentence in page.sentences],
                observation_meta={sentence.text: {"label": sentence.label, "insight_ids": list(sentence.insight_ids)} for sentence in page.sentences},
                schedule_ids=list(page.schedule_ids),
                narrative_insight_ids=list(dict.fromkeys(i for sentence in page.sentences for i in sentence.insight_ids)),
            )
        )
    assert slides
    path = write_fdd_presentation(tmp_path / "held_out.pptx", slides[:8])
    assert path.is_file()
    assert rendered_deck_text(path)


@pytest.mark.skipif(not _URL, reason="databook URL not set")
def test_rendered_decks_do_not_leak_rounded_figures():
    rooms, _held = _rooms()
    identities = {}
    decks = {}
    facts_by_deal = {}
    for room in rooms:
        key = load_answer_key(_KEYS / room["key"])
        identities[room["deal_id"]] = {
            "names": room.get("names") or [],
            "figures": [item["value"] for item in key.get("golden_facts") or [] if item.get("value") is not None],
        }
        facts_by_deal[room["deal_id"]] = [
            float(row["value"]) for row in comparison_facts(room["deal_id"]) if row.get("value") is not None
        ]
        folder = _DEALS / room["id"] / "reports"
        texts = []
        for report_dir in ("fdd_report", "cdd_deck"):
            found = sorted((folder / report_dir).glob("*.pptx"), key=lambda path: path.stat().st_mtime) if (folder / report_dir).is_dir() else []
            found = [path for path in found if not path.name.startswith("~$")]
            if found:
                texts.append(rendered_deck_text(found[-1]))
        if texts:
            decks[room["deal_id"]] = "\n".join(texts)
    if len(decks) < 2:
        pytest.skip("fewer than two rendered rooms")
    faults = rendered_leakage_faults(decks, identities, facts_by_deal=facts_by_deal)
    assert faults == []
