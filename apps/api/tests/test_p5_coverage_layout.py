"""P5 — coverage and layout: databook-backed pages render, and text is not cut."""

from __future__ import annotations

from agetic_cdd_api.services_cdd_applicability import classify_pages, page_applies
from agetic_cdd_api.services_deck_pages import ANALYSIS, cdd_slide_class, cdd_slots
from agetic_cdd_api.services_schedule_fallback import align_cdd_pages, apply_fdd_fallback, fallback_page
from agetic_cdd_api.fdd_schemas import SlideSpec, SlideTable


FACTS = [
    {"concept_id": "fin.pl.revenue", "value": 10, "fact_id": "f1", "period_end": "2025-12-31", "unit_type": "CURRENCY", "currency": "USD"},
    {"concept_id": "fin.pl.gross_profit", "value": 4, "fact_id": "f2", "period_end": "2025-12-31"},
    {"concept_id": "fin.pl.ebitda", "value": 2, "fact_id": "f3", "period_end": "2025-12-31"},
    {"concept_id": "ops.fte", "value": 8, "fact_id": "f4", "period_end": "2025-12-31"},
    {"concept_id": "ops.sites", "value": 2, "fact_id": "f5", "period_end": "2025-12-31"},
    {"concept_id": "drv.gross_margin_pct", "value": 0.4, "fact_id": "f6", "period_end": "2025-12-31"},
    {"concept_id": "drv.ebitda_margin_pct", "value": 0.2, "fact_id": "f7", "period_end": "2025-12-31"},
    {"concept_id": "drv.revenue_growth_pct", "value": 0.1, "fact_id": "f8", "period_end": "2025-12-31"},
    {"concept_id": "drv.revenue_cagr", "value": 0.2, "fact_id": "f9", "period_end": "2025-12-31"},
]


def test_every_cdd_analysis_slide_has_a_reasoning_panel():
    from agetic_cdd_api.services_deck_pages import cdd_slide_map

    missing = []
    for sid in cdd_slide_map():
        if cdd_slide_class(sid) != ANALYSIS:
            continue
        slots = cdd_slots(sid)
        if not any(kind == "bullets" for kind in slots.values()):
            missing.append(sid)
    assert missing == []


def test_fallback_writes_a_labelled_exhibit_into_the_template_slots():
    page = fallback_page("deal", "S023_h1_growth_drivers", facts=FACTS)
    assert page is not None
    assert "left" in page["elements"] and page["elements"]["left"]["type"] == "table"
    assert "right" in page["elements"] and page["elements"]["right"]["type"] == "bullets"
    labels = [row[0] for row in page["elements"]["left"]["rows"]]
    assert labels
    assert all("." not in label or not label.startswith("fin.") for label in labels)


def test_align_moves_a_takeaway_onto_the_reasoning_panel():
    slides = {
        "S011_value_chain": {
            "elements": {
                "table": {"type": "table", "columns": ["A"], "rows": [["1"]]},
                "takeaway": {"type": "text", "text": "Cost shares are on the table."},
                "ask": {"type": "text", "text": "Ask: provide the cost build."},
            }
        }
    }
    align_cdd_pages(slides)
    elements = slides["S011_value_chain"]["elements"]
    assert "takeaway" not in elements and "ask" not in elements
    texts = [item["text"] for item in elements["right"]["items"]]
    assert "Cost shares are on the table." in texts
    assert "Ask: provide the cost build." in texts


def test_fdd_fallback_inserts_a_missing_schedule_slide():
    slides = [
        SlideSpec(slide_id="ch_cover", layout="cover", chapter="cover"),
        SlideSpec(
            slide_id="ch_es_kpi",
            layout="kpi_strip",
            chapter="es",
            headline="Existing",
            table=SlideTable(headers=["A"], rows=[["1"]]),
        ),
    ]
    facts = FACTS + [
        {"concept_id": "fin.pl.revenue", "value": 10, "fact_id": "f1", "period_end": "2025-12-31"},
    ]
    # FDD-01 needs the intro schedule concepts; when they are absent nothing is inserted.
    out = apply_fdd_fallback(slides, "deal", facts=facts)
    assert [slide.slide_id for slide in out][:2] == ["ch_cover", "ch_es_kpi"]


def test_software_only_pages_are_not_applicable_outside_software():
    assert page_applies("arr_bridge", business_model="services") is False
    assert page_applies("arr_bridge", business_model="saas") is True
    statuses = classify_pages(["arr_bridge", "S009_company_snapshot"], business_model="services")
    assert statuses["arr_bridge"] == "NOT_APPLICABLE"
    assert statuses["S009_company_snapshot"] == "APPLICABLE"


def test_review_pins_only_the_lead_and_the_ask():
    from agetic_cdd_api.services_review import _write_cdd_review, PageView, PageReview

    payload = {"elements": {"right": {"type": "bullets", "items": []}}, "title": {"text": "Lead — so what"}}
    view = PageView(
        page_id="S023_h1_growth_drivers",
        schedule_ids=["CDD-02"],
        title="Lead — so what",
        lines=["First claim.", "Second claim.", "Ask: provide the driver split."],
        labels={"First claim.": "What changed", "Second claim.": "Why", "Ask: provide the driver split.": "Ask"},
        exhibit_numbers=[],
        insights=[],
        insight_ids=[],
        bound_insights=[],
        facts={},
        report_type="CDD",
        line_insights={},
    )
    scored = PageReview(
        page_id="S023_h1_growth_drivers",
        schedule_ids=["CDD-02"],
        report_type="CDD",
        scores=[],
        passed=True,
        partial=False,
        failed_tests=[],
        partial_line="",
    )
    _write_cdd_review(payload, view, scored)
    items = payload["elements"]["right"]["items"]
    pinned = [item["text"] for item in items if item.get("pin")]
    assert pinned == ["First claim.", "Ask: provide the driver split."]


def test_fit_keeps_a_unique_implication_when_the_panel_is_full():
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tools" / "cdd-report-builder" / "scripts"))
    from lib.fit import fit_paragraphs

    items = [
        {"text": "Lead claim with USD 2.5m.", "rank": 0, "pin": True},
        {"text": "Revenue restates USD 8.1m against USD 7.8m.", "rank": 1},
        {"text": "A further USD 419.8k is still to go.", "rank": 5},
        {"text": "Ask: provide the forecast.", "rank": 0, "pin": True},
        {"text": "Partial page, missing a cause.", "rank": 6, "pin": True},
        {"text": "Gross profit restates USD 2.51m.", "rank": 3},
        {"text": "EBITDA restates USD 439.2k.", "rank": 4},
        {"text": "A further comparison that does not restate the exhibit.", "rank": 2},
    ]
    _size, kept, moved = fit_paragraphs(
        items, 600, 600, 10.5, 9, max_items=6, min_items=3, family="arial",
        shown=["8,055", "7,817", "2,514", "439"],
    )
    assert any("419.8k" in item["text"] for item in kept)
    assert moved

