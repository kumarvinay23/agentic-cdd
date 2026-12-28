"""B2 — plausibility gate: bad extracts never become claims or RFIs."""

from __future__ import annotations

from agetic_cdd_api.fdd_schemas import ClaimsLedgerEntry
from agetic_cdd_api.services_fdd_claims import (
    extract_financial_from_performance_metrics,
)
from agetic_cdd_api.services_fdd_plausibility import (
    assess_claim_candidate,
    filter_plausible_financial_claims,
    is_scale_outlier,
    is_zero_amid_nonzero,
)


def test_scale_outlier_rejects_808m_style_ebitda() -> None:
    assert is_scale_outlier("ebitda", -808.91)
    assert is_scale_outlier("ebitda", 808910.0)
    assert not is_scale_outlier("ebitda", 0.561)
    assert not is_scale_outlier("ebitda", 1.115)


def test_zero_amid_nonzero_revenue() -> None:
    assert is_zero_amid_nonzero(0.0, [11.869, 13.412])
    assert not is_zero_amid_nonzero(13.412, [11.869, 7.558])


def test_assess_blocks_zero_revenue_with_peers() -> None:
    failure = assess_claim_candidate(
        metric_key="revenue",
        fiscal_year=2025,
        value=0.0,
        peer_by_year={2023: 7.558, 2024: 11.869},
        source_cell="IW!ModelInputs!E5",
        source_agent="historical_performance",
    )
    assert failure is not None
    assert failure.reason == "zero_amid_nonzero"
    assert failure.source_cell == "IW!ModelInputs!E5"


def test_assess_blocks_scale_outlier_ebitda() -> None:
    failure = assess_claim_candidate(
        metric_key="ebitda",
        fiscal_year=2025,
        value=-808.91,
        peer_by_year={2024: 1.115, 2023: -0.731},
        source_agent="historical_performance",
    )
    assert failure is not None
    assert failure.reason == "scale_outlier"


def test_performance_metrics_skip_outlier() -> None:
    claims = extract_financial_from_performance_metrics(
        "historical_performance",
        {
            "ebitda_fy2023_usd_m": -0.731,
            "ebitda_fy2024_usd_m": 1.115,
            "ebitda_fy2025_usd_m": -808.91,  # extraction failure
            "revenue_fy2024_usd_m": 11.869,
            "revenue_fy2025_usd_m": 13.412,
        },
    )
    years = {(c.metric_key, c.fiscal_year) for c in claims}
    assert ("ebitda", 2025) not in years
    assert ("ebitda", 2024) in years
    assert ("revenue", 2025) in years


def test_performance_metrics_skip_zero_amid_peers() -> None:
    claims = extract_financial_from_performance_metrics(
        "historical_performance",
        {
            "revenue_fy2023_usd_m": 7.558,
            "revenue_fy2024_usd_m": 11.869,
            "revenue_fy2025_usd_m": 0.0,  # false zero
        },
    )
    years = {c.fiscal_year for c in claims if c.metric_key == "revenue"}
    assert 2025 not in years
    assert 2024 in years


def test_filter_plausible_drops_and_keeps() -> None:
    raw = [
        ClaimsLedgerEntry(
            claim_id="c1",
            source_agent="historical_performance",
            text="ebitda_fy2025 = -808.91",
            kind="financial",
            metric_key="ebitda",
            fiscal_year=2025,
            claimed_value=-808.91,
        ),
        ClaimsLedgerEntry(
            claim_id="c2",
            source_agent="historical_performance",
            text="ebitda_fy2024 = 1.115",
            kind="financial",
            metric_key="ebitda",
            fiscal_year=2024,
            claimed_value=1.115,
        ),
    ]
    kept, failures = filter_plausible_financial_claims(raw)
    assert len(kept) == 1
    assert kept[0].fiscal_year == 2024
    assert len(failures) == 1
    assert failures[0].reason == "scale_outlier"
