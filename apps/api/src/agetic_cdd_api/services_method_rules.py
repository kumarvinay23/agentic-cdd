"""Method rules kept apart from analysis.

Every ontology rule carries display text and a place: footer, slide notes or
glossary. A method sentence found in an observation slot is taken out and its
rule fires instead; the rule's display text then appears once in its place.
Rule wording and the sentence patterns live in the ontology, not here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Iterable, Optional

from agetic_cdd_api.services_ontology import load_ontology

_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])")
_RULE_TAG = re.compile(r"\[(M-\d+)\]")


@dataclass(frozen=True)
class RuleDisplay:
    rule_id: str
    text: str
    place: str
    term: str = ""


@dataclass
class Placement:
    fired: list[str] = field(default_factory=list)
    footer: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    glossary: list[tuple[str, str]] = field(default_factory=list)


def method_policy() -> dict[str, Any]:
    return dict(load_ontology().b.get("method_rule_policy") or {})


def rule_display(rule_id: str) -> Optional[RuleDisplay]:
    rule = load_ontology().rules.get(rule_id)
    if not rule:
        return None
    display = rule.get("display") or {}
    places = method_policy().get("places") or ["footer", "notes", "glossary"]
    place = str(display.get("place") or "notes")
    return RuleDisplay(
        rule_id=rule_id,
        text=str(display.get("text") or rule.get("description") or rule_id),
        place=place if place in places else "notes",
        term=str(display.get("term") or ""),
    )


@lru_cache(maxsize=1)
def _patterns() -> tuple[tuple[str, re.Pattern[str]], ...]:
    compiled: list[tuple[str, re.Pattern[str]]] = []
    for rule in load_ontology().b.get("rules") or []:
        for pattern in rule.get("matches") or []:
            compiled.append((str(rule["id"]), re.compile(pattern, re.I)))
    return tuple(compiled)


def match_method_rule(sentence: str) -> Optional[str]:
    """The method rule a sentence states, if any."""
    text = " ".join(str(sentence or "").split())
    if not text:
        return None
    tagged = _RULE_TAG.search(text)
    if tagged and rule_display(tagged.group(1)) is not None:
        return tagged.group(1)
    if method_policy().get("skip_sentences_with_figures") and re.search(r"\d", text):
        return None
    return next((rule_id for rule_id, pattern in _patterns() if pattern.search(text)), None)


def split_sentences(text: str) -> list[str]:
    return [part for part in _SENTENCE_END.split(" ".join(str(text or "").split())) if part]


def strip_method_sentences(text: str) -> tuple[str, list[str]]:
    """Remove method sentences from a text; return the rest and the rules that fired."""
    fired: list[str] = []
    kept: list[str] = []
    for sentence in split_sentences(text):
        rule_id = match_method_rule(sentence)
        if rule_id:
            fired.append(rule_id)
        else:
            kept.append(sentence)
    if not fired:
        return text, []
    return " ".join(kept), fired


def placement_for(rule_ids: Iterable[str]) -> Placement:
    """Each fired rule once, in its place."""
    placement = Placement()
    for rule_id in dict.fromkeys(rule_ids):
        display = rule_display(rule_id)
        if display is None:
            continue
        placement.fired.append(rule_id)
        if display.place == "footer":
            placement.footer.append(display.text)
        elif display.place == "glossary":
            placement.glossary.append((display.term or rule_id, display.text))
        else:
            placement.notes.append(f"{rule_id}: {display.text}")
    return placement


def method_sentences(texts: Iterable[str]) -> list[tuple[str, str]]:
    """(rule_id, sentence) for every method sentence still in the given texts."""
    found: list[tuple[str, str]] = []
    for text in texts:
        for sentence in split_sentences(text):
            rule_id = match_method_rule(sentence)
            if rule_id:
                found.append((rule_id, sentence))
    return found


# ------------------------------------------------------------------ CDD content pages


def place_cdd_pages(slides: dict[str, Any], *, exempt_pages: Iterable[str] = ()) -> list[str]:
    """Take method sentences out of every CDD observation slot and fire their rules.

    Each page gets ``rules_fired``, ``method_footer`` and ``method_notes``.
    Returns every fired rule id in the deck, in first-fired order.
    """
    exempt = set(exempt_pages)
    deck: list[str] = []
    for sid, payload in slides.items():
        if sid in exempt:
            continue
        for page in payload if isinstance(payload, list) else [payload]:
            if isinstance(page, dict):
                deck.extend(_place_cdd_page(page))
    return list(dict.fromkeys(deck))


def cdd_observation_texts(page: dict[str, Any]) -> list[str]:
    slots = set((method_policy().get("observation_slots") or {}).get("CDD") or [])
    texts: list[str] = []
    for key in ("title", "subtitle"):
        block = page.get(key)
        if key in slots and isinstance(block, dict):
            texts.append(str(block.get("text") or ""))
    for element in (page.get("elements") or {}).values():
        if not isinstance(element, dict) or element.get("type") not in slots:
            continue
        if element.get("type") == "text":
            texts.append(str(element.get("text") or ""))
        else:
            texts.extend(str(item.get("text") if isinstance(item, dict) else item) for item in element.get("items") or [])
    return texts


def _place_cdd_page(page: dict[str, Any]) -> list[str]:
    slots = set((method_policy().get("observation_slots") or {}).get("CDD") or [])
    fired: list[str] = []
    for key in ("title", "subtitle"):
        block = page.get(key)
        if key not in slots or not isinstance(block, dict):
            continue
        kept, rules = strip_method_sentences(str(block.get("text") or ""))
        if rules and (kept or key != "title"):
            block["text"] = kept
            fired.extend(rules)
    for element in (page.get("elements") or {}).values():
        if not isinstance(element, dict) or element.get("type") not in slots:
            continue
        if element.get("type") == "text":
            kept, rules = strip_method_sentences(str(element.get("text") or ""))
            if rules:
                element["text"] = kept
                fired.extend(rules)
        else:
            items = []
            for item in element.get("items") or []:
                text = str(item.get("text") if isinstance(item, dict) else item)
                kept, rules = strip_method_sentences(text)
                fired.extend(rules)
                if rules and not kept:
                    continue
                if rules and isinstance(item, dict):
                    item = {**item, "text": kept}
                elif rules:
                    item = kept
                items.append(item)
            element["items"] = items
    if fired:
        placement = placement_for([*page.get("rules_fired", []), *fired])
        page["rules_fired"] = placement.fired
        page["method_footer"] = placement.footer
        page["method_notes"] = placement.notes
    return fired


def cdd_glossary_rows(fired: Iterable[str]) -> list[tuple[str, str]]:
    return placement_for(fired).glossary


# ------------------------------------------------------------------ FDD slides


def place_fdd_slides(slides: Iterable[Any], *, fired_by_slide: Optional[dict[str, list[str]]] = None) -> list[Any]:
    """Take method sentences out of FDD headlines and observations and fire their rules.

    Footer rules go to ``method_footer`` (printed with the source line), notes
    rules to the slide notes, and glossary rules to the glossary slide (or the
    notes when the deck has none).
    """
    policy = method_policy()
    exempt = set(policy.get("exempt_fdd_layouts") or [])
    extra = fired_by_slide or {}
    staged: list[tuple[Any, dict[str, Any], Placement]] = []
    glossary_rows: list[tuple[str, str]] = []
    for slide in slides:
        fired = list(extra.get(str(slide.slide_id), []))
        updates: dict[str, Any] = {}
        if str(slide.layout) not in exempt:
            headline, rules = strip_method_sentences(slide.headline or "")
            if rules and headline:
                updates["headline"] = headline
                fired.extend(rules)
            subtitle = str(getattr(slide, "subtitle", "") or "")
            if subtitle:
                kept, rules = strip_method_sentences(subtitle)
                if rules:
                    updates["subtitle"] = kept
                    fired.extend(rules)
            observations: list[str] = []
            changed = False
            for line in slide.observations or []:
                kept, rules = strip_method_sentences(line)
                if rules:
                    changed = True
                    fired.extend(rules)
                if kept:
                    observations.append(kept)
            if changed:
                updates["observations"] = observations
            footnotes: list[str] = []
            notes_changed = False
            for line in getattr(slide, "footnotes", None) or []:
                kept, rules = strip_method_sentences(line)
                if rules:
                    notes_changed = True
                    fired.extend(rules)
                if kept:
                    footnotes.append(kept)
            if notes_changed:
                updates["footnotes"] = footnotes
        placement = placement_for([*(getattr(slide, "rules_fired", None) or []), *fired])
        glossary_rows.extend(placement.glossary)
        staged.append((slide, updates, placement))

    glossary_index = next(
        (i for i, (slide, _u, _p) in enumerate(staged) if str(slide.layout) == "glossary" and slide.table is not None),
        None,
    )
    out: list[Any] = []
    for index, (slide, updates, placement) in enumerate(staged):
        if placement.fired:
            updates["rules_fired"] = placement.fired
            updates["method_footer"] = placement.footer
            notes = list(slide.notes or [])
            notes.extend(text for text in placement.notes if text not in notes)
            if glossary_index is None:
                notes.extend(f"{term}: {text}" for term, text in placement.glossary if f"{term}: {text}" not in notes)
            updates["notes"] = notes
        if index == glossary_index and glossary_rows:
            rows = [list(row) for row in slide.table.rows]
            terms = {str(row[0]).strip().lower() for row in rows if row}
            for term, text in dict.fromkeys(glossary_rows):
                if term.strip().lower() not in terms:
                    rows.append([term, text])
                    terms.add(term.strip().lower())
            updates["table"] = slide.table.model_copy(update={"rows": rows})
        out.append(slide.model_copy(update=updates) if updates else slide)
    return out
