"""RL-4 — method rules kept apart from analysis."""

from __future__ import annotations

import copy
import importlib.util
import json
import re
from collections import Counter
from pathlib import Path

import pytest
from pptx import Presentation

from agetic_cdd_api.fdd_schemas import SlideSpec, SlideTable
from agetic_cdd_api.services_fdd_deck_gate import DeckReleaseGate, NamedBlockFlag, stamp_slide_completeness
from agetic_cdd_api.services_fdd_pptx import write_fdd_presentation
from agetic_cdd_api.services_method_rules import (
    cdd_glossary_rows,
    cdd_observation_texts,
    match_method_rule,
    method_policy,
    method_sentences,
    place_cdd_pages,
    place_fdd_slides,
    rule_display,
    strip_method_sentences,
)
from agetic_cdd_api.services_ontology import load_ontology

_API = Path(__file__).resolve().parents[1]
_ROOT = _API.parents[1]
_SAVED_DECKS = sorted((_API / "data" / "deals").glob("*/reports/cdd_deck/_cdd_skill_work/content.json"))


def _page(subtitle: str, takeaway: str, bullets: list[str]) -> dict:
    return {
        "title": {"text": "Retention held through the period", "refs": ["F1"], "kind": "interpretation"},
        "subtitle": {"text": subtitle, "refs": ["F1"], "kind": "fact"},
        "elements": {
            "takeaway": {"type": "text", "text": takeaway, "refs": ["F1"], "kind": "fact"},
            "bullets": {"type": "bullets", "items": [{"text": b, "refs": ["F1"], "kind": "fact"} for b in bullets]},
            "table": {"type": "table", "columns": ["Year", "Note"], "rows": [["FY24", "A missing year is not interpolated."]]},
        },
    }


def _fired_once(page: dict) -> None:
    shown = [*page.get("method_footer", []), *page.get("method_notes", [])]
    assert len(shown) == len(set(shown))
    for rule_id in page["rules_fired"]:
        display = rule_display(rule_id)
        if display.place == "footer":
            assert page["method_footer"].count(display.text) == 1
        elif display.place == "notes":
            assert sum(display.text in note for note in page["method_notes"]) == 1


def test_every_rule_carries_display_text_and_a_place() -> None:
    places = set(method_policy()["places"])
    for rule in load_ontology().b["rules"]:
        display = rule.get("display") or {}
        assert display.get("text"), rule["id"]
        assert display.get("place") in places, rule["id"]
        if display["place"] == "glossary":
            assert display.get("term"), rule["id"]
    methods = [rule for rule in load_ontology().b["rules"] if rule["type"] == "method"]
    assert methods and all(rule.get("matches") for rule in methods)


def test_method_rule_config_carries_no_deal_content() -> None:
    methods = [rule for rule in load_ontology().b["rules"] if rule["type"] == "method"]
    blob = json.dumps(methods)
    assert not re.search(r"(?i)\b(Umoja|VHP|CalFoods|Compost\s*Crew|Project\s+Nova|Baytown)\b", blob)
    assert not re.search(r"\d", json.dumps([rule["display"]["text"] for rule in methods]))


def test_sentences_are_matched_to_rules() -> None:
    assert match_method_rule("A missing month is not interpolated.") == "M-02"
    assert match_method_rule("Plan years carry a P suffix and are not results.") == "M-01"
    assert match_method_rule("It is not a recommendation to invest.") == "M-17"
    assert match_method_rule("Revenue grew because pricing rose.") is None
    assert match_method_rule("They sit inside 1,200 accounts, so they are not added again.") is None
    assert match_method_rule("Each stored year is shown on its own. [M-02]") == "M-02"
    kept, fired = strip_method_sentences("Each stored year is shown on its own. [M-02]")
    assert kept == ""
    assert fired == ["M-02"]
    kept, fired = strip_method_sentences("Each point is the rate stored for that year. A missing year is not interpolated.")
    assert kept == "Each point is the rate stored for that year."
    assert fired == ["M-02"]
    assert strip_method_sentences("Churn rose in the latest year.") == ("Churn rose in the latest year.", [])


def test_cdd_observation_slots_lose_method_sentences_and_rules_appear_once() -> None:
    slides = {
        "S020_retention": _page(
            "Each point is the rate stored for that year. A missing year is not interpolated.",
            "Retention held at the workbook rate. Plan years are not added to this curve.",
            ["Churn rose in the latest year.", "A missing month is not interpolated.", "It is not a recommendation to invest."],
        ),
        "S002_disclaimer": _page("It is not a recommendation to invest.", "Plan years carry a P suffix and are not results.", []),
    }
    fired = place_cdd_pages(slides, exempt_pages={"S002_disclaimer"})
    page = slides["S020_retention"]
    assert method_sentences(cdd_observation_texts(page)) == []
    assert page["subtitle"]["text"] == "Each point is the rate stored for that year."
    assert page["elements"]["takeaway"]["text"] == "Retention held at the workbook rate."
    assert [item["text"] for item in page["elements"]["bullets"]["items"]] == ["Churn rose in the latest year."]
    assert page["elements"]["table"]["rows"][0][1] == "A missing year is not interpolated."
    assert set(page["rules_fired"]) == {"M-01", "M-02", "M-17"}
    _fired_once(page)
    assert "It is not a recommendation to invest." in slides["S002_disclaimer"]["subtitle"]["text"]
    assert "rules_fired" not in slides["S002_disclaimer"]
    assert cdd_glossary_rows(fired) == [("P (suffix)", rule_display("M-01").text)]


@pytest.mark.skipif(not _SAVED_DECKS, reason="no saved CDD builds in data/deals")
@pytest.mark.parametrize("path", _SAVED_DECKS, ids=lambda p: p.parts[-5])
def test_saved_cdd_decks_keep_method_rules_out_of_observations(path: Path) -> None:
    from agetic_cdd_api.report_cdd_skill import _method_pages, skill_dir

    exempt = _method_pages(skill_dir())
    slides = copy.deepcopy(json.loads(path.read_text())["slides"])
    place_cdd_pages(slides, exempt_pages=exempt)
    for sid, payload in slides.items():
        if sid in exempt:
            continue
        for page in payload if isinstance(payload, list) else [payload]:
            if not isinstance(page, dict):
                continue
            assert method_sentences(cdd_observation_texts(page)) == [], sid
            if page.get("rules_fired"):
                _fired_once(page)


def test_fdd_observations_lose_method_sentences() -> None:
    slides = [
        SlideSpec(
            slide_id="ch_qoe_sens",
            layout="section_table_obs",
            chapter="qoe",
            headline="Diligence EBITDA rests on three treatments",
            observations=[
                "Sensitivities are judgemental and are not added to diligence EBITDA.",
                "Required-to-go uses plan EBITDA less YTD EBITDA (never net loss as delivery).",
                "Plan years carry a P suffix and are not results.",
                "Owner costs were normalised.",
            ],
            footnotes=["Completeness: complete"],
        ),
        SlideSpec(
            slide_id="ch_app_glossary",
            layout="glossary",
            chapter="appendix",
            table=SlideTable(title="Glossary", headers=["Term", "Definition"], rows=[["LTM", "Last twelve months"]]),
        ),
    ]
    placed = place_fdd_slides(slides)
    slide, glossary = placed
    assert slide.observations == ["Owner costs were normalised."]
    assert set(slide.rules_fired) == {"M-18", "M-19", "M-01"}
    assert slide.method_footer == [rule_display("M-18").text]
    assert slide.notes == [f"M-19: {rule_display('M-19').text}"]
    assert slide.footnotes == ["Completeness: complete"]
    assert ["P (suffix)", rule_display("M-01").text] in glossary.table.rows
    again = place_fdd_slides(placed)
    assert again[0].method_footer == slide.method_footer and again[0].notes == slide.notes
    assert Counter(row[0] for row in again[1].table.rows)["P (suffix)"] == 1


def test_blocked_fdd_slide_moves_the_rule_out_of_observations() -> None:
    gate = DeckReleaseGate(
        allowed=False,
        deal_id="rl4-blocked",
        open_blocks=[NamedBlockFlag(code="R-PL-01", schedule_id="FDD-02", message="Revenue does not tie")],
    )
    slide = SlideSpec(slide_id="ch_qoe_bridge", layout="section_table_obs", chapter="qoe", observations=["Owner costs were normalised."])
    stamped = stamp_slide_completeness([slide], gate)[0]
    assert stamped.completeness_state == "blocked"
    assert not any("Blocked by" in line for line in stamped.observations)
    assert "R-PL-01" in stamped.rules_fired
    placed = place_fdd_slides([stamped])[0]
    assert placed.method_footer == [rule_display("R-PL-01").text]


def test_fdd_pptx_prints_footer_rules_and_notes(tmp_path: Path) -> None:
    slide = SlideSpec(
        slide_id="ch_trading",
        layout="section_table_obs",
        chapter="trading",
        headline="Trading held",
        source="Management accounts",
        observations=["Sensitivities are judgemental and are not added to diligence EBITDA.", "Margin held."],
        notes=["Analyst: check the bridge."],
    )
    out = write_fdd_presentation(tmp_path / "deck.pptx", [slide])
    prs = Presentation(str(out))
    page = prs.slides[0]
    texts = [shape.text_frame.text for shape in page.shapes if shape.has_text_frame]
    assert any(rule_display("M-18").text in text and "Management accounts" in text for text in texts)
    assert not any(text.startswith("Sensitivities are judgemental") for text in texts)
    assert "Analyst: check the bridge." in page.notes_slide.notes_text_frame.text


def test_cdd_renderer_prints_method_footer_and_notes() -> None:
    spec = importlib.util.spec_from_file_location("render_deck", _ROOT / "tools" / "cdd-report-builder" / "scripts" / "render_deck.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    page = {"title": {"text": "T", "refs": [], "kind": "fact"}, "method_notes": ["M-03: A note."], "method_footer": ["A footer."]}
    notes = module.notes_text("S1", page, {}, [], [])
    assert "METHOD RULES" in notes and "M-03: A note." in notes
    assert "A footer." not in notes.split("METHOD RULES")[0]
