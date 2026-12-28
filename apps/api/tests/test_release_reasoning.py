"""Release tests: deck-level gates and the multi-deal proof."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml

import test_comparisons_rl2 as rl2
from agetic_cdd_api.services_comparisons import comparison_facts, with_annual_rollups
from agetic_cdd_api.services_composer import compose_deal
from agetic_cdd_api.services_release import (
    assert_reasoning_release,
    deck_faults,
    hardcoding_faults,
    leakage_faults,
    load_answer_key,
    new_deal_runs,
    perturb_facts,
    perturbation_changed,
    recall_threshold,
    score_deal,
)

_URL = os.environ.get("AGETIC_CDD_DATABOOK_DATABASE_URL", "").strip() or os.environ.get(
    "DATABOOK_URL", ""
).strip()
_KEYS = Path(__file__).resolve().parent / "fixtures" / "release"


def _compose_rich(**kwargs):
    deal = rl2._rich_deal()
    return compose_deal(
        deal.deal_id,
        deal.rows,
        sector_packs=["recurring_collection"],
        materiality_threshold=20.0,
        **kwargs,
    )


def test_release_policy_is_configuration():
    from agetic_cdd_api.services_release import release_policy

    policy = release_policy()
    assert policy["recall_threshold"] == 0.8
    assert policy["title_separator"]
    assert policy["truncated_endings"]


def test_deck_level_tests_pass_on_a_composed_synthetic_deal():
    composition = _compose_rich()
    report = deck_faults(composition)
    assert report.passed, report.as_dict()
    assert report.pages


def test_partial_page_may_keep_an_ask_without_a_composed_title():
    composition = _compose_rich()
    page = composition.pages["FDD-02"]
    assert page.sentences
    page.title = None
    page.partial_reason = "no so-what result"
    report = deck_faults(composition)
    assert not any(
        item.page_id == "FDD-02" and item.detail == "the analysis title is missing"
        for item in report.faults
    )


def test_complete_page_without_a_title_fails_the_deck_gate():
    composition = _compose_rich()
    page = composition.pages["FDD-02"]
    page.title = None
    page.partial_reason = ""
    page.partial_line = ""
    report = deck_faults(composition)
    assert any(
        item.page_id == "FDD-02" and item.detail == "the analysis title is missing"
        for item in report.faults
    )


def test_a_restating_observation_fails_the_deck_gate():
    composition = _compose_rich()
    page = composition.pages["FDD-02"]
    values = [
        abs(float(row["value"]))
        for insight in composition.insights
        if insight.schedule_id == "FDD-02"
        for fact_id in insight.input_fact_ids
        for row in [composition.facts.get(fact_id) or {}]
        if row.get("value") is not None
    ]
    assert values
    page.sentences[0].text = f"The exhibit shows {values[0]:.0f}."
    page.sentences[0].insight_ids = []
    report = deck_faults(composition)
    assert any(item.test_id == "observation_restatement" for item in report.faults)


def test_hardcoding_checks_find_no_deal_names_or_recipe_figures():
    assert hardcoding_faults() == []


def test_new_deal_runs_with_only_facts_and_an_optional_pack():
    deal = rl2._rich_deal("source-room")
    composition = new_deal_runs(deal.rows, deal_id="brand-new-room", sector_packs=["recurring_collection"])
    assert composition.deal_id == "brand-new-room"
    assert composition.pages["FDD-02"].title
    assert deck_faults(composition).passed


def test_perturbing_revenue_changes_the_dependent_sentence():
    deal = rl2._rich_deal("perturb-room")
    before = compose_deal(deal.deal_id, deal.rows, sector_packs=["recurring_collection"], materiality_threshold=20.0)
    after = compose_deal(
        deal.deal_id,
        perturb_facts(deal.rows, "fin.pl.revenue", 1.1),
        sector_packs=["recurring_collection"],
        materiality_threshold=20.0,
    )
    assert perturbation_changed(before, after, "fin.pl.revenue")


def test_assert_reasoning_release_skips_a_deal_with_no_facts():
    report = assert_reasoning_release("no-such-deal-for-release")
    assert report.passed


def _rooms():
    return list((yaml.safe_load((_KEYS / "rooms.yaml").read_text()) or {}).get("rooms") or [])


@pytest.mark.skipif(not _URL, reason="databook URL not set")
def test_five_rooms_score_against_their_answer_keys():
    rooms = _rooms()
    assert len(rooms) >= 5
    outputs = {}
    identities = {}
    threshold = recall_threshold()
    failures = []
    for room in rooms:
        deal_id = room["deal_id"]
        rows = with_annual_rollups(comparison_facts(deal_id))
        if not rows:
            failures.append(f"{room['id']}: no facts")
            continue
        composition = compose_deal(deal_id, rows, sector_packs=room.get("sector_packs") or None)
        outputs[deal_id] = composition
        key = load_answer_key(_KEYS / room["key"])
        identities[deal_id] = {
            "names": room.get("names") or [],
            "figures": [item["value"] for item in key.get("golden_facts") or [] if item.get("value") is not None],
        }
        scored = score_deal(composition, key)
        if scored.golden_fact_faults:
            failures.append(f"{room['id']} golden facts: {scored.golden_fact_faults}")
        if scored.recall < threshold:
            misses = [hit.insight_id + ":" + hit.detail for hit in scored.hits if not hit.found]
            failures.append(f"{room['id']} recall {scored.recall:.2f} by schedule {scored.by_schedule}: {misses}")
        gate = deck_faults(composition)
        if not gate.passed:
            failures.append(f"{room['id']} deck faults: {gate.as_dict()}")
    leaks = leakage_faults(outputs, identities)
    if leaks:
        failures.append("leakage: " + "; ".join(leaks))
    assert not failures, "\n".join(failures)


@pytest.mark.skipif(not _URL, reason="databook URL not set")
def test_live_perturbation_on_the_first_room():
    room = _rooms()[0]
    rows = with_annual_rollups(comparison_facts(room["deal_id"]))
    before = compose_deal(room["deal_id"], rows, sector_packs=room.get("sector_packs") or None)
    after = compose_deal(
        room["deal_id"],
        perturb_facts(rows, "fin.pl.revenue", 1.1),
        sector_packs=room.get("sector_packs") or None,
    )
    assert perturbation_changed(before, after, "fin.pl.revenue")
