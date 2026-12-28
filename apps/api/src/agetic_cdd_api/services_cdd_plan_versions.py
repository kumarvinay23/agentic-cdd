"""N10 — plan_version dimension + confirmed base case (reuses FDD plan objects)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable


@dataclass
class PlanVersion:
    plan_version: str
    label: str
    is_base_case: bool = False
    confirmed: bool = False
    figures: dict[str, float] = field(default_factory=dict)
    fact_ids: dict[str, str] = field(default_factory=dict)


def from_fdd_plan_objects(objects: Iterable[dict[str, Any]]) -> list[PlanVersion]:
    """Adapt FDD evidence-object / plan rows into CDD plan versions."""
    out: list[PlanVersion] = []
    for raw in objects:
        if not isinstance(raw, dict):
            continue
        version = str(
            raw.get("plan_version")
            or raw.get("version")
            or raw.get("scenario")
            or ""
        ).strip()
        if not version:
            continue
        figures = {}
        fact_ids = {}
        for key in ("revenue", "ebitda", "gross_profit"):
            if raw.get(key) is not None:
                try:
                    figures[key] = float(raw[key])
                except (TypeError, ValueError):
                    pass
            fid = raw.get(f"{key}_fact_id") or (raw.get("fact_ids") or {}).get(key)
            if fid:
                fact_ids[key] = str(fid)
        out.append(
            PlanVersion(
                plan_version=version,
                label=str(raw.get("label") or version),
                is_base_case=bool(raw.get("is_base_case") or raw.get("base_case")),
                confirmed=bool(raw.get("confirmed")),
                figures=figures,
                fact_ids=fact_ids,
            )
        )
    return out


def confirmed_base_case(versions: Iterable[PlanVersion]) -> PlanVersion | None:
    """Return the confirmed base-case plan version, if any."""
    for v in versions:
        if v.is_base_case and v.confirmed:
            return v
    # Prefer confirmed base even if flag only on one side.
    for v in versions:
        if v.is_base_case:
            return v if v.confirmed else None
    return None


def require_base_case(versions: Iterable[PlanVersion]) -> PlanVersion:
    base = confirmed_base_case(versions)
    if base is None:
        raise ValueError("N10: no confirmed base-case plan_version")
    return base
