"""Sprint A must-fail / done-when cases: O1 databook spine, N1 entity, N2 as-of."""

from __future__ import annotations

from datetime import date

import pytest

from agetic_cdd_api.services_cdd_asof import (
    check_r_per_05,
    column_basis,
    resolve_document_as_of,
)
from agetic_cdd_api.report_cdd_calcs import _one_basis_bridge
from agetic_cdd_api.report_cdd_evidence import _format_perimeter
from agetic_cdd_api.services_cdd_databook import (
    CddDatabookSpine,
    is_plan_authority,
    prefer_spine_over_vdr,
    require_fact_id,
    scrub_generic_extract_cite,
)
from agetic_cdd_api.services_cdd_entity import (
    DealEntity,
    check_r_ent_01,
    clear_entity_registry,
    filter_target_facts,
    register_entities,
)
from agetic_cdd_api.services_fdd_facts import PublishedPlCell


def test_o1_require_fact_id_fails_without_id():
    with pytest.raises(ValueError, match="O1"):
        require_fact_id(47.8, None, label="revenue")


def test_o1_require_fact_id_rejects_generic_extract():
    with pytest.raises(ValueError, match="O1"):
        require_fact_id(47.8, "generic extract:row-1", label="revenue")


def test_o1_spine_beats_vdr_generic():
    spine = CddDatabookSpine(
        cells={
            "revenue": {
                2023: PublishedPlCell(46.0, "f-rev-23", "accounts", "revenue", 2023),
                2024: PublishedPlCell(47.8, "f-rev-24", "accounts", "revenue", 2024),
            }
        }
    )
    vdr = [("FY2023", 3.6, "generic extract", "actual"), ("FY2024", 4.4, "generic extract", "actual")]
    points = prefer_spine_over_vdr(spine, vdr)
    assert points[0][1] == 46.0
    assert points[1][1] == 47.8
    assert all("generic" not in p[2] for p in points)


def test_o1_generic_extract_blocked_when_spine_empty():
    spine = CddDatabookSpine()
    vdr = [("FY2023", 3.6, "generic extract", "actual"), ("FY2024", 4.4, "generic extract", "actual")]
    assert prefer_spine_over_vdr(spine, vdr) == []


def test_o1_plan_workbook_is_plan_authority():
    assert is_plan_authority("FIN_MGMT_MODEL")
    assert not is_plan_authority("FIN_QOE")


def test_o1_scrub_generic_extract_cite_label():
    assert "generic extract" not in scrub_generic_extract_cite(
        "Summary P&L (VHP Forecast Model) - generic extract, verify"
    ).lower()


def test_o1_one_basis_bridge_skips_generic_extract():
    facts = [
        {
            "source": "vdr_direct",
            "module": "HPF",
            "row_label": "Revenue",
            "section_title": "Summary P&L - generic extract, verify",
            "module_title": "Historical Performance",
            "_generic_extract": True,
            "cells": {"2025": 4.4, "2027P": 14.92},
            "period_status": {"2025": "actual", "2027P": "forecast"},
            "id": "HPF-V190-R2",
        }
    ]
    assert _one_basis_bridge(facts) is None


def test_o10_perimeter_never_dict_dump():
    text = _format_perimeter(
        {
            "service": "Dry goods supply chain and distribution services",
            "customer": "food banks",
        }
    )
    assert text.startswith("service:")
    assert "{" not in text
    assert "food banks" in text


def test_n1_r_ent_01_blocks_acquired_preclose_as_target():
    clear_entity_registry()
    reg = register_entities(
        "deal-test",
        [
            DealEntity("ent-target", "Target Co", role="TARGET", confirmed=True),
            DealEntity(
                "ent-acq",
                "Acquired Co",
                role="ACQUIRED",
                acquired_on=date(2024, 6, 1),
                confirmed=True,
            ),
        ],
    )
    facts = [
        {
            "fact_id": "f-bad",
            "entity_id": "ent-acq",
            "status": "SELECTED",
            "period_end": "2023-12-31",
            "value": 100.0,
            "concept_id": "fin.pl.revenue",
        }
    ]
    flags = check_r_ent_01(facts, reg)
    assert flags and flags[0]["code"] == "R-ENT-01"
    kept = filter_target_facts(facts, reg)
    assert kept == []


def test_n1_acquired_postclose_allowed():
    clear_entity_registry()
    reg = register_entities(
        "deal-test-2",
        [
            DealEntity("ent-target", "Target Co", role="TARGET", confirmed=True),
            DealEntity(
                "ent-acq",
                "Acquired Co",
                role="ACQUIRED",
                acquired_on=date(2023, 1, 1),
                confirmed=True,
            ),
        ],
    )
    facts = [
        {
            "fact_id": "f-ok",
            "entity_id": "ent-acq",
            "status": "SELECTED",
            "period_end": "2024-12-31",
            "value": 10.0,
        }
    ]
    assert check_r_ent_01(facts, reg) == []


def test_n2_forecast_quarter_not_ytd_actual():
    as_of, source = resolve_document_as_of(
        sheet_rows=[("As of", "2024-09-30")],
        filename="model.xlsx",
    )
    assert as_of == date(2024, 9, 30)
    assert source == "sheet_as_at"
    assert column_basis(period_end="2024-06-30", as_of_date=as_of) == "ACTUAL"
    assert column_basis(period_end="2024-12-31", as_of_date=as_of) == "FORECAST"
    assert column_basis(period_end="2025-03-31", as_of_date=as_of, header="Q1 Forecast") == "FORECAST"


def test_n2_r_per_05_blocks_actual_after_as_of():
    flags = check_r_per_05(
        [{"fact_id": "f1", "basis": "ACTUAL", "period_end": "2025-03-31", "doc_id": "d1"}],
        document_as_of={"d1": date(2024, 9, 30)},
    )
    assert flags and flags[0]["code"] == "R-PER-05"
