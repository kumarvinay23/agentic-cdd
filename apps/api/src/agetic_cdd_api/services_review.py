"""An independent review pass over analysis pages (RL-8).

The reviewer is separate from the composer. It is given only the page, its
exhibit and its insights, and it scores the tests in ``review_policy``. A
failing page goes back to the composer at most twice, then is marked partial
with the failed test shown. Scores are logged per run. Pass rates are tracked
by deal and by schedule.

Nothing here names a company, an account or a deal figure. The rubric is
configuration, so a report type can drop or retune a test.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from agetic_cdd_api.services_insights import Insight, check_insights, insight_kinds
from agetic_cdd_api.services_ontology import has_phrase, load_ontology, norm

logger = logging.getLogger(__name__)

_NUMBER_RE = re.compile(r"(?<![A-Za-z0-9_\-./])(\d[\d,]*(?:\.\d+)?)\s*(bn|[kKmM](?![a-z]))?(\s*%)?")
_TOKEN_RE = re.compile(r"\{\{[^{}]+\}\}")
_SCALES = {"": 1.0, "k": 1e3, "m": 1e6, "bn": 1e9}
_YEAR_RE = re.compile(r"^(19|20)\d{2}$")
_SIGNED_RESULTS = ("change", "change_pct", "variance", "variance_pct", "delta")


@dataclass
class PageView:
    """What the reviewer is allowed to see: the page, its exhibit, its insights."""

    page_id: str
    schedule_ids: list[str]
    title: str = ""
    lines: list[str] = field(default_factory=list)
    labels: dict[str, str] = field(default_factory=dict)
    exhibit_numbers: list[float] = field(default_factory=list)
    insights: list[Insight] = field(default_factory=list)
    insight_ids: list[str] = field(default_factory=list)
    # Every insight the page cites or shows, from any schedule; only the unit-aware check reads them.
    bound_insights: list[Insight] = field(default_factory=list)
    facts: dict[str, dict[str, Any]] = field(default_factory=dict)
    report_type: str = ""
    line_insights: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class TestScore:
    test_id: str
    label: str
    passed: bool
    detail: str = ""


@dataclass
class PageReview:
    page_id: str
    schedule_ids: list[str]
    report_type: str
    scores: list[TestScore]
    reworks: int = 0
    passed: bool = False
    partial: bool = False
    failed_tests: list[str] = field(default_factory=list)
    partial_line: str = ""
    unbound_figures: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "page_id": self.page_id,
            "schedule_ids": list(self.schedule_ids),
            "report_type": self.report_type,
            "passed": self.passed,
            "partial": self.partial,
            "reworks": self.reworks,
            "failed_tests": list(self.failed_tests),
            "partial_line": self.partial_line,
            "scores": [asdict(item) for item in self.scores],
            "unbound_figures": list(self.unbound_figures),
        }


@dataclass
class ReviewRun:
    deal_id: str
    report_type: str
    pages: list[PageReview] = field(default_factory=list)
    logged_at: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "deal_id": self.deal_id,
            "report_type": self.report_type,
            "logged_at": self.logged_at,
            "pages": [item.as_dict() for item in self.pages],
            "pass_rates": pass_rates(self),
        }


def review_policy() -> dict[str, Any]:
    return dict(load_ontology().b.get("review_policy") or {})


def required_tests(report_type: str) -> list[dict[str, Any]]:
    policy = review_policy()
    by_id = {str(item["id"]): item for item in policy.get("tests") or []}
    report = str(report_type or "").upper()
    wanted = list(((policy.get("by_report") or {}).get(report) or {}).get("required") or by_id)
    return [by_id[item] for item in wanted if item in by_id]


def max_reworks() -> int:
    return int(review_policy().get("max_reworks") or 0)


def report_type_of(schedule_ids: Iterable[str], fallback: str = "") -> str:
    for item in schedule_ids:
        text = str(item)
        if text.startswith("FDD"):
            return "FDD"
        if text.startswith("CDD"):
            return "CDD"
    return str(fallback or "").upper()


# ------------------------------------------------------------------ scoring


def score_page(view: PageView) -> list[TestScore]:
    """Score the six tests. The reviewer does not see composer internals."""
    report = view.report_type or report_type_of(view.schedule_ids)
    scores: list[TestScore] = []
    for spec in required_tests(report):
        test_id = str(spec["id"])
        label = str(spec.get("label") or test_id)
        passed, detail = _score_one(test_id, spec, view)
        scores.append(TestScore(test_id=test_id, label=label, passed=passed, detail=detail))
    return scores


def _score_one(test_id: str, spec: Mapping[str, Any], view: PageView) -> tuple[bool, str]:
    if test_id == "finding":
        return _states_finding(spec, view)
    if test_id == "ask":
        return _names_ask(spec, view)
    if test_id == "exhibit":
        return _agrees_with_exhibit(view)
    return _covers_kind(spec, view)


def _page_text(view: PageView) -> str:
    return "\n".join([view.title, *view.lines])


def _cited_ids(view: PageView) -> set[str]:
    ids = {str(item) for item in view.insight_ids if item}
    for cited in (view.line_insights or {}).values():
        ids.update(str(item) for item in cited if item)
    return ids


def _insight_pool(view: PageView) -> list[Insight]:
    by_id = {item.insight_id: item for item in [*view.insights, *view.bound_insights]}
    return list(by_id.values())


def _exhibit_concepts(view: PageView) -> set[str]:
    concepts: set[str] = set()
    for row in view.facts.values():
        if row.get("value") is None or not row.get("concept_id"):
            continue
        if _exhibit_has(float(row["value"]), view.exhibit_numbers):
            concepts.add(str(row["concept_id"]))
    return concepts


def _concerns_exhibit(insight: Insight, view: PageView) -> bool:
    """True when the insight is about the exhibit: a printed figure, or the same concept."""
    if not view.exhibit_numbers:
        return True
    values: list[float] = []
    for result in insight.results:
        if result.value is not None:
            values.append(float(result.value))
    for fact_id in insight.input_fact_ids:
        row = view.facts.get(fact_id) or {}
        if row.get("value") is not None:
            values.append(float(row["value"]))
    if not values:
        return True
    if any(_exhibit_has(value, view.exhibit_numbers) for value in values):
        return True
    concepts = _exhibit_concepts(view)
    if not concepts:
        return False
    return any(str((view.facts.get(fact_id) or {}).get("concept_id") or "") in concepts for fact_id in insight.input_fact_ids)


def _page_insights(view: PageView) -> list[Insight]:
    """Bound insights of the required schedule that the page cites and that concern the exhibit."""
    cited = _cited_ids(view)
    schedules = {str(item) for item in view.schedule_ids if item}
    out: list[Insight] = []
    for insight in _insight_pool(view):
        if cited and insight.insight_id not in cited:
            continue
        if not cited:
            continue
        if schedules and insight.schedule_id not in schedules:
            continue
        if not _concerns_exhibit(insight, view):
            continue
        out.append(insight)
    return out


def _cited(view: PageView) -> list[Insight]:
    """Cited insights are the bound insights of the page's own schedule."""
    return _page_insights(view)


def _on_page_kinds(view: PageView) -> set[str]:
    """Kinds come from bound insights of the page's own schedule, not from labels or keywords."""
    return {insight.kind for insight in _page_insights(view)}


def _form_in_text(form: str, text: str) -> bool:
    """True when the printed form appears as its own number, not inside a longer figure."""
    if not form:
        return False
    return re.search(rf"(?<![0-9.]){re.escape(form)}(?![0-9])", text) is not None


def _insight_named(insight: Insight, text: str) -> bool:
    if insight.insight_id and insight.insight_id in text:
        return True
    for result in insight.results:
        if result.value is None:
            continue
        printed = _printed_forms(float(result.value), result.unit_type)
        if any(_form_in_text(form, text) for form in printed):
            return True
    return False


def _printed_forms(value: float, unit_type: str) -> list[str]:
    forms = [f"{value:g}", f"{abs(value):g}"]
    if unit_type == "PERCENT":
        forms += [f"{value * 100:.1f}%", f"{abs(value) * 100:.1f}%"]
    return forms


def _marker_kinds(text: str) -> set[str]:
    plain = norm(text or "")
    found: set[str] = set()
    for kind, spec in insight_kinds().items():
        if any(has_phrase(plain, norm(marker)) for marker in spec.get("markers") or []):
            found.add(kind)
    return found


def _states_finding(spec: Mapping[str, Any], view: PageView) -> tuple[bool, str]:
    kinds = set(spec.get("kinds") or [])
    if _on_page_kinds(view) & kinds:
        return True, ""
    return False, "the page does not state a finding"


def _covers_kind(spec: Mapping[str, Any], view: PageView) -> tuple[bool, str]:
    wanted = set(spec.get("kinds") or [])
    if _on_page_kinds(view) & wanted:
        return True, ""
    label = str(spec.get("label") or spec.get("id"))
    return False, f"the page does not {label}"


def _names_ask(spec: Mapping[str, Any], view: PageView) -> tuple[bool, str]:
    """Ask passes only when a bound ask insight concerns the exhibit, or a request is cited."""
    policy = review_policy()
    text = _page_text(view)
    token = str(policy.get("request_token") or "req")
    if "{{" + token + ":" in text:
        return True, ""
    pattern = str(policy.get("request_id_pattern") or r"\bR\d{2,}\b")
    if re.search(pattern, text):
        return True, ""
    wanted = set(spec.get("kinds") or ["ask"])
    for insight in _page_insights(view):
        if insight.kind in wanted:
            return True, ""
    return False, "the page does not name the ask"


def _agrees_with_exhibit(view: PageView) -> tuple[bool, str]:
    cited = _cited(view)
    if view.facts:
        faults = check_insights(cited, view.facts)
        if faults:
            return False, faults[0]
    text = _page_text(view)
    policy = review_policy()
    up = [norm(item) for item in policy.get("up_words") or []]
    down = [norm(item) for item in policy.get("down_words") or []]
    agree = [norm(item) for item in policy.get("agree_words") or []]
    plain = norm(text)
    said_up = any(has_phrase(plain, word) for word in up)
    said_down = any(has_phrase(plain, word) for word in down)
    for insight in cited:
        signed = _signed_move(insight)
        if signed is None:
            continue
        named = [
            line for line in view.lines
            if insight.insight_id and insight.insight_id in (view.line_insights.get(line) or [])
        ]
        if not named:
            named = [
                line for line in [view.title, *view.lines]
                if _insight_move_named(insight, line) or (insight.insight_id and insight.insight_id in line)
            ]
            named = [
                line for line in named
                if insight.insight_id in (view.line_insights.get(line) or [insight.insight_id])
            ]
        check_lines = named or ([text] if not view.insight_ids else [])
        for line in check_lines:
            line_plain = norm(line)
            line_up = any(has_phrase(line_plain, word) for word in up)
            line_down = any(has_phrase(line_plain, word) for word in down)
            if signed > 0 and line_down and not line_up:
                return False, "the page says a figure fell while the insight shows a rise"
            if signed < 0 and line_up and not line_down:
                return False, "the page says a figure rose while the insight shows a fall"
        if view.facts and not _printed_result_matches(insight, text, view.facts):
            return False, "a figure on the page does not recompute from its insight"
    if any(insight.kind == "contradiction" for insight in cited) and any(has_phrase(plain, word) for word in agree):
        if not any(has_phrase(plain, norm(marker)) for marker in (insight_kinds().get("contradiction") or {}).get("markers") or []):
            return False, "the page treats two sources as agreeing while an insight records a conflict"
    unmatched = _unmatched_figures(text, view)
    if unmatched:
        return False, f"the page states {unmatched[0]} which is not on the exhibit or in its insights"
    return True, ""


def _insight_move_named(insight: Insight, text: str) -> bool:
    """True when the line prints the insight's signed movement, not merely a shared level."""
    if insight.insight_id and insight.insight_id in text:
        return True
    for name in _SIGNED_RESULTS:
        result = insight.result(name)
        if result is None or result.value is None:
            continue
        printed = _printed_forms(float(result.value), result.unit_type)
        if any(_form_in_text(form, text) for form in printed):
            return True
    return False


def _signed_move(insight: Insight) -> Optional[float]:
    for name in _SIGNED_RESULTS:
        result = insight.result(name)
        if result is not None and result.value is not None and result.value != 0:
            return float(result.value)
    return None


def _printed_result_matches(insight: Insight, text: str, facts: Mapping[str, dict[str, Any]]) -> bool:
    from agetic_cdd_api.services_insights import recompute_insight

    fresh = recompute_insight(insight, facts).recomputed
    if fresh is None:
        return True
    for result in insight.results:
        if result.value is None:
            continue
        printed = _printed_forms(float(result.value), result.unit_type)
        if not any(form and form in text for form in printed):
            continue
        rebuilt = fresh.result(result.name)
        if rebuilt is None or rebuilt.value is None:
            return False
        if abs(float(rebuilt.value) - float(result.value)) > 1e-6:
            return False
    return True


def _has_figure(text: str) -> bool:
    return bool(_NUMBER_RE.search(text or ""))


def _figures(text: str) -> list[tuple[str, float]]:
    from agetic_cdd_api.services_fdd_tokens import strip_allowed_labels

    found: list[tuple[str, float]] = []
    for match in _NUMBER_RE.finditer(strip_allowed_labels(text or "")):
        digits = match.group(1).replace(",", "")
        if _YEAR_RE.match(digits):
            continue
        scale = _SCALES[(match.group(2) or "").lower()]
        value = float(digits) * scale
        if match.group(3):
            value = value / 100.0
        found.append((match.group(0).strip(), value))
    return found


def _exhibit_has(value: float, shown: Iterable[float]) -> bool:
    from agetic_cdd_api.services_exhibit_bind import exhibit_has

    return exhibit_has(value, shown)


def _insight_has(value: float, insights: Iterable[Insight], facts: Mapping[str, dict[str, Any]]) -> bool:
    for insight in insights:
        for result in insight.results:
            if result.value is None:
                continue
            raw = float(result.value)
            if abs(value - raw) <= max(0.05, abs(raw) * 0.02):
                return True
            if result.unit_type == "PERCENT" and abs(value - raw) <= 0.02:
                return True
            if result.unit_type == "PERCENT" and abs(value - raw * 100) <= 0.15:
                return True
            if result.unit_type in {"RATIO", "MULTIPLE"} and abs(value - raw) <= 0.05:
                return True
        materiality = insight.materiality
        for raw in (materiality.ratio, materiality.amount, materiality.threshold):
            if raw is None:
                continue
            if abs(value - float(raw)) <= max(0.05, abs(float(raw)) * 0.02):
                return True
        for fact_id in insight.input_fact_ids:
            row = facts.get(fact_id) or {}
            if row.get("value") is None:
                continue
            raw = float(row["value"])
            if abs(value - raw) <= max(0.05, abs(raw) * 0.02):
                return True
            if abs(value) >= 1 and abs(value - raw / 1e3) <= 0.15:
                return True
            if abs(value) >= 1 and abs(value - raw / 1e6) <= 0.15:
                return True
    return False


def _formatted_support(view: PageView) -> set[str]:
    """Printed forms the exhibit, facts and insight results can support."""
    from agetic_cdd_api.services_insights import format_value

    shown: set[str] = set()

    def add(value: Optional[float], unit_type: str, currency: Optional[str] = None) -> None:
        if value is None:
            return
        for extra in (0, 1):
            text = format_value(float(value), unit_type, currency, extra=extra)
            shown.add(text)
            shown.add(text.replace(",", ""))
            for part in re.findall(r"\d[\d,]*(?:\.\d+)?(?:bn|[kKmM])?%?", text.replace(" ", "")):
                shown.add(part)
                shown.add(part.replace(",", ""))

    for number in view.exhibit_numbers:
        add(number, "CURRENCY")
        add(number, "COUNT")
        add(number, "PERCENT")
        add(number / 100.0 if abs(number) > 1 else number, "PERCENT")
    for row in view.facts.values():
        add(row.get("value"), str(row.get("unit_type") or "COUNT"), row.get("currency"))
    insight_rows = list(view.insights) or _cited(view)
    for insight in insight_rows:
        for result in insight.results:
            add(result.value, result.unit_type, result.currency)
            if result.value is not None:
                add(abs(float(result.value)), result.unit_type, result.currency)
        for raw in (insight.materiality.ratio, insight.materiality.amount, insight.materiality.threshold):
            add(raw, "MULTIPLE")
            add(raw, "CURRENCY")
        for raw in (insight.params or {}).values():
            add(raw, "PERCENT")
            add(abs(float(raw)), "PERCENT")
            add(raw, "COUNT")
        for fact_id in insight.input_fact_ids:
            row = view.facts.get(fact_id) or {}
            add(row.get("value"), str(row.get("unit_type") or "COUNT"), row.get("currency"))
            for dim in (row.get("dimensions") or {}).values():
                for printed, value in _figures(str(dim)):
                    add(value, "COUNT")
                    shown.add(printed.replace(",", ""))
    return shown


def strict_figures_enforced() -> bool:
    policy = load_ontology().b.get("release_policy") or {}
    return str(policy.get("strict_checks") or "report") == "enforce"


def unbound_figures(text: str, view: PageView) -> list[str]:
    """Printed figures that no insight bound to this page explains at the printed precision."""
    from agetic_cdd_api.services_figures import insight_expected, label_text, unsupported

    by_id = {item.insight_id: item for item in view.insights}
    bound = [by_id[item] for item in view.insight_ids if item in by_id]
    if not bound and not view.insights and not view.facts:
        return []
    support = [value for insight in bound for value in insight_expected(insight, view.facts)]
    return [item.text for item in unsupported(text, support, labels=label_text(bound, view.facts))]


def _narrative_text(view: PageView) -> str:
    """Title and panel lines, leaving out asks and partial markers."""
    policy = review_policy()
    ask_label = str(policy.get("ask_label") or "Ask")
    request = re.compile(str(policy.get("request_id_pattern") or r"\bR\d{2,}\b"))
    lines = [
        line for line in view.lines
        if (view.labels.get(line) or "") != ask_label
        and not request.search(str(line))
        and "{{" + str(policy.get("request_token") or "req") + ":" not in str(line)
        and not str(line).lower().startswith("partial page")
    ]
    return "\n".join([view.title, *lines])


def _unmatched_figures(text: str, view: PageView) -> list[str]:
    """Figures that match neither the exhibit nor a cited insight or its facts."""
    if strict_figures_enforced():
        return unbound_figures(_narrative_text(view), view)
    if not view.exhibit_numbers and not view.insights and not view.facts:
        return []
    support = _formatted_support(view)
    unmatched: list[str] = []
    insights = list(view.insights) or _cited(view)
    for printed, value in _figures(text):
        compact = printed.replace(" ", "").replace(",", "")
        if compact in support or printed.replace(",", "") in support:
            continue
        if any(compact in item.replace(" ", "").replace(",", "") for item in support):
            continue
        if _exhibit_has(value, view.exhibit_numbers) or _insight_has(value, insights, view.facts):
            continue
        unmatched.append(printed)
    return unmatched


def _only_restates(sentence: str, exhibit_numbers: Iterable[float]) -> bool:
    shown = list(exhibit_numbers)
    found = _figures(sentence)
    if not found or not shown:
        return False
    return all(_exhibit_has(value, shown) for _printed, value in found) and not _marker_kinds(sentence)


# ------------------------------------------------------------------ rework and mark


def review_page(
    view: PageView,
    *,
    rework: Optional[Any] = None,
) -> tuple[PageView, PageReview]:
    """Score the page; send it back for rework at most twice; then mark partial."""
    report = view.report_type or report_type_of(view.schedule_ids)
    view.report_type = report
    scores = score_page(view)
    reworks = 0
    limit = max_reworks()
    while not _all_passed(scores) and rework is not None and reworks < limit:
        reworks += 1
        view = rework(view, [item.test_id for item in scores if not item.passed], reworks)
        view.report_type = report
        scores = score_page(view)
    failed = [item.label for item in scores if not item.passed]
    passed = not failed
    partial_line = ""
    if not passed:
        tests = "; ".join(failed)
        partial_line = str(review_policy().get("partial_line") or "Partial page, failed review: {tests}.").replace(
            "{tests}", tests
        )
    return view, PageReview(
        page_id=view.page_id,
        schedule_ids=list(view.schedule_ids),
        report_type=report,
        scores=scores,
        reworks=reworks,
        passed=passed,
        partial=not passed,
        failed_tests=failed,
        partial_line=partial_line,
        unbound_figures=unbound_figures(_narrative_text(view), view),
    )


def _all_passed(scores: Iterable[TestScore]) -> bool:
    return all(item.passed for item in scores)


def pass_rate_target() -> float:
    return float(review_policy().get("pass_rate_target") or 0.0)


def pass_rates(run: ReviewRun) -> dict[str, Any]:
    """Pass rates by deal and by schedule. A partial page is not a pass."""
    target = pass_rate_target()
    by_schedule: dict[str, dict[str, Any]] = {}
    for page in run.pages:
        keys = page.schedule_ids[:1] or [page.page_id]
        for schedule_id in keys:
            row = by_schedule.setdefault(schedule_id, {"pages": 0, "passed": 0, "partial": 0})
            row["pages"] += 1
            row["passed"] += int(page.passed)
            row["partial"] += int(page.partial)
    for row in by_schedule.values():
        row["rate"] = (row["passed"] / row["pages"]) if row["pages"] else 0.0
        row["target"] = target
        row["meets_target"] = row["rate"] >= target if row["pages"] else True
    pages = len(run.pages)
    passed = sum(1 for item in run.pages if item.passed)
    partial = sum(1 for item in run.pages if item.partial)
    rate = (passed / pages) if pages else 0.0
    return {
        "deal_id": run.deal_id,
        "pages": pages,
        "passed": passed,
        "partial": partial,
        "rate": rate,
        "target": target,
        "meets_target": rate >= target if pages else True,
        "by_schedule": by_schedule,
    }


def log_scores(run: ReviewRun, *, deal_key: str = "", root: Optional[Path] = None) -> dict[str, Any]:
    """Write the run's scores. A missing deal folder keeps the payload in memory."""
    run.logged_at = datetime.now(UTC).isoformat()
    payload = run.as_dict()
    key = str(deal_key or run.deal_id or "").strip()
    if not key:
        return payload
    try:
        from agetic_cdd_api.services_deals import ensure_deal_folder

        folder = (root / key) if root is not None else ensure_deal_folder(key)
        out = Path(folder) / "outputs"
        out.mkdir(parents=True, exist_ok=True)
        path = out / "review_scores.jsonl"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload) + "\n")
    except Exception as exc:  # noqa: BLE001 - a log miss does not fail the review
        logger.warning("review scores for %s were not logged: %s", key, exc)
    return payload


# ------------------------------------------------------------------ views from drafts and decks


def _shown_ids(draft: Any, texts: Iterable[str]) -> list[str]:
    """Insights behind composed sentences the page still shows."""
    if draft is None:
        return []
    shown = set(texts)
    sentences = [s for s in [draft.title, *draft.alternate_titles, *draft.sentences, *draft.overflow] if s is not None]
    return [i for s in sentences if s.text in shown for i in s.insight_ids]


def _shown_ids(draft: Any, texts: Iterable[str]) -> list[str]:
    """Insights behind composed sentences the page still shows."""
    if draft is None:
        return []
    shown = set(texts)
    sentences = [s for s in [draft.title, *draft.alternate_titles, *draft.sentences, *draft.overflow] if s is not None]
    return [i for s in sentences if s.text in shown for i in s.insight_ids]


def _bound_insights(composition: Any, ids: Iterable[str]) -> list[Insight]:
    """Insights the page cites, including those that belong to another schedule."""
    wanted = set(ids)
    rows = composition.insights if composition is not None else []
    return [item for item in rows if item.insight_id in wanted]


def view_from_draft(page: Any, composition: Any, *, report_type: str = "") -> PageView:
    insights = [item for item in composition.insights if item.schedule_id in page.schedule_ids]
    ids = list(dict.fromkeys(
        [i for s in ([page.title] if page.title else []) + list(page.sentences) for i in s.insight_ids]
    ))
    labels = {s.text: s.label for s in page.sentences if s.label}
    return PageView(
        page_id=page.page_id,
        schedule_ids=list(page.schedule_ids),
        title=page.title.text if page.title else "",
        lines=list(page.lines),
        labels=labels,
        exhibit_numbers=[],
        insights=insights,
        insight_ids=ids,
        bound_insights=_bound_insights(composition, ids),
        facts=dict(composition.facts),
        report_type=report_type or report_type_of(page.schedule_ids),
        line_insights={s.text: list(s.insight_ids) for s in page.sentences},
    )


def _exhibit_numbers(node: Any) -> list[float]:
    from agetic_cdd_api.services_composer import _numbers

    return _numbers(node)


def view_from_fdd_slide(slide: Any, composition: Any) -> PageView:
    pages = composition.pages if composition is not None else {}
    draft = pages.get(str(slide.slide_id))
    own = getattr(slide, "schedule_ids", None)
    schedule_ids = [str(item) for item in own] if own else list(draft.schedule_ids if draft else [])
    insights = [item for item in (composition.insights if composition is not None else []) if item.schedule_id in schedule_ids]
    exhibit = []
    if getattr(slide, "table", None) is not None:
        exhibit += _exhibit_numbers(slide.table.model_dump())
    exhibit += _exhibit_numbers([kpi.model_dump() for kpi in (slide.kpis or [])])
    labels = {
        text: str((meta or {}).get("label") or "")
        for text, meta in (slide.observation_meta or {}).items()
    }
    return PageView(
        page_id=str(slide.slide_id),
        schedule_ids=schedule_ids,
        title=str(slide.headline or ""),
        lines=list(slide.observations or []),
        labels=labels,
        exhibit_numbers=exhibit,
        insights=insights,
        insight_ids=list(slide.narrative_insight_ids or []),
        bound_insights=_bound_insights(composition, [*(slide.narrative_insight_ids or []), *_shown_ids(
            draft,
            [str(slide.headline or ""), *(slide.observations or [])])]),
        facts=dict(composition.facts) if composition is not None else {},
        report_type="FDD",
        line_insights={line: list((meta or {}).get("insight_ids") or []) for line, meta in (slide.observation_meta or {}).items()},
    )


def _is_ask_line(text: str, label: Any = None) -> bool:
    ask = str(review_policy().get("ask_label") or "Ask")
    return str(label or "") == ask or str(text or "").startswith(f"{ask}:") or str(text or "").lower().startswith("ask ")


def _cdd_payload(slides: Mapping[str, Any], page_id: str) -> Optional[dict[str, Any]]:
    payload = slides.get(page_id)
    target = payload[0] if isinstance(payload, list) and payload else payload
    return target if isinstance(target, dict) else None


def view_from_cdd_page(page_id: str, payload: Mapping[str, Any], composition: Any) -> PageView:
    draft = (composition.pages if composition is not None else {}).get(page_id)
    own = payload.get("schedule_ids") if isinstance(payload, Mapping) else None
    schedule_ids = [str(item) for item in own] if own else list(draft.schedule_ids if draft else [])
    insights = [item for item in (composition.insights if composition is not None else []) if item.schedule_id in schedule_ids]
    title_block = payload.get("title") or {}
    title = str(title_block.get("text") if isinstance(title_block, dict) else title_block or "")
    lines: list[str] = []
    labels: dict[str, str] = {}
    ids: list[str] = []
    elements = payload.get("elements") or {}
    exhibit_nodes = []
    for name, element in elements.items():
        if not isinstance(element, dict):
            continue
        if element.get("type") == "bullets":
            for item in element.get("items") or []:
                text = str(item.get("text") if isinstance(item, dict) else item)
                lines.append(text)
                if isinstance(item, dict):
                    if item.get("label"):
                        labels[text] = str(item["label"])
                    ids.extend(str(i) for i in item.get("insight_ids") or [])
        elif element.get("type") == "text" and name in {"takeaway", "ask"}:
            text = str(element.get("text") or "")
            if text and text not in lines:
                lines.append(text)
                if name == "ask":
                    labels[text] = str(review_policy().get("ask_label") or "Ask")
                ids.extend(str(i) for i in element.get("insight_ids") or [])
        else:
            exhibit_nodes.append(element)
    if isinstance(title_block, dict):
        ids.extend(str(i) for i in title_block.get("insight_ids") or [])
    line_insights = {}
    for element in elements.values():
        if isinstance(element, dict) and element.get("type") == "bullets":
            for item in element.get("items") or []:
                if isinstance(item, dict):
                    line_insights[str(item.get("text") or "")] = [str(i) for i in item.get("insight_ids") or []]
        elif isinstance(element, dict) and element.get("type") == "text":
            line_insights[str(element.get("text") or "")] = [str(i) for i in element.get("insight_ids") or []]
    return PageView(
        page_id=page_id,
        schedule_ids=schedule_ids,
        title=title,
        lines=lines,
        labels=labels,
        exhibit_numbers=_exhibit_numbers(exhibit_nodes),
        insights=insights,
        insight_ids=list(dict.fromkeys(ids)),
        bound_insights=_bound_insights(composition, [*ids, *_shown_ids(draft, [title, *lines])]),
        facts=dict(composition.facts) if composition is not None else {},
        report_type="CDD",
        line_insights=line_insights,
    )


def _need_kinds(failed: Iterable[str], report_type: str) -> list[str]:
    by_id = {str(item["id"]): item for item in required_tests(report_type)}
    kinds: list[str] = []
    for test_id in failed:
        kinds.extend(str(item) for item in (by_id.get(test_id) or {}).get("kinds") or [])
    return list(dict.fromkeys(kinds))


def rework_draft(page: Any, failed: Iterable[str], attempt: int, *, requests: Optional[Iterable[Any]] = None) -> Any:
    from agetic_cdd_api.services_composer import rework_page

    report = report_type_of(page.schedule_ids)
    ask_text, ask_id = ("", "")
    if "ask" in set(failed):
        ask_text, ask_id = _ask_for_page(page.schedule_ids, requests)
    return rework_page(page, need_kinds=_need_kinds(failed, report), ask_text=ask_text, ask_insight_id=ask_id, attempt=attempt)


def _ask_for_page(schedule_ids: Iterable[str], requests: Optional[Iterable[Any]]) -> tuple[str, str]:
    items = [item for item in (requests or []) if getattr(item, "display_id", None) or getattr(item, "request_id", None)]
    if not items:
        return "", ""
    names = _schedule_words(schedule_ids)
    chosen = next(
        (
            item
            for item in items
            if names and any(word in norm(f"{item.title} {getattr(item, 'detail', '')}") for word in names)
        ),
        None,
    )
    if chosen is None:
        from agetic_cdd_api.services_fdd_register import best_request_for_topic, page_topic_tokens

        topic = page_topic_tokens("", schedule_ids=list(schedule_ids), title=" ".join(names))
        chosen = best_request_for_topic(items, topic, set())
    if chosen is None:
        chosen = items[0]
    title = " ".join(str(chosen.title or "").split()) or "Information request"
    display = chosen.display_id or chosen.request_id
    return f"{title} ({{{{req:{display}}}}}).", display


def _schedule_words(schedule_ids: Iterable[str]) -> list[str]:
    words: list[str] = []
    schedules = {str(item["id"]): item for item in load_ontology().b.get("schedules") or []}
    for schedule_id in schedule_ids:
        name = str((schedules.get(str(schedule_id)) or {}).get("name") or "")
        words.extend(part for part in norm(name).split() if len(part) > 3)
    return words


def apply_draft_to_view(view: PageView, page: Any) -> PageView:
    kept_asks = [
        line
        for line in view.lines
        if (view.labels.get(line) or "") == str(review_policy().get("ask_label") or "Ask")
        or "{{" + str(review_policy().get("request_token") or "req") + ":" in line
        or re.search(str(review_policy().get("request_id_pattern") or r"\bR\d{2,}\b"), line)
    ]
    view.title = page.title.text if page.title else view.title
    kept_gaps = [
        line for line in view.lines
        if str(line).startswith("Not compared.") or str(line).lower().startswith("partial page")
    ]
    view.lines = list(page.lines)
    view.labels = {s.text: s.label for s in page.sentences if s.label}
    for line in kept_gaps:
        if line not in view.lines:
            view.lines.append(line)
    for line in kept_asks:
        if line not in view.lines:
            view.lines.append(line)
            view.labels[line] = str(review_policy().get("ask_label") or "Ask")
    view.insight_ids = list(dict.fromkeys(
        [i for s in ([page.title] if page.title else []) + list(page.sentences) for i in s.insight_ids]
    ))
    view.bound_insights = [item for item in [*view.insights, *view.bound_insights] if item.insight_id in set(view.insight_ids)]
    view.line_insights = {s.text: list(s.insight_ids) for s in page.sentences}
    return view


def review_composition(
    composition: Any,
    *,
    report_type: str = "",
    requests: Optional[Iterable[Any]] = None,
    deal_key: str = "",
    log: bool = True,
    root: Optional[Path] = None,
) -> ReviewRun:
    """Review every composed analysis page. Used by tests and by a deck build."""
    run = ReviewRun(deal_id=str(composition.deal_id), report_type=report_type)
    request_rows = list(requests or [])
    for page in composition.pages.values():
        report = report_type or report_type_of(page.schedule_ids)
        view = view_from_draft(page, composition, report_type=report)

        def _rework(current: PageView, failed: list[str], attempt: int, page_id=page.page_id) -> PageView:
            draft = composition.pages[page_id]
            updated = rework_draft(draft, failed, attempt, requests=request_rows)
            composition.pages[page_id] = updated
            return apply_draft_to_view(current, updated)

        _view, scored = review_page(view, rework=_rework)
        updated = composition.pages[page.page_id]
        if scored.partial:
            _mark_draft_partial(updated, scored)
        run.pages.append(scored)
    if log:
        log_scores(run, deal_key=deal_key or composition.deal_id, root=root)
    return run


def _mark_draft_partial(page: Any, scored: PageReview) -> None:
    extra = scored.partial_line
    if extra and extra not in page.lines:
        page.partial_line = extra if not page.partial_line else f"{page.partial_line} {extra}"
    reason = "failed review: " + "; ".join(scored.failed_tests)
    page.partial_reason = f"{page.partial_reason}; {reason}" if page.partial_reason else reason


def review_fdd_slides(
    slides: list[Any],
    *,
    deal_key: str,
    composition: Any = None,
    requests: Any = None,
    log: bool = True,
    root: Optional[Path] = None,
) -> tuple[list[Any], ReviewRun]:
    """Review FDD analysis slides after they have been composed and asked."""
    from agetic_cdd_api.services_composer import _compose_for_deck, last_composition

    composition = composition or last_composition(deal_key, "FDD") or _compose_for_deck(deal_key, "FDD")
    request_rows = list(getattr(requests, "items", None) or requests or [])
    deck_pages = set(composition.pages)
    run = ReviewRun(deal_id=str(composition.deal_id or deal_key), report_type="FDD")
    out = []
    for slide in slides:
        if str(slide.slide_id) not in deck_pages or getattr(slide, "completeness_state", "") == "blocked":
            out.append(slide)
            continue
        view = view_from_fdd_slide(slide, composition)
        draft = composition.pages.get(str(slide.slide_id))

        def _rework(current: PageView, failed: list[str], attempt: int, page=draft) -> PageView:
            if page is not None:
                page = rework_draft(page, failed, attempt, requests=request_rows)
                composition.pages[page.page_id] = page
                current = apply_draft_to_view(current, page)
            current.lines = [line for line in current.lines if not str(line).startswith("Partial page, failed review:")]
            return current

        view, scored = review_page(view, rework=_rework)
        run.pages.append(scored)
        out.append(_write_fdd_review(slide, view, scored))
    written = []
    for slide in out:
        page_id = str(slide.slide_id)
        if page_id not in deck_pages or getattr(slide, "completeness_state", "") == "blocked":
            written.append(slide)
            continue
        view = view_from_fdd_slide(slide, composition)
        _view, scored = review_page(view, rework=None)
        written.append(slide.model_copy(update={"review_passed": scored.passed, "review_failed_tests": list(scored.failed_tests)}))
    if log:
        log_scores(run, deal_key=deal_key, root=root)
    return written, run


def _write_fdd_review(slide: Any, view: PageView, scored: PageReview) -> Any:
    observations = [line for line in view.lines if not str(line).startswith("Partial page, failed review:")]
    meta = dict(slide.observation_meta or {})
    for line, label in view.labels.items():
        meta.setdefault(line, {})
        if label:
            meta[line] = {**meta[line], "label": label}
        meta[line] = {**meta[line], "pin": False}
    for line in observations:
        ids = list((view.line_insights or {}).get(line) or [])
        if not ids:
            continue
        meta.setdefault(line, {})
        meta[line] = {**meta[line], "insight_ids": ids}
    lead = next((line for line in observations if not _is_ask_line(line, view.labels.get(line))), "")
    for line in observations:
        if (
            line == lead
            or _is_ask_line(line, view.labels.get(line))
            or str(line).lower().startswith("partial page")
        ):
            meta.setdefault(line, {})
            meta[line] = {**meta[line], "pin": True}
    insight_ids = list(dict.fromkeys([
        *(i for line in [view.title, *observations] for i in (meta.get(line) or {}).get("insight_ids") or []),
        *view.insight_ids,
    ]))
    updates: dict[str, Any] = {
        "headline": view.title or slide.headline,
        "observations": observations,
        "observation_meta": meta,
        "review_passed": scored.passed,
        "review_failed_tests": list(scored.failed_tests),
        "narrative_insight_ids": insight_ids,
        "schedule_ids": list(view.schedule_ids or slide.schedule_ids or []),
    }
    if scored.partial:
        draft = None
        try:
            draft = composition.pages.get(str(slide.slide_id)) if composition is not None else None
        except Exception:
            draft = None
        partial_line = scored.partial_line
        missing = list(getattr(draft, "not_compared", None) or [])
        if "explains a cause" in scored.failed_tests and missing:
            partial_line = "Partial page, " + missing[0]
        observations = observations + [partial_line]
        meta[partial_line] = {"pin": True}
        reason = slide.partial_reason or ""
        extra = "failed review: " + "; ".join(scored.failed_tests)
        if missing and "explains a cause" in scored.failed_tests:
            extra = missing[0]
        updates.update({
            "observations": observations,
            "observation_meta": meta,
            "partial_reason": f"{reason}; {extra}" if reason else extra,
        })
        notes = list(slide.notes or [])
        if scored.partial_line not in notes:
            notes.append(scored.partial_line)
        updates["notes"] = notes
    return slide.model_copy(update=updates)


def review_cdd_pages(
    slides: dict[str, Any],
    *,
    deal_key: str,
    composition: Any = None,
    requests: Any = None,
    log: bool = True,
    root: Optional[Path] = None,
) -> ReviewRun:
    """Review CDD analysis pages after they have been composed and asked."""
    from agetic_cdd_api.services_composer import _compose_for_deck, last_composition

    composition = composition or last_composition(deal_key, "CDD") or _compose_for_deck(deal_key, "CDD")
    request_rows = list(getattr(requests, "items", None) or requests or [])
    deck_pages = sorted(composition.pages)
    run = ReviewRun(deal_id=str(composition.deal_id or deal_key), report_type="CDD")
    for page_id in deck_pages:
        payload = _cdd_payload(slides, page_id)
        if payload is None:
            missing = PageReview(
                page_id=page_id,
                schedule_ids=list(composition.pages[page_id].schedule_ids),
                report_type="CDD",
                scores=[],
                passed=False,
                partial=True,
                failed_tests=["page missing"],
                partial_line="Partial page, failed review: page missing.",
            )
            run.pages.append(missing)
            continue
        view = view_from_cdd_page(page_id, payload, composition)
        draft = composition.pages.get(page_id)

        def _rework(current: PageView, failed: list[str], attempt: int, page=draft) -> PageView:
            if page is not None:
                page = rework_draft(page, failed, attempt, requests=request_rows)
                composition.pages[page.page_id] = page
                current = apply_draft_to_view(current, page)
            current.lines = [line for line in current.lines if not str(line).startswith("Partial page, failed review:")]
            return current

        view, scored = review_page(view, rework=_rework)
        run.pages.append(scored)
        _write_cdd_review(payload, view, scored)
    if log:
        log_scores(run, deal_key=deal_key, root=root)
    return run


def _write_cdd_review(payload: dict[str, Any], view: PageView, scored: PageReview) -> None:
    if view.title:
        title = payload.get("title")
        if isinstance(title, dict):
            title["text"] = view.title
        else:
            payload["title"] = {"text": view.title}
    elements = payload.setdefault("elements", {})
    bullets = next((name for name, element in elements.items() if isinstance(element, dict) and element.get("type") == "bullets"), None)
    lines = [line for line in view.lines if not str(line).startswith("Partial page, failed review:")]
    seen: set[str] = set()
    unique: list[str] = []
    for line in lines:
        key = " ".join(str(line).replace("†", "").split()).lower()
        if not key or key in seen:
            continue
        seen.add(key)
        unique.append(line)
    lines = unique
    if scored.partial:
        lines = lines + [scored.partial_line]
    if bullets:
        existing = {str(item.get("text") if isinstance(item, dict) else item): item for item in (elements[bullets].get("items") or [])}
        items = []
        for line in lines:
            prior = existing.get(line)
            row = dict(prior) if isinstance(prior, dict) else {"text": line, "refs": [], "kind": "calc"}
            row["text"] = line
            if not row.get("insight_ids") and view.schedule_ids:
                row["insight_ids"] = list((view.line_insights or {}).get(line) or [])
            if view.labels.get(line):
                row["label"] = view.labels[line]
            row["pin"] = False
            if line == scored.partial_line:
                row["pin"] = True
                row["kind"] = "gap"
            items.append(row)
        lead = next((item["text"] for item in items if not _is_ask_line(item["text"], item.get("label"))), "")
        for item in items:
            if item["text"] == lead or _is_ask_line(item["text"], item.get("label")) or str(item["text"]).lower().startswith("partial page"):
                item["pin"] = True
        elements[bullets]["items"] = items
    elif lines:
        from agetic_cdd_api.services_deck_pages import cdd_slots

        slots = cdd_slots(view.page_id)
        panel = next((name for name, kind in slots.items() if kind == "bullets"), None)
        items = []
        for line in lines:
            row = {"text": line, "refs": [], "kind": "calc",
                   "insight_ids": list((view.line_insights or {}).get(line) or [])}
            if view.labels.get(line):
                row["label"] = view.labels[line]
            row["pin"] = False
            if line == scored.partial_line:
                row["kind"] = "gap"
            items.append(row)
        lead = next((item["text"] for item in items if not _is_ask_line(item["text"], item.get("label"))), "")
        for item in items:
            if item["text"] == lead or _is_ask_line(item["text"], item.get("label")) or str(item["text"]).lower().startswith("partial page"):
                item["pin"] = True
        if panel:
            elements[panel] = {"type": "bullets", "items": items}
    if scored.partial:
        payload["partial_reason"] = "failed review: " + "; ".join(scored.failed_tests)
        payload["notes"] = "\n".join([str(payload.get("notes") or ""), scored.partial_line]).strip()
    payload["review_passed"] = scored.passed
    payload["review_failed_tests"] = list(scored.failed_tests)
