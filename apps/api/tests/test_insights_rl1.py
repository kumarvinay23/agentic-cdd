"""RL-1 — insight records: conclusions built from facts and recomputed before render."""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from agetic_cdd_api.fdd_schemas import ExhibitStoreDoc, SlideSpec
from agetic_cdd_api.services_fdd_narrative_bind import bind_text, stamp_slide_narrative_bindings
from agetic_cdd_api.services_insights import (
    Insight,
    InsightError,
    build_insight,
    check_insights,
    fact_token,
    insight_kinds,
    insight_markers,
    insight_recipes,
    insight_token,
    load_insights,
    recompute_insight,
    refresh_insights,
    render_sentence,
    store_insights,
    verify_rendered,
)
from agetic_cdd_api.services_ontology import load_ontology

_URL = os.environ.get("AGETIC_CDD_DATABOOK_DATABASE_URL", "").strip()


def _fact(
    fact_id: str,
    deal_id: str,
    concept: str,
    value: float,
    *,
    unit: str = "CURRENCY",
    currency: str | None = "USD",
    fy: int = 2024,
    tier: str = "A",
    status: str = "SELECTED",
    locations: list[str] | None = None,
    derived_from: list[str] | None = None,
) -> dict:
    return {
        "fact_id": fact_id,
        "deal_id": deal_id,
        "concept_id": concept,
        "value": value,
        "unit_type": unit,
        "currency": currency if unit == "CURRENCY" else None,
        "period_type": "FY",
        "period_end": f"{fy}-12-31",
        "fiscal_year": fy,
        "status": status,
        "evidence_tier": tier,
        "source_location_ids": [f"loc-{fact_id}"] if locations is None else locations,
        "derived_from": derived_from or [],
    }


def _deal_a() -> dict:
    deal = "rl1-deal-a"
    facts = {
        "a-rev-23": _fact("a-rev-23", deal, "fin.pl.revenue", 1_000_000.0, fy=2023, tier="A"),
        "a-rev-24": _fact("a-rev-24", deal, "fin.pl.revenue", 1_250_000.0, fy=2024, tier="B"),
        "a-mat": _fact("a-mat", deal, "qoe.materiality_threshold", 50_000.0, tier="B"),
    }
    return {"deal": deal, "facts": facts, "base": "a-rev-23", "current": "a-rev-24", "change": 250_000.0, "pct": 0.25}


def _deal_b() -> dict:
    deal = "rl1-deal-b"
    facts = {
        "b-acc-22": _fact("b-acc-22", deal, "kpi.customers_active", 400.0, unit="COUNT", fy=2022, tier="C"),
        "b-acc-25": _fact("b-acc-25", deal, "kpi.customers_active", 340.0, unit="COUNT", fy=2025, tier="B"),
    }
    return {"deal": deal, "facts": facts, "base": "b-acc-22", "current": "b-acc-25", "change": -60.0, "pct": -0.15}


DEALS = [_deal_a(), _deal_b()]


def _change(deal: dict, kind: str = "trend") -> Insight:
    return build_insight(
        deal_id=deal["deal"],
        schedule_id="FDD-02",
        kind=kind,
        recipe_id="CMP-CHANGE",
        input_fact_ids=[deal["base"], deal["current"]],
        facts=deal["facts"],
    )


def test_ontology_declares_the_insight_class_and_closed_kinds() -> None:
    bundle = load_ontology().b
    assert bundle["meta"]["version"] == "1.1.0"
    fields = " ".join(bundle["record_classes"]["insight"])
    for name in (
        "insight_id",
        "schedule_id",
        "kind",
        "input_fact_ids",
        "recipe_id",
        "results",
        "materiality",
        "grade",
        "finding_ids",
        "request_ids",
        "source_location_ids",
    ):
        assert name in fields
    assert set(insight_kinds()) == {"cause", "comparison", "trend", "implication", "contradiction", "ask"}
    for recipe in insight_recipes().values():
        assert set(recipe["kinds"]) <= set(insight_kinds())


def test_kind_outside_the_closed_list_is_refused() -> None:
    deal = DEALS[0]
    with pytest.raises(InsightError):
        _change(deal, kind="opinion")
    good = _change(deal)
    with pytest.raises(ValidationError):
        Insight.model_validate({**good.model_dump(), "kind": "opinion"})
    with pytest.raises(InsightError, match="does not produce"):
        _change(deal, kind="contradiction")


@pytest.mark.parametrize("deal", DEALS, ids=lambda d: d["deal"])
def test_recomputation_reproduces_every_rendered_value(deal: dict) -> None:
    insight = _change(deal)
    assert insight.result("change").value == pytest.approx(deal["change"])
    assert insight.result("change_pct").value == pytest.approx(deal["pct"])
    assert recompute_insight(insight, deal["facts"]).ok
    template = f"The figure moved by {insight_token(insight.insight_id, 'change')} ({insight_token(insight.insight_id, 'change_pct')}) year on year."
    bound = render_sentence(template, [insight], deal["facts"])
    assert bound.ok, bound.faults
    assert bound.insight_ids == [insight.insight_id]
    assert [value for _, value, _ in bound.values] == pytest.approx([deal["change"], deal["pct"]])
    assert verify_rendered(bound.text, template, [insight], deal["facts"]) == []


@pytest.mark.parametrize("deal", DEALS, ids=lambda d: d["deal"])
def test_changing_an_input_changes_the_insight_and_its_sentence(deal: dict) -> None:
    insight = _change(deal)
    template = f"The figure grew by {insight_token(insight.insight_id, 'change_pct')}."
    before = render_sentence(template, [insight], deal["facts"]).text

    facts = {key: dict(row) for key, row in deal["facts"].items()}
    facts[deal["current"]]["value"] = facts[deal["current"]]["value"] * 1.1
    faults = check_insights([insight], facts)
    assert any("recomputes to" in fault for fault in faults)
    assert verify_rendered(before, template, [insight], facts)

    fresh, problems = refresh_insights([insight], facts)
    assert problems == []
    assert fresh[0].insight_id == insight.insight_id
    assert fresh[0].result("change_pct").value != insight.result("change_pct").value
    after = render_sentence(template, fresh, facts)
    assert after.ok, after.faults
    assert after.text != before
    assert check_insights(fresh, facts) == []


def test_grade_is_capped_by_the_weakest_input_tier() -> None:
    deal = DEALS[0]
    assert _change(deal).grade == "B"
    stronger = build_insight(
        deal_id=deal["deal"],
        schedule_id="FDD-02",
        kind="trend",
        recipe_id="CMP-CHANGE",
        input_fact_ids=[deal["base"], deal["current"]],
        facts=deal["facts"],
        grade="A",
    )
    assert stronger.grade == "B"
    weaker = build_insight(
        deal_id=deal["deal"],
        schedule_id="FDD-02",
        kind="trend",
        recipe_id="CMP-CHANGE",
        input_fact_ids=[deal["base"], deal["current"]],
        facts=deal["facts"],
        grade="C",
    )
    assert weaker.grade == "C"
    assert _change(DEALS[1]).grade == "C"

    facts = {key: dict(row) for key, row in deal["facts"].items()}
    facts[deal["current"]]["evidence_tier"] = "C"
    assert any("grade" in fault for fault in check_insights([stronger], facts))


def test_source_locations_are_inherited_through_derived_inputs() -> None:
    deal = "rl1-deal-c"
    facts = {
        "c-gp": _fact("c-gp", deal, "fin.pl.gross_profit", 300.0, locations=["loc-gp"]),
        "c-cogs": _fact("c-cogs", deal, "fin.pl.cogs", 700.0, locations=["loc-cogs"]),
        "c-rev": _fact("c-rev", deal, "fin.pl.revenue", 1000.0, status="DERIVED", locations=[], derived_from=["c-gp", "c-cogs"]),
    }
    insight = build_insight(
        deal_id=deal,
        schedule_id="FDD-02",
        kind="comparison",
        recipe_id="CMP-SHARE",
        input_fact_ids=["c-gp", "c-rev"],
        facts=facts,
    )
    assert insight.result("share").value == pytest.approx(0.3)
    assert insight.source_location_ids == ["loc-gp", "loc-cogs"]


def test_materiality_comes_from_the_deals_own_threshold() -> None:
    deal = DEALS[0]
    insight = _change(deal)
    assert insight.materiality.threshold == 50_000.0
    assert insight.materiality.amount == pytest.approx(250_000.0)
    assert insight.materiality.material is True
    assert insight.materiality.ratio == pytest.approx(5.0)
    small = build_insight(
        deal_id=deal["deal"],
        schedule_id="FDD-02",
        kind="trend",
        recipe_id="CMP-CHANGE",
        input_fact_ids=[deal["base"], deal["current"]],
        facts=deal["facts"],
        materiality_threshold=1_000_000.0,
    )
    assert small.materiality.material is False
    assert _change(DEALS[1]).materiality.material is None


def test_inputs_must_be_usable_and_computable() -> None:
    deal = DEALS[0]
    facts = {key: dict(row) for key, row in deal["facts"].items()}
    facts[deal["base"]]["status"] = "HELD"
    with pytest.raises(InsightError, match="not usable"):
        build_insight(
            deal_id=deal["deal"], schedule_id="FDD-02", kind="trend", recipe_id="CMP-CHANGE",
            input_fact_ids=[deal["base"], deal["current"]], facts=facts,
        )
    with pytest.raises(InsightError, match="not found"):
        build_insight(
            deal_id=deal["deal"], schedule_id="FDD-02", kind="trend", recipe_id="CMP-CHANGE",
            input_fact_ids=["missing", deal["current"]], facts=deal["facts"],
        )
    facts = {key: dict(row) for key, row in deal["facts"].items()}
    facts[deal["base"]]["value"] = 0.0
    with pytest.raises(InsightError, match="divides by zero"):
        build_insight(
            deal_id=deal["deal"], schedule_id="FDD-02", kind="trend", recipe_id="CMP-CHANGE",
            input_fact_ids=[deal["base"], deal["current"]], facts=facts,
        )
    with pytest.raises(InsightError, match="unknown schedule"):
        build_insight(
            deal_id=deal["deal"], schedule_id="XX-99", kind="trend", recipe_id="CMP-CHANGE",
            input_fact_ids=[deal["base"], deal["current"]], facts=deal["facts"],
        )


def test_cagr_uses_the_input_periods() -> None:
    deal = DEALS[1]
    insight = build_insight(
        deal_id=deal["deal"],
        schedule_id="CDD-01",
        kind="trend",
        recipe_id="CMP-CAGR",
        input_fact_ids=[deal["base"], deal["current"]],
        facts=deal["facts"],
    )
    assert insight.result("years").value == pytest.approx(3.0)
    assert insight.result("cagr").value == pytest.approx((340 / 400) ** (1 / 3) - 1)


def test_an_ask_links_its_request() -> None:
    deal = DEALS[0]
    with pytest.raises(InsightError, match="request"):
        build_insight(deal_id=deal["deal"], schedule_id="GOV-03", kind="ask", recipe_id="CMP-ASK", input_fact_ids=[], facts={})
    ask = build_insight(
        deal_id=deal["deal"], schedule_id="GOV-03", kind="ask", recipe_id="CMP-ASK",
        input_fact_ids=[], facts={}, request_ids=["REQ-1"], finding_ids=["F-1"],
    )
    assert ask.request_ids == ["REQ-1"] and ask.finding_ids == ["F-1"]
    assert recompute_insight(ask, {}).ok


def test_comparative_or_causal_sentences_must_bind_an_insight() -> None:
    deal = DEALS[0]
    insight = _change(deal)
    unbound = render_sentence(f"Revenue rose to {fact_token(deal['current'])}.", [insight], deal["facts"])
    assert any("without an insight" in fault for fault in unbound.faults)
    plain = render_sentence(f"Revenue was {fact_token(deal['current'])}.", [insight], deal["facts"])
    assert plain.ok, plain.faults
    assert plain.fact_ids == [deal["current"]]
    bound = render_sentence(
        f"Revenue rose to {fact_token(deal['current'])}, up {insight_token(insight.insight_id, 'change_pct')}.",
        [insight],
        deal["facts"],
    )
    assert bound.ok, bound.faults
    typed = render_sentence("Revenue was 1,250,000 last year.", [insight], deal["facts"])
    assert any("without a fact or insight" in fault for fault in typed.faults)
    assert insight_markers("Margin is lower than plan because of pricing")
    assert not insight_markers("The company operates three sites")


def test_slide_stamp_resolves_insight_tokens_and_flags_unbound_comparisons() -> None:
    deal = DEALS[0]
    insight = _change(deal)
    store = ExhibitStoreDoc(run_id="r", deal_slug="rl1", updated_at="")
    slide = SlideSpec(
        slide_id="s1",
        layout="section_table_obs",
        chapter="es",
        headline=f"Revenue grew {insight_token(insight.insight_id, 'change_pct')} year on year",
        observations=["Margins declined because of input costs", "The business operates from one site"],
    )
    stamped = stamp_slide_narrative_bindings([slide], store, insights=[insight], facts=deal["facts"])[0]
    assert "25.0%" in stamped.headline
    assert "{{in:" not in stamped.headline
    assert stamped.narrative_insight_ids == [insight.insight_id]
    assert stamped.narrative_bind_faults == []
    assert len(stamped.insight_bind_faults) == 1
    assert "Margins declined" in stamped.insight_bind_faults[0]

    result = bind_text(f"Up {insight_token(insight.insight_id, 'change')}", store, insights=[insight], facts=deal["facts"])
    assert result.ok, result.faults
    assert result.insight_ids == [insight.insight_id]


def test_insights_store_in_the_record_class_and_load_back() -> None:
    deal = DEALS[1]
    insight = _change(deal)
    store_insights(deal["deal"], [insight])
    assert load_insights(deal["deal"]) == [insight]
    with pytest.raises(InsightError):
        store_insights("another-deal", [insight])


def test_no_deal_content_in_insight_code_or_recipes() -> None:
    root = Path(__file__).resolve().parents[1] / "src" / "agetic_cdd_api"
    pattern = re.compile(r"\b(Umoja|VHP|CalFoods|Compost\s*Crew|Project\s+Nova)\b", re.I)
    assert not pattern.search((root / "services_insights.py").read_text())
    bundle = load_ontology().b
    config = repr([bundle["insight_kinds"], bundle["insight_recipes"], bundle["insight_policy"]])
    assert not pattern.search(config)
    assert not re.search(r"\b(fin|kpi|ops|mkt|qoe|sec)\.[a-z]", repr(bundle["insight_recipes"]))
    assert not re.search(r"\d{3,}", repr(bundle["insight_recipes"]))


@pytest.mark.skipif(not _URL, reason="AGETIC_CDD_DATABOOK_DATABASE_URL is not set")
def test_insights_persist_in_the_record_table() -> None:
    from agetic_cdd_api.services_databook_migrate import apply_databook_migrations, psql
    from agetic_cdd_api.services_ontology import insert_deal

    deal = DEALS[0]
    apply_databook_migrations(_URL)
    psql(_URL, f"DELETE FROM record WHERE deal_id = '{deal['deal']}'; DELETE FROM deal WHERE deal_id = '{deal['deal']}';")
    insert_deal(
        _URL,
        {"deal_id": deal["deal"], "reporting_currency": "USD", "fiscal_year_end": "12-31", "latest_actual_month": "2024-12-31"},
    )
    insight = _change(deal)
    store_insights(deal["deal"], [insight])
    row = psql(
        _URL,
        f"SELECT record_class, evidence_tier, ontology_version FROM record WHERE record_id = '{insight.insight_id}';",
    ).stdout
    assert "insight" in row and "B" in row and load_ontology().version in row
    assert load_insights(deal["deal"]) == [insight]
    psql(_URL, f"DELETE FROM record WHERE deal_id = '{deal['deal']}'; DELETE FROM deal WHERE deal_id = '{deal['deal']}';")
