"""Sprint C: O8 fallback, O9 web, O10 checker, O11 inventory, N4–N6."""

from __future__ import annotations

from datetime import date

import pytest

from agetic_cdd_api.services_cdd_applicability import classify_pages, gap_score_pages, page_applies
from agetic_cdd_api.services_cdd_fallback import fill_from_databook_schedules, needs_databook_fallback
from agetic_cdd_api.services_cdd_gate import (
    assert_deck_release_ok,
    build_withheld_inventory,
    check_slot_content,
    exceptions_appendix_rows,
    sanitise_deck_slides,
)
from agetic_cdd_api.services_cdd_milestones import (
    classify_milestone,
    history_start,
    parse_milestones,
)
from agetic_cdd_api.services_cdd_org import (
    confirm_profiles,
    management_page_rows,
    parse_org_boxes,
    titles_not_swapped,
)
from agetic_cdd_api.services_cdd_web import attach_web_research, should_trigger_web_research


def test_o8_databook_fallback_when_blocked():
    assert needs_databook_fallback(blocked=True, coverage=1.0)
    assert needs_databook_fallback(blocked=False, coverage=0.2)
    assert not needs_databook_fallback(blocked=False, coverage=0.5)
    result = fill_from_databook_schedules(
        module_id="HPF",
        schedules={
            "pl_revenue": [
                {"label": "FY2024", "value": 47.8, "fact_id": "f-1"},
            ]
        },
        blocked=True,
        coverage=0.0,
    )
    assert result.used
    assert result.filled["pl_revenue"][0]["fact_id"] == "f-1"
    assert result.events[0].reason == "blocked"


def test_o9_web_research_market_only():
    assert should_trigger_web_research(page_id="market_volume", schedule_rows=[])
    assert not should_trigger_web_research(page_id="historical_revenue", schedule_rows=[])
    page = attach_web_research(
        {"page_id": "competitor_landscape", "title": "Competitors"},
        [{"title": "Industry report", "url": "https://example.com/r", "retrieved_on": "2024-01-15"}],
    )
    assert page["doc_type"] == "MKT_WEB_RESEARCH"
    assert page["citations"][0]["retrieved_on"] == "2024-01-15"
    with pytest.raises(ValueError, match="O9"):
        attach_web_research({"page_id": "historical_performance"}, [{"title": "x", "url": "u"}])


def test_o10_program_text_and_dict_dump_fail():
    assert check_slot_content("mkt.1", "TODO: fill market slot")
    # Structured element trees are fine; only leaf program-text fails.
    assert not check_slot_content("mkt.1", {"type": "text", "text": "Market sizing"})
    issues = sanitise_deck_slides(
        {
            "S050_market": {
                "title": "Market",
                "body": "placeholder market copy",
            }
        }
    )
    assert issues
    with pytest.raises(ValueError, match="O10"):
        assert_deck_release_ok({"S050_market": {"body": "FIXME slot_id=market"}})
    # Normal skill-shaped elements must not trip the gate.
    assert not sanitise_deck_slides(
        {"S001_cover": {"elements": {"title": {"type": "text", "text": "Cover"}}}}
    )


def test_o11_withheld_inventory_row_per_page():
    withheld = [
        {"page_id": "S020_nrr", "reason": "no survey", "missing_evidence": ["survey_file"], "title": "NRR"},
        {"page_id": "S030_tam", "reason": "no sizing", "missing": ["tam_source"], "title": "TAM"},
    ]
    inv = build_withheld_inventory(withheld)
    assert len(inv) == 2
    assert inv[0]["data_gap_id"] == "gap-S020_nrr"
    assert inv[0]["info_request_id"] == "ir-S020_nrr"
    rows = exceptions_appendix_rows(inv)
    assert rows[1]["page"] == "S030_tam"
    assert "tam_source" in rows[1]["missing"]


def test_n4_management_requires_second_source():
    extract = parse_org_boxes(
        [
            {"name": "Ada Lovelace", "title": "CEO", "doc_id": "org1"},
            {"name": "Alan Turing", "title": "CFO", "doc_id": "org1"},
        ]
    )
    assert management_page_rows(extract.profiles) == []
    confirmed = confirm_profiles(
        extract.profiles,
        [
            {"name": "Ada Lovelace", "title": "CEO", "doc_id": "cim"},
            {"name": "Alan Turing", "title": "CFO", "doc_id": "cim"},
        ],
    )
    rows = management_page_rows(confirmed)
    assert titles_not_swapped(rows, [("Ada Lovelace", "CEO"), ("Alan Turing", "CFO")])
    # Swapped titles must fail the helper.
    swapped = [{"name": "Ada Lovelace", "title": "CFO"}, {"name": "Alan Turing", "title": "CEO"}]
    assert not titles_not_swapped(swapped, [("Ada Lovelace", "CEO"), ("Alan Turing", "CFO")])


def test_n5_history_starts_at_operating_not_filing():
    assert classify_milestone("Certificate of incorporation", doc_type="CORP_FILING") == "REGISTRATION"
    assert classify_milestone("First customer revenue") == "OPERATING_START"
    assert classify_milestone("FY2026 plan") == "PLAN"
    ms = parse_milestones(
        [
            {"label": "Incorporated", "date": "2010-01-01", "doc_type": "CORP_FILING"},
            {"label": "Operations began", "date": "2015-06-01"},
            {"label": "Budget 2026", "date": "2026-01-01", "milestone_type": "PLAN"},
        ]
    )
    assert history_start(ms) == date(2015, 6, 1)


def test_n6_software_pages_na_on_non_software():
    assert not page_applies("nrr_grr", business_model="recurring_collection")
    assert page_applies("nrr_grr", business_model="saas")
    statuses = classify_pages(
        ["historical_performance", "nrr_grr", "arr_bridge"],
        business_model="food_supply",
    )
    assert statuses["nrr_grr"] == "NOT_APPLICABLE"
    assert statuses["historical_performance"] == "APPLICABLE"
    score = gap_score_pages(statuses, withheld=["nrr_grr", "historical_performance"])
    assert "nrr_grr" in score["not_applicable"]
    assert score["withheld"] == ["historical_performance"]
    assert "nrr_grr" not in score["withheld"]
