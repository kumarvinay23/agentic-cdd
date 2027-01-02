"""A required concept is a gap only after the databook and the data room are searched.

A concept already stored as a databook fact is present. A derived concept is
present when its inputs are present. Otherwise the room is searched by the
concept's synonyms and by the document types that can evidence it, including
pointer notes. Only a search that finds nothing may report a gap.
"""

from __future__ import annotations

import re
from typing import Any

from agetic_cdd_api.services_ontology import load_ontology


def concept_index() -> dict[str, dict[str, Any]]:
    return {str(item["id"]): item for item in load_ontology().b.get("concepts") or [] if item.get("id")}


def schedule_index() -> dict[str, dict[str, Any]]:
    return {str(item["id"]): item for item in load_ontology().b.get("schedules") or [] if item.get("id")}


def concepts_in_databook(facts: list[dict[str, Any]]) -> set[str]:
    """Concept ids that have a stored value."""
    present = {
        str(row.get("concept_id") or "")
        for row in facts
        if row.get("concept_id") and row.get("value") is not None
    }
    present.discard("")
    return present | _derived_present(present)


def schedule_concepts_ready(schedule_id: str, facts: list[dict[str, Any]]) -> bool:
    """True when every required concept of the schedule is in the databook."""
    schedule = schedule_index().get(schedule_id) or {}
    required = [str(item) for item in schedule.get("required_concepts") or [] if item]
    if not required:
        return False
    present = concepts_in_databook(facts)
    return all(concept in present for concept in required)


def search_concept(
    concept_id: str,
    *,
    documents: list[dict[str, Any]],
    texts: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Search the room for one concept. ``found`` is true only when a document yields it."""
    concept = concept_index().get(concept_id) or {}
    synonyms = [str(item).lower() for item in concept.get("synonyms") or [] if str(item).strip()]
    label = str(concept.get("label") or concept_id).lower()
    if label and label not in synonyms:
        synonyms.append(label)
    evidence = {str(item) for item in concept.get("evidence_doc_types") or []}
    searches = list(synonyms[:4]) or [concept_id]
    texts = texts or {}
    hits: list[str] = []
    for row in documents:
        doc_type = str(row.get("doc_type") or "")
        name = str(row.get("file_name") or "")
        blob = (texts.get(name) or "").lower()
        # The room search covers every document. Evidence types rank the search; they do not hide a file.
        if any(phrase and phrase in blob for phrase in synonyms):
            hits.append(name)
        elif doc_type in evidence and str(row.get("status") or "") in {"READ", "PARTIAL"} and int(row.get("facts_count") or 0) > 0:
            hits.append(name)
    # A pointer is followed by searching the documents it names.
    if not hits:
        for row in documents:
            if str(row.get("doc_type") or "") != "POINTER_NOTE":
                continue
            pointer = (texts.get(str(row.get("file_name") or "")) or "").lower()
            if not pointer:
                continue
            for other in documents:
                other_name = str(other.get("file_name") or "")
                if other_name and other_name.lower() in pointer:
                    blob = (texts.get(other_name) or "").lower()
                    if any(phrase and phrase in blob for phrase in synonyms):
                        hits.append(other_name)
    return {
        "concept_id": concept_id,
        "found": bool(hits),
        "hits": hits,
        "searches": searches,
    }


def gap_allowed(
    concept_id: str,
    *,
    facts: list[dict[str, Any]],
    documents: list[dict[str, Any]],
    texts: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Whether a gap may be reported, and the searches that were run."""
    if concept_id in concepts_in_databook(facts):
        return {"gap": False, "reason": "databook", "searches": []}
    search = search_concept(concept_id, documents=documents, texts=texts)
    if search["found"]:
        return {"gap": False, "reason": "data_room", "searches": search["searches"], "hits": search["hits"]}
    return {"gap": True, "reason": "not_found", "searches": search["searches"]}


def false_gap_rate(reported: list[str], present: set[str]) -> float:
    """Share of reported gap concepts that the answer key says are present."""
    if not reported:
        return 0.0
    wrong = sum(1 for concept in reported if concept in present)
    return wrong / len(reported)


def reported_gap_concepts(deal_id: str) -> list[str]:
    """Concepts the publisher reports as gaps after the databook and the room are searched."""
    from agetic_cdd_api.services_publisher import publish

    reported: list[str] = []
    for gap in publish(deal_id).get("gaps") or []:
        issue = str((gap.get("fields") or {}).get("issue") or "")
        concept = issue.split(" is required", 1)[0].strip()
        if concept:
            reported.append(concept)
    return reported


def measure_false_gap_rate(deal_id: str, present: set[str]) -> dict[str, Any]:
    reported = reported_gap_concepts(deal_id)
    wrong = [concept for concept in reported if concept in present]
    return {
        "reported": reported,
        "false": wrong,
        "rate": false_gap_rate(reported, present),
    }


def _derived_present(present: set[str]) -> set[str]:
    """A derived concept counts as present when every input concept is present."""
    extra: set[str] = set()
    calculations = load_ontology().b.get("calculations") or []
    by_target = {str(item.get("target") or item.get("id") or ""): item for item in calculations if isinstance(item, dict)}
    concept_token = re.compile(r"[a-z]+\.[a-z0-9_.]+")
    for concept_id, calc in by_target.items():
        concept_id = concept_id.split("[", 1)[0]
        if not concept_id.startswith("drv.") or concept_id in present:
            continue
        inputs = [str(item) for item in calc.get("inputs") or calc.get("concepts") or [] if item]
        if not inputs:
            inputs = [token.split("[", 1)[0] for token in concept_token.findall(str(calc.get("expr") or ""))]
        if inputs and all(item in present or item in extra for item in inputs):
            extra.add(concept_id)
    # Common derived margins are present when their statement inputs are.
    pairs = {
        "drv.gross_margin_pct": ("fin.pl.gross_profit", "fin.pl.revenue"),
        "drv.ebitda_margin_pct": ("fin.pl.ebitda", "fin.pl.revenue"),
        "drv.revenue_growth_pct": ("fin.pl.revenue",),
        "drv.revenue_cagr": ("fin.pl.revenue",),
        "drv.opex_pct_revenue": ("fin.pl.opex", "fin.pl.revenue"),
        "drv.financial_debt": ("fin.bs.borrowings_non_current", "debt.balance"),
        "drv.net_financial_debt": ("fin.bs.cash", "fin.bs.borrowings_non_current"),
        "drv.current_ratio": ("fin.bs.current_assets", "fin.bs.current_liabilities"),
    }
    for concept_id, inputs in pairs.items():
        if concept_id in present:
            continue
        if concept_id == "drv.financial_debt":
            if any(item in present for item in inputs):
                extra.add(concept_id)
            continue
        if all(item in present for item in inputs):
            extra.add(concept_id)
    return extra
