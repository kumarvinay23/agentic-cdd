"""A9 fit/lint + B8 waterfall specs."""

from __future__ import annotations

from pathlib import Path

from agetic_cdd_api.services_fdd_format import fit_text, lint_module_for_adhoc_format
from agetic_cdd_api.services_fdd_waterfall import (
    ebitda_yoy_waterfall,
    qoe_waterfall,
    waterfall_from_bridge_rows,
)


def test_fit_text_keeps_the_whole_string() -> None:
    long = "Please explain the FY2025 labour and SG&A step-up versus revenue growth"
    assert fit_text(long, max_chars=60) == long


def test_fit_text_prefers_short_label() -> None:
    out = fit_text(
        "Very long finding title that will not fit on one line of the table",
        max_chars=40,
        short_label="Cost growth outpaced revenue",
    )
    assert out == "Cost growth outpaced revenue"


def test_waterfall_from_bridge() -> None:
    chart = waterfall_from_bridge_rows(
        chart_id="wf_test",
        title="Test",
        rows=[
            ("Opening", 1.115),
            ("Gross profit", 0.310),
            ("Labour", -0.232),
            ("Closing", 0.561),
        ],
    )
    assert chart is not None
    assert chart.steps[0].kind == "total"
    assert chart.steps[2].kind == "decrease"
    assert chart.steps[-1].kind == "total"


def test_qoe_and_yoy_helpers() -> None:
    q = qoe_waterfall(
        management=0.572,
        adjustments=[("Bad debt reverse", -0.011)],
        diligence=0.561,
    )
    assert q is not None
    y = ebitda_yoy_waterfall(
        opening=1.115,
        steps=[("Gross profit", 0.310), ("SG&A", -0.864)],
        closing=0.561,
    )
    assert y is not None
    assert y.as_dict()["chart_id"] == "wf_ebitda_yoy"


def test_lint_flags_adhoc_format() -> None:
    hits = lint_module_for_adhoc_format('x = f"{value:.2f}"\nok = format_display(v)\n')
    assert hits
    assert any("L1" in h for h in hits)
