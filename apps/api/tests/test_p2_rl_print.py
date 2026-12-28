"""P2 — CDD Why alignment, partial review print, appendix asks, duplicate lines."""

from __future__ import annotations

from agetic_cdd_api.fdd_schemas import RequestListDoc, RequestListItem, SlideSpec
from agetic_cdd_api.services_exhibit_bind import align_cdd_reasoning, bind_cdd_title, dedupe_cdd_lines
from agetic_cdd_api.services_fdd_register import attach_fdd_asks
from agetic_cdd_api.services_review import review_cdd_pages


def test_cdd_why_stays_on_the_title_period_and_subject() -> None:
    fy24 = {
        "title": {"text": "Revenue up 18.0% to USD 4.2m in FY24"},
        "elements": {
            "chart": {"type": "chart", "categories": ["FY23", "FY24"], "values": [3.6, 4.2], "title": "Revenue"},
            "left": {
                "type": "bullets",
                "items": [
                    {"text": "Revenue rose to USD 4.2m in FY24.", "label": "What changed"},
                    {
                        "text": "Revenue moved from USD 4.2m in FY24 to USD 4.8m in FY25, driven by Route Sales.",
                        "label": "Why",
                    },
                    {
                        "text": "Revenue came to USD 2.1m in the YTD to Jun-26, higher than the prior YTD.",
                        "label": "Against what",
                    },
                ],
            },
        },
    }
    align_cdd_reasoning(fy24, page_id="S009_company_snapshot")
    labels = {
        item.get("label"): item.get("text")
        for item in fy24["elements"]["left"]["items"]
        if isinstance(item, dict)
    }
    assert "FY25" not in str(labels.get("Why") or "")
    assert "YTD" not in str(labels.get("Against what") or "")
    assert "No matching insight" in str(labels.get("Why") or "")
    retention = {
        "title": {"text": "Revenue compounding at 12.0% a year"},
        "elements": {
            "chart": {"type": "chart", "categories": ["GRR", "NRR"], "values": [91.0, 104.0], "title": "Retention %"},
            "left": {
                "type": "bullets",
                "items": [
                    {
                        "text": "Revenue moved from USD 4.2m in FY24 to USD 4.8m in FY25, driven by Route Sales.",
                        "label": "Why",
                    },
                    {
                        "text": "Revenue came to USD 4.8m in FY25, 14.0% higher than in FY24.",
                        "label": "Against what",
                    },
                ],
            },
        },
    }
    bind_cdd_title(retention, page_id="S048_downturn_resilience")
    align_cdd_reasoning(retention, page_id="S048_downturn_resilience")
    why = next(item["text"] for item in retention["elements"]["left"]["items"] if item.get("label") == "Why")
    against = next(item["text"] for item in retention["elements"]["left"]["items"] if item.get("label") == "Against what")
    assert "Route Sales" not in why
    assert "No matching insight" in why
    assert "No matching insight" in against


def test_cdd_thin_page_prints_partial_review_line() -> None:
    slides = {
        "S048_downturn_resilience": {
            "title": {"text": "Retention is 97.9"},
            "elements": {
                "chart": {"type": "chart", "categories": ["GRR"], "values": [97.9], "title": "Retention"},
                "left": {
                    "type": "bullets",
                    "items": [
                        {
                            "text": "Revenue moved from USD 4.2m in FY24 to USD 4.8m in FY25, driven by Route Sales.",
                            "label": "Why",
                        },
                        {"text": "The book is still concentrated.", "label": "So what"},
                        {"text": "Provide support for retention (R22; slide 048).", "label": "Ask"},
                    ],
                },
            },
        }
    }
    run = review_cdd_pages(slides, deal_key="p2-cdd-partial", requests=[], log=False)
    page = slides["S048_downturn_resilience"]
    items = [item["text"] for item in page["elements"]["left"]["items"]]
    scored = next(item for item in run.pages if item.page_id == "S048_downturn_resilience")
    assert scored.partial
    assert any(text.startswith("Partial page, failed review:") for text in items)
    assert any("cause" in text or "explains a cause" in text for text in items if text.startswith("Partial page"))


def test_fdd_glossary_and_register_covers_do_not_receive_support_asks() -> None:
    slides = [
        SlideSpec(
            slide_id="ch_trading_ytd",
            layout="section_table_obs",
            chapter="trading",
            headline="Current trading year to date",
            observations=[],
        ),
        SlideSpec(
            slide_id="ch_app_register_0",
            layout="section_table_obs",
            chapter="appendix",
            headline="Document register: 4 entries covering data-room files (1/1)",
            observations=[],
        ),
        SlideSpec(
            slide_id="ch_app_glossary",
            layout="glossary",
            chapter="appendix",
            headline="Glossary",
            observations=[],
        ),
        SlideSpec(
            slide_id="ch_deal_requests",
            layout="section_table_obs",
            chapter="deal",
            headline="Requests",
            observations=[],
        ),
    ]
    requests = RequestListDoc(
        run_id="r",
        deal_slug="deal",
        updated_at="",
        items=[RequestListItem(request_id="r01", display_id="R01", title="Explain current trading year to date")],
    )
    findings = type("F", (), {"findings": []})()
    out = attach_fdd_asks(slides, deal_id="deal", findings=findings, requests=requests)
    by_id = {slide.slide_id: slide for slide in out}
    assert any("R01" in line or "trading" in line.lower() for line in by_id["ch_trading_ytd"].observations)
    assert not any("Provide support for" in line for line in by_id["ch_app_glossary"].observations)
    assert not any("Provide support for" in line for line in by_id["ch_app_register_0"].observations)


def test_cdd_duplicate_so_what_and_ask_collapse_after_bind() -> None:
    payload = {
        "title": {"text": "Revenue compounding at 12.0% a year"},
        "elements": {
            "left": {
                "type": "bullets",
                "items": [
                    {"text": "The USD 0.6m movement is above the materiality threshold.", "label": "So what"},
                    {"text": "Provide support for revenue compounding (R17; slide 046).", "label": "Ask"},
                    {"text": "The USD 0.6m movement is above the materiality threshold.", "label": "So what"},
                    {"text": "Provide support for revenue compounding (R17; slide 046).", "label": "Ask"},
                ],
            },
            "takeaway": {"type": "text", "text": "The USD 0.6m movement is above the materiality threshold."},
            "ask": {"type": "text", "text": "Provide support for revenue compounding (R17; slide 046)."},
        },
    }
    dedupe_cdd_lines(payload)
    texts = [item["text"] for item in payload["elements"]["left"]["items"]]
    assert texts.count("The USD 0.6m movement is above the materiality threshold.") == 1
    assert texts.count("Provide support for revenue compounding (R17; slide 046).") == 1
    assert payload["elements"]["takeaway"]["text"] == ""
    assert payload["elements"]["ask"]["text"] == ""
