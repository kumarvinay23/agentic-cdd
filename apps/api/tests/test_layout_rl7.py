"""RL-7 — layout sized to content: nothing is cut, and what does not fit goes to the notes."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from pptx import Presentation
from pptx.util import Inches

import test_comparisons_rl2 as rl2
from agetic_cdd_api import services_fdd_pptx as fdd_pptx
from agetic_cdd_api.fdd_schemas import KpiTile, SlideSpec, SlideTable
from agetic_cdd_api.report_cdd_deck_v4 import _clean
from agetic_cdd_api.report_cdd_skill import skill_dir
from agetic_cdd_api.services_composer import compose_deal, layout_policy
from agetic_cdd_api.services_fdd_format import fit_text

sys.path.insert(0, str(Path(skill_dir()) / "scripts"))
from lib.fit import fit_paragraphs, text_width_pt  # noqa: E402

LONG = "The movement in this line is explained by several items that each need a document behind them. "
PANEL_LAYOUTS = [
    "section_table_obs",
    "section_chart_obs",
    "kpi_strip",
    "adj_detail",
    "findings_rank",
    "request_table",
    "ledger_table",
    "glossary",
]


def _line(index: int, repeat: int = 4) -> str:
    return f"Point {index:02d}. " + (LONG * repeat).strip()


def _slide_text(slide) -> str:
    parts = []
    for shape in slide.shapes:
        if shape.has_text_frame:
            parts.append(shape.text_frame.text)
        if getattr(shape, "has_table", False) and shape.has_table:
            parts.extend(cell.text for row in shape.table.rows for cell in row.cells)
    return "\n".join(parts)


def _render(spec: SlideSpec):
    prs = Presentation()
    prs.slide_width, prs.slide_height = fdd_pptx.SLIDE_W, fdd_pptx.SLIDE_H
    slide = fdd_pptx.render_slide(prs, spec)
    notes = slide.notes_slide.notes_text_frame.text if slide.has_notes_slide else ""
    return _slide_text(slide), notes


# ------------------------------------------------------------------ measuring


def test_text_is_measured_with_a_real_or_conservative_font():
    line = "Revenue rose to a higher figure than the prior year"
    for family in ("arial", "calibri"):
        assert text_width_pt(line, 14, family=family) > len(line) * 14 * 0.35


def test_the_lowest_ranked_paragraph_moves_first_and_no_text_changes():
    items = [{"text": _line(i), "rank": rank} for i, rank in enumerate([0, 3, 1, 2])]
    items.append({"text": "Marker.", "pin": True})
    size, kept, moved = fit_paragraphs(items, 300, 180, 10.5, 9, family="arial")
    assert 9 <= size <= 10.5
    assert moved and [m["rank"] for m in moved] == sorted(m["rank"] for m in moved)
    assert max(k["rank"] for k in kept if not k.get("pin")) < min(m["rank"] for m in moved)
    assert kept[-1]["text"] == "Marker."
    assert sorted(x["text"] for x in kept + moved) == sorted(x["text"] for x in items)


def test_a_panel_holds_at_most_the_policy_number_of_paragraphs():
    limit = layout_policy()["max_paragraphs"]
    items = [{"text": f"Short {i}."} for i in range(limit + 4)]
    _size, kept, moved = fit_paragraphs(items, 600, 600, 10.5, 9, max_items=limit, family="arial")
    assert [k["text"] for k in kept] == [f"Short {i}." for i in range(limit)]
    assert len(moved) == 4


def test_a_restating_paragraph_moves_before_a_lower_ranked_implication():
    items = [
        {"text": "Revenue came to USD 8.1m, 3.0% higher than USD 7.8m.", "rank": 1},
        {"text": "Gross profit came to USD 2.51m, 0.0% higher than USD 2.51m.", "rank": 3},
        {"text": "EBITDA came to USD 439.2k, 11.8% lower than USD 497.9k.", "rank": 4},
        {"text": "Reaching EBITDA of USD 859.0k needs a further USD 419.8k, USD 84.0k a month.", "rank": 5},
        {"text": "Ask: provide the latest forecast.", "rank": 0, "pin": True},
        {"text": "Partial page, failed review: explains a cause.", "rank": 6, "pin": True},
        {"text": "The lead claim stays on the page.", "rank": 0, "pin": True},
        {"text": "A further comparison that does not restate the exhibit.", "rank": 2},
    ]
    shown = ["Revenue", "7,817", "8,055", "3.0%", "Gross profit", "2,513", "2,514", "0.0%", "EBITDA", "498", "439", "-11.8%"]
    _size, kept, moved = fit_paragraphs(items, 600, 600, 10.5, 9, max_items=6, min_items=3, family="arial", shown=shown)
    kept_text = [item["text"] for item in kept]
    assert "Reaching EBITDA of USD 859.0k needs a further USD 419.8k, USD 84.0k a month." in kept_text
    assert any("439.2k" in item["text"] or "2.51m" in item["text"] or "8.1m" in item["text"] for item in moved)
    assert len([item for item in kept if not str(item["text"]).lower().startswith("partial page")]) <= 6


def test_helpers_no_longer_shorten_strings():
    text = (LONG * 6).strip()
    assert fit_text(text, max_chars=60) == text
    assert _clean(text) == text


# ------------------------------------------------------------------ FDD deck


@pytest.mark.parametrize("layout", PANEL_LAYOUTS)
def test_every_line_is_on_the_slide_or_in_its_notes(layout):
    observations = [_line(i) for i in range(9)]
    footnotes = ["Basis: unaudited.", _line(20), "A third footnote.", "A fourth footnote."]
    spec = SlideSpec(
        slide_id="x",
        layout=layout,
        headline="A headline long enough to wrap, " * 6,
        table=SlideTable(headers=["Item", "Notes"], rows=[["One", (LONG * 3).strip()]]),
        observations=observations,
        footnotes=footnotes,
        kpis=[KpiTile(label=f"Tile {i}", value=f"{i}m") for i in range(8)],
    )
    shown, notes = _render(spec)
    for text in observations + footnotes:
        assert text in shown or text in notes, (layout, text[:40])
    assert spec.headline.strip() in shown
    assert (LONG * 3).strip() in shown
    for tile in spec.kpis:
        if layout == "kpi_strip":
            assert tile.label in shown or f"{tile.label}: {tile.value}" in notes


def test_composed_paragraphs_are_labelled_and_overflow_keeps_the_best_ranked():
    labels = layout_policy()["paragraph_labels"]
    lines = [_line(i, repeat=7) for i in range(6)]
    spec = SlideSpec(
        slide_id="x",
        layout="section_table_obs",
        headline="Title",
        table=SlideTable(headers=["Item"], rows=[["One"]]),
        observations=lines,
        observation_meta={line: {"label": labels["trend"], "rank": 5 - i} for i, line in enumerate(lines)},
    )
    shown, notes = _render(spec)
    assert f"{labels['trend']}: Point 05." in shown
    assert lines[0] not in shown
    assert f"Moved from the page: {labels['trend']}: {lines[0]}" in notes


def test_a_long_table_shrinks_its_type_before_leaving_the_slide():
    rows = [[f"Request {i}", (LONG * 2).strip(), "High"] for i in range(16)]
    prs = Presentation()
    prs.slide_width, prs.slide_height = fdd_pptx.SLIDE_W, fdd_pptx.SLIDE_H
    slide = fdd_pptx.render_slide(
        prs, SlideSpec(slide_id="x", layout="request_table", table=SlideTable(headers=["Request", "Why", "Priority"], rows=rows))
    )
    table = next(s for s in slide.shapes if getattr(s, "has_table", False) and s.has_table).table
    assert table.cell(1, 0).text_frame.paragraphs[0].runs[0].font.size.pt < 8
    assert table.columns[1].width > table.columns[0].width
    assert [table.cell(i + 1, 1).text for i in range(16)] == [row[1] for row in rows]


# ------------------------------------------------------------------ CDD deck


def test_cdd_bullets_label_insights_and_move_the_rest_to_notes():
    import render_deck

    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    box = slide.shapes.add_textbox(0, 0, Inches(5), Inches(2))
    items = [{"text": _line(i, repeat=2), "label": "Why", "rank": i} for i in range(5)]
    page: dict = {"notes": "Analyst note."}
    log = render_deck.Log()
    render_deck.render_bullets(box, {"items": items}, "S1", "body", log, page)
    shown = box.text_frame.text
    assert "Why: Point 00." in shown
    for item in items:
        assert item["text"] in shown or item["text"] in page["notes"]
    assert log.items[0]["moved_to_notes"] >= 1 and page["notes"].startswith("Analyst note.")


def test_cdd_evidence_notes_keep_whole_facts():
    import render_deck

    fact = (LONG * 4).strip()
    notes = render_deck.notes_text(
        "S1", {"elements": {"t": {"text": fact, "kind": "fact", "refs": ["F1"]}}}, {"F1": {"text": fact}}, [], []
    )
    assert notes.count(fact) == 2


def test_cdd_source_line_keeps_every_document():
    import render_deck

    facts = {
        f"F{i}": {"module_title": "Module", "citations": {"doc": [f"A rather long document name number {i}.xlsx"], "web": []}}
        for i in range(30)
    }
    line = render_deck.source_line(list(facts), facts, {}, False)
    assert "number 29" in line


@pytest.mark.parametrize("name", ["takeaway", "lead"])
def test_cdd_block_too_long_for_its_box_moves_whole_to_notes(name):
    import render_deck

    prs = Presentation()
    box = prs.slides.add_slide(prs.slide_layouts[6]).shapes.add_textbox(0, 0, Inches(6), Inches(0.5))
    text = (LONG * 8).strip()
    page: dict = {}
    render_deck.render_text(box, {"text": text}, "S1", name, render_deck.Log(), page)
    assert box.text_frame.text == layout_policy()["see_notes"]
    assert text in page["notes"]


# ------------------------------------------------------------------ composer


def test_composed_sentences_carry_a_label_and_a_distinct_rank():
    deal = rl2._rich_deal()
    composition = compose_deal(deal.deal_id, deal.rows, sector_packs=["recurring_collection"], materiality_threshold=20.0)
    labels = layout_policy()["paragraph_labels"]
    limit = layout_policy()["max_paragraphs"]
    assert any(len(page.sentences) > 4 for page in composition.pages.values())
    for page in composition.pages.values():
        assert len(page.lines) <= limit, page.page_id
        assert all(s.label == labels[s.kind] for s in page.sentences + page.overflow)
        ranks = [s.rank for s in page.sentences + page.overflow]
        assert len(set(ranks)) == len(ranks), page.page_id
        if page.overflow:
            assert max(s.rank for s in page.sentences) < min(s.rank for s in page.overflow)


def test_the_deck_slide_carries_labels_for_the_renderer():
    from agetic_cdd_api.services_composer import apply_to_fdd_slides

    deal = rl2._rich_deal()
    composition = compose_deal(
        deal.deal_id, deal.rows, sector_packs=["recurring_collection"], materiality_threshold=20.0,
        pages={"ch_es_kpi": ["FDD-02"]},
    )
    start = SlideSpec(slide_id="ch_es_kpi", layout="kpi_strip", observations=["The lease is not in the data room."])
    slide = apply_to_fdd_slides([start], composition)[0]
    page = composition.pages["ch_es_kpi"]
    assert slide.observation_meta[page.sentences[0].text]["label"] == page.sentences[0].label
    drafted = "The lease is not in the data room."
    assert drafted not in slide.observations
    assert any(drafted in note for note in slide.notes)
    shown, _notes = _render(slide)
    assert f"{page.sentences[0].label}: {page.sentences[0].text}" in shown
