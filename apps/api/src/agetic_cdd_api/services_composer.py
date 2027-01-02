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
from dataclasses import asdict, dataclass, field, replace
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


@dataclass(frozen=True)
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
    alternate_titles: tuple[Sentence, ...] = ()
    sentences: tuple[Sentence, ...] = ()
    overflow: tuple[Sentence, ...] = ()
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
    # The deal's insights before the exhibit filter, by schedule; candidate titles are drawn from these.
    pool: dict[str, list[Insight]] = field(default_factory=dict)
    scopes: dict[str, Any] = field(default_factory=dict)
    sector_packs: list[str] = field(default_factory=list)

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

    def rank(self, threshold: Optional[float]) -> tuple[int, int, int, float, int]:
        lead = 0 if self.lead else 1
        relevance = self.order
        if self.amount is None:
            return (relevance, lead, 1, -self.size, self.order)
        if threshold and threshold > 0:
            return (relevance, lead, 0 if self.amount >= threshold else 2, -self.amount / threshold, self.order)
        return (relevance, lead, 0, -self.amount, self.order)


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
        from agetic_cdd_api.services_insights import _param_unit

        param = name[len(PARAM_PREFIX):]
        return float(insight.params.get(param, 0.0)), _param_unit(param)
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
    scope: Any = None,
    claimed: Optional[set[str]] = None,
) -> tuple[PageDraft, list[Insight]]:
    """The page's title and observations, plus any implication insights built for it.

    With a scope, only insights about the exhibit's subject and period are candidates.
    """
    from agetic_cdd_api.services_exhibit_bind import insight_fits

    wanted = list(schedule_ids)
    specs = specs if specs is not None else required_comparisons(wanted, list(sector_pack_files()))
    order = {str(spec["id"]): index * 100 for index, spec in enumerate(specs)}
    templates = sentence_templates()
    policy = composer_policy()
    from agetic_cdd_api.services_comparisons import insight_ratio_units_ok
    from agetic_cdd_api.services_exhibit_bind import insight_matches_subjects

    schedule_insights = [
        item for item in run.insights
        if item.schedule_id in wanted and insight_ratio_units_ok(item, facts)
    ]
    insights = [item for item in schedule_insights if insight_fits(item, facts, scope)]
    page = PageDraft(page_id=page_id, schedule_ids=wanted)

    cards: list[_Card] = []
    drivers: dict[str, list[Insight]] = {}
    record_recipes = {"CMP-FACILITY-EXCEPTION", "CMP-LEASE-COVER", "CMP-CAP-DILUTION", "CMP-ASSET-TIE"}

    def _cards_for(pool: list[Insight]) -> list[_Card]:
        built: list[_Card] = []
        grouped: dict[str, list[Insight]] = {}
        for item in pool:
            if item.kind == "cause" and "item" in template_for("cause", item.recipe_id, templates):
                grouped.setdefault(str(item.comparison_id), []).append(item)
                continue
            fallback = 0 if item.recipe_id in record_recipes else 10**6
            built.append(_card(item, facts, order.get(str(item.comparison_id), fallback), templates))
        for comparison_id, group in grouped.items():
            built.extend(_driver_cards(group, facts, order.get(comparison_id, 10**6), templates))
        return built

    cards = _cards_for(insights)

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
    limit = int(policy.get("max_sentences") or 6)
    floor = int(policy.get("min_paragraphs") or 3)
    missing = [name for name, kinds in needs.items() if not any(card.insight.kind in kinds for card in cards)]
    chosen = _choose(cards, limit)
    chosen = _keep_required(chosen, cards, [str(spec["id"]) for spec in specs], limit)
    chosen = _keep_record(chosen, cards, [str(spec["id"]) for spec in specs], limit)
    chosen = _keep_review_kinds(chosen, cards, limit)
    if len(chosen) < floor:
        fitted_ids = {item.insight_id for item in insights}
        extra_pool = [
            item for item in schedule_insights
            if item.insight_id not in fitted_ids and insight_fits(item, facts, scope)
        ]
        extra_cards = _cards_for(extra_pool)
        for card in extra_cards:
            card.lead = bool(card.concepts & lead)
        extra_cards = _unique(sorted(extra_cards, key=lambda card: card.rank(threshold)))
        for card in extra_cards:
            if len(chosen) >= floor:
                break
            if card not in chosen:
                card.priority = len(chosen)
                chosen.append(card)
        cards = cards + [card for card in extra_cards if card not in cards]

    reasons = [item for item in run.not_computable if item.schedule_id in wanted]
    page.not_compared = _reason_lines(reasons, specs)
    if missing:
        words = policy.get("partial_text") or {}
        missing_text = " and ".join(str(words.get(name) or name) for name in missing)
        page.partial_reason = missing_text
        page.partial_line = str(policy.get("partial_line") or "{missing}").replace("{missing}", missing_text)

    known = list({item.insight_id: item for item in [*schedule_insights, *insights]}.values())

    def sentence(card: _Card, template: str) -> Sentence:
        text, insight_ids, fact_ids, faults = _render(template, known, facts)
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

    sentences = [sentence(card, card.claim) for card in chosen]
    if cards and "implication" in missing:
        remaining = [name for name in missing if name != "implication"]
        budget = limit - (1 if remaining else 0)
        ask = _ask_sentence(cards[0], insights, facts, policy)
        if ask is not None:
            while len(sentences) >= budget and sentences:
                sentences.pop()
            if len(sentences) < budget:
                sentences.append(ask)
                missing = remaining
                if not missing:
                    page.partial_reason = ""
                    page.partial_line = ""
                else:
                    words = policy.get("partial_text") or {}
                    missing_text = " and ".join(str(words.get(name) or name) for name in missing)
                    page.partial_reason = missing_text
                    page.partial_line = str(policy.get("partial_line") or "{missing}").replace("{missing}", missing_text)
    overflow = [sentence(card, card.claim) for card in cards if card not in chosen]
    # Keep choose-order ranks so a so-what is not treated as the least important line.
    page.sentences = _unique_ranks(sentences)
    if page.partial_line:
        page_limit = int(policy.get("max_page_lines") or limit)
        fitted = list(page.sentences)
        while len(fitted) + 1 > page_limit and fitted:
            drop_at = next((index for index in range(len(fitted) - 1, -1, -1) if fitted[index].kind != "ask"), len(fitted) - 1)
            overflow.insert(0, fitted.pop(drop_at))
        page.sentences = tuple(fitted)
    start = max((item.rank for item in page.sentences), default=-1) + 1
    page.overflow = _unique_ranks(overflow, start=start)
    if cards:
        ordered = [card for card in cards if card.question != "so_what"] or cards
        # Inspection requires the title to cite a comparison or implication.
        # A cause can lead the body without becoming the claim.
        tail_kinds = set(
            ((load_ontology().b.get("release_policy") or {}).get("inspection") or {}).get("title_tail_kinds")
            or ("trend", "comparison", "contradiction", "implication")
        )
        claim_cards = [card for card in ordered if card.insight.kind in tail_kinds] or ordered
        subjects = set(getattr(scope, "subjects", None) or [])
        if subjects:
            matched = [
                card for card in claim_cards
                if insight_matches_subjects(card.insight, facts, scope)
            ]
            if matched:
                claim_cards = matched
            else:
                claim_cards = []
        claim_cards = _prefer_exhibit_claims(page_id, claim_cards, cards, facts, scope)
        options = [sentence(card, _title_template(card, cards, threshold)) for card in claim_cards]
        # A claim an earlier page of the deck already made gives way to the next ranked one.
        # When every claim is already used, the page stays uncomposed rather than repeating it.
        unused = [item for item in options if claimed is None or item.text.partition(" — ")[0] not in claimed]
        if claimed is not None and not unused:
            used_ids = {card.insight.insight_id for card in claim_cards}
            leftover = [
                item for item in schedule_insights
                if item.insight_id not in used_ids and insight_fits(item, facts, scope)
            ]
            leftover_cards = _cards_for(leftover)
            cards = cards + [card for card in leftover_cards if card not in cards]
            leftover_claims = [
                card for card in leftover_cards
                if card.insight.kind in tail_kinds and insight_matches_subjects(card.insight, facts, scope)
            ]
            leftover_claims = _prefer_exhibit_claims(page_id, leftover_claims, leftover_cards or cards, facts, scope)
            leftover_options = [sentence(card, _title_template(card, leftover_cards or cards, threshold)) for card in leftover_claims]
            unused = [item for item in leftover_options if item.text.partition(" — ")[0] not in claimed]
            if unused:
                options = leftover_options
        if not unused:
            page.title = None
            page.alternate_titles = ()
            page.sentences = ()
            page.overflow = ()
            page.partial_line = ""
            page.partial_reason = uncomposed_reason()
            return page, ([extra.insight] if extra is not None else [])
        lead = unused[0]
        page.title = lead
        page.alternate_titles = tuple(item for item in options if item is not lead)
        _keep_second_implication(page, cards, limit)
    return page, ([extra.insight] if extra is not None else [])


def _linked_so_what(top: _Card, cards: list[_Card]) -> Optional[_Card]:
    """The so-what the title already states for this claim, if the title template found one."""
    measured = set(composer_policy().get("materiality_recipes") or [])
    return next(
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


def _keep_second_implication(page: PageDraft, cards: list[_Card], limit: int) -> None:
    """A full page keeps a second implication when the title already states the first so-what or comparison."""
    title = page.title
    if title is None:
        return
    budget = limit - (1 if page.partial_line else 0)
    top = next((card for card in cards if str(card.insight.comparison_id or "") == title.comparison_id), None)
    if top is None:
        return
    linked = _linked_so_what(top, cards)
    linked_id = str(linked.insight.comparison_id or "") if linked is not None else ""
    other = next(
        (
            item
            for item in page.overflow
            if item.kind == "implication" and item.comparison_id and item.comparison_id != linked_id
            and item.comparison_id not in {sentence.comparison_id for sentence in page.sentences}
        ),
        None,
    )
    if other is None:
        return
    questions = [str(item["id"]) for item in composer_policy().get("questions") or []]
    if len(page.sentences) < budget:
        sentences = [*page.sentences, other]
        overflow = [item for item in page.overflow if item is not other]
    else:
        body = next((item for item in page.sentences if linked_id and item.comparison_id == linked_id), None)
        if body is None and linked is None:
            # The title already states this comparison, so the body can carry the missing implication.
            body = next(
                (
                    item
                    for item in page.sentences
                    if item.comparison_id == title.comparison_id and item.kind == "comparison"
                ),
                None,
            )
        if body is None:
            return
        sentences = [other if item is body else item for item in page.sentences]
        overflow = [body if item is other else item for item in page.overflow]
    sentences.sort(key=lambda item: questions.index(item.question) if item.question in questions else len(questions))
    page.sentences = _unique_ranks(replace(item, rank=index) for index, item in enumerate(sentences))
    start = max((item.rank for item in page.sentences), default=-1) + 1
    page.overflow = _unique_ranks(overflow, start=start)


def _unique_ranks(sentences: Iterable[Sentence], *, start: int = 0) -> tuple[Sentence, ...]:
    """Give every sentence a distinct rank, preserving which line matters more."""
    items = list(sentences)
    order = sorted(range(len(items)), key=lambda index: (items[index].rank, index))
    ranks = {index: start + offset for offset, index in enumerate(order)}
    return tuple(replace(items[index], rank=ranks[index]) for index in range(len(items)))


def _unique(cards: list[_Card]) -> list[_Card]:
    """Two comparisons that find the same values say one thing."""
    seen: set[tuple] = set()
    out: list[_Card] = []
    for card in cards:
        key = (card.insight.kind, card.value_key)
        if key in seen:
            continue
        seen.add(key)
        out.append(card)
    return out


_RECORD_RECIPES = {"CMP-FACILITY-EXCEPTION", "CMP-LEASE-COVER", "CMP-CAP-DILUTION", "CMP-ASSET-TIE"}


def _drop_replaceable(out: list[_Card], wanted: set[str], *, keep_required: bool = True) -> int | None:
    """Drop the last line that is not a record insight, and optionally not required."""
    return next(
        (
            index
            for index in range(len(out) - 1, -1, -1)
            if str(out[index].insight.recipe_id or "") not in _RECORD_RECIPES
            and (not keep_required or str(out[index].insight.comparison_id) not in wanted)
        ),
        None,
    )


def _keep_required(chosen: list[_Card], cards: list[_Card], required: list[str], limit: int) -> list[_Card]:
    """Keep a schedule's required comparisons on the page when the line budget allows."""
    wanted = [item for item in required if item]
    wanted_set = set(wanted)
    present = {str(card.insight.comparison_id) for card in chosen}
    out = list(chosen)
    for comparison_id in wanted:
        if comparison_id in present:
            continue
        extra = next((card for card in cards if str(card.insight.comparison_id) == comparison_id), None)
        if extra is None:
            continue
        if len(out) >= limit:
            drop_at = _drop_replaceable(out, wanted_set)
            if drop_at is None:
                break
            present.discard(str(out[drop_at].insight.comparison_id))
            out.pop(drop_at)
        extra.priority = len(out)
        out.append(extra)
        present.add(comparison_id)
    return out


def _keep_review_kinds(chosen: list[_Card], cards: list[_Card], limit: int) -> list[_Card]:
    """Keep a fitting cause and implication on the page when the line budget allows."""
    out = list(chosen)
    present = {card.insight.insight_id for card in out}
    for kind in ("cause", "implication"):
        if any(card.insight.kind == kind for card in out):
            continue
        extra = next((card for card in cards if card.insight.kind == kind and card.insight.insight_id not in present), None)
        if extra is None:
            continue
        if len(out) >= limit:
            drop_at = next(
                (
                    index
                    for index in range(len(out) - 1, -1, -1)
                    if out[index].insight.kind not in {"cause", "implication"}
                ),
                None,
            )
            if drop_at is None:
                continue
            present.discard(out[drop_at].insight.insight_id)
            out.pop(drop_at)
        extra.priority = len(out)
        out.append(extra)
        present.add(extra.insight.insight_id)
    return out


_EXHIBIT_CLAIM_KEYS = {
    "ch_qoe_sens": ("sensitivity", "downside", "upside", "ebitda_shock"),
    "ch_es_cases": ("source", "cim", "management", "diligence", "view"),
    "ch_bs_facilities": ("facility", "book_vs_lender"),
    "ch_bs_net_debt": ("net_debt", "leverage", "interest_cover", "cash_interest"),
}


def _prefer_exhibit_claims(
    page_id: str,
    claim_cards: list[_Card],
    cards: list[_Card] | None = None,
    facts: Any = None,
    scope: Any = None,
) -> list[_Card]:
    """On a named exhibit, prefer claims about that exhibit over sibling schedule insights."""
    keys = _EXHIBIT_CLAIM_KEYS.get(str(page_id or ""))
    if not keys:
        return claim_cards
    from agetic_cdd_api.services_exhibit_bind import insight_matches_subjects

    pool = list(cards or claim_cards)
    picked = [
        card for card in pool
        if any(key in str(card.insight.comparison_id or "") for key in keys)
        and (scope is None or insight_matches_subjects(card.insight, facts or {}, scope))
    ]
    if picked:
        return picked
    picked = [
        card for card in claim_cards
        if any(key in str(card.insight.comparison_id or "") for key in keys)
    ]
    return picked or claim_cards


def _keep_record(chosen: list[_Card], cards: list[_Card], required: list[str], limit: int) -> list[_Card]:
    """Keep facility, lease, dilution and asset-tie insights that carry source figures."""
    wanted = {item for item in required if item}
    present = {card.insight.insight_id for card in chosen}
    out = list(chosen)
    for card in cards:
        if str(card.insight.recipe_id or "") not in _RECORD_RECIPES or card.insight.insight_id in present:
            continue
        if len(out) >= limit:
            drop_at = _drop_replaceable(out, wanted, keep_required=False)
            if drop_at is None:
                break
            present.discard(out[drop_at].insight.insight_id)
            out.pop(drop_at)
        card.priority = len(out)
        out.append(card)
        present.add(card.insight.insight_id)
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
    taken_subjects = {card.subject for card in chosen}
    for card in cards:
        if len(chosen) >= limit:
            break
        if card not in chosen and card.subject not in taken_subjects:
            take(card)
            taken_subjects.add(card.subject)
    for card in cards:
        if len(chosen) >= limit:
            break
        if card not in chosen and (card.question, card.subject) not in taken:
            take(card)
    for card in cards:
        if len(chosen) >= limit:
            break
        if card not in chosen:
            take(card)
    return sorted(chosen, key=lambda card: (questions.index(card.question), cards.index(card)))


def _currency_pair(insight: Insight, facts: Mapping[str, FactRow]) -> Optional[tuple[FactRow, FactRow]]:
    """Two currency facts of the same concept, earliest and latest, from an insight's inputs."""
    rows = [facts[fact_id] for fact_id in insight.input_fact_ids if fact_id in facts]
    grouped: dict[str, list[FactRow]] = {}
    for row in rows:
        if row.get("unit_type") != "CURRENCY" or row.get("value") is None:
            continue
        grouped.setdefault(str(row.get("concept_id") or ""), []).append(row)
    for items in grouped.values():
        ordered = sorted(items, key=lambda row: str(row.get("period_end") or ""))
        if len(ordered) >= 2 and str(ordered[0].get("period_end") or "") != str(ordered[-1].get("period_end") or ""):
            return ordered[0], ordered[-1]
    return None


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
    recipes = insight_recipes()
    for card in cards:
        source = card.insight
        if source.recipe_id in allowed and card.amount is not None and card.amount >= threshold:
            if source.recipe_id == "CMP-CHANGE" and not card.same_subject:
                continue
            if "implication" not in (recipes.get(source.recipe_id) or {}).get("kinds", []):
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
        pair = _currency_pair(source, facts)
        if pair is None:
            continue
        earlier, later = pair
        if abs(float(later["value"]) - float(earlier["value"])) < threshold:
            continue
        try:
            insight = build_insight(
                deal_id=source.deal_id,
                schedule_id=source.schedule_id,
                kind="implication",
                recipe_id="CMP-CHANGE",
                input_fact_ids=[str(earlier["fact_id"]), str(later["fact_id"])],
                facts=facts,
                materiality_threshold=threshold,
                comparison_id=source.comparison_id,
            )
        except InsightError:
            continue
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


def _ask_sentence(card: _Card, insights: list[Insight], facts: Mapping[str, FactRow], policy: dict[str, Any]) -> Optional[Sentence]:
    """An ask bound to the page's top insight when no so-what result could be composed."""
    insight = card.insight
    wording = str(policy.get("ask_template") or "Ask management to support this figure.").rstrip(".")
    result = insight.results[0].name if insight.results else ""
    marker = f"{{{{in:{insight.insight_id}.{result}}}}}" if result else ""
    if marker and "{r}" in wording:
        template = wording.replace("{r}", marker) + "."
    elif marker:
        template = f"{wording} {marker}."
    else:
        template = f"{wording}."
    text, insight_ids, fact_ids, faults = _render(template, insights, facts)
    if faults:
        return None
    return Sentence(
        question="so_what",
        kind="ask",
        template=template,
        text=text,
        insight_ids=insight_ids or [insight.insight_id],
        fact_ids=fact_ids,
        comparison_id=str(insight.comparison_id or ""),
        recipe_id=insight.recipe_id,
        label=str((layout_policy().get("paragraph_labels") or {}).get("ask") or "Ask"),
        rank=0,
    )


def _claim(page: PageDraft, claimed: set[str]) -> None:
    if page.title is not None:
        claimed.add(page.title.text.partition(" — ")[0])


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
    lines = []
    for code, labels in grouped.items():
        text = f"{_cap(', '.join(dict.fromkeys(labels)))}: {_mid(meanings.get(code, code).rstrip('.'))}."
        docs = _missing_source_docs(reasons, by_id, code)
        if docs:
            text = text.rstrip(".") + ". Missing source: " + ", ".join(docs) + "."
        lines.append(text)
    return lines


def _missing_source_docs(reasons: list[NotComputable], specs: dict[str, dict[str, Any]], code: str) -> list[str]:
    """Name ontology evidence documents for concepts a comparison could not run."""
    from agetic_cdd_api.services_ontology import load_ontology

    concepts = load_ontology().concepts
    found: list[str] = []
    for item in reasons:
        if item.reason_code != code:
            continue
        spec = specs.get(item.comparison_id) or {}
        roles = spec.get("concepts") or [spec.get("concept")]
        first = roles[0] if roles else None
        concept = str(first.get("concept") if isinstance(first, dict) else first or "")
        for doc in (concepts.get(concept) or {}).get("evidence_doc_types") or []:
            name = str(doc or "").strip()
            if name and name != "AGENT_OUTPUT" and name not in found:
                found.append(name.replace("_", " ").title())
            if len(found) >= 3:
                return found
    return found


def _drop_for_room(sentences: list[Sentence], wanted: Iterable[str]) -> Optional[Sentence]:
    """Make room by dropping a repeated comparison before the page's so-what."""
    blocked = {str(item) for item in wanted} | {"ask"}
    comparisons = [item for item in sentences if item.kind == "comparison"]
    if len(comparisons) > 1:
        extra = next((item for item in reversed(comparisons) if item.kind not in blocked), None)
        if extra is not None:
            return extra
    return next((item for item in reversed(sentences) if item.kind not in blocked), None)


def rework_page(
    page: PageDraft,
    *,
    need_kinds: Iterable[str],
    ask_text: str = "",
    ask_insight_id: str = "",
    attempt: int = 1,
) -> PageDraft:
    """Put missing insight kinds back on the page. The reviewer calls this; it does not score.

    Only the composer writes sentences. A moved sentence is replaced, never edited.
    """
    wanted = [str(item) for item in need_kinds if item and item != "ask"]
    sentences, overflow = list(page.sentences), list(page.overflow)
    present = {item.kind for item in sentences}
    limit = int(composer_policy().get("max_page_lines") or composer_policy().get("max_sentences") or 6)
    room = limit - (1 if page.partial_line else 0)
    for kind in wanted:
        if kind in present:
            continue
        found = next((item for item in overflow if item.kind == kind), None)
        if found is None:
            continue
        overflow = [item for item in overflow if item is not found]
        if len(sentences) >= room and attempt >= 2:
            drop = _drop_for_room(sentences, wanted)
            if drop is not None:
                sentences = [item for item in sentences if item is not drop]
                overflow.append(drop)
        if len(sentences) < room:
            sentences.append(replace(found, rank=0))
            present.add(kind)
    if ask_text:
        bound = "{{req:" in ask_text or re.search(r"\bR\d{2,}\b", ask_text)
        sentences = [
            item for item in sentences
            if item.kind != "ask" or (bound and ("{{req:" in item.text or re.search(r"\bR\d{2,}\b", item.text)))
        ]
        if not any(item.kind == "ask" or ask_text == item.text for item in sentences):
            if len(sentences) >= room:
                drop = _drop_for_room(sentences, wanted)
                if drop is not None:
                    sentences = [item for item in sentences if item is not drop]
                    overflow.append(drop)
            if len(sentences) < room:
                sentences.append(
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
    page.sentences, page.overflow = tuple(sentences), tuple(overflow)
    return page


def recompose_page(
    composition: Composition,
    page_id: str,
    schedule_ids: Iterable[str],
    *,
    claimed: Optional[set[str]] = None,
) -> PageDraft:
    """Compose a page again for a wider schedule list, through the composer only."""
    from agetic_cdd_api.services_comparisons import ComparisonRun, required_comparisons

    wanted = list(schedule_ids)
    run = ComparisonRun(deal_id=composition.deal_id)
    run.insights = [item for group in composition.pool.values() for item in group]
    specs = required_comparisons(wanted, composition.sector_packs or None)
    page, extra = compose_page(page_id, wanted, run, composition.facts, threshold=composition.threshold, specs=specs,
                               scope=composition.scopes.get(page_id), claimed=claimed)
    composition.pages[page_id] = page
    known = {item.insight_id for item in composition.insights}
    composition.insights.extend(item for item in extra if item.insight_id not in known)
    return page


def composed_texts(page: PageDraft) -> set[str]:
    """Every sentence the composer wrote for the page."""
    return {s.text for s in ([page.title] if page.title else [])
            + [*page.alternate_titles, *page.sentences, *page.overflow]}


def page_rewrite_faults(view: Any, page: Optional[PageDraft], *, ask_label: str = "Ask") -> list[str]:
    """Sentences on a rendered page that the composer did not write and that cite no insight."""
    if page is None:
        return []
    written = composed_texts(page)
    faults = []
    if page.title is not None and view.title and view.title not in written:
        faults.append(f"title rewritten after compose: {view.title}")
    for line in view.lines:
        if not str(line).strip() or line in written or str(line) == page.partial_line:
            continue
        if (view.labels.get(line) or "") == ask_label or str(line).lower().startswith("partial page"):
            continue
        prefix = str(composer_policy().get("not_compared_prefix") or "Not compared.")
        if str(line).startswith(prefix):
            continue
        faults.append(f"sentence rewritten after compose: {line}")
    return faults


def verify_page(page: PageDraft, insights: Iterable[Insight], facts: Mapping[str, FactRow]) -> list[str]:
    """Recompute every sentence on the page and report any that no longer reproduces."""
    known = list(insights)
    faults: list[str] = []
    for item in ([page.title] if page.title else []) + [*page.alternate_titles, *page.sentences, *page.overflow]:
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
    scopes: Optional[Mapping[str, Any]] = None,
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
    out.insights = list(run.insights)
    for item in run.insights:
        out.pool.setdefault(item.schedule_id, []).append(item)
    if deal_id:
        try:
            from agetic_cdd_api.services_record_insights import generate_record_insights

            seen = {item.insight_id for item in out.insights}
            for item in generate_record_insights(deal_id, store=False):
                if item.insight_id in seen:
                    continue
                out.insights.append(item)
                out.pool.setdefault(item.schedule_id, []).append(item)
                seen.add(item.insight_id)
        except Exception as exc:  # noqa: BLE001 - a missing record must not drop comparison insights
            logger.warning("record insights for %s were not composed: %s", deal_id, exc)
    run.insights = list(out.insights)
    packs = list(dict.fromkeys(str(item) for item in (sector_packs if sector_packs is not None else sector_pack_files())))
    out.sector_packs = packs
    out.scopes = dict(scopes or {})
    claimed: set[str] = set()
    # Schedule-id pages are composed so both decks store the same insights.
    # They must not consume title claims that the real slides still need.
    placeholders = set(analysis_schedules())
    slide_pages = [page_id for page_id in wanted if page_id not in placeholders]
    for page_id, schedule_ids in wanted.items():
        specs = required_comparisons(schedule_ids, packs)
        page_claimed = None if slide_pages and page_id in placeholders else claimed
        page, extra = compose_page(page_id, schedule_ids, run, out.facts, threshold=threshold, specs=specs,
                                   scope=out.scopes.get(page_id), claimed=page_claimed)
        if page_claimed is claimed:
            _claim(page, claimed)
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


def split_legacy(lines: Iterable[str], exhibit_numbers: Iterable[float]) -> tuple[list[str], list[str]]:
    """Sentences that say something the exhibit does not, and restatements or unbound comparisons."""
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


def _note_lines(page: PageDraft) -> list[str]:
    """Speaker notes: the further insights and why comparisons could not run."""
    notes = [f"Further insight: {item.text}" for item in page.overflow]
    notes += [f"Not compared. {line}" for line in page.not_compared]
    return notes


def uncomposed_reason() -> str:
    return str(composer_policy().get("uncomposed_reason") or "no insight about this exhibit's subject and period")


def _topic_without_figures(topic: str) -> str:
    """An uncomposed title names the exhibit without reprinting its figures."""
    from agetic_cdd_api.services_figures import parse_figures

    text = str(topic or "")
    for figure in reversed(parse_figures(text)):
        text = text[: figure.start] + text[figure.end :]
    cleaned = re.sub(r"[$€£₹¥]", "", text)
    cleaned = re.sub(r"\b(changed|moved|rose|fell)\s*[+\-]\s*", " ", cleaned, flags=re.I)
    cleaned = re.sub(r"\b(from|to|is|of|were|was)\s+(?=(from|to|and|,|\.|$))", " ", cleaned, flags=re.I)
    cleaned = " ".join(cleaned.replace(" ,", ",").split()).strip(" -—,;:+")
    return cleaned or "This exhibit"


def _uncomposed_title(topic: str) -> str:
    wording = str(composer_policy().get("uncomposed_title") or "{topic}")
    return wording.replace("{topic}", _topic_without_figures(topic).rstrip("."))


def _partial_line(reason: str) -> str:
    return str(composer_policy().get("partial_line") or "Partial page, {missing}.").replace("{missing}", reason)


def _floor_lines(draft: Optional[PageDraft]) -> list[tuple[str, str]]:
    """Three labelled lines so an analysis panel is never left with a single marker."""
    labels = layout_policy().get("paragraph_labels") or {}
    kinds = [("comparison", labels.get("comparison") or "Against what"),
             ("implication", labels.get("implication") or "So what"),
             ("cause", labels.get("cause") or "Why")]
    reasons = list(draft.not_compared) if draft is not None else []
    if draft is not None:
        reasons = [item.text for item in draft.sentences] + reasons
    lines: list[tuple[str, str]] = []
    for index, reason in enumerate(reasons):
        kind, label = kinds[index % len(kinds)]
        text = str(reason).strip()
        if text and text not in {item[0] for item in lines}:
            lines.append((text, label))
        if len(lines) >= 3:
            break
    fallback = uncomposed_reason()
    pads = [
        f"{fallback}.",
        "The exhibit is on the page; a comparison for this subject is still open.",
        "The ask on this page names the document that would close the comparison.",
    ]
    for index, text in enumerate(pads):
        if len(lines) >= 3:
            break
        if text not in {item[0] for item in lines}:
            lines.append((text, kinds[index][1]))
    return lines[:3]


def mark_uncomposed_fdd(slide: Any, draft: Optional[PageDraft] = None) -> Any:
    """An analysis slide no composed insight fits keeps no drafted narrative."""
    reason = uncomposed_reason()
    topic = (slide.table.title if slide.table is not None and slide.table.title else slide.headline) or slide.slide_id
    line = _partial_line(reason)
    floor = _floor_lines(draft)
    notes = [*slide.notes, *(f"Not carried to the page (no insight behind it): {x}" for x in [slide.headline, *slide.observations] if x)]
    observations = [text for text, _label in floor] + [line]
    meta = {text: {"label": label, "rank": index} for index, (text, label) in enumerate(floor)}
    meta[line] = {"pin": True}
    return slide.model_copy(update={
        "headline": _uncomposed_title(topic),
        "observations": observations,
        "observation_meta": meta,
        "notes": list(dict.fromkeys(notes)),
        "partial_reason": reason,
        "narrative_insight_ids": [],
        "narrative_fact_ids": [],
        "composed_templates": [],
        "insight_bind_faults": [],
    })


def mark_uncomposed_cdd(page_id: str, payload: dict[str, Any], draft: Optional[PageDraft] = None) -> None:
    """An analysis CDD slide no composed insight fits keeps no drafted narrative."""
    from agetic_cdd_api.services_deck_pages import cdd_slots

    reason = uncomposed_reason()
    title = payload.get("title") or {}
    title_text = str(title.get("text") if isinstance(title, dict) else title or "")
    slots = cdd_slots(page_id)
    from agetic_cdd_api.services_deck_pages import cdd_slide_map

    spec = cdd_slide_map().get(str(page_id).partition("__")[0]) or {}
    topic = str(spec.get("blueprint_title") or "") or next(
        (str(shape.get("title") or "") for name, shape in (payload.get("elements") or {}).items()
         if isinstance(shape, dict) and shape.get("type") in {"chart", "table"} and shape.get("title")
         and (not slots or name in slots)),
        "",
    ) or title_text or page_id
    payload["title"] = {"text": _uncomposed_title(topic), "refs": [], "kind": "calc", "insight_ids": []}
    elements = {}
    for name, element in (payload.get("elements") or {}).items():
        if not isinstance(element, dict) or (slots and name not in slots):
            continue
        if element.get("type") == "bullets":
            element = {**element, "items": []}
        elif element.get("type") == "text" and name in {"takeaway", "ask"}:
            continue
        elements[name] = element
    line = _partial_line(reason)
    floor = [
        {"text": text, "refs": [], "kind": "gap", "label": label, "rank": index}
        for index, (text, label) in enumerate(_floor_lines(draft))
    ]
    panel = next((name for name, kind in slots.items() if kind == "bullets"), None) or \
        next((name for name, element in elements.items() if element.get("type") == "bullets"), None)
    if panel:
        elements[panel] = {"type": "bullets", "items": [*floor, {"text": line, "refs": [], "kind": "gap", "pin": True}]}
    elif "takeaway" in slots:
        elements["takeaway"] = {"type": "text", "text": line, "refs": [], "kind": "gap", "pin": True}
    else:
        payload["notes"] = "\n".join([str(payload.get("notes") or ""), line]).strip()
    payload["elements"] = elements
    payload["partial_reason"] = reason
    payload.pop("review_passed", None)


# ------------------------------------------------------------------ FDD deck


def page_has_insight(page: Optional[PageDraft]) -> bool:
    """True when the composer wrote a title or a panel sentence for the page."""
    return page is not None and (page.title is not None or bool(page.sentences))


def apply_to_fdd_slides(slides: Iterable[Any], composition: Composition) -> list[Any]:
    """Write composed titles and observations onto the FDD slides that have a schedule."""
    done: set[str] = set()
    out: list[Any] = []
    for slide in slides:
        page = composition.pages.get(str(slide.slide_id))
        if not page_has_insight(page) or slide.slide_id in done or slide.completeness_state == "blocked":
            out.append(slide)
            continue
        done.add(slide.slide_id)
        marker = [page.partial_line] if page.partial_line else []
        observations = [s.text for s in page.sentences] + marker
        room = int(composer_policy().get("max_page_lines") or 6) - len(observations)
        prefix = str(composer_policy().get("not_compared_prefix") or "Not compared.")
        gap_label = str((layout_policy().get("paragraph_labels") or {}).get("comparison") or "Against what")
        gap_lines: list[str] = []
        for line in page.not_compared:
            if room <= 0:
                break
            text = f"{prefix} {line}"
            observations.append(text)
            gap_lines.append(text)
            room -= 1
        title = page.title
        sentences = ([title] if title else []) + list(page.sentences)
        alternates = [item.text for item in page.alternate_titles if item.text]
        fact_ids = list(dict.fromkeys(f for s in sentences for f in s.fact_ids))
        insight_ids = list(dict.fromkeys(i for s in sentences for i in s.insight_ids))
        notes = list(slide.notes or [])
        notes += [line for line in _note_lines(page) if line not in notes]
        # Drafted lines are not carried: an analysis panel holds composed sentences only.
        notes += [f"Replaced by composed analysis: {line}" for line in slide.observations if line not in notes]
        meta = {s.text: {"label": s.label, "rank": s.rank, "insight_ids": list(s.insight_ids)} for s in page.sentences}
        meta.update({line: {"pin": True} for line in marker})
        meta.update({line: {"label": gap_label, "pin": False, "kind": "gap"} for line in gap_lines})
        updates: dict[str, Any] = {
            "observations": observations,
            "observation_meta": meta,
            "notes": notes,
            "composed_templates": [s.template for s in sentences],
            "dropped_observations": list(slide.observations),
            "partial_reason": page.partial_reason,
            "narrative_insight_ids": insight_ids,
            "narrative_fact_ids": fact_ids,
            "figure_ids": list(dict.fromkeys([*(slide.figure_ids or []), *fact_ids])),
            "insight_bind_faults": [],
            "schedule_ids": list(page.schedule_ids),
            "alternate_headlines": alternates,
        }
        if title:
            updates["headline"] = title.text
        out.append(slide.model_copy(update=updates))
    return out


def compose_fdd_slides(slides: list[Any], *, deal_key: str, composition: Optional[Composition] = None) -> list[Any]:
    """Compose the FDD analysis slides from the databook; unchanged when the deal has none."""
    composition = composition or _compose_for_deck(deal_key, "FDD", slides=slides)
    return apply_to_fdd_slides(slides, composition) if composition.facts else list(slides)


_LAST_COMPOSITION: dict[tuple[str, str], Composition] = {}


def last_composition(deal_key: str, deck: str) -> Optional[Composition]:
    """The composition from the latest deck build, so review scores the same insights."""
    found = _LAST_COMPOSITION.get((str(deal_key or ""), deck))
    if found is not None:
        return found
    return load_stored_composition(deal_key, deck)


def _composition_path(deal_key: str, deck: str) -> Optional[Any]:
    from pathlib import Path

    from agetic_cdd_api.services_deals import deals_root

    slug = str(deal_key or "").strip()
    kind = str(deck or "").strip().upper()
    if not slug or kind not in {"CDD", "FDD"}:
        return None
    return deals_root() / slug / "outputs" / f"{kind.lower()}_composition.json"


def _scope_as_dict(scope: Any) -> dict[str, Any]:
    if scope is None:
        return {}
    if isinstance(scope, Mapping):
        return dict(scope)
    periods = []
    for item in getattr(scope, "periods", None) or []:
        periods.append({"kind": getattr(item, "kind", ""), "year": getattr(item, "year", 0), "month": getattr(item, "month", 0)})
    return {
        "subjects": sorted(getattr(scope, "subjects", None) or []),
        "periods": periods,
        "concepts": sorted(getattr(scope, "concepts", None) or []),
        "numbers": list(getattr(scope, "numbers", None) or []),
    }


def _scope_from_dict(payload: Mapping[str, Any] | None) -> Any:
    from agetic_cdd_api.services_exhibit_bind import ExhibitScope, Period

    data = dict(payload or {})
    return ExhibitScope(
        subjects=set(data.get("subjects") or []),
        periods={Period(str(item.get("kind") or ""), int(item.get("year") or 0), int(item.get("month") or 0))
                 for item in data.get("periods") or [] if isinstance(item, Mapping)},
        concepts=set(data.get("concepts") or []),
        numbers=[float(item) for item in data.get("numbers") or []],
    )


def _sentence_from_dict(payload: Mapping[str, Any] | None) -> Optional[Sentence]:
    if not payload:
        return None
    return Sentence(
        question=str(payload.get("question") or ""),
        kind=str(payload.get("kind") or ""),
        template=str(payload.get("template") or ""),
        text=str(payload.get("text") or ""),
        insight_ids=list(payload.get("insight_ids") or []),
        fact_ids=list(payload.get("fact_ids") or []),
        comparison_id=str(payload.get("comparison_id") or ""),
        recipe_id=str(payload.get("recipe_id") or ""),
        label=str(payload.get("label") or ""),
        rank=int(payload.get("rank") or 0),
    )


def dump_composition(composition: Composition) -> dict[str, Any]:
    """A JSON-ready copy of the generate-time composition."""
    from agetic_cdd_api.services_insights import Insight

    pages = {}
    for page_id, page in composition.pages.items():
        pages[page_id] = {
            "page_id": page.page_id,
            "schedule_ids": list(page.schedule_ids),
            "title": asdict(page.title) if page.title is not None else None,
            "alternate_titles": [asdict(item) for item in page.alternate_titles],
            "sentences": [asdict(item) for item in page.sentences],
            "overflow": [asdict(item) for item in page.overflow],
            "partial_line": page.partial_line,
            "partial_reason": page.partial_reason,
            "not_compared": list(page.not_compared),
        }
    return {
        "deal_id": composition.deal_id,
        "threshold": composition.threshold,
        "sector_packs": list(composition.sector_packs),
        "facts": composition.facts,
        "insights": [item.model_dump() if isinstance(item, Insight) else item for item in composition.insights],
        "pool": {
            schedule: [item.model_dump() if isinstance(item, Insight) else item for item in items]
            for schedule, items in composition.pool.items()
        },
        "pages": pages,
        "scopes": {page_id: _scope_as_dict(scope) for page_id, scope in composition.scopes.items()},
    }


def composition_from_dict(payload: Mapping[str, Any]) -> Composition:
    from agetic_cdd_api.services_insights import Insight

    pages = {}
    for page_id, raw in dict(payload.get("pages") or {}).items():
        if not isinstance(raw, Mapping):
            continue
        pages[str(page_id)] = PageDraft(
            page_id=str(raw.get("page_id") or page_id),
            schedule_ids=list(raw.get("schedule_ids") or []),
            title=_sentence_from_dict(raw.get("title") if isinstance(raw.get("title"), Mapping) else None),
            alternate_titles=tuple(
                item for item in (_sentence_from_dict(row) for row in raw.get("alternate_titles") or [] if isinstance(row, Mapping))
                if item is not None
            ),
            sentences=tuple(
                item for item in (_sentence_from_dict(row) for row in raw.get("sentences") or [] if isinstance(row, Mapping))
                if item is not None
            ),
            overflow=tuple(
                item for item in (_sentence_from_dict(row) for row in raw.get("overflow") or [] if isinstance(row, Mapping))
                if item is not None
            ),
            partial_line=str(raw.get("partial_line") or ""),
            partial_reason=str(raw.get("partial_reason") or ""),
            not_compared=list(raw.get("not_compared") or []),
        )
    insights = [Insight.model_validate(item) for item in payload.get("insights") or [] if isinstance(item, Mapping)]
    pool = {
        str(schedule): [Insight.model_validate(item) for item in items if isinstance(item, Mapping)]
        for schedule, items in dict(payload.get("pool") or {}).items()
    }
    return Composition(
        deal_id=str(payload.get("deal_id") or ""),
        pages=pages,
        insights=insights,
        facts={str(key): dict(value) for key, value in dict(payload.get("facts") or {}).items() if isinstance(value, Mapping)},
        threshold=payload.get("threshold"),
        pool=pool,
        scopes={str(page_id): _scope_from_dict(scope) for page_id, scope in dict(payload.get("scopes") or {}).items()},
        sector_packs=list(payload.get("sector_packs") or []),
    )


def store_composition(deal_key: str, deck: str, composition: Optional[Composition]) -> None:
    """Write the generate-time composition beside the deal so a later inspect can reuse it."""
    import json

    if composition is None or not composition.facts:
        return
    path = _composition_path(deal_key, deck)
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(dump_composition(composition), ensure_ascii=False, default=str), encoding="utf-8")
        _LAST_COMPOSITION[(str(deal_key or ""), str(deck or "").upper())] = composition
    except OSError as exc:
        logger.warning("composition for %s %s was not stored: %s", deal_key, deck, exc)


def load_stored_composition(deal_key: str, deck: str) -> Optional[Composition]:
    import json

    path = _composition_path(deal_key, deck)
    if path is None or not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, Mapping) or not payload.get("pages"):
        return None
    composition = composition_from_dict(payload)
    _LAST_COMPOSITION[(str(deal_key or ""), str(deck or "").upper())] = composition
    return composition


def _compose_for_deck(
    deal_key: str,
    deck: str,
    *,
    built: Optional[Iterable[str]] = None,
    scopes: Optional[Mapping[str, Any]] = None,
) -> Composition:
    from agetic_cdd_api.services_published_pages import _deal_id

    deal_id = _deal_id(deal_key) or str(deal_key or "").strip()
    if not deal_id:
        return Composition(deal_id="")
    from agetic_cdd_api.services_deck_pages import assign_schedules, primary_pages

    if built is None:
        deck_pages = primary_pages(deck)
    else:
        from agetic_cdd_api.services_comparisons import comparison_facts, run_comparisons, with_annual_rollups

        rows = with_annual_rollups(comparison_facts(deal_id))
        run = run_comparisons(deal_id, rows, sector_packs=list(sector_pack_files()))
        facts = {str(row["fact_id"]): row for row in rows}
        from agetic_cdd_api.services_deck_pages import compose_order

        deck_pages = compose_order(
            deck, assign_schedules(deck, built, scopes=scopes, insights=run.insights, facts=facts),
        )
    # Every schedule is composed as well, so both decks store the same set of
    # insights and building one does not delete what the other one cites.
    every = {schedule: [schedule] for schedule in analysis_schedules()}
    composition = compose_deal(deal_id, pages={**every, **deck_pages}, scopes=scopes)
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

    from agetic_cdd_api.services_deck_pages import cdd_slots

    # Page ids start with the slide number, so this is the order of the deck.
    for page_id, page in sorted(composition.pages.items()):
        payload = slides.get(page_id)
        target = payload[0] if isinstance(payload, list) and payload else payload
        if not isinstance(target, dict) or not page_has_insight(page):
            report["no_page"].extend(page.schedule_ids)
            continue
        elements = target.setdefault("elements", {})
        slots = cdd_slots(page_id)
        def drawn(name: str) -> bool:
            return not slots or name in slots

        # Only a panel the template draws is written; sentences with no drawn panel go to the notes.
        bullets = next((n for n, kind in slots.items() if kind == "bullets"), None) or next(
            (n for n, e in elements.items() if drawn(n) and isinstance(e, dict) and e.get("type") == "bullets"), None)
        takeaway = "takeaway" if drawn("takeaway") and (slots or isinstance(elements.get("takeaway"), dict)) else None
        dropped = [
            str(item.get("text") if isinstance(item, dict) else item)
            for n, e in elements.items() if isinstance(e, dict) and e.get("type") == "bullets"
            for item in e.get("items") or []
        ]
        unplaced = list(page.sentences)

        def bound(sentence: Sentence) -> dict[str, Any]:
            return {
                "text": sentence.text, "refs": refs(sentence), "kind": "calc", "insight_ids": list(sentence.insight_ids),
                "label": sentence.label, "rank": sentence.rank,
            }

        for name, element in list(elements.items()):
            if isinstance(element, dict) and element.get("type") == "bullets":
                elements[name] = {**element, "items": []}
        if bullets:
            elements.setdefault(bullets, {"type": "bullets", "items": []})
            marker = [{"text": page.partial_line, "refs": [book.ensure_run()] if book else [], "kind": "gap", "pin": True}] if page.partial_line else []
            extra = []
            room = int(policy.get("max_page_lines") or 6) - len(page.sentences) - len(marker)
            prefix = str(policy.get("not_compared_prefix") or "Not compared.")
            gap_label = str((layout_policy().get("paragraph_labels") or {}).get("comparison") or "Against what")
            for line in page.not_compared:
                if room <= 0:
                    break
                extra.append({
                    "text": f"{prefix} {line}",
                    "refs": [book.ensure_run()] if book else [],
                    "kind": "gap",
                    "label": gap_label,
                    "pin": False,
                })
                room -= 1
            elements[bullets]["items"] = [bound(s) for s in page.sentences] + marker + extra
            if page.sentences:
                target.setdefault("heads", {})[f"{bullets}_head"] = str(policy.get("panel_head") or "")
            unplaced = []
            # Drafted takeaways are notes once the template draws a reasoning panel.
            for alias in ("takeaway", "ask"):
                leftover = elements.get(alias)
                if slots and alias not in slots and isinstance(leftover, dict) and leftover.get("text"):
                    notes_pre = list(target.get("notes") or []) if isinstance(target.get("notes"), list) else [str(target.get("notes") or "")]
                    moved = f"Replaced by composed analysis: {leftover['text']}"
                    if moved not in notes_pre:
                        target["notes"] = "\n".join([*notes_pre, moved]).strip()
                    elements.pop(alias, None)
        elif takeaway and page.sentences:
            lead = next((s for s in page.sentences if s.question == "so_what"), page.sentences[0])
            elements[takeaway] = {"type": "text", **{k: v for k, v in bound(lead).items() if k not in {"label", "rank"}}}
            unplaced = [s for s in page.sentences if s is not lead]
        title = page.title
        if title:
            target["title"] = bound(title)
            target["alternate_titles"] = [bound(item) for item in page.alternate_titles]
        notes = [f"Insight: {s.text}" for s in unplaced] + _note_lines(page)
        notes += [f"Replaced by composed analysis: {d}" for d in dropped if d]
        if page.partial_line and not bullets:
            notes.append(page.partial_line)
        if notes:
            target["notes"] = "\n".join([str(target.get("notes") or ""), *notes]).strip()
        target["schedule_ids"] = list(page.schedule_ids)
        report["pages"][page_id] = {
            "schedule_ids": page.schedule_ids,
            "partial_reason": page.partial_reason,
            "title": title.text if title else "",
            "dropped": dropped,
        }
    return report


def _floor_needed(lines: Iterable[str]) -> int:
    shown = [str(line) for line in lines if str(line).strip() and not str(line).lower().startswith("partial page")]
    return max(0, int(layout_policy().get("min_paragraphs") or 3) - len(shown))


def _not_compared_lines(page: Optional[PageDraft]) -> list[str]:
    prefix = str(composer_policy().get("not_compared_prefix") or "Not compared.")
    if page is None:
        return []
    return [f"{prefix} {line}" for line in page.not_compared if str(line).strip()]


def pad_cdd_panels(slides: dict[str, Any], composition: Optional[Composition] = None) -> dict[str, Any]:
    """Keep at least three labelled paragraphs on an analysis panel after review."""
    from agetic_cdd_api.services_deck_pages import ANALYSIS, cdd_page, cdd_slide_class, cdd_slots

    pages = composition.pages if composition is not None else {}
    for page_id, payload in list(slides.items()):
        target = cdd_page(slides, page_id)
        if target is None or cdd_slide_class(page_id) != ANALYSIS:
            continue
        slots = cdd_slots(page_id)
        panel = next((name for name, kind in slots.items() if kind == "bullets"), None)
        if not panel:
            continue
        elements = target.setdefault("elements", {})
        items = list((elements.get(panel) or {}).get("items") or [])
        texts = [str(item.get("text") if isinstance(item, dict) else item) for item in items]
        need = _floor_needed(texts)
        if need <= 0:
            continue
        draft = pages.get(page_id)
        extras = [line for line in _not_compared_lines(draft) if line not in texts]
        extras += [text for text, _label in _floor_lines(draft) if text not in texts and text not in extras]
        labels = layout_policy().get("paragraph_labels") or {}
        for line in extras:
            if need <= 0:
                break
            items.append({
                "text": line,
                "refs": [],
                "kind": "gap",
                "label": labels.get("comparison") or "Against what",
                "pin": False,
            })
            texts.append(line)
            need -= 1
        elements[panel] = {"type": "bullets", "items": items}
        slides[page_id] = payload if isinstance(payload, list) else target
    return slides


def pad_fdd_panels(slides: list[Any], composition: Optional[Composition] = None) -> list[Any]:
    """Keep at least three labelled paragraphs on an FDD analysis slide after review."""
    from agetic_cdd_api.services_deck_pages import ANALYSIS, fdd_slide_class

    pages = composition.pages if composition is not None else {}
    out = []
    for slide in slides:
        if fdd_slide_class(slide) != ANALYSIS:
            out.append(slide)
            continue
        observations = list(slide.observations or [])
        need = _floor_needed(observations)
        if need <= 0:
            out.append(slide)
            continue
        draft = pages.get(str(slide.slide_id))
        extras = [line for line in _not_compared_lines(draft) if line not in observations]
        extras += [text for text, _label in _floor_lines(draft) if text not in observations and text not in extras]
        meta = dict(slide.observation_meta or {})
        labels = layout_policy().get("paragraph_labels") or {}
        for line in extras:
            if need <= 0:
                break
            observations.append(line)
            meta[line] = {"label": labels.get("comparison") or "Against what", "pin": False, "kind": "gap"}
            need -= 1
        out.append(slide.model_copy(update={"observations": observations, "observation_meta": meta}))
    return out


def compose_cdd_pages(slides: dict[str, Any], *, deal_key: str, book: Any = None,
                      composition: Optional[Composition] = None) -> dict[str, Any]:
    """Compose the CDD analysis pages from the databook; unchanged when the deal has none."""
    composition = composition or _compose_for_deck(deal_key, "CDD", built=slides)
    return apply_to_cdd_pages(slides, composition, book) if composition.facts else {}
