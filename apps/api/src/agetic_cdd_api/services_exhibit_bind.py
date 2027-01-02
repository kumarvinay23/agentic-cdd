"""Read what an exhibit is about, so the composer only considers insights that fit it.

An exhibit's labels name subjects and periods. Subjects are the families in
``composer_policy.exhibit_filter.subjects``; periods are read from labels such
as a fiscal year, a year-to-date stub or a month-end. Nothing here writes text onto a page.
"""

from __future__ import annotations

import functools
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from agetic_cdd_api.services_ontology import load_ontology

_RAW_BALANCE = re.compile(r"\s+\d[\d,]*(?:\.\d+)?\s*$")
_MONTHS = {name: index for index, name in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}
_MON = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*"
_YEAR = r"((?:19|20)?\d{2})"
_ROLLING_RE = re.compile(rf"\b(ytd|ltm|ttm)\s*(?:to\s+)?(?:{_MON}[\s\-/']*)?{_YEAR}\b", re.I)
_FY_RE = re.compile(rf"\bfy\s*'?{_YEAR}[aepfb]?\b", re.I)
_FY_ONLY_RE = re.compile(r"\bfy\b", re.I)
_MONTH_RE = re.compile(rf"\b{_MON}[\s\-/']+{_YEAR}\b", re.I)
_ISO_RE = re.compile(r"\b((?:19|20)\d{2})-(\d{2})-\d{2}\b")
_BARE_YEAR_RE = re.compile(r"(?<![\d.,$])((?:19|20)\d{2})(?:[aepfb]|h[12]|q[1-4])?(?![\d.,%])", re.I)
_HALF_RE = re.compile(r"\b((?:19|20)\d{2})h[12]\b", re.I)
_WORD_RE = re.compile(r"[a-z0-9&]+(?:-[a-z0-9]+)*")


def clean_printed_members(text: str) -> str:
    """Replace raw `name | date | balance` keys inside a printed sentence."""
    def replace(match: re.Match[str]) -> str:
        raw = match.group(0)
        cleaned = display_member(raw)
        return cleaned + (" " if raw[-1:].isspace() else "")

    return re.sub(r"\b[\w./-]+(?:\s*\|\s*[^|—,]*)+", replace, str(text or ""))


def display_member(member: str) -> str:
    """A printable member name: the stored key without pipes or a trailing balance."""
    text = " ".join(str(member or "").split())
    if "|" in text:
        text = text.split("|", 1)[0].strip()
    text = re.sub(r"\.(pdf|xlsx|xls|csv|docx)$", "", text, flags=re.I)
    text = _RAW_BALANCE.sub("", text).strip(" -")
    return text or str(member or "")


def filter_policy() -> dict[str, Any]:
    return dict((load_ontology().b.get("composer_policy") or {}).get("exhibit_filter") or {})


@dataclass(frozen=True)
class Period:
    kind: str
    year: int
    month: int = 0


@dataclass
class ExhibitScope:
    """The subjects and periods an exhibit shows."""

    subjects: set[str] = field(default_factory=set)
    periods: set[Period] = field(default_factory=set)
    concepts: set[str] = field(default_factory=set)
    numbers: list[float] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (self.subjects or self.periods or self.concepts or self.numbers)


def _words(text: str) -> str:
    return " " + " ".join(_WORD_RE.findall(str(text or "").lower())) + " "


@functools.lru_cache(maxsize=1)
def _subject_index() -> tuple[tuple[str, tuple[str, ...]], ...]:
    index: dict[str, list[str]] = {}
    for family in filter_policy().get("subjects") or []:
        for word in family.get("words") or []:
            index.setdefault(_words(word), []).append(str(family["id"]))
    return tuple(sorted(((word, tuple(ids)) for word, ids in index.items()), key=lambda item: -len(item[0])))


def subjects_in(text: str) -> set[str]:
    """Subject families a label names. The longest phrase wins, so a qualified term is one subject."""
    plain = _words(text)
    found: set[str] = set()
    for word, ids in _subject_index():
        if word in plain:
            found.update(ids)
            plain = plain.replace(word, " | ")
    return found


@functools.lru_cache(maxsize=None)
def concept_subjects(concept_id: str) -> frozenset[str]:
    """Families of a concept; the most specific prefix decides."""
    best, found = 0, set()
    for family in filter_policy().get("subjects") or []:
        for prefix in family.get("concepts") or []:
            prefix = str(prefix)
            if concept_id == prefix or concept_id.startswith(prefix if prefix.endswith(".") else prefix + "."):
                if len(prefix) > best:
                    best, found = len(prefix), {str(family["id"])}
                elif len(prefix) == best:
                    found.add(str(family["id"]))
    return frozenset(found)


def _year(text: str) -> int:
    value = int(text)
    return value if value > 99 else 2000 + value


def periods_in(text: str) -> set[Period]:
    """Periods a label names."""
    found: set[Period] = set()
    rest = str(text or "")

    def take(pattern: re.Pattern[str], make: Any) -> None:
        nonlocal rest
        for match in pattern.finditer(rest):
            found.add(make(match))
        rest = pattern.sub(" ", rest)

    take(_ISO_RE, lambda m: Period("as_at", int(m.group(1)), int(m.group(2))))
    take(_ROLLING_RE, lambda m: Period("ytd" if m.group(1).lower() == "ytd" else "ltm", _year(m.group(3)),
                                       _MONTHS.get((m.group(2) or "").lower(), 0)))
    take(_FY_RE, lambda m: Period("year", _year(m.group(1))))
    take(_FY_ONLY_RE, lambda m: Period("year", 0))
    take(_MONTH_RE, lambda m: Period("as_at", _year(m.group(2)), _MONTHS[m.group(1).lower()]))
    take(_HALF_RE, lambda m: Period("ytd", int(m.group(1))))
    take(_BARE_YEAR_RE, lambda m: Period("year", int(m.group(1))))
    return found


def fact_period(row: Mapping[str, Any]) -> Period | None:
    kinds = filter_policy().get("period_types") or {}
    period_type = str(row.get("period_type") or "")
    kind = str(kinds.get(period_type, "as_at"))
    end = str(row.get("period_end") or "")
    if not kind or len(end) < 7:
        return None
    try:
        year, month = int(end[:4]), int(end[5:7])
    except ValueError:
        return None
    if kind == "year" and row.get("fiscal_year"):
        year = int(row["fiscal_year"])
    return Period(kind, year, 0 if kind == "year" else month)


def scope_of(labels: Iterable[Any]) -> ExhibitScope:
    """The scope an exhibit's labels describe."""
    limit = int(filter_policy().get("max_label_words") or 8)
    concepts = load_ontology().concepts
    scope = ExhibitScope()
    for raw in labels:
        label = " ".join(str(raw or "").split())
        if not label:
            continue
        if label in concepts:
            scope.concepts.add(label)
            scope.subjects |= concept_subjects(label)
            continue
        scope.periods |= periods_in(label)
        if len(label.split()) <= limit:
            scope.subjects |= subjects_in(label)
    return scope


def fdd_scope(slide: Any) -> ExhibitScope:
    labels: list[Any] = [getattr(slide, "chart_title", "")]
    table = getattr(slide, "table", None)
    if table is not None:
        labels += [table.title, *table.headers]
        labels += [row[0] for row in table.rows if row]
    labels += [kpi.label for kpi in getattr(slide, "kpis", None) or []]
    scope = scope_of(labels)
    scope.numbers = _exhibit_numbers(slide)
    return scope


def cdd_scope(payload: Mapping[str, Any], page_id: str = "") -> ExhibitScope:
    labels: list[Any] = []
    figures: list[Any] = []
    labels.append(payload.get("subtitle"))
    heads = payload.get("heads") or {}
    if isinstance(heads, Mapping):
        labels += list(heads.values())
    if page_id:
        from agetic_cdd_api.services_deck_pages import cdd_slide_map

        spec = cdd_slide_map().get(str(page_id).partition("__")[0]) or {}
        labels += [spec.get("blueprint_title"), *(spec.get("metrics") or [])]
        spec_heads = spec.get("heads") or {}
        if isinstance(spec_heads, Mapping):
            labels += list(spec_heads.values())
        token = str(page_id).partition("__")[0]
        if "_" in token:
            labels.append(token.split("_", 1)[1].replace("_", " "))
    for element in (payload.get("elements") or {}).values():
        if not isinstance(element, Mapping):
            continue
        kind = element.get("type")
        labels.append(element.get("head"))
        if kind == "chart":
            labels += [element.get("title"), element.get("unit_label"), *(element.get("categories") or [])]
            labels += [series.get("name") for series in element.get("series") or [] if isinstance(series, Mapping)]
            figures.append(element)
        elif kind == "table":
            labels += [element.get("title"), *(element.get("columns") or [])]
            for row in element.get("rows") or []:
                if not row:
                    continue
                labels.append(row[0])
                labels += [
                    cell for cell in row[1:]
                    if isinstance(cell, str) and cell.strip() and not any(ch.isdigit() for ch in cell)
                ]
            figures.append(element)
        elif kind == "kpis":
            labels += [item.get("label") for item in element.get("items") or [] if isinstance(item, Mapping)]
            figures.append(element)
        elif kind == "bullets":
            for item in element.get("items") or []:
                labels.append(item.get("text") if isinstance(item, Mapping) else item)
            figures.append(element)
    scope = scope_of(labels)
    scope.numbers = _exhibit_numbers(figures)
    return scope


def _exhibit_numbers(node: Any) -> list[float]:
    from agetic_cdd_api.services_composer import _numbers

    if hasattr(node, "table") or hasattr(node, "kpis"):
        payload: dict[str, Any] = {}
        table = getattr(node, "table", None)
        if table is not None:
            payload["table"] = table.model_dump() if hasattr(table, "model_dump") else table
        payload["kpis"] = [
            item.model_dump() if hasattr(item, "model_dump") else item
            for item in (getattr(node, "kpis", None) or [])
        ]
        node = payload
    elif hasattr(node, "model_dump"):
        node = node.model_dump()
    return _numbers(node)


def exhibit_has(value: float, shown: Iterable[float]) -> bool:
    """True when a stored figure matches a printed exhibit figure, including scale and sign."""
    target = abs(float(value))
    for number in shown:
        printed = abs(float(number))
        for factor in (1.0, 1e3, 1e6):
            if abs(target - printed * factor) <= max(0.05, target * 0.02):
                return True
            if factor != 1.0 and abs(target - printed / factor) <= max(0.05, target * 0.02):
                return True
    return False


def insight_concerns_exhibit(insight: Any, facts: Mapping[str, Mapping[str, Any]], numbers: Iterable[float]) -> bool:
    """True when the insight prints a figure on the exhibit, or uses a concept the exhibit shows."""
    shown = [float(item) for item in numbers]
    if not shown:
        return True
    values: list[float] = []
    for result in getattr(insight, "results", None) or []:
        value = getattr(result, "value", None)
        if value is not None:
            values.append(float(value))
    for fact_id in getattr(insight, "input_fact_ids", None) or []:
        row = facts.get(fact_id) or {}
        if row.get("value") is not None:
            values.append(float(row["value"]))
    if not values:
        return True
    if any(exhibit_has(value, shown) for value in values):
        return True
    concepts = {
        str(row.get("concept_id") or "")
        for row in facts.values()
        if row.get("value") is not None and row.get("concept_id") and exhibit_has(float(row["value"]), shown)
    }
    if not concepts:
        return False
    return any(str((facts.get(fact_id) or {}).get("concept_id") or "") in concepts for fact_id in insight.input_fact_ids)


def _period_fits(period: Period, shown: Iterable[Period]) -> bool:
    pairs = {frozenset(pair) for pair in filter_policy().get("compatible_periods") or []}
    for other in shown:
        if other.year and period.year and other.year != period.year:
            continue
        if other.kind != period.kind and frozenset((other.kind, period.kind)) not in pairs:
            continue
        if other.month and period.month and other.month != period.month:
            continue
        return True
    return False


def insight_main_concepts(insight: Any, facts: Mapping[str, Mapping[str, Any]]) -> set[str]:
    """Concepts the insight is about, excluding ratio denominators."""
    from agetic_cdd_api.services_insights import insight_recipes

    roles = (insight_recipes().get(getattr(insight, "recipe_id", "")) or {}).get("inputs") or []
    rows = [(str(role), facts.get(fact_id) or {}) for role, fact_id in zip(roles, getattr(insight, "input_fact_ids", None) or [])]
    rows = [(role, row) for role, row in rows if row]
    denominators = set(filter_policy().get("denominator_roles") or [])
    main = [row for role, row in rows if role not in denominators] or [row for _role, row in rows]
    return {str(row.get("concept_id") or "") for row in main if row.get("concept_id")}


def insight_matches_subjects(insight: Any, facts: Mapping[str, Mapping[str, Any]], scope: ExhibitScope | None) -> bool:
    """True when the insight's main concepts belong to the exhibit's subjects."""
    if scope is None or not scope.subjects:
        return True
    concepts = insight_main_concepts(insight, facts)
    if not concepts:
        return True
    subjects = set().union(*(concept_subjects(concept) for concept in concepts))
    return bool(subjects & scope.subjects or concepts & scope.concepts)


def insight_fits(insight: Any, facts: Mapping[str, Mapping[str, Any]], scope: ExhibitScope | None) -> bool:
    """True when the insight is about the exhibit's subject and its latest period is on the exhibit."""
    from agetic_cdd_api.services_comparisons import insight_ratio_units_ok

    if not insight_ratio_units_ok(insight, facts):
        return False
    if scope is None or scope.empty:
        return True
    from agetic_cdd_api.services_insights import insight_recipes

    roles = (insight_recipes().get(insight.recipe_id) or {}).get("inputs") or []
    rows = [(str(role), facts.get(fact_id) or {}) for role, fact_id in zip(roles, insight.input_fact_ids)]
    rows = [(role, row) for role, row in rows if row]
    if not rows:
        return True
    concepts = insight_main_concepts(insight, facts)
    valued = any((facts.get(fact_id) or {}).get("value") is not None for fact_id in insight.input_fact_ids)
    valued = valued or any(getattr(result, "value", None) is not None for result in getattr(insight, "results", None) or [])
    if scope.subjects and not insight_matches_subjects(insight, facts, scope):
        return False
    if scope.numbers and valued:
        # Printed figures are the same test review uses to decide the insight is about the exhibit.
        if not insight_concerns_exhibit(insight, facts, scope.numbers):
            return False
    elif scope.subjects:
        subjects = set().union(*(concept_subjects(concept) for concept in concepts))
        if not (subjects & scope.subjects or concepts & scope.concepts):
            return False
    if scope.periods:
        dated = [(str(row.get("period_end") or ""), row) for _role, row in rows if fact_period(row) is not None]
        if dated:
            latest = fact_period(max(dated, key=lambda item: item[0])[1])
            if latest is not None and not _period_fits(latest, scope.periods):
                return False
    return True
