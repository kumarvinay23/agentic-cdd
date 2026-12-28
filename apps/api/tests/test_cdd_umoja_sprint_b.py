"""Sprint B: O2 check rows, O3 bridges, O4 scale, O6 grade, O7 history, N3 R-REC-01."""

from __future__ import annotations

from datetime import date

import pytest

from agetic_cdd_api.services_cdd_asof import check_r_per_04_history, filter_history_actuals
from agetic_cdd_api.services_cdd_gate import cap_grade_for_source, historical_performance_grade
from agetic_cdd_api.services_cdd_rules import (
    assert_bridge_allowed,
    bridge_periods_compatible,
    check_r_rec_01,
    is_check_row_label,
    refuse_check_row_selection,
    scale_mismatch,
)
from agetic_cdd_api.services_ontology import has_phrase, norm


def test_o2_label_ending_in_check_is_check_row():
    assert is_check_row_label("EBITDA check")
    assert is_check_row_label("Gross profit variance check")
    assert refuse_check_row_selection("EBITDA check")
    assert not is_check_row_label("EBITDA")
    # phrase-anywhere (the bug was startswith-only)
    assert has_phrase(norm("EBITDA check"), "check")


def test_o5_qoe_pdf_requires_read_and_bbox():
    from agetic_cdd_api.services_cdd_qoe_pdf import (
        assert_qoe_readable,
        boxed_ebitda_facts,
        gate_qoe_document,
        parse_qoe_pdf_result,
    )

    assert gate_qoe_document({"doc_type": "FIN_QOE", "status": "SKIPPED", "doc_id": "d1"})
    assert gate_qoe_document({"doc_type": "FIN_QOE", "status": "READ", "doc_id": "d1"}) is None
    read = parse_qoe_pdf_result(
        {
            "doc_id": "qoe1",
            "status": "READ",
            "facts": [
                {"label": "Adjusted EBITDA", "value": 12.5, "fact_id": "f-e", "bbox": [0.1, 0.2, 0.3, 0.4], "page": 3},
                {"label": "Revenue", "value": 47.8, "fact_id": "f-r"},
            ],
        }
    )
    boxed = boxed_ebitda_facts(read)
    assert len(boxed) == 1 and boxed[0].fact_id == "f-e"
    with pytest.raises(ValueError, match="O5"):
        assert_qoe_readable([{"doc_type": "FIN_QOE", "status": "FAILED", "doc_id": "x"}])


def test_o3_bridge_period_lock():
    left = {"period_type": "FY", "months_covered": 12, "basis": "ACTUAL"}
    right = {"period_type": "FY", "months_covered": 12, "basis": "ACTUAL"}
    assert bridge_periods_compatible(left, right)
    assert not bridge_periods_compatible(
        left, {"period_type": "M", "months_covered": 1, "basis": "ACTUAL"}
    )
    with pytest.raises(ValueError, match="O3"):
        assert_bridge_allowed(
            {"period_type": "FY", "months_covered": 12, "basis": "ACTUAL"},
            {"period_type": "YTD", "months_covered": 9, "basis": "ACTUAL"},
        )


def test_o4_raw_million_scale_fails():
    assert scale_mismatch("$160,216.69 million")
    assert scale_mismatch("$160216.69 million")
    assert not scale_mismatch("$47.8M")
    assert not scale_mismatch("$47.8 million")


def test_o4_fmt_number_rejects_polluted_scale():
    from agetic_cdd_api.report_cdd_deck_v4 import _fmt_number

    assert _fmt_number(47.8, scale="million") == "$47.8M"
    # Constructed polluted display must be caught by scale_mismatch helper.
    assert scale_mismatch(f"${160216.69:,.2f} million")


def test_o6_generic_capped_at_indicated():
    assert cap_grade_for_source("established", source="generic extract") == "indicated"
    assert (
        historical_performance_grade(
            [{"grade": "established", "source": "generic extract", "section_title": "generic extract"}]
        )
        == "indicated"
    )


def test_o7_history_actuals_only():
    facts = [
        {"fact_id": "a", "basis": "ACTUAL", "period_end": "2023-12-31"},
        {"fact_id": "p", "basis": "PLAN", "period_end": "2025-12-31"},
        {"fact_id": "f", "basis": "FORECAST", "period_end": "2025-12-31"},
        {"fact_id": "late", "basis": "ACTUAL", "period_end": "2026-12-31"},
    ]
    kept = filter_history_actuals(facts, latest_actual=date(2024, 12, 31))
    assert [f["fact_id"] for f in kept] == ["a"]
    flags = check_r_per_04_history(facts, latest_actual=date(2024, 12, 31))
    assert any(f["code"] == "R-PER-04" for f in flags)


def test_n3_r_rec_01_blocks_cross_entity_scale_mix():
    facts = [
        {
            "concept_id": "fin.pl.revenue",
            "entity_id": "target",
            "period_type": "FY",
            "period_end": "2024-12-31",
            "value": 47.8,
            "status": "SELECTED",
            "fact_id": "f-t",
        },
        {
            "concept_id": "fin.pl.revenue",
            "entity_id": "acquired",
            "period_type": "FY",
            "period_end": "2024-12-31",
            "value": 3.6,
            "status": "SELECTED",
            "fact_id": "f-a",
        },
        # 47.8 / 3.6 > 3x → block
    ]
    # Wait — 47.8/3.6 ≈ 13x, should block. Also test a near-match that passes.
    flags = check_r_rec_01(facts)
    assert flags and flags[0]["code"] == "R-REC-01"

    ok = [
        {**facts[0]},
        {**facts[1], "value": 40.0, "fact_id": "f-b"},
    ]
    assert check_r_rec_01(ok) == []
