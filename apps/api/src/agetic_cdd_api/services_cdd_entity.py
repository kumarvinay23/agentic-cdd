"""N1 — Entity / perimeter for CDD and databook facts.

Target schedules must not SELECT acquired-entity pre-close facts (R-ENT-01).
Documents carry ``entity_id``; facts inherit it — no silent CONSOLIDATED default
when the document has a real entity.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Iterable, Literal

EntityRole = Literal["TARGET", "ACQUIRED", "COUNTERPARTY", "CONSOLIDATED", "OTHER"]


@dataclass
class DealEntity:
    entity_id: str
    name: str
    role: EntityRole = "TARGET"
    acquired_on: date | None = None
    in_perimeter_from: date | None = None
    confirmed: bool = False


@dataclass
class EntityRegistry:
    deal_id: str
    entities: list[DealEntity] = field(default_factory=list)

    def by_id(self, entity_id: str) -> DealEntity | None:
        for ent in self.entities:
            if ent.entity_id == entity_id:
                return ent
        return None

    def target_ids(self) -> set[str]:
        return {e.entity_id for e in self.entities if e.role == "TARGET"} | {
            e.entity_id for e in self.entities if e.role == "CONSOLIDATED"
        }

    def acquired_ids(self) -> set[str]:
        return {e.entity_id for e in self.entities if e.role == "ACQUIRED"}

    def unconfirmed(self) -> list[DealEntity]:
        return [e for e in self.entities if e.role in {"TARGET", "ACQUIRED"} and not e.confirmed]


_REGISTRIES: dict[str, EntityRegistry] = {}


def register_entities(deal_id: str, entities: Iterable[DealEntity | dict[str, Any]]) -> EntityRegistry:
    """Store confirmed deal entities (in-memory; SQL-backed when migrate lands)."""
    rows: list[DealEntity] = []
    for raw in entities:
        if isinstance(raw, DealEntity):
            rows.append(raw)
            continue
        if not isinstance(raw, dict):
            continue
        acquired = _parse_date(raw.get("acquired_on"))
        rows.append(
            DealEntity(
                entity_id=str(raw.get("entity_id") or raw.get("id") or "").strip(),
                name=str(raw.get("name") or "").strip(),
                role=str(raw.get("role") or "TARGET").upper(),  # type: ignore[arg-type]
                acquired_on=acquired,
                in_perimeter_from=_parse_date(raw.get("in_perimeter_from")) or acquired,
                confirmed=bool(raw.get("confirmed")),
            )
        )
    rows = [r for r in rows if r.entity_id]
    reg = EntityRegistry(deal_id=str(deal_id), entities=rows)
    _REGISTRIES[str(deal_id)] = reg
    return reg


def get_entity_registry(deal_id: str) -> EntityRegistry | None:
    return _REGISTRIES.get(str(deal_id))


def clear_entity_registry(deal_id: str | None = None) -> None:
    if deal_id is None:
        _REGISTRIES.clear()
    else:
        _REGISTRIES.pop(str(deal_id), None)


def resolve_document_entity(
    document: dict[str, Any] | None,
    *,
    registry: EntityRegistry | None = None,
    default: str | None = None,
) -> str:
    """Return entity_id for a document. Prefer explicit document.entity_id."""
    doc = document or {}
    eid = str(doc.get("entity_id") or "").strip()
    if eid:
        return eid
    if registry and len(registry.target_ids()) == 1:
        return next(iter(registry.target_ids()))
    if default:
        return default
    # Last resort — keep CONSOLIDATED only when nothing else is known.
    return "CONSOLIDATED"


def fact_entity_id(
    *,
    document: dict[str, Any] | None = None,
    explicit: str | None = None,
    registry: EntityRegistry | None = None,
) -> str:
    if explicit and str(explicit).strip():
        return str(explicit).strip()
    return resolve_document_entity(document, registry=registry)


def check_r_ent_01(
    facts: Iterable[Any],
    registry: EntityRegistry,
    *,
    schedule_kind: str = "target",
) -> list[dict[str, Any]]:
    """Block when target schedules SELECT acquired-entity pre-close facts.

    Returns flag dicts with code R-ENT-01 (severity=block).
    """
    if schedule_kind != "target":
        return []
    target_ids = registry.target_ids()
    acquired = {e.entity_id: e for e in registry.entities if e.role == "ACQUIRED"}
    if not acquired:
        return []
    flags: list[dict[str, Any]] = []
    for fact in facts:
        status = _attr(fact, "status")
        if status not in {"SELECTED", "DERIVED"}:
            continue
        eid = str(_attr(fact, "entity_id") or "")
        if eid in target_ids or eid not in acquired:
            continue
        ent = acquired[eid]
        period_end = _parse_date(_attr(fact, "period_end"))
        close = ent.acquired_on or ent.in_perimeter_from
        # Pre-close acquired revenue must not appear as target.
        if close is None or (period_end is not None and period_end < close):
            flags.append(
                {
                    "code": "R-ENT-01",
                    "severity": "block",
                    "fact_id": _attr(fact, "fact_id"),
                    "entity_id": eid,
                    "period_end": _attr(fact, "period_end"),
                    "message": (
                        "Target schedule cannot SELECT acquired-entity pre-close facts "
                        f"(entity={eid})."
                    ),
                    "passed": False,
                }
            )
    return flags


def filter_target_facts(
    facts: Iterable[Any],
    registry: EntityRegistry,
) -> list[Any]:
    """Drop acquired pre-close facts from a target-history view."""
    acquired = {e.entity_id: e for e in registry.entities if e.role == "ACQUIRED"}
    target_ids = registry.target_ids()
    kept: list[Any] = []
    for fact in facts:
        eid = str(_attr(fact, "entity_id") or "")
        if eid in acquired:
            ent = acquired[eid]
            period_end = _parse_date(_attr(fact, "period_end"))
            close = ent.acquired_on or ent.in_perimeter_from
            if close is None or (period_end is not None and period_end < close):
                continue
        if target_ids and eid and eid not in target_ids and eid not in acquired:
            # Unknown entity — keep only if no targets registered.
            if registry.target_ids():
                continue
        kept.append(fact)
    return kept


def publish_blocked_until_confirmed(registry: EntityRegistry) -> bool:
    """True when TARGET/ACQUIRED entities exist but are not deal-profile confirmed."""
    return bool(registry.unconfirmed())


def _attr(obj: Any, key: str) -> Any:
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)


def _parse_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    text = str(value).strip()[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None
