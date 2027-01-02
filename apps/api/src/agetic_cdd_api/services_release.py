"""Deck-level release tests and the multi-deal proof (Reasoning Layer release).

A deck is released only when the generic tests in this module pass. Each
deal's answer key is test data, never code. Nothing here names a company,
an account label or a deal figure.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from agetic_cdd_api.services_composer import Composition, analysis_schedules, compose_deal, restates
from agetic_cdd_api.services_fdd_bridge import GateBlockedError
from agetic_cdd_api.services_insights import check_insights, format_value, insight_markers
from agetic_cdd_api.services_method_rules import method_sentences
from agetic_cdd_api.services_ontology import load_ontology
from agetic_cdd_api.services_figures import Expected, expected_from, find_figure, parse_figures
from agetic_cdd_api.services_review import view_from_cdd_page, view_from_draft, view_from_fdd_slide

logger = logging.getLogger(__name__)
_YEAR_RE = re.compile(r"^(19|20)\d{2}$")
_PROD = Path(__file__).resolve().parent
_ROOT = Path(__file__).resolve().parents[4]


def release_policy() -> dict[str, Any]:
    return dict(load_ontology().b.get("release_policy") or {})


@dataclass
class ReleaseFault:
    test_id: str
    page_id: str
    detail: str

    def as_dict(self) -> dict[str, str]:
        return asdict(self)


@dataclass
class ReleaseReport:
    deal_id: str
    faults: list[ReleaseFault] = field(default_factory=list)
    pages: int = 0

    @property
    def passed(self) -> bool:
        return not self.faults

    def as_dict(self) -> dict[str, Any]:
        return {
            "deal_id": self.deal_id,
            "passed": self.passed,
            "pages": self.pages,
            "faults": [item.as_dict() for item in self.faults],
        }


@dataclass
class InsightHit:
    insight_id: str
    schedule_id: str
    found: bool
    detail: str = ""


@dataclass
class DealScore:
    deal_id: str
    recall: float
    by_schedule: dict[str, dict[str, Any]]
    hits: list[InsightHit]
    golden_fact_faults: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "deal_id": self.deal_id,
            "recall": self.recall,
            "by_schedule": self.by_schedule,
            "hits": [asdict(item) for item in self.hits],
            "golden_fact_faults": list(self.golden_fact_faults),
        }


def _pages_for(composition: Composition, report_type: str = "") -> list[Any]:
    wanted = str(report_type or "").upper()
    out = []
    for page in composition.pages.values():
        kinds = [str(item) for item in page.schedule_ids]
        if wanted == "FDD" and not any(item.startswith("FDD") for item in kinds):
            continue
        if wanted == "CDD" and not any(item.startswith("CDD") for item in kinds):
            continue
        out.append(page)
    return out


def _page_kinds(page: Any, composition: Composition) -> set[str]:
    kinds = {item.kind for item in composition.insights if item.schedule_id in page.schedule_ids}
    if page.title:
        kinds.add(page.title.kind)
    for sentence in list(page.sentences) + list(page.overflow):
        kinds.add(sentence.kind)
    return kinds


def _observation_lines(page: Any) -> list[str]:
    policy = release_policy()
    prefix = str(policy.get("partial_prefix") or "Partial page")
    return [line for line in page.lines if not str(line).startswith(prefix) and not str(line).lower().startswith("partial")]


def _exhibit_numbers(composition: Composition, page: Any) -> list[float]:
    numbers: list[float] = []
    for insight in composition.insights:
        if insight.schedule_id not in page.schedule_ids:
            continue
        for fact_id in insight.input_fact_ids:
            row = composition.facts.get(fact_id) or {}
            if row.get("value") is not None:
                numbers.append(abs(float(row["value"])))
    return numbers


def _truncated(text: str) -> bool:
    stripped = str(text or "").rstrip()
    return any(stripped.endswith(ending) for ending in release_policy().get("truncated_endings") or ["…", "..."])


def _title_ok(title: str) -> bool:
    separator = str(release_policy().get("title_separator") or " — ")
    if separator not in title:
        return False
    claim, _, tail = title.partition(separator)
    return bool(claim.strip()) and bool(tail.strip())


def _page_partial(page: Any) -> tuple[bool, str]:
    reason = str(getattr(page, "partial_reason", "") or "").strip()
    if reason:
        return True, reason
    for line in getattr(page, "lines", []) or []:
        text = str(line)
        if "partial" in text.lower() and text.strip():
            return True, text
    return False, ""


def deck_faults(
    composition: Composition,
    *,
    report_type: str = "",
    findings: Any = None,
    requests: Any = None,
    slides: Any = None,
) -> ReleaseReport:
    """Run the deck-level tests on a composed deal. An empty composition has nothing to refuse."""
    report = ReleaseReport(deal_id=str(composition.deal_id))
    if not composition.facts:
        return report
    pages = _pages_for(composition, report_type)
    report.pages = len(pages)
    complete = (load_ontology().b.get("composer_policy") or {}).get("complete_needs") or {}
    comparison_kinds = set(complete.get("comparison") or ["trend", "comparison", "contradiction"])
    implication_kinds = set(complete.get("implication") or ["implication", "ask"])

    for page in pages:
        view = view_from_draft(page, composition, report_type=report_type)
        lines = _observation_lines(page)
        exhibit = _exhibit_numbers(composition, page)
        composed = {
            sentence.text
            for sentence in list(page.sentences) + list(page.overflow)
            if sentence.insight_ids
        }
        if page.title and page.title.insight_ids:
            composed.add(page.title.text)
        for line in lines:
            if line in composed:
                continue
            if restates(line, exhibit) and not insight_markers(line):
                report.faults.append(ReleaseFault("observation_restatement", page.page_id, line))
        for rule_id, sentence in method_sentences(lines):
            report.faults.append(ReleaseFault("method_disclaimer", page.page_id, f"{rule_id}: {sentence}"))

        kinds = _page_kinds(page, composition)
        partial, reason = _page_partial(page)
        has_comparison = bool(kinds & comparison_kinds)
        has_implication = bool(kinds & implication_kinds)
        if not (has_comparison and has_implication) and not (partial and reason):
            missing = []
            if not has_comparison:
                missing.append("comparison")
            if not has_implication:
                missing.append("implication")
            report.faults.append(
                ReleaseFault("page_coverage", page.page_id, "missing " + " and ".join(missing) + " with no partial reason")
            )

        title = page.title.text if page.title else ""
        if title and not _title_ok(title):
            report.faults.append(ReleaseFault("title_claim", page.page_id, title))
        elif not title and not partial:
            # A partial page can carry a review ask without a composed claim title.
            report.faults.append(ReleaseFault("title_claim", page.page_id, "the analysis title is missing"))

        from agetic_cdd_api.services_review import _unmatched_figures

        unmatched = _unmatched_figures(" ".join([title, *page.lines]), view)
        for printed in unmatched:
            report.faults.append(ReleaseFault("number_recompute", page.page_id, printed))

        for text in [title, *page.lines]:
            if _truncated(text):
                report.faults.append(ReleaseFault("truncated", page.page_id, text))

    insight_ids = [item.insight_id for item in composition.insights]
    if len(insight_ids) != len(set(insight_ids)):
        report.faults.append(ReleaseFault("ids", "", "an insight ID is reused"))
    known_facts = set(composition.facts)
    for insight in composition.insights:
        for fact_id in insight.input_fact_ids:
            if fact_id not in known_facts:
                report.faults.append(ReleaseFault("ids", insight.insight_id, f"dangling fact {fact_id}"))
    recompute = check_insights(composition.insights, composition.facts)
    for fault in recompute:
        report.faults.append(ReleaseFault("number_recompute", "", fault))

    if findings is not None or requests is not None:
        from agetic_cdd_api.services_fdd_register import register_faults

        for fault in register_faults(findings, requests, composition.insights):
            report.faults.append(ReleaseFault("ids", "", fault))

    if slides is not None:
        report.faults.extend(_slide_faults(slides, composition, report_type))
    return report


def _slide_faults(slides: Any, composition: Composition, report_type: str) -> list[ReleaseFault]:
    faults: list[ReleaseFault] = []
    wanted = str(report_type or "").upper()
    if wanted == "FDD" or (wanted == "" and isinstance(slides, list)):
        for slide in slides or []:
            page_id = str(getattr(slide, "slide_id", "") or "")
            if page_id not in composition.pages:
                continue
            view = view_from_fdd_slide(slide, composition)
            faults.extend(_view_text_faults(view, composition.pages.get(page_id)))
        return faults
    if isinstance(slides, Mapping):
        from agetic_cdd_api.services_deck_pages import primary_pages

        deck_pages = primary_pages("CDD")
        seen: set[str] = set()
        for page_id in deck_pages:
            payload = slides.get(page_id)
            target = payload[0] if isinstance(payload, list) and payload else payload
            if not isinstance(target, dict):
                continue
            seen.add(page_id)
            title_block = target.get("title") or {}
            title = str(title_block.get("text") if isinstance(title_block, dict) else title_block or "")
            if "on the databook" in title.lower():
                faults.append(ReleaseFault("title_claim", page_id, title))
            if page_id not in composition.pages:
                if title and not _title_ok(title) and not target.get("partial_reason"):
                    faults.append(ReleaseFault("title_claim", page_id, title))
                continue
            view = view_from_cdd_page(page_id, target, composition)
            faults.extend(_view_text_faults(view, composition.pages.get(page_id)))
        for page_id, payload in slides.items():
            if page_id in seen:
                continue
            target = payload[0] if isinstance(payload, list) and payload else payload
            if not isinstance(target, dict) or not target.get("fallback"):
                continue
            title_block = target.get("title") or {}
            title = str(title_block.get("text") if isinstance(title_block, dict) else title_block or "")
            if "on the databook" in title.lower() or (title and not _title_ok(title)):
                faults.append(ReleaseFault("title_claim", str(page_id), title or "fallback title is missing"))
    return faults


def _view_text_faults(view: Any, draft: Any = None) -> list[ReleaseFault]:
    faults: list[ReleaseFault] = []
    lines = [line for line in view.lines if "partial" not in str(line).lower()]
    from agetic_cdd_api.services_review import review_policy

    ask_label = str(review_policy().get("ask_label") or "Ask")
    for line in lines:
        if (getattr(view, "labels", None) or {}).get(line) == ask_label:
            continue
        if restates(line, view.exhibit_numbers) and not insight_markers(line):
            faults.append(ReleaseFault("observation_restatement", view.page_id, line))
    for rule_id, sentence in method_sentences(lines):
        faults.append(ReleaseFault("method_disclaimer", view.page_id, f"{rule_id}: {sentence}"))
    drafted_partial = draft is not None and bool(getattr(draft, "partial_reason", "")) and getattr(draft, "title", None) is None
    if view.title and not _title_ok(view.title) and not drafted_partial:
        faults.append(ReleaseFault("title_claim", view.page_id, view.title))
    for text in [view.title, *view.lines]:
        if _truncated(text):
            faults.append(ReleaseFault("truncated", view.page_id, text))
    return faults


def evaluate_reasoning_release(
    deal_key: str,
    *,
    report_type: str = "",
    slides: Any = None,
    findings: Any = None,
    requests: Any = None,
    composition: Optional[Composition] = None,
) -> ReleaseReport:
    from agetic_cdd_api.services_composer import last_composition
    from agetic_cdd_api.services_published_pages import _deal_id

    if composition is None:
        cached = last_composition(deal_key, str(report_type or "").upper()) if report_type else None
        composition = cached or compose_deal(_deal_id(deal_key) or deal_key)
    return deck_faults(composition, report_type=report_type, findings=findings, requests=requests, slides=slides)


def assert_reasoning_release(
    deal_key: str,
    *,
    report_type: str = "",
    slides: Any = None,
    findings: Any = None,
    requests: Any = None,
    composition: Optional[Composition] = None,
    pipeline_faults: Optional[Iterable[ReleaseFault]] = None,
) -> ReleaseReport:
    """Refuse the deck when a reasoning-layer release test fails. Skip when the deal has no facts."""
    report = evaluate_reasoning_release(
        deal_key,
        report_type=report_type,
        slides=slides,
        findings=findings,
        requests=requests,
        composition=composition,
    )
    pipeline = list(pipeline_faults or [])
    if pipeline and not strict_checks_enforced():
        for item in pipeline:
            logger.warning("pipeline fault on %s: %s %s", deal_key, item.page_id, item.detail)
    else:
        report.faults.extend(pipeline)
    if report.passed:
        return report
    first = report.faults[0]
    raise GateBlockedError(
        f"Deck blocked — reasoning-layer release tests failed ({len(report.faults)}): "
        f"{first.test_id} on {first.page_id or 'deck'}: {first.detail}"
    )


def load_answer_key(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in {".yaml", ".yml"}:
        import yaml

        return dict(yaml.safe_load(text) or {})
    return dict(json.loads(text))


def _close(left: float, right: float) -> bool:
    policy = release_policy()
    rel = float(policy.get("figure_rel_tol") or 0.02)
    abs_tol = float(policy.get("figure_abs_tol") or 0.05)
    return abs(left - right) <= max(abs_tol, abs(right) * rel)


def strict_checks_enforced() -> bool:
    return str(release_policy().get("strict_checks") or "report") == "enforce"


def inspect_release_deck(
    path: Path | str,
    *,
    deal_key: str,
    report_type: str,
    slides: Optional[Iterable[Any]] = None,
    content: Optional[Mapping[str, Any]] = None,
    composition: Optional[Composition] = None,
) -> Any:
    """Inspect a finished deck. In report mode faults are logged; in enforce mode they block."""
    from agetic_cdd_api.services_deck_inspector import inspect_rendered_deck

    enforce = strict_checks_enforced()
    try:
        report = inspect_rendered_deck(path, deal_key=deal_key, report_type=report_type, slides=slides,
                                       content=content, composition=composition)
    except Exception as exc:  # noqa: BLE001 - a report-only check never stops a build
        if enforce:
            raise
        logger.warning("could not inspect %s: %s", path, exc)
        return None
    if report.passed:
        return report
    if not enforce:
        logger.info("post-render inspection of %s: %s", path, report.counts())
        return report
    first = report.faults[0]
    raise GateBlockedError(
        f"Deck blocked — post-render inspection failed ({len(report.faults)}): "
        f"{first.test_id} on {first.page_id or 'deck'}: {first.detail}"
    )


@dataclass
class _ScoredPage:
    page_id: str
    text: str
    kinds: set[str]


def _drafted_pages(composition: Composition, schedule_id: str) -> list[_ScoredPage]:
    """The composed pages of a schedule, as a slide would show them."""
    out = []
    for page in composition.pages.values():
        if schedule_id not in page.schedule_ids and page.page_id != schedule_id:
            continue
        sentences = [s for s in ([page.title] if page.title else []) + list(page.sentences) if s.kind != "ask"]
        out.append(_ScoredPage(page.page_id, "\n".join(s.text for s in sentences), {s.kind for s in sentences}))
    return out


def _rendered_pages(decks: Iterable[Any], schedule_id: str) -> list[_ScoredPage]:
    from agetic_cdd_api.services_deck_inspector import is_partial

    out = []
    for deck in decks:
        for slide in deck.for_schedule(schedule_id):
            body = [p for p in slide.paragraphs if p.kind != "ask" and not is_partial(p.text)]
            kinds = {p.kind for p in body if p.kind} | set(slide.title_kinds)
            out.append(_ScoredPage(slide.page_id, "\n".join([slide.title, *(p.text for p in body)]), kinds))
    return out


def _figure_options(item: Any) -> list[Expected]:
    """An expected figure and any other source-backed reading of it."""
    options = [expected_from(item)]
    if isinstance(item, Mapping):
        for other in item.get("alternatives") or []:
            base = {"unit": item.get("unit"), "currency": item.get("currency"), "tolerance": item.get("tolerance")}
            options.append(expected_from({**base, **(other if isinstance(other, Mapping) else {"value": other})}))
    return options


def _text_has_figure(text: str, value: Any, unit_type: str = "") -> bool:
    """True when ``text`` prints ``value`` in its unit at the precision shown."""
    figures = parse_figures(text)
    if unit_type:
        return find_figure(figures, Expected(float(value), unit_type)) is not None
    return any(find_figure(figures, option) is not None for option in _figure_options(value))


def _score_page(page: _ScoredPage, item: Mapping[str, Any]) -> list[str]:
    figures = parse_figures(page.text)
    missing: list[str] = []
    for wanted in item.get("figures") or []:
        options = _figure_options(wanted)
        if not any(find_figure(figures, option) is not None for option in options):
            label = wanted.get("label") if isinstance(wanted, Mapping) else ""
            first = options[0]
            shown = format_value(first.value, first.unit_type, first.currency or None) if first.unit_type else f"{first.value:g}"
            missing.append(f"{label} {shown}" if label else shown)
    missing.extend(str(p) for p in item.get("phrases") or [] if str(p).strip() and str(p).lower() not in page.text.lower())
    kinds = item.get("kind") or []
    kinds = [kinds] if isinstance(kinds, str) else list(kinds)
    if kinds and not page.kinds & set(kinds):
        missing.append("a " + " or ".join(kinds) + " paragraph")
    return missing


def score_deal(
    composition: Composition,
    answer_key: Mapping[str, Any],
    decks: Optional[Iterable[Any]] = None,
) -> DealScore:
    """Insight recall and golden-fact checks against one deal's answer key.

    With ``decks``, each insight is looked for on the rendered slide of its schedule.
    Without them, the composed page is scored. A hit needs every expected figure and
    the comparison kind on one page.
    """
    from agetic_cdd_api.services_deck_inspector import bind_deck

    rendered = list(decks) if decks is not None else None
    for deck in rendered or []:
        bind_deck(deck, composition)
    facts = list(answer_key.get("golden_facts") or [])
    fact_faults: list[str] = []
    for item in facts:
        concept = str(item.get("concept") or "")
        wanted = item.get("value")
        if wanted is None:
            continue
        matches = [
            row
            for row in composition.facts.values()
            if str(row.get("concept_id") or "") == concept
            and (not item.get("period_type") or row.get("period_type") == item.get("period_type"))
            and (not item.get("period_end") or str(row.get("period_end") or "")[:10] == str(item.get("period_end"))[:10])
            and (not item.get("basis") or row.get("basis") == item.get("basis"))
            and not (row.get("dimensions") or {})
        ]
        if not matches:
            fact_faults.append(f"{concept}: golden fact is not in the databook")
            continue
        if not any(_close(float(row["value"]), float(wanted)) for row in matches if row.get("value") is not None):
            fact_faults.append(f"{concept}: databook value does not match the golden fact")

    hits: list[InsightHit] = []
    by_schedule: dict[str, dict[str, int]] = {}
    for item in answer_key.get("golden_insights") or []:
        insight_id = str(item.get("id") or "")
        schedule_id = str(item.get("schedule_id") or "")
        pages = _rendered_pages(rendered, schedule_id) if rendered is not None else _drafted_pages(composition, schedule_id)
        pages = [page for page in pages if page.text.strip()]
        found, detail = False, ""
        if not pages:
            detail = "the schedule has no rendered slide" if rendered is not None else "the schedule page is empty"
        else:
            missing = min((_score_page(page, item) for page in pages), key=len)
            found = not missing
            detail = "missing " + ", ".join(missing) if missing else ""
        hits.append(InsightHit(insight_id=insight_id, schedule_id=schedule_id, found=found, detail=detail))
        bucket = by_schedule.setdefault(schedule_id, {"hit": 0, "total": 0})
        bucket["total"] += 1
        bucket["hit"] += int(found)
    total = len(hits)
    recall = (sum(1 for item in hits if item.found) / total) if total else 1.0
    scored = {
        schedule: {
            "hit": values["hit"],
            "total": values["total"],
            "recall": (values["hit"] / values["total"]) if values["total"] else 1.0,
        }
        for schedule, values in by_schedule.items()
    }
    return DealScore(
        deal_id=str(composition.deal_id),
        recall=recall,
        by_schedule=scored,
        hits=hits,
        golden_fact_faults=fact_faults,
    )


def _read_side_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def deck_inspection_composition(deal_id: str, kind: str, path: Path | str) -> Optional[Composition]:
    """Inspect a finished deck with the generate-time composition when it was stored."""
    from agetic_cdd_api.fdd_schemas import SlideSpec
    from agetic_cdd_api.services_comparisons import comparison_facts, run_comparisons, with_annual_rollups
    from agetic_cdd_api.services_composer import load_stored_composition, page_has_insight
    from agetic_cdd_api.services_deck_pages import (
        ANALYSIS,
        assign_schedules,
        cdd_page,
        cdd_slide_class,
        compose_order,
        fdd_slide_class,
    )
    from agetic_cdd_api.services_exhibit_bind import cdd_scope, fdd_scope

    path = Path(path)
    kind = str(kind).upper()
    deal_key = path.parents[2].name if len(path.parents) >= 3 else ""
    stored = load_stored_composition(deal_key, kind) if deal_key else None
    if stored is not None and stored.pages:
        return stored
    rows = with_annual_rollups(comparison_facts(deal_id))
    if not rows:
        return None
    scopes: dict[str, Any] = {}
    built: list[str] = []
    if kind == "FDD":
        side = _read_side_json(path.with_name(path.stem + "_figures.json")) or {}
        slides = []
        for item in side.get("slides") or []:
            if hasattr(item, "slide_id"):
                slides.append(item)
            elif isinstance(item, Mapping):
                slides.append(SlideSpec.model_validate(item))
        analysis = [slide for slide in slides if fdd_slide_class(slide) == ANALYSIS]
        built = [str(slide.slide_id) for slide in analysis]
        scopes = {str(slide.slide_id): fdd_scope(slide) for slide in analysis}
    else:
        content = _read_side_json(path.parent / "_cdd_skill_work" / "content.json") or {}
        pages = content.get("slides") or {}
        if not isinstance(pages, Mapping):
            return None
        built = [str(page_id) for page_id in pages if cdd_slide_class(str(page_id)) == ANALYSIS]
        scopes = {page_id: cdd_scope(cdd_page(pages, page_id) or {}, page_id) for page_id in built}
    if not built:
        return None
    facts = {str(row["fact_id"]): row for row in rows}
    run = run_comparisons(deal_id, rows)
    deck_pages = compose_order(kind, assign_schedules(kind, built, scopes=scopes, insights=run.insights, facts=facts))
    every = {schedule: [schedule] for schedule in analysis_schedules()}
    composition = compose_deal(deal_id, rows, pages={**every, **deck_pages}, scopes=scopes)
    composition.pages = {
        page_id: page for page_id, page in composition.pages.items()
        if page_id in deck_pages and page_has_insight(page)
    }
    return composition


def deal_baseline(deal_key: str, deal_id: str, answer_key: Mapping[str, Any],
                  *, sector_packs: Optional[Iterable[str]] = None) -> dict[str, Any]:
    """Measure one deal's finished decks: recall per schedule, inspection faults and comparison coverage."""
    from datetime import UTC, datetime

    from agetic_cdd_api.services_comparisons import comparison_coverage_report
    from agetic_cdd_api.services_composer import composer_policy
    from agetic_cdd_api.services_deals import deals_root
    from agetic_cdd_api.services_deck_inspector import deal_register, inspect_deck, read_deck

    packs = list(sector_packs) if sector_packs is not None else None
    folder = deals_root() / deal_key
    coverage = comparison_coverage_report(deal_id, sector_packs=packs)
    from agetic_cdd_api.services_deck_pages import primary_pages

    pages = {schedule: [schedule] for schedule in analysis_schedules()}
    for kind in ("FDD", "CDD"):
        pages.update(primary_pages(kind))
    composition = compose_deal(deal_id, pages=pages, sector_packs=packs)

    decks, inspections = [], {}
    for kind, report_dir in (("FDD", "fdd_report"), ("CDD", "cdd_deck")):
        found = sorted((folder / "reports" / report_dir).glob("*.pptx"), key=lambda p: p.stat().st_mtime)
        found = [p for p in found if not p.name.startswith("~$")]
        if not found:
            inspections[kind] = {"missing": f"no {kind} deck has been rendered"}
            continue
        path = found[-1]
        deck = read_deck(path, kind)
        side = path.with_name(path.stem + "_figures.json")
        run_id = str(json.loads(side.read_text(encoding="utf-8")).get("run_id") or "") if side.is_file() else ""
        findings, requests = deal_register(deal_key, run_id)
        inspected = deck_inspection_composition(deal_id, kind, path) or composition
        report = inspect_deck(deck, composition=inspected, findings=findings, requests=requests,
                              source_folder=folder / "outputs")
        inspections[kind] = {
            "rendered_at": datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat(),
            **report.as_dict(),
            "path": str(path.relative_to(folder)),
        }
        decks.append(deck)

    drafted = Composition(deal_id=composition.deal_id, insights=composition.insights, facts=composition.facts,
                          pages={k: v for k, v in composition.pages.items() if k in analysis_schedules()},
                          threshold=composition.threshold)
    return {
        "deal": deal_key,
        "deal_id": deal_id,
        "measured_at": datetime.now(UTC).isoformat(),
        "strict_checks": str(release_policy().get("strict_checks") or "report"),
        "rendered_recall": score_deal(composition, answer_key, decks).as_dict(),
        "composed_recall": score_deal(drafted, answer_key).as_dict(),
        "inspection": inspections,
        "comparison_coverage": coverage,
        "false_gaps": _false_gap_measure(deal_key, deal_id),
        "withheld_despite_databook": _withheld_despite_databook(deal_key),
    }


def _false_gap_measure(deal_key: str, deal_id: str) -> dict[str, Any]:
    """False-gap rate against the labelled RL-5 key, after the room has been searched."""
    from pathlib import Path

    import yaml

    from agetic_cdd_api.services_gap_search import measure_false_gap_rate

    key_path = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "rl5_gap_answer_key.yaml"
    present: set[str] = set()
    if key_path.is_file():
        payload = yaml.safe_load(key_path.read_text(encoding="utf-8")) or {}
        for deal in payload.get("deals") or []:
            if str(deal.get("slug") or "") == deal_key:
                present = {str(item) for item in deal.get("present") or []}
    try:
        return measure_false_gap_rate(deal_id, present)
    except Exception as exc:  # noqa: BLE001 - measurement still reports the decks
        return {"rate": None, "error": str(exc), "reported": [], "false": []}


def _withheld_despite_databook(deal_key: str) -> list[str]:
    from agetic_cdd_api.services_deals import deals_root
    from agetic_cdd_api.services_schedule_fallback import withheld_despite_databook

    work = deals_root() / deal_key / "reports" / "cdd_deck" / "_cdd_skill_work" / "content.json"
    if not work.is_file():
        return []
    import json

    content = json.loads(work.read_text(encoding="utf-8"))
    return withheld_despite_databook(deal_key, list(content.get("withhold") or []))




def perturb_facts(facts: Iterable[Mapping[str, Any]], concept: str, factor: float = 1.1) -> list[dict[str, Any]]:
    """Copy facts and scale one concept so dependent sentences must move."""
    out: list[dict[str, Any]] = []
    for row in facts:
        item = dict(row)
        if str(item.get("concept_id") or "") == concept and item.get("value") is not None:
            item["value"] = float(item["value"]) * factor
        out.append(item)
    return out


def perturbation_changed(before: Composition, after: Composition, concept: str) -> bool:
    """True when a composed title or sentence that cites the concept changed."""
    def cited(composition: Composition) -> dict[str, str]:
        texts: dict[str, str] = {}
        for page in composition.pages.values():
            if page.title and any(
                (composition.facts.get(fid) or {}).get("concept_id") == concept for fid in page.title.fact_ids
            ):
                texts[f"{page.page_id}:title"] = page.title.text
            for sentence in page.sentences:
                if any((composition.facts.get(fid) or {}).get("concept_id") == concept for fid in sentence.fact_ids):
                    texts[f"{page.page_id}:{sentence.template}"] = sentence.text
        return texts

    left, right = cited(before), cited(after)
    if not left:
        return False
    return any(left.get(key) != right.get(key) for key in left)
def _printed_currency_forms(value: float) -> set[str]:
    forms: set[str] = set()
    for currency in (None, "USD", "EUR", "GBP"):
        try:
            forms.add(format_value(value, "CURRENCY", currency))
            forms.add(format_value(abs(value), "CURRENCY", currency))
        except Exception:  # noqa: BLE001 - a format miss still checks the other currencies
            continue
    return {item for item in forms if item}


def _same_rounded_currency(left: float, right: float) -> bool:
    return _close(left, right) or bool(_printed_currency_forms(left) & _printed_currency_forms(right))


def _other_explains(value: float, own_values: Iterable[float]) -> bool:
    return any(_same_rounded_currency(value, float(item)) for item in own_values)


def _text_has_distinctive_figure(text: str, value: float) -> bool:
    """Match a golden figure as a currency amount at the precision printed on the page."""
    return _text_has_figure(text, value, "CURRENCY") or _text_has_figure(text, abs(value), "CURRENCY")


def rendered_deck_text(path: Path | str) -> str:
    """All drawn text on a finished PPTX, including rounded exhibit figures."""
    from pptx import Presentation

    prs = Presentation(str(path))
    parts: list[str] = []
    for slide in prs.slides:
        for shape in slide.shapes:
            if getattr(shape, "has_text_frame", False):
                parts.append(shape.text_frame.text)
            if getattr(shape, "has_table", False) and shape.has_table:
                for row in shape.table.rows:
                    parts.extend(cell.text for cell in row.cells)
    return "\n".join(parts)


def rendered_leakage_faults(
    decks: Mapping[str, str],
    identities: Mapping[str, Mapping[str, Any]],
    facts_by_deal: Optional[Mapping[str, Iterable[float]]] = None,
) -> list[str]:
    """No deal's names or distinctive rounded figures appear in another deal's rendered deck."""
    faults: list[str] = []
    figures_by_deal = {
        key: [float(item) for item in (identities.get(key) or {}).get("figures") or []]
        for key in identities
    }
    own_by_deal = {
        key: [float(item) for item in (facts_by_deal or {}).get(key) or figures_by_deal.get(key) or []]
        for key in identities
    }
    for deal_id, identity in identities.items():
        names = [str(item) for item in identity.get("names") or [] if str(item).strip()]
        figures = [float(item) for item in identity.get("figures") or []]
        for other_id, text in decks.items():
            if other_id == deal_id:
                continue
            for name in names:
                if re.search(r"\b" + re.escape(name) + r"\b", text, re.I):
                    faults.append(f"{deal_id} name {name!r} appears in {other_id}")
            for value in figures:
                if abs(value) < 1000:
                    continue
                if not _figure_unique(value, figures_by_deal=figures_by_deal, deal_id=deal_id):
                    continue
                if _other_explains(value, own_by_deal.get(other_id) or []):
                    continue
                if _text_has_distinctive_figure(text, value):
                    faults.append(f"{deal_id} figure {value} appears in {other_id}")
    return faults


def leakage_faults(
    outputs: Mapping[str, Composition],
    identities: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    """No deal's names or distinctive figures appear in another deal's output."""
    faults: list[str] = []
    texts = {
        deal_id: " ".join(
            [
                *(page.title.text for page in composition.pages.values() if page.title),
                *(line for page in composition.pages.values() for line in page.lines),
            ]
        )
        for deal_id, composition in outputs.items()
    }
    figures_by_deal = {
        key: [float(item) for item in (identities.get(key) or {}).get("figures") or []]
        for key in identities
    }
    for deal_id, identity in identities.items():
        names = [str(item) for item in identity.get("names") or [] if str(item).strip()]
        figures = [float(item) for item in identity.get("figures") or []]
        for other_id, text in texts.items():
            if other_id == deal_id:
                continue
            for name in names:
                if re.search(r"\b" + re.escape(name) + r"\b", text, re.I):
                    faults.append(f"{deal_id} name {name!r} appears in {other_id}")
            for value in figures:
                if abs(value) < 1000:
                    continue
                if not _figure_unique(value, figures_by_deal=figures_by_deal, deal_id=deal_id):
                    continue
                own = [
                    float(row["value"])
                    for row in outputs[other_id].facts.values()
                    if row.get("value") is not None
                ]
                if _other_explains(value, own):
                    continue
                if _text_has_distinctive_figure(text, value):
                    continue
                if _figure_unique(value, figures_by_deal=figures_by_deal, deal_id=deal_id) and _text_has_distinctive_figure(text, value):
                    faults.append(f"{deal_id} figure {value} appears in {other_id}")
    return faults


def _figure_unique(value: float, *, figures_by_deal: Mapping[str, list[float]], deal_id: str) -> bool:
    owners = [
        key
        for key, figures in figures_by_deal.items()
        if any(_close(value, item) for item in figures)
    ]
    return owners == [deal_id]


def hardcoding_faults() -> list[str]:
    """Build checks: no company name, and recipe code stays generic."""
    faults: list[str] = []
    scripts = [
        _ROOT / "scripts" / "check_no_deal_names_in_prod.py",
        _ROOT / "scripts" / "check_recipes_generic.py",
    ]
    for script in scripts:
        if not script.is_file():
            faults.append(f"missing {script.name}")
            continue
        result = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, cwd=str(_ROOT))
        if result.returncode != 0:
            faults.append((result.stderr or result.stdout or script.name).strip())
    return faults


def new_deal_runs(facts: Iterable[Mapping[str, Any]], *, deal_id: str = "deal-new", sector_packs: Optional[Iterable[str]] = None) -> Composition:
    """A new room runs with only its facts, a deal id and an optional sector pack."""
    rows = []
    for row in facts:
        item = dict(row)
        item["deal_id"] = deal_id
        rows.append(item)
    return compose_deal(deal_id, rows, sector_packs=list(sector_packs) if sector_packs is not None else None)


def recall_threshold() -> float:
    return float(release_policy().get("recall_threshold") or 0.8)


def analysis_page_ids() -> list[str]:
    return analysis_schedules()
