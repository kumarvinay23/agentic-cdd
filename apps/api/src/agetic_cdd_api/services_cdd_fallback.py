"""O8 — Databook schedule fallback when a module is blocked or coverage is thin."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class FallbackEvent:
    module_id: str
    schedule_id: str
    fact_ids: list[str] = field(default_factory=list)
    reason: str = ""


@dataclass
class FallbackResult:
    filled: dict[str, Any] = field(default_factory=dict)
    events: list[FallbackEvent] = field(default_factory=list)

    @property
    def used(self) -> bool:
        return bool(self.events)


def module_coverage(required: int, present: int) -> float:
    if required <= 0:
        return 1.0
    return max(0.0, min(1.0, present / required))


def needs_databook_fallback(
    *,
    blocked: bool,
    coverage: float,
    threshold: float = 0.40,
) -> bool:
    """True when module is blocked or coverage is under 40% (O8)."""
    return bool(blocked) or coverage < threshold


def fill_from_databook_schedules(
    *,
    module_id: str,
    schedules: dict[str, list[dict[str, Any]]],
    blocked: bool = False,
    coverage: float = 0.0,
    required_keys: tuple[str, ...] = (),
) -> FallbackResult:
    """Fill module slots from databook schedules before withhold.

    ``schedules`` maps schedule_id → list of fact dicts with value/fact_id/label.
    """
    result = FallbackResult()
    if not needs_databook_fallback(blocked=blocked, coverage=coverage):
        return result
    for schedule_id, rows in (schedules or {}).items():
        if not rows:
            continue
        payload: list[dict[str, Any]] = []
        fids: list[str] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            if required_keys and not any(row.get(k) is not None for k in required_keys):
                continue
            fid = str(row.get("fact_id") or row.get("id") or "")
            payload.append(
                {
                    "label": row.get("label") or row.get("period") or schedule_id,
                    "value": row.get("value"),
                    "fact_id": fid,
                    "source": row.get("source") or "databook_schedule",
                }
            )
            if fid:
                fids.append(fid)
        if not payload:
            continue
        result.filled[schedule_id] = payload
        result.events.append(
            FallbackEvent(
                module_id=module_id,
                schedule_id=schedule_id,
                fact_ids=fids,
                reason="blocked" if blocked else f"coverage={coverage:.0%}<40%",
            )
        )
    return result


def log_fallbacks(events: list[FallbackEvent]) -> list[dict[str, Any]]:
    return [
        {
            "module_id": e.module_id,
            "schedule_id": e.schedule_id,
            "fact_ids": list(e.fact_ids),
            "reason": e.reason,
        }
        for e in events
    ]
