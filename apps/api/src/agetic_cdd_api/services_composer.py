"""A composer that writes analysis pages from insight records (RL-3).

A page takes the insights of its schedules, ranks them against the deal's own
materiality threshold and answers four questions in order: what changed, why,
against what, so what. The title is the top insight's claim plus its
implication. Every number, label and period is rendered from a bound fact or
insight, so a changed input changes the sentence.

Wording lives in ``composer_policy.sentence_templates`` in the ontology, by
insight kind and recipe; sector pack files add templates for their own
recipes. Nothing here names a company, an account label or a deal figure.
"""

from __future__ import annotations

import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any, Iterable, Mapping, Optional

from agetic_cdd_api.services_comparisons import (
    ComparisonRun,
    NotComputable,
    comparison_facts,
    comparison_reason_codes,
    required_comparisons,
    run_comparisons,
    sector_pack_files,
)
from agetic_cdd_api.services_insights import (
    MATERIALITY_RESULT,
    PARAM_PREFIX,
    Insight,
    InsightError,
    build_insight,
    deal_materiality,
    insight_markers,
    insight_recipes,
    render_sentence,
    store_insights,
    format_value,
)
from agetic_cdd_api.services_ontology import load_ontology

logger = logging.getLogger(__name__)

FactRow = dict[str, Any]

_PLACEHOLDER_RE = re.compile(r"\{([^{}]+)\}")
_WORD_HEADS = {
    "Name": "name", "name": "name_mid", "Member": "member_cap", "member": "member",
    "v": None, "n": "number", "when": "when", "p": "period",
}
_RESULT_HEADS = {"r": None, "abs": "abs", "pts": "pts", "pct": "pct", "num": "number"}
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_TEMPLATE_META = {"amount", "weigh", "sign_of"}
_LITERAL_RE = re.compile(r"(?<![A-Za-z0-9\-])(\d[\d,]*(?:\.\d+)?)\s*(bn|[kKmM](?![a-z]))?(\s*%)?")
_SCALES = {"": 1.0, "k": 1e3, "m": 1e6, "bn": 1e9}
_EXHIBIT_SCALES = (1.0, 1e3, 1e6)


@dataclass
class Sentence:
    question: str
    kind: str
    template: str
    text: str
    insight_ids: list[str] = field(default_factory=list)
    fact_ids: list[str] = field(default_factory=list)
    comparison_id: str = ""
    recipe_id: str = ""
    # RL-7 — the paragraph label of its insight kind, and how much it matters on the
    # page (lower matters more); the layout moves the highest number out first.
    label: str = ""
    rank: int = 0


@dataclass
class PageDraft:
    page_id: str
    schedule_ids: list[str]
    title: Optional[Sentence] = None
    # Further titles in rank order, for when an earlier page of the deck made the same claim.
    alternate_titles: list[Sentence] = field(default_factory=list)
    sentences: list[Sentence] = field(default_factory=list)
    overflow: list[Sentence] = field(default_factory=list)
    partial_line: str = ""
    partial_reason: str = ""
    not_compared: list[str] = field(default_factory=list)

    @property
    def partial(self) -> bool:
        return bool(self.partial_reason)

    @property
    def lines(self) -> list[str]:
        """Observation lines: the insight sentences, then the partial marker."""
        return [item.text for item in self.sentences] + ([self.partial_line] if self.partial_line else [])


@dataclass
class Composition:
    deal_id: str
    pages: dict[str, PageDraft] = field(default_factory=dict)
    insights: list[Insight] = field(default_factory=list)
    facts: dict[str, FactRow] = field(default_factory=dict)
    threshold: Optional[float] = None

    def verify(self) -> list[str]:
        return [fault for page in self.pages.values() for fault in verify_page(page, self.insights, self.facts)]

    def as_dict(self) -> dict[str, Any]:
        return {
            "deal_id": self.deal_id,
            "materiality_threshold": self.threshold,
            "pages": {page_id: {**asdict(page), "partial": page.partial} for page_id, page in self.pages.items()},
            "insights": [item.model_dump() for item in self.insights],
        }


@dataclass
class _Card:
    question: str
    insight: Insight
    claim: str
    headline: str
    tail: str
    short: str
    subject: str
    concepts: set[str]
    order: int
    amount: Optional[float] = None
    size: float = 0.0
    total: str = ""
    same_subject: bool = False
    insight_ids: list[str] = field(default_factory=list)
    value_key: tuple = ()
    priority: Optional[int] = None

    lead: bool = False

    def rank(self, threshold: Optional[float]) -> tuple[int, int, float, int]:
        lead = 0 if self.lead else 1
        if self.amount is None:
            return (lead, 1, -self.size, self.order)
        if threshold and threshold > 0:
            return (lead, 0 if self.amount >= threshold else 2, -self.amount / threshold, self.order)
        return (lead, 0, -self.amount, self.order)


# ------------------------------------------------------------------ configuration


def composer_policy() -> dict[str, Any]:
    return dict(load_ontology().b.get("composer_policy") or {})


def layout_policy() -> dict[str, Any]:
    return dict(load_ontology().b.get("layout_policy") or {})


def sentence_templates() -> dict[str, dict[str, Any]]:
    """Templates by kind then recipe; sector pack files add their own."""
    merged = {
        kind: dict(value) for kind, value in (composer_policy().get("sentence_templates") or {}).items()
    }
    for pack in sector_pack_files().values():
        for kind, recipes in (pack.get("templates") or {}).items():
            for recipe_id, template in recipes.items():
                merged.setdefault(kind, {}).setdefault(recipe_id, template)
    return merged


def template_for(kind: str, recipe_id: str, templates: Optional[dict[str, dict[str, Any]]] = None) -> dict[str, Any]:
    templates = templates or sentence_templates()
    return (templates.get(kind) or {}).get(recipe_id) or templates.get("default") or {}


def template_faults() -> list[str]:
    """Templates may name only their recipe's inputs and results, and carry no figures."""
    recipes = insight_recipes()
    faults: list[str] = []
    templates = sentence_templates()
    for spec in required_comparisons(sector_packs=list(sector_pack_files())):
        if recipes.get(spec.get("recipe"), {}).get("outputs") and spec["recipe"] not in (templates.get(spec.get("kind")) or {}):
            faults.append(f"{spec.get('id')}: no sentence template for {spec.get('kind')} {spec['recipe']}")
    for kind, by_recipe in templates.items():
        if kind == "default":
            continue
        for recipe_id, template in by_recipe.items():
            recipe = recipes.get(recipe_id)
            if recipe is None:
                faults.append(f"template {kind}: unknown recipe {recipe_id}")
                continue
            roles = set(recipe.get("inputs") or [])
            results = {str(item["name"]) for item in recipe.get("outputs") or []}
            results |= {PARAM_PREFIX + str(item) for item in recipe.get("params") or []}
            for key, text in template.items():
                if key in _TEMPLATE_META:
                    continue
                where = f"template {kind} {recipe_id}.{key}"
                if re.search(r"\d", _PLACEHOLDER_RE.sub(" ", text)):
                    faults.append(f"{where}: carries a figure")
                cited = any(b == "items" or b.partition(":")[0] in _RESULT_HEADS for b in _PLACEHOLDER_RE.findall(text))
                if key.startswith(("claim", "headline", "lead")) and not cited:
                    faults.append(f"{where}: cites no result, so nothing binds it to an insight")
                for body in _PLACEHOLDER_RE.findall(text):
                    head, _, arg = body.partition(":")
                    if body in {"times", "items"}:
                        continue
                    if body.startswith("?"):
                        if body[1:].split("|")[0] not in results:
                            faults.append(f"{where}: unknown result in {{{body}}}")
                    elif head in _WORD_HEADS:
                        if arg not in roles:
                            faults.append(f"{where}: unknown input in {{{body}}}")
                    elif head not in _RESULT_HEADS or arg not in results:
                        faults.append(f"{where}: unknown placeholder {{{body}}}")
    return faults


# ------------------------------------------------------------------ words from facts


def concept_label(concept_id: str) -> str:
    label = str((load_ontology().concepts.get(concept_id) or {}).get("label") or "")
    if not label:
        for pack in sector_pack_files().values():
            found = next((c for c in pack.get("concepts") or [] if c.get("id") == concept_id), None)
            if found:
                label = str(found.get("label") or "")
                break
    label = label or concept_id.rsplit(".", 1)[-1].replace("_", " ")
    for suffix in composer_policy().get("drop_label_suffixes") or []:
        label = label.removesuffix(" " + suffix)
    return label


def _mid(text: str) -> str:
    """Lower the first letter for use inside a sentence, unless it starts an acronym."""
    if len(text) > 1 and text[1].isupper():
        return text
    return text[:1].lower() + text[1:]


def _cap(text: str) -> str:
    return text[:1].upper() + text[1:]


def _member_words(dimensions: Mapping[str, Any]) -> list[str]:
    policy = composer_policy()
    labels = policy.get("member_labels") or {}
    order = [str(item["id"]) for item in load_ontology().b.get("dimensions") or []]
    out: list[str] = []
    for key in sorted(dimensions, key=lambda item: order.index(item) if item in order else len(order)):
        from agetic_cdd_api.services_exhibit_bind import display_member

        member = display_member(str(dimensions[key]))
        word = labels.get(member) or (member.replace("_", " ").lower() if member.isupper() and len(member) > 3 else member)
        out.append(str((policy.get("member_words") or {}).get(key) or "{member}").replace("{member}", word))
    return out


def fact_words(row: FactRow, modifier: str) -> str:
    """The name, member or period of a fact, built from its concept, basis, dimensions and dates."""
    if modifier in {"member", "member_cap"}:
        text = ", ".join(_member_words(row.get("dimensions") or {})) or _mid(concept_label(str(row.get("concept_id") or "")))
        return _cap(text) if modifier == "member_cap" else text
    if modifier in {"name", "name_mid"}:
        label = concept_label(str(row.get("concept_id") or ""))
        members = _member_words(row.get("dimensions") or {})
        basis = (composer_policy().get("basis_words") or {}).get(str(row.get("basis") or ""))
        said = [label.lower(), *(member.lower() for member in members)]
        if basis and not any(basis.split()[0][:6] in text for text in said):
            label = f"{basis} {_mid(label)}"
        if members:
            label = f"{label} ({', '.join(members)})"
        return _cap(label) if modifier == "name" else _mid(label)
    words = composer_policy().get("period_words") or {}
    period_type = str(row.get("period_type") or "")
    entry = words.get(period_type) or words.get("default") or {}
    text = str(entry.get("when" if modifier == "when" else "label") or "")
    end = _as_date(row.get("period_end"))
    year = row.get("fiscal_year") if period_type == "FY" and row.get("fiscal_year") else (end.year if end else None)
    if "{yy}" in text and year is None:
        return ""
    if "{mon}" in text and end is None:
        return ""
    return text.replace("{yy}", f"{int(year) % 100:02d}" if year is not None else "").replace(
        "{mon}", _MONTHS[end.month - 1] if end else ""
    )


def _as_date(value: Any) -> Optional[date]:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


# ------------------------------------------------------------------ one insight to text


def _is_zero(value: float, unit_type: str) -> bool:
    limit = (composer_policy().get("zero_below") or {}).get(unit_type, 1e-9)
    return abs(value) < float(limit)


def _result_value(insight: Insight, name: str) -> tuple[float, str]:
    if name.startswith(PARAM_PREFIX):
        return float(insight.params.get(name[len(PARAM_PREFIX):], 0.0)), "PERCENT"
    result = insight.result(name)
    if result is None or result.value is None:
        return 0.0, ""
    return float(result.value), result.unit_type


def _compile(template: str, insight: Insight, roles: Mapping[str, FactRow], extra: Optional[Mapping[str, str]] = None) -> str:
    """Turn template placeholders into fact and insight tokens."""
    shown: dict[str, set[float]] = {}
    for body in _PLACEHOLDER_RE.findall(template):
        head, _, arg = body.partition(":")
        if head == "v" and arg in roles:
            shown.setdefault(_printed(roles[arg]), set()).add(float(roles[arg]["value"]))

    def replace(match: re.Match[str]) -> str:
        body = match.group(1)
        if extra and body in extra:
            return extra[body]
        if body == "times":
            return f"{{{{in:{insight.insight_id}.{MATERIALITY_RESULT}}}}}"
        if body.startswith("?"):
            name, *words = body[1:].split("|")
            value, unit_type = _result_value(insight, name)
            index = 2 if _is_zero(value, unit_type) else (0 if value > 0 else 1)
            return words[min(index, len(words) - 1)]
        head, _, arg = body.partition(":")
        if head in _WORD_HEADS:
            row = roles.get(arg) or next(iter(roles.values()))
            modifier = _WORD_HEADS[head]
            # Two different figures that would print the same get one more decimal.
            if head == "v" and len(shown.get(_printed(row), ())) > 1:
                modifier = "fine"
            return f"{{{{fact:{row['fact_id']}{'|' + modifier if modifier else ''}}}}}"
        if head in _RESULT_HEADS:
            modifier = _RESULT_HEADS[head]
            return f"{{{{in:{insight.insight_id}.{arg}{'|' + modifier if modifier else ''}}}}}"
        raise InsightError(f"unknown placeholder {{{body}}}")

    return _PLACEHOLDER_RE.sub(replace, template)


def _printed(row: FactRow) -> str:
    return format_value(float(row["value"]), str(row.get("unit_type") or ""), row.get("currency"))


def _tidy(text: str) -> str:
    text = " ".join(str(text or "").split())
    text = re.sub(r"\s+([,.;:)])", r"\1", text).replace("( ", "(")
    return _cap(text)


def _render(template: str, insights: Iterable[Insight], facts: Mapping[str, FactRow]) -> tuple[str, list[str], list[str], list[str]]:
    bound = render_sentence(template, insights, facts)
    fact_ids = list(dict.fromkeys(bound.fact_ids))
    return _tidy(bound.text), bound.insight_ids, fact_ids, bound.faults


def _variant(template: dict[str, Any], key: str, insight: Insight, roles: Mapping[str, FactRow]) -> str:
    rows = list(roles.values())
    main = str(template.get("sign_of") or str(template.get("weigh") or "").partition("result:")[2])
    main = main or (insight.results[0].name if insight.results else "")
    value, unit_type = _result_value(insight, main)
    suffixes: list[str] = []
    if template.get("sign_of") == "required_to_go" and value <= 0:
        suffixes.append("_met")
    same = len(rows) > 1 and fact_words(rows[0], "name") == fact_words(rows[1], "name")
    if main and _is_zero(value, unit_type):
        suffixes.extend(["_flat_same", "_flat"] if same else ["_flat"])
    # A share of a movement only reads as a share when it lies within the movement.
    if any(r.name == "share_of_change" and r.value is not None and not 0 <= r.value <= 1 for r in insight.results):
        suffixes.append("_offset")
    # A percent change across zero misleads, so the two values are stated instead.
    if any(r.name == "change_pct" for r in insight.results) and len(rows) > 1:
        if float(rows[0]["value"]) * float(rows[1]["value"]) < 0:
            suffixes.append("_turned")
    if rows and rows[0].get("unit_type") == "PERCENT":
        suffixes.append("_rate")
    if same:
        suffixes.append("_same")
    if insight.comparison_id in (composer_policy().get("percent_comparisons") or []):
        suffixes.append("_percent")
    return str(next((template[key + s] for s in suffixes if key + s in template), template.get(key) or ""))


def _weigh(template: dict[str, Any], insight: Insight, roles: Mapping[str, FactRow]) -> Optional[float]:
    kind, _, name = str(template.get("weigh") or "").partition(":")
    if kind == "result":
        value, unit_type = _result_value(insight, name)
        return abs(value) if unit_type == "CURRENCY" else None
    if kind == "input":
        row = roles.get(name)
        if row and row.get("unit_type") == "CURRENCY":
            return abs(float(row["value"]))
    return None


def _size(insight: Insight) -> float:
    return next((abs(item.value) for item in insight.results if item.unit_type == "PERCENT" and item.value is not None), 0.0)


def _roles(insight: Insight, facts: Mapping[str, FactRow]) -> dict[str, FactRow]:
    names = insight_recipes()[insight.recipe_id].get("inputs") or []
    return {name: facts[fact_id] for name, fact_id in zip(names, insight.input_fact_ids)}


def _question_of(kind: str) -> str:
    return next((str(q["id"]) for q in composer_policy().get("questions") or [] if kind in q["kinds"]), "")


def _default_extra(insight: Insight) -> dict[str, str]:
    """Recipes without their own template print their results by name."""
    parts = [f"{item.name.replace('_', ' ')} {{{{in:{insight.insight_id}.{item.name}}}}}" for item in insight.results]
    return {"results": ", ".join(parts)}


def _card(insight: Insight, facts: Mapping[str, FactRow], order: int, templates: dict[str, Any]) -> _Card:
    template = template_for(insight.kind, insight.recipe_id, templates)
    roles = _roles(insight, facts)
    extra = None
    if template is templates.get("default"):
        roles = {"first": next(iter(roles.values())), **roles}
        extra = _default_extra(insight)
    text = {key: _compile(_variant(template, key, insight, roles), insight, roles, extra) for key in ("claim", "headline", "tail", "short")}
    rows = list(roles.values())
    return _Card(
        question=_question_of(insight.kind),
        insight=insight,
        claim=text["claim"],
        headline=text["headline"],
        tail=text["tail"],
        short=text["short"],
        subject=str(rows[-1].get("concept_id") or "") if rows else "",
        concepts={str(row.get("concept_id") or "") for row in rows},
        order=order,
        amount=_weigh(template, insight, roles),
        size=_size(insight),
        same_subject=len(rows) > 1 and fact_words(rows[0], "name") == fact_words(rows[1], "name"),
        insight_ids=[insight.insight_id],
        value_key=(insight.recipe_id, tuple(round(float(row["value"]), 6) for row in rows)),
    )


def _driver_cards(group: list[Insight], facts: Mapping[str, FactRow], order: int, templates: dict[str, Any]) -> list[_Card]:
    """One sentence for a total's largest drivers; the rest follow as overflow."""
    template = template_for("cause", group[0].recipe_id, templates)
    amount = str(template.get("amount") or "")
    ranked = sorted(group, key=lambda item: (-abs(_result_value(item, amount)[0]), item.insight_id))
    count = int(composer_policy().get("driver_items") or 2)
    cards: list[_Card] = []
    for index, batch in enumerate([ranked[:count]] + [[item] for item in ranked[count:]]):
        first = batch[0]
        roles = _roles(first, facts)
        total = roles.get("total_current") or {}

        def worded(key: str, item: Insight) -> str:
            own = _roles(item, facts)
            same = (own.get("driver_current") or {}).get("concept_id") == total.get("concept_id")
            return _compile(str(template.get(key + "_same") if same and key + "_same" in template else template[key]), item, own)

        items = " and ".join(worded("item", item) for item in batch)
        cards.append(
            _Card(
                question=_question_of("cause"),
                insight=first,
                claim=_compile(template["lead"], first, roles, {"items": items}),
                headline=worded("headline", first),
                tail=_compile(_variant(template, "tail", first, roles), first, roles),
                short="",
                subject=str(total.get("concept_id") or ""),
                concepts={str(total.get("concept_id") or "")},
                order=order + index,
                amount=_weigh(template, first, roles),
                size=_size(first),
                total=str(total.get("concept_id") or ""),
                insight_ids=[item.insight_id for item in batch],
                value_key=(first.recipe_id, tuple(sorted(item.insight_id for item in batch))),
            )
        )
    return cards


# ------------------------------------------------------------------ a page


def compose_page(
    page_id: str,
    schedule_ids: Iterable[str],
    run: ComparisonRun,
    facts: Mapping[str, FactRow],
    *,
    threshold: Optional[float] = None,
    specs: Optional[list[dict[str, Any]]] = None,
) -> tuple[PageDraft, list[Insight]]:
    """The page's title and observations, plus any implication insights built for it."""
    wanted = list(schedule_ids)
    specs = specs if specs is not None else required_comparisons(wanted, list(sector_pack_files()))
    order = {str(spec["id"]): index * 100 for index, spec in enumerate(specs)}
    templates = sentence_templates()
    policy = composer_policy()
    insights = [item for item in run.insights if item.schedule_id in wanted]
    page = PageDraft(page_id=page_id, schedule_ids=wanted)

    cards: list[_Card] = []
    drivers: dict[str, list[Insight]] = {}
    for item in insights:
        if item.kind == "cause" and "item" in template_for("cause", item.recipe_id, templates):
            drivers.setdefault(str(item.comparison_id), []).append(item)
            continue
        cards.append(_card(item, facts, order.get(str(item.comparison_id), 10**6), templates))
    for comparison_id, group in drivers.items():
        cards.extend(_driver_cards(group, facts, order.get(comparison_id, 10**6), templates))

    lead = _lead_concepts(wanted)
    for card in cards:
        card.lead = bool(card.concepts & lead)
    cards = _unique(sorted(cards, key=lambda card: card.rank(threshold)))
    extra = _materiality_implication(cards, facts, threshold, templates)
    if extra is not None:
        cards.append(extra)
        cards.sort(key=lambda card: card.rank(threshold))
        insights = insights + [extra.insight]

    needs = policy.get("complete_needs") or {}
    limit = int(policy.get("max_sentences") or 4)
    missing = [name for name, kinds in needs.items() if not any(card.insight.kind in kinds for card in cards)]
    chosen = _choose(cards, limit - 1 if missing else limit)

    reasons = [item for item in run.not_computable if item.schedule_id in wanted]
    page.not_compared = _reason_lines(reasons, specs)
    if missing:
        words = policy.get("partial_text") or {}
        missing_text = " and ".join(str(words.get(name) or name) for name in missing)
        page.partial_reason = missing_text
        page.partial_line = str(policy.get("partial_line") or "{missing}").replace("{missing}", missing_text)

    def sentence(card: _Card, template: str) -> Sentence:
        text, insight_ids, fact_ids, faults = _render(template, insights, facts)
        if faults:
            raise InsightError(f"{card.insight.comparison_id}: {'; '.join(faults[:3])}")
        return Sentence(
            question=card.question,
            kind=card.insight.kind,
            template=template,
            text=text,
            insight_ids=insight_ids,
            fact_ids=fact_ids,
            comparison_id=str(card.insight.comparison_id or ""),
            recipe_id=card.insight.recipe_id,
            label=str((layout_policy().get("paragraph_labels") or {}).get(card.insight.kind) or ""),
            rank=card.priority if card.priority is not None else len(cards) + cards.index(card),
        )

    page.sentences = [sentence(card, card.claim) for card in chosen]
    page.overflow = [sentence(card, card.claim) for card in cards if card not in chosen]
    if cards:
        ordered = [card for card in cards if card.question != "so_what"] or cards
        page.title = sentence(ordered[0], _title_template(ordered[0], cards, threshold))
        page.alternate_titles = [sentence(card, _title_template(card, cards, threshold)) for card in ordered[1:]]
    return page, ([extra.insight] if extra is not None else [])


def _unique(cards: list[_Card]) -> list[_Card]:
    """Two comparisons that find the same values say one thing."""
    seen: set[tuple] = set()
    out: list[_Card] = []
    for card in cards:
        if card.value_key in seen:
            continue
        seen.add(card.value_key)
        out.append(card)
    return out


def _choose(cards: list[_Card], limit: int) -> list[_Card]:
    """The best answer to each question in order, then the next best, without repeating a subject."""
    questions = [str(q["id"]) for q in composer_policy().get("questions") or []]
    chosen: list[_Card] = []
    taken: set[tuple[str, str]] = set()

    def take(card: _Card) -> None:
        card.priority = len(chosen)
        chosen.append(card)
        taken.add((card.question, card.subject))

    for question in questions:
        options = [card for card in cards if card.question == question]
        if question == "why":
            changed = next((card.subject for card in chosen if card.question == "changed"), "")
            options.sort(key=lambda card: card.total != changed)
        if options and len(chosen) < limit:
            take(options[0])
    for card in cards:
        if len(chosen) >= limit:
            break
        if card not in chosen and (card.question, card.subject) not in taken:
            take(card)
    return sorted(chosen, key=lambda card: (questions.index(card.question), cards.index(card)))


def _materiality_implication(
    cards: list[_Card],
    facts: Mapping[str, FactRow],
    threshold: Optional[float],
    templates: dict[str, Any],
) -> Optional[_Card]:
    """With no other so-what, a movement above the deal's materiality says it matters."""
    if not threshold or threshold <= 0 or any(card.question == "so_what" for card in cards):
        return None
    allowed = set(composer_policy().get("materiality_recipes") or [])
    for card in cards:
        source = card.insight
        if source.recipe_id not in allowed or card.amount is None or card.amount < threshold:
            continue
        if source.recipe_id == "CMP-CHANGE" and not card.same_subject:
            continue
        insight = build_insight(
            deal_id=source.deal_id,
            schedule_id=source.schedule_id,
            kind="implication",
            recipe_id=source.recipe_id,
            input_fact_ids=source.input_fact_ids,
            facts=facts,
            materiality_threshold=threshold,
            comparison_id=source.comparison_id,
        )
        return _card(insight, facts, card.order, templates)
    return None


def _title_template(top: _Card, cards: list[_Card], threshold: Optional[float]) -> str:
    """The top claim plus its implication, else the materiality multiple, else what it is compared with."""
    # A materiality so-what speaks only for the movement it measured.
    measured = set(composer_policy().get("materiality_recipes") or [])
    linked = next(
        (
            card
            for card in cards
            if card.question == "so_what"
            and card is not top
            and card.short
            and card.subject == top.subject
            and (card.insight.recipe_id not in measured or card.insight.comparison_id == top.insight.comparison_id)
        ),
        None,
    )
    recipe_id = top.insight.recipe_id
    movement = recipe_id in (composer_policy().get("materiality_title_recipes") or []) and (
        recipe_id != "CMP-CHANGE" or top.same_subject
    )
    if linked is not None:
        tail = linked.short
    elif movement and threshold and top.amount is not None and top.amount >= threshold:
        tail = f"{top.tail}, {{{{in:{top.insight.insight_id}.{MATERIALITY_RESULT}}}}} the materiality threshold"
    else:
        tail = top.tail
    return f"{top.headline} — {tail}" if tail else top.headline


def _unused_title(page: PageDraft, claimed: set[str]) -> Optional[Sentence]:
    """The best-ranked title whose claim no earlier page of the deck made."""
    options = ([page.title] if page.title else []) + page.alternate_titles
    chosen = next((item for item in options if item.text.partition(" — ")[0] not in claimed), page.title)
    if chosen is not None:
        claimed.add(chosen.text.partition(" — ")[0])
    return chosen


def _reason_lines(reasons: list[NotComputable], specs: list[dict[str, Any]]) -> list[str]:
    """One line per reason code naming the concepts that could not be compared."""
    by_id = {str(spec["id"]): spec for spec in specs}
    grouped: dict[str, list[str]] = {}
    for item in reasons:
        spec = by_id.get(item.comparison_id) or {}
        roles = spec.get("concepts") or [spec.get("concept")]
        first = roles[0] if roles else None
        concept = str(first.get("concept") if isinstance(first, dict) else first or "")
        if concept:
            grouped.setdefault(item.reason_code, []).append(_mid(concept_label(concept)))
    meanings = comparison_reason_codes()
    return [
        f"{_cap(', '.join(dict.fromkeys(labels)))}: {_mid(meanings.get(code, code).rstrip('.'))}."
        for code, labels in grouped.items()
    ]


def rework_page(
    page: PageDraft,
    *,
    need_kinds: Iterable[str],
    ask_text: str = "",
    ask_insight_id: str = "",
    attempt: int = 1,
) -> PageDraft:
    """Put missing insight kinds back on the page. The reviewer calls this; it does not score."""
    wanted = [str(item) for item in need_kinds if item and item != "ask"]
    present = {item.kind for item in page.sentences}
    limit = int(composer_policy().get("max_page_lines") or composer_policy().get("max_sentences") or 6)
    for kind in wanted:
        if kind in present:
            continue
        found = next((item for item in page.overflow if item.kind == kind), None)
        if found is None:
            continue
        page.overflow = [item for item in page.overflow if item is not found]
        if len(page.sentences) >= limit and attempt >= 2:
            drop = next((item for item in reversed(page.sentences) if item.kind not in wanted and item.kind != "ask"), None)
            if drop is not None:
                page.sentences = [item for item in page.sentences if item is not drop]
                page.overflow.append(drop)
        if len(page.sentences) < limit or attempt >= 2:
            found.rank = 0
            page.sentences.append(found)
            present.add(kind)
    if ask_text and not any(item.kind == "ask" or ask_text == item.text for item in page.sentences):
        page.sentences.append(
            Sentence(
                question="so_what",
                kind="ask",
                template=ask_text,
                text=ask_text,
                insight_ids=[ask_insight_id] if ask_insight_id else [],
                label=str((layout_policy().get("paragraph_labels") or {}).get("ask") or "Ask"),
                rank=0,
            )
        )
    return page


def verify_page(page: PageDraft, insights: Iterable[Insight], facts: Mapping[str, FactRow]) -> list[str]:
    """Recompute every sentence on the page and report any that no longer reproduces."""
    known = list(insights)
    faults: list[str] = []
    for item in ([page.title] if page.title else []) + page.alternate_titles + page.sentences + page.overflow:
        text, _insight_ids, _fact_ids, found = _render(item.template, known, facts)
        faults.extend(f"{page.page_id}: {fault}" for fault in found)
        if text != item.text:
            faults.append(f"{page.page_id}: {item.text!r} recomputes to {text!r}")
        if not item.insight_ids:
            faults.append(f"{page.page_id}: sentence without an insight: {item.text!r}")
    return faults


# ------------------------------------------------------------------ a deal


def analysis_schedules() -> list[str]:
    return [str(item["id"]) for item in load_ontology().b.get("schedules") or [] if item.get("required_comparisons")]


def _lead_concepts(schedule_ids: Iterable[str]) -> set[str]:
    wanted = set(schedule_ids)
    found: set[str] = set()
    for schedule in load_ontology().b.get("schedules") or []:
        if str(schedule.get("id") or "") in wanted:
            found.update(str(item) for item in schedule.get("lead_concepts") or [])
    return found


def compose_deal(
    deal_id: str,
    facts: Optional[Iterable[FactRow]] = None,
    *,
    pages: Optional[Mapping[str, Iterable[str]]] = None,
    sector_packs: Optional[Iterable[str]] = None,
    materiality_threshold: Optional[float] = None,
    store: bool = False,
) -> Composition:
    """Compose pages from the deal's insights. By default one page per analysis schedule.

    A deal with no facts composes nothing, so a deck without a databook is left alone.
    """
    from agetic_cdd_api.services_comparisons import with_annual_rollups

    rows = comparison_facts(deal_id) if facts is None else [dict(row) for row in facts]
    rows = with_annual_rollups(rows)
    out = Composition(deal_id=deal_id)
    if not rows:
        return out
    out.facts = {str(row["fact_id"]): row for row in rows}
    threshold = materiality_threshold
    if threshold is None:
        threshold = deal_materiality(deal_id, None if facts is None else out.facts)
    out.threshold = threshold
    wanted = {page_id: list(ids) for page_id, ids in (pages or {s: [s] for s in analysis_schedules()}).items()}
    run = run_comparisons(deal_id, rows, sector_packs=sector_packs, materiality_threshold=threshold)
    from agetic_cdd_api.services_insight_fill import fill_missing_insights

    run.insights.extend(
        fill_missing_insights(
            deal_id,
            rows,
            run,
            threshold=threshold,
            schedule_ids=sorted({sid for ids in wanted.values() for sid in ids} | set(analysis_schedules())),
        )
    )
    out.insights = list(run.insights)
    packs = list(dict.fromkeys(str(item) for item in (sector_packs if sector_packs is not None else sector_pack_files())))
    for page_id, schedule_ids in wanted.items():
        specs = required_comparisons(schedule_ids, packs)
        page, extra = compose_page(page_id, schedule_ids, run, out.facts, threshold=threshold, specs=specs)
        out.pages[page_id] = page
        out.insights.extend(item for item in extra if item.insight_id not in {i.insight_id for i in out.insights})
    if store:
        store_insights(deal_id, out.insights)
    return out


# ------------------------------------------------------------------ restatement


def _numbers(node: Any) -> list[float]:
    """Every figure an exhibit shows."""
    if isinstance(node, bool) or node is None:
        return []
    if isinstance(node, (int, float)):
        return [abs(float(node))]
    if isinstance(node, str):
        return [float(m.group(1).replace(",", "")) * _SCALES[(m.group(2) or "").lower()] for m in _LITERAL_RE.finditer(node)]
    if isinstance(node, Mapping):
        return [n for key, value in node.items() if key not in {"refs", "row_refs", "figure_ids", "id"} for n in _numbers(value)]
    if isinstance(node, (list, tuple)):
        return [n for value in node for n in _numbers(value)]
    return []


def restates(sentence: str, exhibit_numbers: Iterable[float]) -> bool:
    """True when every figure in the sentence already sits in the exhibit."""
    from agetic_cdd_api.services_fdd_tokens import strip_allowed_labels

    shown = list(exhibit_numbers)
    found = list(_LITERAL_RE.finditer(strip_allowed_labels(sentence)))
    if not found or not shown:
        return False
    for match in found:
        digits = match.group(1).replace(",", "")
        scale = _SCALES[(match.group(2) or "").lower()]
        value = float(digits) * scale
        tolerance = 10 ** -len(digits.partition(".")[2]) * scale / 2
        if not any(abs(value - number * factor) <= tolerance for number in shown for factor in _EXHIBIT_SCALES):
            return False
    return True


def split_legacy(lines: Iterable[str], exhibit_numbers: Iterable[float]) -> tuple[list[str], list[str]]:
    """Sentences that may stay beside composed ones, and those that may not."""
    shown = list(exhibit_numbers)
    keep: list[str] = []
    dropped: list[str] = []
    for line in lines:
        if not str(line or "").strip():
            continue
        if restates(line, shown) or insight_markers(line):
            dropped.append(line)
        else:
            keep.append(line)
    return keep, dropped


def _page_lines(page: PageDraft, existing: list[str], exhibit: list[float]) -> tuple[list[str], list[str], list[str]]:
    """(existing lines that stay, lines with no insight, lines there is no room for).

    Composed sentences replace restatements and unbound comparisons. A page the composer has
    nothing to say about keeps its text, so no caveat leaves it without a replacement.
    """
    if not page.sentences:
        return list(existing), [], []
    keep, dropped = split_legacy(existing, exhibit)
    room = max(int(composer_policy().get("max_page_lines") or 6) - len(page.lines), 0)
    return keep[:room], dropped, keep[room:]


def _note_lines(page: PageDraft, dropped: list[str]) -> list[str]:
    """Speaker notes: the further insights, why comparisons could not run, and what left the page."""
    notes = [f"Further insight: {item.text}" for item in page.overflow]
    notes += [f"Not compared. {line}" for line in page.not_compared]
    notes += [f"Not carried to the page (no insight behind it): {line}" for line in dropped]
    return notes


# ------------------------------------------------------------------ FDD deck


def apply_to_fdd_slides(slides: Iterable[Any], composition: Composition) -> list[Any]:
    """Write composed titles and observations onto the FDD slides that have a schedule."""
    done: set[str] = set()
    claimed: set[str] = set()
    out: list[Any] = []
    for slide in slides:
        page = composition.pages.get(str(slide.slide_id))
        if page is None or slide.slide_id in done or slide.completeness_state == "blocked":
            out.append(slide)
            continue
        done.add(slide.slide_id)
        exhibit = _numbers(slide.table.model_dump() if slide.table else []) + _numbers([kpi.model_dump() for kpi in slide.kpis])
        keep, dropped, dropped_over = _page_lines(page, list(slide.observations), exhibit)
        marker = [page.partial_line] if page.partial_line else []
        observations = [s.text for s in page.sentences] + keep + marker
        title = _unused_title(page, claimed)
        sentences = ([title] if title else []) + page.sentences
        fact_ids = list(dict.fromkeys(f for s in sentences for f in s.fact_ids))
        insight_ids = list(dict.fromkeys(i for s in sentences for i in s.insight_ids))
        notes = list(slide.notes or [])
        notes += [line for line in _note_lines(page, dropped) + [f"Moved from the page: {x}" for x in dropped_over] if line not in notes]
        meta = {line: {"rank": 100 + index} for index, line in enumerate(keep)}
        meta.update({s.text: {"label": s.label, "rank": s.rank} for s in page.sentences})
        meta.update({line: {"pin": True} for line in marker})
        updates: dict[str, Any] = {
            "observations": observations,
            "observation_meta": meta,
            "notes": notes,
            "composed_templates": [s.template for s in sentences],
            "dropped_observations": dropped,
            "partial_reason": page.partial_reason,
            "narrative_insight_ids": insight_ids,
            "narrative_fact_ids": fact_ids,
            "figure_ids": list(dict.fromkeys([*(slide.figure_ids or []), *fact_ids])),
            "insight_bind_faults": [],
        }
        if title:
            updates["headline"] = title.text
        out.append(slide.model_copy(update=updates))
    return out


def compose_fdd_slides(slides: list[Any], *, deal_key: str) -> list[Any]:
    """Compose the FDD analysis slides from the databook; unchanged when the deal has none."""
    composition = _compose_for_deck(deal_key, "FDD")
    composed = apply_to_fdd_slides(slides, composition) if composition.pages else list(slides)
    from agetic_cdd_api.services_exhibit_bind import bind_fdd_slides

    return bind_fdd_slides(composed)


_LAST_COMPOSITION: dict[tuple[str, str], Composition] = {}


def last_composition(deal_key: str, deck: str) -> Optional[Composition]:
    """The composition from the latest deck build, so review scores the same insights."""
    return _LAST_COMPOSITION.get((str(deal_key or ""), deck))


def _compose_for_deck(deal_key: str, deck: str) -> Composition:
    from agetic_cdd_api.services_published_pages import _deal_id

    deal_id = _deal_id(deal_key) or str(deal_key or "").strip()
    if not deal_id:
        return Composition(deal_id="")
    deck_pages = (composer_policy().get("pages") or {}).get(deck) or {}
    # Every schedule is composed as well, so both decks store the same set of
    # insights and building one does not delete what the other one cites.
    every = {schedule: [schedule] for schedule in analysis_schedules()}
    composition = compose_deal(deal_id, pages={**every, **deck_pages})
    composition.pages = {page_id: page for page_id, page in composition.pages.items() if page_id in deck_pages}
    _LAST_COMPOSITION[(str(deal_key or ""), deck)] = composition
    if composition.pages:
        try:
            store_insights(deal_id, composition.insights)
        except Exception as exc:  # noqa: BLE001 - the deck still binds from the composed set
            logger.warning("insights for %s were not stored: %s", deal_id, exc)
    return composition


# ------------------------------------------------------------------ CDD deck


def source_documents(location_ids: Iterable[str]) -> list[str]:
    """File names behind the source locations, from the databook."""
    from agetic_cdd_api.settings import settings

    url = settings.databook_database_url.strip()
    ids = list(dict.fromkeys(str(item) for item in location_ids if item))
    if not url or not ids:
        return []
    from agetic_cdd_api.services_databook_migrate import psql
    from agetic_cdd_api.services_insights import _json_list, _sql

    result = psql(
        url,
        "SELECT coalesce(json_agg(DISTINCT d.file_name), '[]'::json)::text FROM source_location l "
        f"JOIN document d ON d.doc_id = l.doc_id WHERE l.location_id IN ({', '.join(_sql(i) for i in ids)});",
    )
    return [str(item) for item in _json_list(result.stdout)] if result.returncode == 0 else []


def apply_to_cdd_pages(slides: dict[str, Any], composition: Composition, book: Any = None) -> dict[str, Any]:
    """Write composed titles and observations onto the filled CDD pages that have a schedule.

    Returns what happened per page, and the schedules whose page was not built.
    """
    policy = composer_policy()
    by_insight = {item.insight_id: item for item in composition.insights}
    report: dict[str, Any] = {"pages": {}, "no_page": []}

    def refs(sentence: Sentence) -> list[str]:
        if book is None:
            return list(sentence.insight_ids)
        locations = [loc for i in sentence.insight_ids if i in by_insight for loc in by_insight[i].source_location_ids]
        ref = book.add(module="DBK", title="Published databook", text=sentence.text, docs=source_documents(locations))
        return [ref or book.ensure_run()]

    claimed: set[str] = set()
    # Page ids start with the slide number, so this is the order of the deck.
    for page_id, page in sorted(composition.pages.items()):
        over: list[str] = []
        payload = slides.get(page_id)
        target = payload[0] if isinstance(payload, list) and payload else payload
        if not isinstance(target, dict):
            report["no_page"].extend(page.schedule_ids)
            continue
        elements = target.get("elements") or {}
        bullets = next((n for n, e in elements.items() if isinstance(e, dict) and e.get("type") == "bullets"), None)
        takeaway = "takeaway" if isinstance(elements.get("takeaway"), dict) else None
        if not bullets and not takeaway and page.sentences:
            elements["left"] = {"type": "bullets", "items": []}
            bullets = "left"
            target["elements"] = elements
        exhibit = _numbers([e for n, e in elements.items() if n not in {bullets, takeaway}])
        dropped: list[str] = []
        unplaced = list(page.sentences)

        def bound(sentence: Sentence) -> dict[str, Any]:
            return {
                "text": sentence.text, "refs": refs(sentence), "kind": "calc", "insight_ids": sentence.insight_ids,
                "label": sentence.label, "rank": sentence.rank,
            }

        if bullets:
            items = elements[bullets].get("items") or []
            texts = [str(item.get("text") if isinstance(item, dict) else item) for item in items]
            keep, dropped, over = _page_lines(page, texts, exhibit)
            kept = [item for item, text in zip(items, texts) if text in keep]
            kept = [{**item, "rank": 100 + i} if isinstance(item, dict) else item for i, item in enumerate(kept)]
            marker = [{"text": page.partial_line, "refs": [book.ensure_run()] if book else [], "kind": "gap", "pin": True}] if page.partial_line else []
            elements[bullets]["items"] = [bound(s) for s in page.sentences] + kept + marker
            if page.sentences:
                target.setdefault("heads", {})[f"{bullets}_head"] = str(policy.get("panel_head") or "")
            unplaced = []
        elif takeaway and page.sentences:
            lead = next((s for s in page.sentences if s.question == "so_what"), page.sentences[0])
            dropped = [str(elements[takeaway].get("text") or "")]
            elements[takeaway] = {"type": "text", **{k: v for k, v in bound(lead).items() if k not in {"label", "rank"}}}
            unplaced = [s for s in page.sentences if s is not lead]
        title = _unused_title(page, claimed)
        if title:
            target["title"] = bound(title)
        from agetic_cdd_api.services_exhibit_bind import bind_cdd_title

        bind_cdd_title(target, [item.text for item in ([page.title] if page.title else []) + page.alternate_titles], page_id=page_id)
        from agetic_cdd_api.services_exhibit_bind import align_cdd_reasoning

        align_cdd_reasoning(target, page_id=page_id)
        notes = [f"Insight: {s.text}" for s in unplaced] + _note_lines(page, [d for d in dropped if d])
        notes += [f"Moved from the page: {x}" for x in over]
        if page.partial_line and not bullets:
            notes.append(page.partial_line)
        if notes:
            target["notes"] = "\n".join([str(target.get("notes") or ""), *notes]).strip()
        report["pages"][page_id] = {
            "schedule_ids": page.schedule_ids,
            "partial_reason": page.partial_reason,
            "title": title.text if title else "",
            "dropped": dropped,
        }
    return report


def compose_cdd_pages(slides: dict[str, Any], *, deal_key: str, book: Any = None) -> dict[str, Any]:
    """Compose the CDD analysis pages from the databook; unchanged when the deal has none."""
    composition = _compose_for_deck(deal_key, "CDD")
    return apply_to_cdd_pages(slides, composition, book) if composition.pages else {}
