"""RL-6 — findings, requests and insights share one register, and tokens resolve at build."""

from __future__ import annotations

from agetic_cdd_api.fdd_schemas import (
    Finding,
    FindingSeverity,
    FindingSource,
    FindingsDoc,
    RequestListDoc,
    RequestListItem,
    SlideSpec,
)
from agetic_cdd_api.services_fdd_register import (
    apply_register,
    ask_line,
    open_ask,
    register_faults,
    resolve_fdd_links,
    resolve_register_text,
)
from agetic_cdd_api.services_insights import InsightError, build_insight


def test_an_ask_creates_or_links_its_request() -> None:
    requests = RequestListDoc(run_id="r", deal_slug="d", updated_at="", items=[])
    item, insight = open_ask(
        deal_id="deal",
        schedule_id="GOV-03",
        title="Provide the lease schedule",
        requests=requests,
    )
    assert item.display_id and item.display_id.startswith("R")
    assert insight.kind == "ask"
    assert insight.request_ids == [item.display_id]

    again, linked = open_ask(
        deal_id="deal",
        schedule_id="GOV-03",
        title="Provide the lease schedule",
        requests=RequestListDoc(run_id="r", deal_slug="d", updated_at="", items=[item]),
    )
    assert again.display_id == item.display_id
    assert linked.request_ids == [item.display_id]


def test_build_insight_still_requires_the_link_until_the_register_opens_it() -> None:
    try:
        build_insight(
            deal_id="deal",
            schedule_id="GOV-03",
            kind="ask",
            recipe_id="CMP-ASK",
            input_fact_ids=[],
            facts={},
        )
    except InsightError as exc:
        assert "request" in str(exc)
    else:
        raise AssertionError("an ask with no request should not build")


def test_request_and_slide_tokens_resolve_and_unknown_ids_are_faults() -> None:
    item = RequestListItem(request_id="req_1", display_id="R04", title="Provide the lease schedule")
    text, faults = resolve_register_text(
        "See {{req:R04}} on {{slide:ch_deal_requests_1}}.",
        requests={"R04": item},
        slides={"ch_deal_requests_1": "28"},
    )
    assert text == "See R04 on slide 28."
    assert faults == []
    _text, missing = resolve_register_text(
        "{{req:R99}} {{slide:missing}}",
        requests={"R04": item},
        slides={"ch_deal_requests_1": "28"},
    )
    assert any("R99" in fault for fault in missing)
    assert any("missing" in fault for fault in missing)


def test_register_faults_catch_a_high_finding_with_no_request() -> None:
    findings = FindingsDoc(
        run_id="r",
        deal_slug="d",
        updated_at="",
        findings=[
            Finding(
                finding_id="fnd_a",
                display_id="F01",
                severity=FindingSeverity.HIGH,
                title="Lease gap",
                ask_management="Provide the lease schedule",
                source=FindingSource.MODEL,
            )
        ],
    )
    requests = RequestListDoc(run_id="r", deal_slug="d", updated_at="", items=[])
    findings, requests = apply_register(findings, requests)
    assert register_faults(findings, requests) == []
    bare = findings.model_copy(
        update={"findings": [findings.findings[0].model_copy(update={"request_ref": None})]}
    )
    assert any("no linked request" in fault for fault in register_faults(bare, requests))


def test_unresolved_ask_tokens_resolve_on_the_slide() -> None:
    item = RequestListItem(request_id="req_1", display_id="R02", title="Provide the customer agreement")
    line = ask_line(item, slide_id="ch_deal_requests_1")
    slides = [
        SlideSpec(
            slide_id="ch_trading_mix",
            layout="section_table_obs",
            chapter="trading",
            observations=[line],
            page_no=12,
        ),
        SlideSpec(
            slide_id="ch_deal_requests_1",
            layout="request_table",
            chapter="deal",
            page_no=28,
        ),
    ]
    resolved = resolve_fdd_links(
        slides,
        RequestListDoc(run_id="r", deal_slug="d", updated_at="", items=[item]),
    )
    blob = "\n".join(resolved[0].observations)
    assert "R02" in blob
    assert "slide 28" in blob
    assert "{{" not in blob
