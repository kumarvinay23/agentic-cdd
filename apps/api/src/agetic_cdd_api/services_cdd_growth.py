"""N11 — Organic vs acquired growth + completed-acquisition M&A variant."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable


@dataclass(frozen=True)
class GrowthSplit:
    period: str
    total: float
    organic: float
    acquired: float
    organic_pct: float
    acquired_pct: float


def split_organic_acquired(
    *,
    period: str,
    total: float,
    acquired: float,
) -> GrowthSplit:
    if total is None:
        raise ValueError("N11: total growth required")
    tot = float(total)
    acq = float(acquired or 0.0)
    org = tot - acq
    if tot == 0:
        return GrowthSplit(period, 0.0, 0.0, 0.0, 0.0, 0.0)
    return GrowthSplit(
        period=period,
        total=tot,
        organic=org,
        acquired=acq,
        organic_pct=org / tot,
        acquired_pct=acq / tot,
    )


def ma_variant_pages(
    *,
    has_completed_acquisition: bool,
    base_pages: list[str],
) -> list[str]:
    """Completed-acquisition deals get an M&A bridge / perimeter variant page."""
    pages = list(base_pages)
    if has_completed_acquisition:
        for extra in ("ma_contribution", "organic_vs_acquired", "perimeter_bridge"):
            if extra not in pages:
                pages.append(extra)
    return pages


def growth_rows(splits: Iterable[GrowthSplit]) -> list[dict[str, Any]]:
    return [
        {
            "period": s.period,
            "total": s.total,
            "organic": s.organic,
            "acquired": s.acquired,
            "organic_pct": round(s.organic_pct * 100.0, 1),
            "acquired_pct": round(s.acquired_pct * 100.0, 1),
        }
        for s in splits
    ]
