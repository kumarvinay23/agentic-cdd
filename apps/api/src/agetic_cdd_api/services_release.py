"""Deck-level release tests and the multi-deal proof (Reasoning Layer release).

A deck is released only when the generic tests in this module pass. Each
deal's answer key is test data, never code. Nothing here names a company,
an account label or a deal figure.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from agetic_cdd_api.services_composer import Composition, analysis_schedules, compose_deal, restates
from agetic_cdd_api.services_fdd_bridge import GateBlockedError
from agetic_cdd_api.services_insights import check_insights, insight_markers
from agetic_cdd_api.services_method_rules import method_sentences
from agetic_cdd_api.services_ontology import load_ontology
from agetic_cdd_api.services_review import _figures, view_from_cdd_page, view_from_draft, view_from_fdd_slide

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
        from agetic_cdd_api.services_composer import composer_policy

        deck_pages = (composer_policy().get("pages") or {}).get("CDD") or {}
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


def _page_text(composition: Composition, schedule_id: str) -> str:
    chunks: list[str] = []
    for page in composition.pages.values():
        if schedule_id not in page.schedule_ids and page.page_id != schedule_id:
            continue
        if page.title:
            chunks.append(page.title.text)
        chunks.extend(page.lines)
        chunks.extend(item.text for item in page.overflow)
    return " ".join(chunks)


def _text_has_figure(text: str, value: float) -> bool:
    for printed, found in _figures(text):
        if _close(found, value) or _close(found, abs(value)):
            return True
        if abs(value) >= 1 and (_close(found, value / 1e3) or _close(found, value / 1e6)):
            return True
        if "%" in printed and _close(found, value):
            return True
    compact = text.replace(",", "")
    for form in (f"{value:g}", f"{abs(value):g}", f"{value:.1f}", f"{abs(value):.0f}"):
        if form and form in compact:
            return True
    return False


def score_deal(composition: Composition, answer_key: Mapping[str, Any]) -> DealScore:
    """Insight recall and golden-fact checks against one deal's answer key."""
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
        text = _page_text(composition, schedule_id)
        figures = [float(value) for value in item.get("figures") or []]
        phrases = [str(phrase) for phrase in item.get("phrases") or [] if str(phrase).strip()]
        missing_figures = [value for value in figures if not _text_has_figure(text, value)]
        missing_phrases = [phrase for phrase in phrases if phrase.lower() not in text.lower()]
        found = bool(text.strip()) and not missing_figures and not missing_phrases
        detail = ""
        if not text.strip():
            detail = "the schedule page is empty"
        elif missing_figures or missing_phrases:
            detail = "missing " + ", ".join([*(str(value) for value in missing_figures), *missing_phrases])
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


def _text_has_distinctive_figure(text: str, value: float) -> bool:
    """Match a golden figure only in its own printed currency forms, not a rounded cousin."""
    compact = text.replace(",", "").replace(" ", "")
    forms = {f"{value:g}", f"{abs(value):.0f}", f"{abs(value):.2f}"}
    return any(form and form.replace(",", "") in compact for form in forms)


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
