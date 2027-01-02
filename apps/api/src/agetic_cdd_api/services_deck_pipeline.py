"""One ordered build for both decks (P1).

After the exhibits are built, every deck runs the same steps in the same
order: apply fallback, compose, place method rules, attach asks, review,
number slides, resolve links. Rendering and inspection follow in the builder.

A step that fails is recorded as a pipeline fault. In report mode the deck is
still built and the fault is logged; once strict checks are enforced the
build stops. Nothing here names a company, an account or a deal figure.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

logger = logging.getLogger(__name__)

STEPS = ("apply_fallback", "compose", "place_method_rules", "attach_asks", "review", "number_slides", "resolve_links")


class PipelineError(RuntimeError):
    """A pipeline step failed while strict checks are enforced."""


@dataclass
class PipelineFault:
    step: str
    detail: str


@dataclass
class DeckPipeline:
    deck: str
    deal_key: str
    pages: Any
    composition: Any = None
    requests: Any = None
    faults: list[PipelineFault] = field(default_factory=list)
    context: dict[str, Any] = field(default_factory=dict)

    def step(self, name: str, action: Callable[[], Any]) -> Any:
        """Run one step. A failure is recorded and, when enforced, stops the build."""
        from agetic_cdd_api.services_release import strict_checks_enforced

        try:
            return action()
        except PipelineError:
            raise
        except Exception as exc:  # noqa: BLE001 - every failure is recorded as a release fault
            detail = f"{type(exc).__name__}: {exc}"
            self.faults.append(PipelineFault(name, detail))
            logger.warning("%s deck pipeline step %s failed for %s: %s", self.deck, name, self.deal_key, detail)
            if strict_checks_enforced():
                raise PipelineError(f"{self.deck} pipeline step {name} failed: {detail}") from exc
            return None

    def release_faults(self) -> list[Any]:
        from agetic_cdd_api.services_release import ReleaseFault

        test_id = str(_pipeline_policy().get("fault_test") or "pipeline")
        return [ReleaseFault(test_id, item.step, item.detail) for item in self.faults]


_LAST: dict[tuple[str, str], DeckPipeline] = {}


def last_pipeline(deal_key: str, deck: str) -> Optional[DeckPipeline]:
    return _LAST.get((str(deal_key or ""), deck))


def _pipeline_policy() -> dict[str, Any]:
    from agetic_cdd_api.services_composer import composer_policy

    return dict(composer_policy().get("pipeline") or {})


def _deal_id(deal_key: str) -> str:
    from agetic_cdd_api.services_published_pages import _deal_id as resolve

    return resolve(deal_key) or str(deal_key or "").strip()


def _compose(run: DeckPipeline, built: Iterable[str], scopes: dict[str, Any]) -> None:
    from agetic_cdd_api.services_composer import _compose_for_deck

    run.composition = _compose_for_deck(run.deal_key, run.deck, built=list(built), scopes=scopes)


# ------------------------------------------------------------------ FDD


def run_fdd_pipeline(
    slides: list[Any],
    *,
    deal_key: str,
    findings: Any = None,
    requests: Any = None,
    number: Callable[[list[Any]], list[Any]],
) -> list[Any]:
    from agetic_cdd_api.services_composer import apply_to_fdd_slides, mark_uncomposed_fdd, page_has_insight
    from agetic_cdd_api.services_deck_pages import ANALYSIS, assign_schedules, fdd_slide_class
    from agetic_cdd_api.services_exhibit_bind import fdd_scope

    run = DeckPipeline(deck="FDD", deal_key=deal_key, pages=slides, requests=requests)
    _LAST[(str(deal_key or ""), "FDD")] = run
    analysis = [slide for slide in slides if fdd_slide_class(slide) == ANALYSIS]
    placed = assign_schedules("FDD", [slide.slide_id for slide in analysis])

    def compose() -> list[Any]:
        nonlocal placed
        if not _deal_id(deal_key):
            return list(slides)
        scopes = {str(slide.slide_id): fdd_scope(slide) for slide in analysis}
        _compose(run, [slide.slide_id for slide in analysis], scopes)
        if run.composition is not None:
            placed = assign_schedules(
                "FDD", [slide.slide_id for slide in analysis],
                scopes=scopes, insights=run.composition.insights, facts=run.composition.facts,
            )
        if run.composition is None or not run.composition.facts:
            return list(slides)
        out = apply_to_fdd_slides(slides, run.composition)
        composed = {page_id for page_id, page in run.composition.pages.items() if page_has_insight(page)}
        drafts = dict(run.composition.pages)
        run.composition.pages = {page_id: page for page_id, page in run.composition.pages.items() if page_id in composed}
        marked = [slide if str(slide.slide_id) in composed or fdd_slide_class(slide) != ANALYSIS
                  else mark_uncomposed_fdd(slide, draft=drafts.get(str(slide.slide_id))) for slide in out]
        return [slide.model_copy(update={"schedule_ids": list(placed.get(str(slide.slide_id), slide.schedule_ids or []))})
                if str(slide.slide_id) in placed else slide for slide in marked]

    def fallback() -> list[Any]:
        from agetic_cdd_api.services_schedule_fallback import apply_fdd_fallback

        return apply_fdd_fallback(list(slides), deal_key)

    fallen = run.step("apply_fallback", fallback)
    if fallen is not None:
        slides = fallen
        analysis = [slide for slide in slides if fdd_slide_class(slide) == ANALYSIS]
    composed = run.step("compose", compose)
    pages = composed if composed is not None else list(slides)

    def place() -> list[Any]:
        from agetic_cdd_api.services_method_rules import place_fdd_slides

        return place_fdd_slides(pages)

    pages = run.step("place_method_rules", place) or pages

    def asks() -> list[Any]:
        from agetic_cdd_api.services_fdd_register import attach_fdd_asks

        return attach_fdd_asks(pages, deal_id=_deal_id(deal_key), findings=findings, requests=requests,
                               analysis_ids={str(slide.slide_id) for slide in analysis})

    pages = run.step("attach_asks", asks) or pages
    run.requests = requests

    def rebuild_requests() -> list[Any]:
        from agetic_cdd_api.services_fdd_chapters import rebuild_request_slides

        return rebuild_request_slides(pages, requests)

    pages = run.step("request_slides", rebuild_requests) or pages

    def review() -> list[Any]:
        from agetic_cdd_api.services_review import review_fdd_slides

        if run.composition is None or not run.composition.facts:
            return pages
        reviewed = review_fdd_slides(pages, deal_key=deal_key, composition=run.composition, requests=requests)[0]
        from agetic_cdd_api.services_composer import pad_fdd_panels

        return pad_fdd_panels(reviewed, run.composition)

    pages = run.step("review", review) or pages

    def pin_prints() -> list[Any]:
        from agetic_cdd_api.services_fdd_chapters import pin_fdd_source_prints

        return pin_fdd_source_prints(pages, deal_key, composition=run.composition)

    pages = run.step("pin_source_prints", pin_prints) or pages
    pages = run.step("number_slides", lambda: number(pages)) or pages

    def links() -> list[Any]:
        from agetic_cdd_api.services_fdd_register import resolve_fdd_links

        return resolve_fdd_links(pages, requests)

    pages = run.step("resolve_links", links) or pages
    run.pages = pages
    run.context["placed"] = placed
    _record_unbound_fdd(run, pages, {str(slide.slide_id) for slide in analysis})
    from agetic_cdd_api.services_composer import store_composition

    store_composition(deal_key, "FDD", run.composition)
    return pages


def _record_unbound_fdd(run: DeckPipeline, slides: list[Any], analysis: set[str]) -> None:
    """A comparative sentence on an analysis slide that cites no insight is a pipeline fault."""
    from agetic_cdd_api.services_deck_inspector import is_gap_line
    from agetic_cdd_api.services_insights import insight_markers

    for slide in slides:
        if str(slide.slide_id) not in analysis:
            continue
        meta = slide.observation_meta or {}
        for line in slide.observations or []:
            if is_gap_line(line) or str(line).lower().startswith("partial page"):
                continue
            if insight_markers(line) and not (meta.get(line) or {}).get("insight_ids"):
                run.faults.append(PipelineFault("bind", f"{slide.slide_id}: unbound comparative sentence: {line[:80]}"))


# ------------------------------------------------------------------ CDD


def run_cdd_pipeline(
    slides: dict[str, Any],
    *,
    deal_key: str,
    book: Any,
    fallback: Callable[[dict[str, Any]], None],
    requests_loader: Callable[[], Any],
    number: Callable[[dict[str, Any]], None],
) -> dict[str, Any]:
    """Run the CDD steps. Returns ``{"requests": ..., "faults": ...}`` for the release gate."""
    from agetic_cdd_api.services_composer import apply_to_cdd_pages, mark_uncomposed_cdd, page_has_insight
    from agetic_cdd_api.services_deck_pages import ANALYSIS, assign_schedules, cdd_page, cdd_slide_class
    from agetic_cdd_api.services_exhibit_bind import cdd_scope

    run = DeckPipeline(deck="CDD", deal_key=deal_key, pages=slides)
    _LAST[(str(deal_key or ""), "CDD")] = run

    def analysis_ids() -> list[str]:
        return [sid for sid in slides if cdd_slide_class(sid) == ANALYSIS]

    def apply() -> None:
        from agetic_cdd_api.services_schedule_fallback import align_cdd_pages

        fallback(slides)
        align_cdd_pages(slides)

    run.step("apply_fallback", apply)

    def compose() -> None:
        from agetic_cdd_api.services_schedule_fallback import align_cdd_pages

        built = analysis_ids()
        if not _deal_id(deal_key):
            align_cdd_pages(slides)
            return
        scopes = {sid: cdd_scope(cdd_page(slides, sid) or {}, sid) for sid in built}
        _compose(run, built, scopes)
        if run.composition is None or not run.composition.facts:
            align_cdd_pages(slides)
            return
        apply_to_cdd_pages(slides, run.composition, book)
        composed = {page_id for page_id, page in run.composition.pages.items() if page_has_insight(page)}
        drafts = dict(run.composition.pages)
        run.composition.pages = {page_id: page for page_id, page in run.composition.pages.items() if page_id in composed}
        placed_now = assign_schedules("CDD", built, scopes=scopes,
                                      insights=getattr(run.composition, "insights", None),
                                      facts=getattr(run.composition, "facts", None))
        for sid in built:
            page = cdd_page(slides, sid)
            if page is None:
                continue
            if sid not in composed:
                mark_uncomposed_cdd(sid, page, draft=drafts.get(sid))
            if sid in placed_now:
                page["schedule_ids"] = list(placed_now[sid])
        align_cdd_pages(slides)

    run.step("compose", compose)

    def place() -> None:
        from agetic_cdd_api.report_cdd_skill import skill_dir, _method_pages
        from agetic_cdd_api.services_method_rules import place_cdd_pages

        place_cdd_pages(slides, exempt_pages=_method_pages(skill_dir()))

    run.step("place_method_rules", place)

    def asks() -> Any:
        from agetic_cdd_api.services_fdd_register import attach_cdd_asks

        placed = assign_schedules("CDD", analysis_ids())
        return attach_cdd_asks(slides, deal_slug=deal_key, requests=requests_loader(), pages=placed)

    requests = run.step("attach_asks", asks)
    run.requests = requests
    def align() -> None:
        from agetic_cdd_api.services_schedule_fallback import align_cdd_pages

        align_cdd_pages(slides)

    run.step("align_slots", align)

    def review() -> None:
        from agetic_cdd_api.services_review import review_cdd_pages

        if run.composition is None or not run.composition.facts:
            return
        review_cdd_pages(slides, deal_key=deal_key, composition=run.composition, requests=requests)
        from agetic_cdd_api.services_composer import pad_cdd_panels

        pad_cdd_panels(slides, run.composition)

    run.step("review", review)
    def align() -> None:
        from agetic_cdd_api.services_schedule_fallback import align_cdd_pages

        align_cdd_pages(slides)

    run.step("align_slots", align)
    run.step("number_slides", lambda: number(slides))
    from agetic_cdd_api.services_composer import store_composition

    store_composition(deal_key, "CDD", run.composition)
    return {"requests": requests, "faults": run.faults}
