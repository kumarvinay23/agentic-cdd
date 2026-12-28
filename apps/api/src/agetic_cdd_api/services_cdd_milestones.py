"""N5 — Milestone types. REGISTRATION defaults from corporate docs; PLAN off history."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Iterable, Literal

MilestoneType = Literal["REGISTRATION", "OPERATING_START", "ACQUISITION", "PLAN", "OTHER"]


@dataclass(frozen=True)
class Milestone:
    label: str
    milestone_type: MilestoneType
    event_date: date | None
    doc_id: str | None = None
    fact_id: str | None = None


def classify_milestone(
    label: str,
    *,
    doc_type: str | None = None,
    explicit: str | None = None,
) -> MilestoneType:
    if explicit:
        return str(explicit).upper()  # type: ignore[return-value]
    blob = f"{label} {doc_type or ''}".lower()
    if any(t in blob for t in ("incorporation", "registered", "registration", "certificate of", "filed")):
        return "REGISTRATION"
    if any(t in blob for t in ("budget", "plan", "forecast", "target year")):
        return "PLAN"
    if any(t in blob for t in ("acqui", "merger", "close", "completion")):
        return "ACQUISITION"
    if any(
        t in blob
        for t in (
            "operations began",
            "first revenue",
            "first customer",
            "trading start",
            "launch",
            "opened",
        )
    ):
        return "OPERATING_START"
    # Corporate docs default to REGISTRATION (N5).
    if str(doc_type or "").upper() in {"CORP_CERT", "CORP_FILING", "LEGAL_ENTITY", "CORPORATE"}:
        return "REGISTRATION"
    return "OTHER"


def history_start(
    milestones: Iterable[Milestone],
) -> date | None:
    """History starts at real operating start — not filing/registration."""
    operating = [m for m in milestones if m.milestone_type == "OPERATING_START" and m.event_date]
    if operating:
        return min(m.event_date for m in operating if m.event_date)
    # Fall back to earliest non-registration, non-plan milestone.
    usable = [
        m for m in milestones
        if m.event_date and m.milestone_type not in {"REGISTRATION", "PLAN"}
    ]
    if usable:
        return min(m.event_date for m in usable if m.event_date)
    return None


def filter_history_milestones(milestones: Iterable[Milestone]) -> list[Milestone]:
    """PLAN milestones are off history pages; REGISTRATION kept only as context."""
    return [m for m in milestones if m.milestone_type != "PLAN"]


def parse_milestones(rows: Iterable[dict[str, Any]]) -> list[Milestone]:
    out: list[Milestone] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        label = str(row.get("label") or row.get("name") or "").strip()
        if not label:
            continue
        raw_date = row.get("date") or row.get("event_date")
        event = None
        if raw_date:
            try:
                event = date.fromisoformat(str(raw_date)[:10])
            except ValueError:
                event = None
        out.append(
            Milestone(
                label=label,
                milestone_type=classify_milestone(
                    label,
                    doc_type=row.get("doc_type"),
                    explicit=row.get("milestone_type"),
                ),
                event_date=event,
                doc_id=row.get("doc_id"),
                fact_id=row.get("fact_id"),
            )
        )
    return out
