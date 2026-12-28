"""N12 — Concentration / retention with-and-without rank-1 customer (rank_set)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable


@dataclass(frozen=True)
class ConcentrationView:
    rank_set: str
    include_rank1: bool
    top_n_share: float
    customer_count: int
    labels: tuple[str, ...]


def concentration_views(
    customers: Iterable[dict[str, Any]],
    *,
    top_n: int = 10,
    revenue_key: str = "revenue",
) -> dict[str, ConcentrationView]:
    """Build with-rank-1 and ex-rank-1 concentration views."""
    rows = [c for c in customers if isinstance(c, dict)]
    rows = sorted(
        rows,
        key=lambda r: float(r.get(revenue_key) or 0.0),
        reverse=True,
    )
    total = sum(float(r.get(revenue_key) or 0.0) for r in rows) or 1.0
    top = rows[:top_n]
    share_with = sum(float(r.get(revenue_key) or 0.0) for r in top) / total
    labels_with = tuple(str(r.get("name") or r.get("customer") or "") for r in top)

    without = rows[1:] if rows else []
    total_ex = sum(float(r.get(revenue_key) or 0.0) for r in without) or 1.0
    top_ex = without[:top_n]
    share_ex = sum(float(r.get(revenue_key) or 0.0) for r in top_ex) / total_ex
    labels_ex = tuple(str(r.get("name") or r.get("customer") or "") for r in top_ex)

    return {
        "with_rank1": ConcentrationView(
            rank_set="with_rank1",
            include_rank1=True,
            top_n_share=share_with,
            customer_count=len(top),
            labels=labels_with,
        ),
        "ex_rank1": ConcentrationView(
            rank_set="ex_rank1",
            include_rank1=False,
            top_n_share=share_ex,
            customer_count=len(top_ex),
            labels=labels_ex,
        ),
    }


def retention_ex_rank1(
    retained_revenue: float,
    opening_revenue: float,
    *,
    rank1_opening: float = 0.0,
    rank1_retained: float = 0.0,
) -> dict[str, float]:
    """Retention with and without rank-1 customer."""
    with_r = (retained_revenue / opening_revenue) if opening_revenue else 0.0
    open_ex = opening_revenue - rank1_opening
    ret_ex = retained_revenue - rank1_retained
    ex_r = (ret_ex / open_ex) if open_ex else 0.0
    return {
        "with_rank1": with_r,
        "ex_rank1": ex_r,
        "rank_set_with": "with_rank1",
        "rank_set_ex": "ex_rank1",
    }
