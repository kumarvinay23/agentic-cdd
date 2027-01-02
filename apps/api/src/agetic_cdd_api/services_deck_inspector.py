"""Post-render inspection of a finished FDD or CDD deck.

The inspector reads the PPTX a reader would open. The build's side files only
say which slide is which and which insights each sentence cites; every check
runs on the text that was actually drawn.
"""

from __future__ import annotations

import functools
import json
import re
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from agetic_cdd_api.services_figures import fact_expected, insight_expected, label_text, parse_figures, unsupported
from agetic_cdd_api.services_ontology import load_ontology

_EMU_PER_PT = 12700
_SKILL = Path(__file__).resolve().parents[4] / "tools" / "cdd-report-builder"
_SLIDE_LINK_RE = re.compile(r"\bslide\s+(\d+)\b", re.I)
_TOKEN_RE = re.compile(r"\{\{[^{}]+\}\}")
_CONCEPT_RE = re.compile(r"\b[a-z]{2,5}\.[a-z_]+(?:\.[a-z0-9_]+)+\b")
_CUT_DECIMAL_RE = re.compile(r"(\d[\d,]*\.\d+)\.?\s+(\d[\d,]*)\.$")


def inspection_policy() -> dict[str, Any]:
    return dict((load_ontology().b.get("release_policy") or {}).get("inspection") or {})


@dataclass
class Paragraph:
    text: str
    label: str = ""
    kind: str = ""
    insight_ids: list[str] = field(default_factory=list)


@dataclass
class RenderedSlide:
    number: int
    page_id: str
    analysis: bool
    schedule_ids: list[str] = field(default_factory=list)
    title: str = ""
    title_insight_ids: list[str] = field(default_factory=list)
    title_kinds: set[str] = field(default_factory=set)
    subtitle: str = ""
    paragraphs: list[Paragraph] = field(default_factory=list)
    exhibit: list[str] = field(default_factory=list)
    notes: str = ""
    insight_ids: list[str] = field(default_factory=list)
    fact_ids: list[str] = field(default_factory=list)
    partial: str = ""
    expected_partial: bool = False
    missing_elements: list[str] = field(default_factory=list)
    source_texts: list[str] = field(default_factory=list)

    @property
    def narrative(self) -> str:
        return "\n".join([self.title, *(item.text for item in self.paragraphs)])

    @property
    def kinds(self) -> set[str]:
        return {item.kind for item in self.paragraphs if item.kind}


@dataclass
class RenderedDeck:
    path: str
    report_type: str
    slides: list[RenderedSlide] = field(default_factory=list)
    overflow: list[dict[str, Any]] = field(default_factory=list)
    inventory_requests: list[str] = field(default_factory=list)

    def for_schedule(self, schedule_id: str) -> list[RenderedSlide]:
        return [slide for slide in self.slides if schedule_id in slide.schedule_ids]


@dataclass
class InspectionFault:
    test_id: str
    page_id: str
    slide: int
    detail: str


@dataclass
class InspectionReport:
    path: str
    report_type: str
    slides: int = 0
    analysis_slides: int = 0
    faults: list[InspectionFault] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.faults

    def counts(self) -> dict[str, int]:
        return dict(Counter(item.test_id for item in self.faults).most_common())

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "report_type": self.report_type,
            "passed": self.passed,
            "slides": self.slides,
            "analysis_slides": self.analysis_slides,
            "counts": self.counts(),
            "faults": [asdict(item) for item in self.faults],
        }


# ------------------------------------------------------------------ reading


def _plain(text: Any) -> str:
    return " ".join(str(text or "").replace("†", "").replace("**", "").split())


def _key(text: Any) -> str:
    return re.sub(r"\s+", " ", _plain(text).lstrip("•-* ")).strip().lower()


def _labels() -> dict[str, str]:
    labels = (load_ontology().b.get("layout_policy") or {}).get("paragraph_labels") or {}
    return {str(label): str(kind) for kind, label in labels.items()}


def _split_label(text: str) -> tuple[str, str, str]:
    body = _plain(text)
    for label, kind in _labels().items():
        if body.startswith(label + ":"):
            return label, kind, body[len(label) + 1:].strip()
    from agetic_cdd_api.services_composer import composer_policy

    prefix = str(composer_policy().get("not_compared_prefix") or "Not compared.")
    if body.lower().startswith(prefix.lower()):
        label = str((load_ontology().b.get("layout_policy") or {}).get("paragraph_labels", {}).get("comparison") or "Against what")
        return label, "comparison", body
    return "", "", body.lstrip("•").strip()


def _text_of(shape: Any) -> str:
    return shape.text_frame.text if getattr(shape, "has_text_frame", False) else ""


def _paragraphs_of(shape: Any) -> list[str]:
    return [p.text for p in shape.text_frame.paragraphs if p.text.strip()]


def _cells(shape: Any) -> list[str]:
    if getattr(shape, "has_table", False) and shape.has_table:
        return [cell.text for row in shape.table.rows for cell in row.cells if cell.text.strip()]
    return []


def _notes(slide: Any) -> str:
    return slide.notes_slide.notes_text_frame.text if slide.has_notes_slide else ""


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


@functools.lru_cache(maxsize=1)
def _slide_map() -> dict[str, dict[str, Any]]:
    import yaml

    path = _SKILL / "config" / "slide_map.yaml"
    if not path.is_file():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return {str(item["id"]): item for item in data.get("slides") or []}


def _page_map(report_type: str) -> dict[str, list[str]]:
    from agetic_cdd_api.services_deck_pages import primary_pages

    return primary_pages(report_type)


def read_deck(
    path: Path | str,
    report_type: str = "",
    *,
    slides: Optional[Iterable[Any]] = None,
    content: Optional[Mapping[str, Any]] = None,
    render_log: Optional[Mapping[str, Any]] = None,
) -> RenderedDeck:
    """Read a finished deck. Side files beside the PPTX are used when none are given."""
    from pptx import Presentation

    path = Path(path)
    prs = Presentation(str(path))
    names = [str(slide._element.cSld.get("name") or "") for slide in prs.slides]
    kind = str(report_type or "").upper() or ("CDD" if any(re.match(r"S\d{3}_", n) for n in names) else "FDD")
    deck = RenderedDeck(path=str(path), report_type=kind)
    if kind == "CDD":
        work = path.parent / "_cdd_skill_work"
        content = content if content is not None else (_read_json(work / "content.json") or {})
        render_log = render_log if render_log is not None else (_read_json(work / "render_log.json") or {})
        _read_cdd(deck, prs, content, render_log)
    else:
        if slides is None:
            side = _read_json(path.with_name(path.stem + "_figures.json")) or {}
            slides = side.get("slides") or []
        specs = [item.model_dump() if hasattr(item, "model_dump") else dict(item) for item in slides]
        _read_fdd(deck, prs, specs)
    return deck


def _read_fdd(deck: RenderedDeck, prs: Any, specs: list[dict[str, Any]]) -> None:
    policy = inspection_policy()
    layouts = set(policy.get("fdd_analysis_layouts") or [])
    reference = set(policy.get("fdd_reference_chapters") or [])
    mapping = _page_map("FDD")
    by_id = {str(spec.get("slide_id")): spec for spec in specs}
    for index, slide in enumerate(prs.slides):
        name = str(slide._element.cSld.get("name") or "")
        spec = by_id.get(name) or (specs[index] if len(specs) == len(prs.slides) else {})
        page_id = name or str(spec.get("slide_id") or f"slide-{index + 1}")
        shapes = list(slide.shapes)
        title_shape = next((s for s in shapes if s.name == "title"), None)
        if title_shape is None and spec.get("headline"):
            title_shape = next((s for s in shapes if _key(_text_of(s)) == _key(spec["headline"])), None)
        panel = next((s for s in shapes if s.name == "observations"), None)
        if panel is None:
            for i, shape in enumerate(shapes[:-1]):
                if _text_of(shape).strip() == "Observations":
                    panel = shapes[i + 1]
                    break
        from agetic_cdd_api.services_deck_pages import ANALYSIS, fdd_slide_class

        analysis = fdd_slide_class(spec) == ANALYSIS if spec else panel is not None
        cited = {_key(line): [str(i) for i in (meta or {}).get("insight_ids") or []]
                 for line, meta in (spec.get("observation_meta") or {}).items()}
        paragraphs = [Paragraph(body, label, kind, cited.get(_key(body), [])) for label, kind, body in
                      map(_split_label, _paragraphs_of(panel) if panel is not None and panel.has_text_frame else [])]
        exhibit = []
        for shape in shapes:
            if shape is title_shape or shape is panel:
                continue
            exhibit.extend(_cells(shape))
            text = _text_of(shape).strip()
            if text and not text.startswith("Source:"):
                exhibit.append(text)
        item = RenderedSlide(
            number=index + 1,
            page_id=page_id,
            analysis=(analysis or page_id in mapping) and spec.get("completeness_state") != "blocked",
            title=_plain(_text_of(title_shape)) if title_shape is not None else "",
            paragraphs=paragraphs,
            exhibit=exhibit,
            notes=_notes(slide),
            schedule_ids=[str(item) for item in spec.get("schedule_ids") or []] or mapping.get(page_id, []),
            insight_ids=[str(i) for i in spec.get("narrative_insight_ids") or []],
            fact_ids=[str(i) for i in spec.get("narrative_fact_ids") or []],
            expected_partial=bool(spec.get("partial_reason")) or spec.get("review_passed") is False,
            source_texts=[str(spec.get("headline") or ""), *(str(x) for x in spec.get("observations") or [])],
        )
        item.partial = _partial_marker(item)
        deck.slides.append(item)
        if item.analysis:
            for element, shape in (("title", title_shape), ("observations", panel)):
                if shape is not None:
                    deck.overflow.extend({**row, "element": element} for row in _overflow(item, [shape], "arial"))


_SLIDE_TOKEN_RE = re.compile(r"\{\{slide:([A-Za-z0-9_.-]+)\}\}")


def _rendered_slide_pages(prs: Any) -> dict[str, str]:
    pages: dict[str, str] = {}
    for index, slide in enumerate(prs.slides, start=1):
        name = str(slide._element.cSld.get("name") or "")
        page_id = name.partition("__")[0]
        pages[name] = str(index)
        if page_id and page_id not in pages:
            pages[page_id] = str(index)
    return pages


def _resolve_slide_tokens(text: str, pages: Mapping[str, str]) -> str:
    return _SLIDE_TOKEN_RE.sub(
        lambda match: f"slide {pages[match.group(1)]}" if match.group(1) in pages else match.group(0),
        text or "",
    )


def _read_cdd(deck: RenderedDeck, prs: Any, content: Mapping[str, Any], render_log: Mapping[str, Any]) -> None:
    policy = inspection_policy()
    reference = set(policy.get("cdd_reference_sections") or [])
    panel_names = set(policy.get("cdd_panel_elements") or [])
    exempt = set((load_ontology().b.get("method_rule_policy") or {}).get("exempt_archetypes") or [])
    mapping = _page_map("CDD")
    template = _slide_map()
    payloads = content.get("slides") or {}
    rendered_pages = _rendered_slide_pages(prs)
    logged = [row for row in render_log.get("overflow") or [] if isinstance(row, dict)]
    deck.inventory_requests = [
        str(row.get("info_request")) for row in content.get("exceptions_appendix") or []
        if isinstance(row, dict) and row.get("info_request")
    ]
    for index, slide in enumerate(prs.slides):
        name = str(slide._element.cSld.get("name") or "")
        page_id, _, repeat = name.partition("__")
        spec = template.get(page_id) or {}
        payload = payloads.get(page_id)
        if isinstance(payload, list):
            at = int(repeat) - 1 if repeat.isdigit() else 0
            payload = payload[at] if at < len(payload) else {}
        payload = payload if isinstance(payload, dict) else {}
        elements = payload.get("elements") or {}
        slots = {str(el.get("name")): str(el.get("type")) for el in spec.get("elements") or []}
        shapes = {shape.name: shape for shape in slide.shapes}
        from agetic_cdd_api.services_deck_pages import ANALYSIS, cdd_slide_class

        analysis = cdd_slide_class(page_id) == ANALYSIS

        cited: dict[str, list[str]] = {}
        fact_refs: list[str] = []
        source_texts: list[str] = []
        for element in elements.values():
            if not isinstance(element, dict):
                continue
            for row in element.get("items") or [element]:
                if isinstance(row, dict) and row.get("text"):
                    drawn = _resolve_slide_tokens(str(row["text"]), rendered_pages)
                    source_texts.append(drawn)
                    cited[_key(drawn)] = [str(i) for i in row.get("insight_ids") or []]
                    fact_refs.extend(str(i) for i in row.get("refs") or [])

        paragraphs: list[Paragraph] = []
        panels = []
        exhibit: list[str] = []
        for shape in slide.shapes:
            if shape.name in {"title", "subtitle", "source", "section_tag"} or shape.name.endswith("_head"):
                continue
            element = elements.get(shape.name) if isinstance(elements.get(shape.name), dict) else {}
            kind = str(element.get("type") or slots.get(shape.name) or "")
            if shape.name in panel_names and shape.name in slots and kind in {"bullets", "text", "insufficient"} \
                    and shape.has_text_frame:
                panels.append(shape)
                for raw in _paragraphs_of(shape):
                    label, insight_kind, body = _split_label(raw)
                    paragraphs.append(Paragraph(body, label, insight_kind, cited.get(_key(body), [])))
                continue
            exhibit.extend(_cells(shape))
            if _text_of(shape).strip():
                exhibit.append(_text_of(shape))
        title_block = payload.get("title") or {}
        title_ids = [str(i) for i in title_block.get("insight_ids") or []] if isinstance(title_block, dict) else []
        source_title = _resolve_slide_tokens(
            str(title_block.get("text") or "") if isinstance(title_block, dict) else str(title_block),
            rendered_pages,
        )
        item = RenderedSlide(
            number=index + 1,
            page_id=name or f"slide-{index + 1}",
            analysis=analysis or page_id in mapping,
            schedule_ids=[str(item) for item in payload.get("schedule_ids") or []] or mapping.get(page_id, []),
            title=_plain(_text_of(shapes["title"])) if "title" in shapes else "",
            title_insight_ids=title_ids,
            subtitle=_plain(_text_of(shapes["subtitle"])) if "subtitle" in shapes else "",
            paragraphs=paragraphs,
            exhibit=exhibit,
            notes=_notes(slide),
            insight_ids=list(dict.fromkeys([*title_ids, *(i for ids in cited.values() for i in ids)])),
            fact_ids=list(dict.fromkeys([*fact_refs, *(map(str, title_block.get("refs") or []) if isinstance(title_block, dict) else [])])),
            expected_partial=bool(payload.get("partial_reason")) or payload.get("review_passed") is False,
            missing_elements=[str(n) for n in elements if spec and n not in slots],
            source_texts=[source_title, *source_texts],
        )
        item.partial = _partial_marker(item)
        deck.slides.append(item)
        if item.analysis:
            reported = {str(row.get("element")) for row in logged if row.get("slide") == page_id}
            for element_name in sorted(reported):
                deck.overflow.append({"page_id": item.page_id, "slide": item.number, "element": element_name})
            # The renderer measures titles itself and allows them the gap below the box.
            seen = reported | {"title"}
            measured = [s for s in (shapes.get("title"), *panels) if s is not None and s.name not in seen]
            deck.overflow.extend(_overflow(item, measured, "calibri"))


def is_partial(text: str) -> bool:
    prefix = str((load_ontology().b.get("release_policy") or {}).get("partial_prefix") or "Partial page").lower()
    return str(text or "").lower().startswith(prefix)


def is_gap_line(text: str) -> bool:
    """Partial markers and not-compared reasons are not analysis paragraphs."""
    from agetic_cdd_api.services_composer import composer_policy

    prefix = str(composer_policy().get("not_compared_prefix") or "Not compared.").lower()
    plain = str(text or "").strip().lower()
    if is_partial(text) or plain.startswith(prefix):
        return True
    label, _kind, body = _split_label(text)
    return bool(label) and str(body or "").lower().startswith(prefix)


def _partial_marker(slide: RenderedSlide) -> str:
    return next((p.text for p in slide.paragraphs if is_partial(p.text)), "")


@functools.lru_cache(maxsize=1)
def _fit() -> Any:
    from agetic_cdd_api.services_fdd_pptx import _FIT

    return _FIT


def _overflow(slide: RenderedSlide, shapes: Iterable[Any], family: str) -> list[dict[str, Any]]:
    fit = _fit()
    slack = float(inspection_policy().get("overflow_slack_pt") or 0)
    out = []
    for shape in shapes:
        frame = shape.text_frame
        width = (shape.width - (frame.margin_left or 0) - (frame.margin_right or 0)) / _EMU_PER_PT
        height = (shape.height - (frame.margin_top or 0) - (frame.margin_bottom or 0)) / _EMU_PER_PT
        needed = 0.0
        for para in frame.paragraphs:
            runs = [run for run in para.runs if run.text]
            if not runs:
                continue
            sizes = [run.font.size.pt for run in runs if run.font.size is not None]
            if not sizes:
                needed = 0.0
                break
            size = max(sizes)
            bold = all(run.font.bold for run in runs)
            indent = int(para._p.pPr.get("marL") or 0) / _EMU_PER_PT if para._p.pPr is not None else 0.0
            lines = fit.wrap_lines(para.text, (width - indent) * fit._WIDTH_SAFETY, size, bold, family=family)
            after = para.space_after.pt if para.space_after is not None else 0.0
            needed += lines * size * fit.LINE_SPACING + after
        if needed > height + slack:
            out.append({"page_id": slide.page_id, "slide": slide.number, "element": shape.name,
                        "needed_pt": round(needed, 1), "box_pt": round(height, 1)})
    return out


# ------------------------------------------------------------------ checks


def bind_deck(deck: RenderedDeck, composition: Any) -> None:
    """Recover per-sentence insight IDs from the composed sentences the slide shows."""
    if composition is None:
        return
    kind_of = {item.insight_id: item.kind for item in composition.insights}
    for slide in deck.slides:
        page_id = slide.page_id.partition("__")[0]
        draft = composition.pages.get(page_id) or next(
            (composition.pages[s] for s in slide.schedule_ids if s in composition.pages), None)
        if draft is None:
            slide.title_kinds = {kind_of[i] for i in slide.title_insight_ids if i in kind_of}
            continue
        if page_id in composition.pages:
            slide.expected_partial = slide.expected_partial or bool(draft.partial_reason)
        titles = [t for t in [draft.title, *draft.alternate_titles] if t is not None]
        title = next((t for t in titles if _key(t.text) == _key(slide.title)), None)
        if title is not None:
            slide.title_insight_ids = list(title.insight_ids)
            linked = _linked_tail(title, draft, composition)
            if linked and linked not in slide.title_insight_ids:
                slide.title_insight_ids.append(linked)
        sentences = {_key(s.text): s for s in [*draft.sentences, *draft.overflow]}
        for para in slide.paragraphs:
            found = sentences.get(_key(para.text))
            if found is not None:
                para.insight_ids = list(found.insight_ids)
                para.kind = para.kind or found.kind
        slide.title_kinds = {kind_of[i] for i in slide.title_insight_ids if i in kind_of}
        if title is not None:
            slide.title_kinds.add(title.kind)
        slide.insight_ids = list(dict.fromkeys([
            *slide.insight_ids, *slide.title_insight_ids, *(i for p in slide.paragraphs for i in p.insight_ids),
        ]))


def _linked_tail(title: Any, draft: Any, composition: Any) -> str:
    """The so-what insight a title ends on when that ending prints no figure of its own."""
    from agetic_cdd_api.services_composer import _card, _render, sentence_templates

    separator = str((load_ontology().b.get("release_policy") or {}).get("title_separator") or " — ")
    tail = _key(title.text.partition(separator)[2])
    if not tail:
        return ""
    templates = sentence_templates()
    for insight in composition.insights:
        if insight.schedule_id not in draft.schedule_ids or insight.kind != "implication":
            continue
        if insight.insight_id in title.insight_ids:
            return ""
        try:
            short = _card(insight, composition.facts, 0, templates).short
            text = _render(short, [insight], composition.facts)[0] if short else ""
        except Exception:  # noqa: BLE001 - an insight that cannot be worded is not the ending
            continue
        if text and _key(text) == tail:
            return insight.insight_id
    return ""


def truncation(text: str, *, sources: Iterable[str] = (), corpus: Optional["_Corpus"] = None) -> str:
    """Why ``text`` looks cut short, or an empty string."""
    body = _plain(text)
    if not body:
        return ""
    policy = load_ontology().b.get("release_policy") or {}
    if any(body.endswith(end) for end in policy.get("truncated_endings") or ["…", "..."]):
        return "ends in an ellipsis"
    if body.count("(") > body.count(")") or body.count("[") > body.count("]"):
        return "leaves a bracket open"
    if body[-1] in ",;:—–-/&+":
        return "ends on punctuation"
    last = re.sub(r"[^\w]", "", body.rsplit(" ", 1)[-1]).lower()
    if len(body.split()) > 3 and not body.endswith((".", "!", "?")) and last in set(inspection_policy().get("dangling_endings") or []):
        return f"ends on “{last}”"
    key = _key(body)
    fulls = [_key(source) for source in sources]
    if len(key) > 20 and key not in fulls and any(full.startswith(key) and len(full) > len(key) + 1 for full in fulls):
        return "is shorter than the text it was built from"
    cut = _CUT_DECIMAL_RE.search(body)
    if cut and corpus is not None and corpus.continues(cut.group(1), cut.group(2)):
        return "cuts a decimal number short"
    return ""


class _Corpus:
    """Agent output text, searched for a number the slide cut short."""

    def __init__(self, folder: Optional[Path]) -> None:
        self.folder = folder
        self._text: Optional[str] = None

    def continues(self, before: str, stem: str) -> bool:
        if self._text is None:
            parts = []
            if self.folder is not None and self.folder.is_dir():
                for path in sorted(self.folder.glob("*.json")):
                    try:
                        parts.append(path.read_text(encoding="utf-8", errors="ignore"))
                    except OSError:
                        continue
            self._text = "\n".join(parts)
        pattern = rf"(?<![\d.]){re.escape(before)}[\s.|]+{re.escape(stem)}\.\d"
        return re.search(pattern, self._text) is not None


def inspect_deck(
    deck: RenderedDeck,
    *,
    composition: Any = None,
    findings: Any = None,
    requests: Any = None,
    source_folder: Optional[Path] = None,
) -> InspectionReport:
    """Check titles, panels, figures, IDs, overflow and truncation on the rendered deck."""
    from agetic_cdd_api.services_composer import _numbers, restates
    from agetic_cdd_api.services_insights import insight_markers
    from agetic_cdd_api.services_method_rules import method_sentences

    policy = inspection_policy()
    release = load_ontology().b.get("release_policy") or {}
    separator = str(release.get("title_separator") or " — ")
    empty = {_key(t) for t in policy.get("empty_panel_texts") or []}
    comparison = set(policy.get("comparison_kinds") or ["comparison"])
    implication = set(policy.get("implication_kinds") or ["implication"])
    tail_kinds = set(policy.get("title_tail_kinds") or [])
    low, high = int(policy.get("min_paragraphs") or 3), int(policy.get("max_paragraphs") or 6)
    insights = {item.insight_id: item for item in (composition.insights if composition is not None else [])}
    facts = composition.facts if composition is not None else {}
    corpus = _Corpus(source_folder)
    bind_deck(deck, composition)

    report = InspectionReport(path=deck.path, report_type=deck.report_type, slides=len(deck.slides))

    def fault(test_id: str, slide: RenderedSlide, detail: str) -> None:
        report.faults.append(InspectionFault(test_id, slide.page_id, slide.number, detail))

    for slide in deck.slides:
        for text in [slide.title, slide.subtitle, *(p.text for p in slide.paragraphs)]:
            why = truncation(text, sources=slide.source_texts, corpus=corpus)
            if why:
                fault("truncated", slide, f"{why}: {text[-80:]}")
        for cell in slide.exhibit:
            if _CUT_DECIMAL_RE.search(_plain(cell)) or _plain(cell).endswith(("…", "...")):
                why = truncation(cell, corpus=corpus)
                if why:
                    fault("truncated", slide, f"{why}: {_plain(cell)[-80:]}")
        for name in slide.missing_elements:
            fault("panel_not_rendered", slide, f"element {name} has no slot in the template")
        if not slide.analysis:
            continue
        report.analysis_slides += 1
        body = [p for p in slide.paragraphs if not is_partial(p.text)]
        shown = [p for p in body if _key(p.text) not in empty]
        partial_page = bool(slide.partial or slide.expected_partial)

        if not slide.title:
            fault("title_claim", slide, "the analysis title is missing")
        elif separator not in slide.title or not all(part.strip() for part in slide.title.split(separator, 1)):
            fault("title_claim", slide, slide.title)
        elif _CONCEPT_RE.search(slide.title):
            fault("title_claim", slide, f"prints a concept id: {slide.title}")
        elif insights and not partial_page:
            cited = [insights[i] for i in slide.title_insight_ids if i in insights]
            if not cited:
                fault("title_claim", slide, f"no insight behind the title: {slide.title}")
            elif not {c.kind for c in cited} & tail_kinds and not _states_materiality(slide.title, cited):
                fault("title_claim", slide, f"no comparison or implication in the title: {slide.title}")
            elif not _prints_any(slide.title, cited, facts):
                fault("title_claim", slide, f"the title does not state its insight: {slide.title}")

        if not shown:
            fault("panel_missing", slide, "no reasoning paragraph is drawn")
        elif not low <= len(shown) <= high:
            fault("panel_size", slide, f"{len(shown)} paragraphs; expected {low} to {high}")
        exhibit_numbers = _numbers(slide.exhibit)
        for para in shown:
            if para.kind == "ask" or is_gap_line(para.text):
                continue
            if not para.kind:
                if restates(para.text, exhibit_numbers) and not insight_markers(para.text):
                    fault("observation_restatement", slide, para.text)
                elif insight_markers(para.text):
                    fault("unbound_sentence", slide, para.text)
                else:
                    fault("unlabelled_paragraph", slide, para.text)
        for rule_id, sentence in method_sentences([p.text for p in shown] + ([slide.subtitle] if slide.subtitle else [])):
            fault("method_disclaimer", slide, f"{rule_id}: {sentence}")

        kinds = {p.kind for p in shown if p.kind}
        missing = [name for name, wanted in (("comparison", comparison), ("implication", implication)) if not kinds & wanted]
        if missing and not slide.partial:
            fault("page_coverage", slide, "missing " + " and ".join(missing) + " with no partial marker")
        if slide.expected_partial and not slide.partial:
            fault("partial_marker", slide, "the page is partial but the slide does not say so")

        if insights:
            bound = [insights[i] for i in slide.insight_ids if i in insights]
            asks = [p for p in slide.paragraphs if p.kind == "ask"]
            ask_ids = {i for p in asks for i in p.insight_ids}
            unknown = [i for i in slide.insight_ids if i not in insights and i not in ask_ids]
            # Older FDD builds cite the ask's insight without tying it to the ask line.
            if deck.report_type == "FDD" and asks and not ask_ids and unknown:
                unknown = unknown[:-1]
            for i in unknown:
                fault("ids", slide, f"cites unknown insight {i}")
            narrative = "\n".join([slide.title, *(p.text for p in shown if p.kind != "ask" and not is_gap_line(p.text))])
            support = [value for item in bound for value in insight_expected(item, facts)]
            support += [value for f in slide.fact_ids if (value := fact_expected(facts.get(f) or {})) is not None]
            loose = unsupported(narrative, support, labels=label_text(bound, facts))
            if loose and not (partial_page and not bound):
                fault("number_recompute", slide, ", ".join(dict.fromkeys(f.text for f in loose)))

    for row in deck.overflow:
        report.faults.append(InspectionFault("overflow", row["page_id"], row["slide"], f"{row['element']} overflows its box"))
    report.faults.extend(_id_faults(deck, findings, requests, list(insights.values())))
    return report


def _prints_any(text: str, cited: list[Any], facts: Mapping[str, Any]) -> bool:
    from agetic_cdd_api.services_figures import matches

    figures = parse_figures(text)
    if not figures:
        return False
    support = [value for item in cited for value in insight_expected(item, facts)]
    return any(matches(f, value) for f in figures for value in support)


def _states_materiality(text: str, cited: list[Any]) -> bool:
    from agetic_cdd_api.services_figures import Expected, matches

    ratios = [Expected(float(c.materiality.ratio), "MULTIPLE") for c in cited if c.materiality.ratio is not None]
    return any(matches(f, ratio) for f in parse_figures(text) for ratio in ratios)


def _id_faults(deck: RenderedDeck, findings: Any, requests: Any, insights: list[Any]) -> list[InspectionFault]:
    from agetic_cdd_api.services_review import review_policy

    pattern = re.compile(str(review_policy().get("request_id_pattern") or r"\bR\d{2,}\b"))
    faults: list[InspectionFault] = []
    items = list(getattr(requests, "items", None) or [])
    known = {str(item.display_id) for item in items if getattr(item, "display_id", None)}
    inventory = set(deck.inventory_requests)
    cited: dict[str, RenderedSlide] = {}
    for slide in deck.slides:
        text = "\n".join([slide.title, slide.subtitle, *(p.text for p in slide.paragraphs)])
        for token in _TOKEN_RE.findall(text):
            faults.append(InspectionFault("ids", slide.page_id, slide.number, f"unresolved token {token}"))
        for para in slide.paragraphs:
            for link in _SLIDE_LINK_RE.findall(para.text):
                number = int(link)
                if not 1 <= number <= len(deck.slides):
                    faults.append(InspectionFault("ids", slide.page_id, slide.number, f"links to missing slide {link}"))
                elif link.startswith("0"):
                    faults.append(InspectionFault("ids", slide.page_id, slide.number, f"slide {link} is a template number"))
        if not slide.analysis:
            continue
        for rid in pattern.findall(text):
            cited.setdefault(rid, slide)
            if rid in inventory and rid not in known:
                faults.append(InspectionFault("ids", slide.page_id, slide.number, f"{rid} is also a withheld-page request"))
            elif rid not in known:
                faults.append(InspectionFault("ids", slide.page_id, slide.number, f"{rid} is not in the register"))
    if len(deck.inventory_requests) != len(inventory):
        faults.append(InspectionFault("ids", "", 0, "a withheld-page request ID is reused"))
    if findings is not None or requests is not None:
        from agetic_cdd_api.services_fdd_register import register_faults

        faults.extend(InspectionFault("ids", "", 0, detail) for detail in register_faults(findings, requests, insights))
    if deck.report_type == "FDD":
        fdd_known = {
            str(item.display_id)
            for item in items
            if getattr(item, "display_id", None)
            and not str(getattr(item, "slide_ref", "") or "").startswith("S")
        }
        for rid in sorted(fdd_known - set(cited)):
            faults.append(InspectionFault("uncited_request", "", 0, f"{rid} is not cited on an analysis slide"))
    return faults


# ------------------------------------------------------------------ deal-level entry


def deal_register(deal_key: str, run_id: str = "") -> tuple[Any, Any]:
    from agetic_cdd_api.services_fdd_register import load_deal_register

    return load_deal_register(deal_key, run_id)


def inspect_rendered_deck(
    path: Path | str,
    *,
    deal_key: str,
    report_type: str,
    slides: Optional[Iterable[Any]] = None,
    content: Optional[Mapping[str, Any]] = None,
    composition: Any = None,
    write: bool = True,
) -> InspectionReport:
    """Inspect a just-rendered deck and log the result with the deal's outputs."""
    from agetic_cdd_api.services_composer import last_composition, load_stored_composition
    from agetic_cdd_api.services_deals import deals_root

    path = Path(path)
    kind = str(report_type).upper()
    deck = read_deck(path, kind, slides=slides, content=content)
    composition = composition or last_composition(deal_key, kind) or load_stored_composition(deal_key, kind)
    side = _read_json(path.with_name(path.stem + "_figures.json")) if kind == "FDD" else None
    findings, requests = deal_register(deal_key, str((side or {}).get("run_id") or ""))
    report = inspect_deck(deck, composition=composition, findings=findings, requests=requests,
                          source_folder=deals_root() / deal_key / "outputs")
    folder = deals_root() / deal_key
    if write and deal_key and folder.is_dir():
        out = folder / "outputs"
        out.mkdir(exist_ok=True)
        payload = {"logged_at": datetime.now(UTC).isoformat(), **report.as_dict()}
        with (out / "deck_inspection.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
    return report
