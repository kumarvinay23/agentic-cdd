"""Filler insights are retired.

A page is composed only from insights the required comparisons built. When a
schedule has no cause, comparison or implication, the page is marked partial
rather than given a minted sentence.
"""

from __future__ import annotations

from typing import Any, Iterable, Optional

from agetic_cdd_api.services_comparisons import ComparisonRun
from agetic_cdd_api.services_insights import Insight

FactRow = dict[str, Any]


def fill_missing_insights(
    deal_id: str,
    rows: list[FactRow],
    run: ComparisonRun,
    *,
    threshold: Optional[float] = None,
    schedule_ids: Optional[Iterable[str]] = None,
) -> list[Insight]:
    """No filler insights are minted."""
    del deal_id, rows, run, threshold, schedule_ids
    return []
