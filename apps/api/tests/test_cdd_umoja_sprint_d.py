"""Sprint D: N7–N13 page variants, markets, plan, growth, concentration, survey."""

from __future__ import annotations

import pytest

from agetic_cdd_api.services_cdd_concentration import concentration_views, retention_ex_rank1
from agetic_cdd_api.services_cdd_growth import ma_variant_pages, split_organic_acquired
from agetic_cdd_api.services_cdd_market import one_section_per_market, top_down_sizing
from agetic_cdd_api.services_cdd_plan_versions import (
    PlanVersion,
    confirmed_base_case,
    require_base_case,
)
from agetic_cdd_api.services_cdd_survey import check_r_svy_01, parse_surveys, survey_page_allowed
from agetic_cdd_api.services_cdd_variants import (
    PACK_FOOD_SUPPLY_PROGRAMMES,
    PACK_RECURRING_COLLECTION,
    resolve_sector_pack,
    select_pages_for_deal,
)


def test_n7_page_variants_by_pack():
    assert resolve_sector_pack(business_model="recurring collection routes") == PACK_RECURRING_COLLECTION
    food = select_pages_for_deal(sector_pack=PACK_FOOD_SUPPLY_PROGRAMMES)
    assert food["sector_pack"] == PACK_FOOD_SUPPLY_PROGRAMMES
    assert "programme_mix" in food["pages"]
    assert "route_density" not in food["pages"]
    recurring = select_pages_for_deal(business_model="recurring_collection")
    assert "route_density" in recurring["pages"]
    assert "customer_retention" in recurring["pages"]


def test_n8_one_section_per_market_including_adjacent():
    sections = one_section_per_market(
        [
            {"market_id": "core-us", "label": "US Core", "scope": "CORE"},
            {"market_id": "adj-mx", "label": "Mexico", "scope": "ADJACENT"},
            {"market_id": "core-us", "label": "dup"},  # deduped
        ]
    )
    assert len(sections) == 2
    assert {s.scope for s in sections} == {"CORE", "ADJACENT"}


def test_n9_top_down_sizing_requires_sources():
    sizing = top_down_sizing(
        total_market=1000.0,
        addressable_share=0.4,
        obtainable_share=0.1,
        sources=[{"title": "Census", "url": "https://example.com/census"}],
    )
    assert sizing["tam"] == 1000.0
    assert sizing["sam"] == 400.0
    assert sizing["som"] == 40.0
    with pytest.raises(ValueError, match="N9"):
        top_down_sizing(total_market=100, addressable_share=0.5, obtainable_share=0.5, sources=[])


def test_n10_confirmed_base_case_plan_version():
    versions = [
        PlanVersion("mgmt_v1", "Upside", is_base_case=False, confirmed=True),
        PlanVersion("mgmt_v2", "Base", is_base_case=True, confirmed=True, figures={"revenue": 50.0}),
    ]
    base = require_base_case(versions)
    assert base.plan_version == "mgmt_v2"
    assert confirmed_base_case(
        [PlanVersion("x", "Base", is_base_case=True, confirmed=False)]
    ) is None


def test_n11_organic_vs_acquired_and_ma_pages():
    split = split_organic_acquired(period="FY2024", total=10.0, acquired=3.0)
    assert split.organic == 7.0
    assert round(split.organic_pct, 2) == 0.7
    pages = ma_variant_pages(
        has_completed_acquisition=True,
        base_pages=["historical_performance"],
    )
    assert "organic_vs_acquired" in pages
    assert "ma_contribution" in pages


def test_n12_concentration_ex_rank1():
    customers = [
        {"name": "A", "revenue": 40},
        {"name": "B", "revenue": 30},
        {"name": "C", "revenue": 20},
        {"name": "D", "revenue": 10},
    ]
    views = concentration_views(customers, top_n=3)
    assert views["with_rank1"].include_rank1 is True
    assert views["ex_rank1"].include_rank1 is False
    assert views["ex_rank1"].labels[0] == "B"
    ret = retention_ex_rank1(90, 100, rank1_opening=40, rank1_retained=40)
    assert ret["with_rank1"] == 0.9
    assert abs(ret["ex_rank1"] - (50 / 60)) < 1e-9


def test_n13_survey_r_svy_01_n_ge_30():
    ok = parse_surveys([{"survey_id": "s1", "n": 30, "question": "NPS"}])[0]
    assert survey_page_allowed(ok)
    bad = parse_surveys([{"survey_id": "s2", "n": 12, "question": "NPS"}])[0]
    flags = check_r_svy_01([bad])
    assert flags and flags[0]["code"] == "R-SVY-01"
    assert not survey_page_allowed(bad)
