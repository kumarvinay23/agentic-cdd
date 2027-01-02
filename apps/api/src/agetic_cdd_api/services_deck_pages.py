"""Which deck slides are analysis slides, and which schedule each one carries.

``composer_policy.slide_classes`` classifies every slide as analysis or
reference. ``composer_policy.pages`` lists, for each schedule, the slides that
can carry it in order of preference.
"""

from __future__ import annotations

import functools
from pathlib import Path
from typing import Any, Iterable, Mapping

from agetic_cdd_api.services_ontology import load_ontology

ANALYSIS = "analysis"
REFERENCE = "reference"
_SKILL = Path(__file__).resolve().parents[4] / "tools" / "cdd-report-builder"


def _policy() -> Mapping[str, Any]:
    return load_ontology().b.get("composer_policy") or {}


def schedule_candidates(deck: str) -> dict[str, list[str]]:
    """Schedule id to the slides that can carry it, best first."""
    pages = (_policy().get("pages") or {}).get(str(deck).upper()) or {}
    return {str(schedule): [str(item) for item in ids] for schedule, ids in pages.items()}


def primary_pages(deck: str) -> dict[str, list[str]]:
    """The slide each schedule prefers, for callers that have no built deck."""
    return assign_schedules(deck, [ids[0] for ids in schedule_candidates(deck).values() if ids])


def compose_order(deck: str, placed: Mapping[str, list[str]]) -> dict[str, list[str]]:
    """Primary candidate slides compose before later leftovers, so they keep the lead claim."""
    primary = {ids[0] for ids in schedule_candidates(deck).values() if ids}
    ordered = {page: ids for page, ids in placed.items() if page in primary}
    ordered.update({page: ids for page, ids in placed.items() if page not in primary})
    return ordered


def assign_schedules(
    deck: str,
    built: Iterable[str],
    *,
    scopes: Mapping[str, Any] | None = None,
    insights: Iterable[Any] | None = None,
    facts: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, list[str]]:
    """Place each schedule on its first built candidate slide.

    When exhibit scopes are given, a candidate that cannot take any insight of
    the schedule is passed over for a later candidate that can. A candidate
    another schedule already holds is passed over. When every remaining
    candidate is held, the schedule shares the first one, so it is not lost.
    On both decks, a later built candidate that is still free also takes
    the same schedule, so a leftover facility, walk, cash or mix page can compose.
    When scopes are given, a later candidate that already holds a schedule with
    no fitting comparison can also take this schedule if it can compare the exhibit.
    """
    present = {str(item) for item in built}
    candidates = schedule_candidates(deck)
    by_schedule: dict[str, list[Any]] = {}
    for item in insights or []:
        by_schedule.setdefault(str(getattr(item, "schedule_id", "")), []).append(item)

    def fits(schedule: str, page: str) -> bool:
        if not scopes or page not in scopes or facts is None:
            return True
        from agetic_cdd_api.services_exhibit_bind import insight_fits

        group = by_schedule.get(schedule) or []
        if not group:
            return True
        return any(insight_fits(item, facts, scopes.get(page)) for item in group)

    out: dict[str, list[str]] = {}
    # Schedules with fewer built options choose first.
    order = sorted(candidates, key=lambda s: (len([p for p in candidates[s] if p in present]) or 10**6, s))
    for schedule in order:
        built_pages = [page for page in candidates[schedule] if page in present]
        if not built_pages:
            continue
        fitting = [page for page in built_pages if fits(schedule, page)]
        options = fitting or built_pages
        page = next((item for item in options if item not in out), options[0])
        out.setdefault(page, []).append(schedule)
        comparison_kinds = {"comparison", "trend", "contradiction"}

        def has_fitting_comparison(held: str, candidate: str) -> bool:
            if not scopes or candidate not in scopes or facts is None:
                return False
            from agetic_cdd_api.services_exhibit_bind import insight_fits

            return any(
                str(getattr(item, "kind", "") or "") in comparison_kinds
                and insight_fits(item, facts, scopes.get(candidate))
                for item in by_schedule.get(held) or []
            )

        for later in options:
            if later not in out:
                out.setdefault(later, []).append(schedule)
            elif (
                scopes
                and facts is not None
                and schedule not in out[later]
                and fits(schedule, later)
                and has_fitting_comparison(schedule, later)
                and not any(has_fitting_comparison(held, later) for held in out[later])
            ):
                # A page whose own schedule cannot compare the exhibit can still
                # take a later schedule that can, so review is not left without a comparison.
                out[later].append(schedule)
    return {page: sorted(ids) for page, ids in out.items()}


def candidates_for(deck: str, page_id: str) -> list[str]:
    """Schedules that name this slide as a candidate."""
    return [schedule for schedule, ids in schedule_candidates(deck).items() if page_id in ids]


def unplaced_schedules(deck: str, placed: Mapping[str, Iterable[str]]) -> list[str]:
    held = {schedule for ids in placed.values() for schedule in ids}
    return [schedule for schedule in schedule_candidates(deck) if schedule not in held]


def _classes(deck: str) -> Mapping[str, Any]:
    return (_policy().get("slide_classes") or {}).get(deck) or {}


def _get(slide: Any, name: str, default: Any = "") -> Any:
    return slide.get(name, default) if isinstance(slide, Mapping) else getattr(slide, name, default)


def fdd_slide_class(slide: Any) -> str:
    rules = _classes("FDD")
    slide_id = str(_get(slide, "slide_id"))
    if slide_id in (rules.get("reference_slides") or []) or _get(slide, "completeness_state") == "blocked":
        return REFERENCE
    if str(_get(slide, "layout")) in (rules.get("analysis_layouts") or []) and \
            str(_get(slide, "chapter")) not in (rules.get("reference_chapters") or []):
        return ANALYSIS
    return REFERENCE


@functools.lru_cache(maxsize=1)
def cdd_slide_map() -> dict[str, dict[str, Any]]:
    import yaml

    path = _SKILL / "config" / "slide_map.yaml"
    if not path.is_file():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return {str(item["id"]): item for item in data.get("slides") or []}


def cdd_slide_class(page_id: str) -> str:
    rules = _classes("CDD")
    page_id = str(page_id).partition("__")[0]
    spec = cdd_slide_map().get(page_id)
    if spec is None:
        return ANALYSIS if candidates_for("CDD", page_id) else REFERENCE
    exempt = (load_ontology().b.get("method_rule_policy") or {}).get("exempt_archetypes") or []
    if page_id in (rules.get("reference_slides") or []) or spec.get("method_page") \
            or spec.get("archetype") in exempt or spec.get("section") in (rules.get("reference_sections") or []):
        return REFERENCE
    return ANALYSIS


def cdd_slots(page_id: str) -> dict[str, str]:
    """Template element names and types of a CDD slide; empty when the slide is not in the template."""
    spec = cdd_slide_map().get(str(page_id)) or {}
    return {str(item["name"]): str(item.get("type") or "") for item in spec.get("elements") or []}


def cdd_page(slides: Mapping[str, Any], page_id: str) -> dict[str, Any] | None:
    payload = slides.get(page_id)
    target = payload[0] if isinstance(payload, list) and payload else payload
    return target if isinstance(target, dict) else None
