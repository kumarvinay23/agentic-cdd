"""Publish schedule tabs from the databook view.

A cell is written only when it carries a fact id and a source cell. A required
concept with no such cell is a GOV-05 gap. The file-backed databook is left
in place.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from agetic_cdd_api.services_ontology import load_ontology, stamp
from agetic_cdd_api.services_rule_checker import open_flags

logger = logging.getLogger(__name__)

_GAP = "GOV-05"


def publish(deal_id: str) -> dict[str, Any]:
    """Build one tab per schedule that has a sourced fact. Record the gaps."""
    onto = load_ontology()
    blocked = _blocked(deal_id)
    tabs: dict[str, list[dict[str, Any]]] = {}
    covered: set[tuple[str, str]] = set()
    for row in _view_rows(deal_id):
        cell = _cell(row)
        if not _sourced(cell):
            continue
        for schedule in _schedules(row):
            if schedule in blocked or schedule == _GAP:
                continue
            write_cell(cell)
            tabs.setdefault(schedule, []).append(cell)
            covered.add((schedule, str(row.get("concept_id") or "")))
    gaps = _gaps(deal_id, onto, tabs, covered, facts=_deal_facts(deal_id))
    _store_gaps(deal_id, gaps)
    tabs[_GAP] = gaps
    return {
        "tabs": tabs,
        "gaps": gaps,
        "completeness": tab_completeness(tabs, onto),
        "comparisons": _comparisons(deal_id),
    }


def _comparisons(deal_id: str) -> dict[str, Any]:
    """Run and store each schedule's required comparisons; return coverage per schedule."""
    from agetic_cdd_api.services_comparisons import run_comparisons

    try:
        return run_comparisons(deal_id, store=True).coverage()
    except Exception as exc:  # noqa: BLE001 - comparisons never block a publish
        logger.warning("comparisons for %s failed: %s", deal_id, exc)
        return {}


def tab_completeness(tabs: dict[str, list], onto) -> dict[str, float]:
    """Sourced required concepts over required concepts. An empty requirement scores 1."""
    by_id = {schedule["id"]: schedule for schedule in onto.b.get("schedules") or [] if schedule.get("id")}
    scores: dict[str, float] = {}
    for schedule_id, cells in tabs.items():
        required = [concept for concept in (by_id.get(schedule_id) or {}).get("required_concepts") or [] if concept]
        if schedule_id == _GAP or not required:
            scores[schedule_id] = 1.0
            continue
        sourced = {str(cell.get("concept_id") or "") for cell in cells if _sourced(cell)}
        scores[schedule_id] = round(len([concept for concept in required if concept in sourced]) / len(required), 4)
    scores.setdefault(_GAP, 1.0)
    return scores


def write_cell(cell: dict[str, Any]) -> dict[str, Any]:
    """Refuse a published cell that has no fact id or no source cell."""
    if not str(cell.get("fact_id") or "").strip() or not str(cell.get("cell_range") or "").strip():
        raise ValueError("a published cell needs a fact id and a source cell")
    return cell


def _blocked(deal_id: str) -> set[str]:
    return {
        str(flag["schedule_id"])
        for flag in open_flags(deal_id)
        if flag.get("severity") == "block" and flag.get("schedule_id")
    }


def _sourced(cell: dict[str, Any]) -> bool:
    return bool(str(cell.get("fact_id") or "").strip() and str(cell.get("cell_range") or "").strip())


def _cell(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "fact_id": row.get("fact_id"),
        "concept_id": row.get("concept_id"),
        "value": row.get("value"),
        "period_type": row.get("period_type"),
        "period_end": row.get("period_end"),
        "cell_range": row.get("cell_range"),
        "sheet_or_page": row.get("sheet_or_page"),
        "dimensions": row.get("dimensions") or {},
    }


def _schedules(row: dict[str, Any]) -> list[str]:
    schedules = row.get("schedules") or []
    if isinstance(schedules, str):
        return [item.strip() for item in schedules.strip("{}").split(",") if item.strip()]
    return [str(item) for item in schedules if item]


def _gaps(
    deal_id: str,
    onto,
    tabs: dict[str, list],
    covered: set[tuple[str, str]],
    facts: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Report a required concept only after the databook and the room have been searched."""
    from agetic_cdd_api.services_gap_search import concepts_in_databook, gap_allowed

    by_id = {schedule["id"]: schedule for schedule in onto.b.get("schedules") or [] if schedule.get("id")}
    facts = facts if facts is not None else _deal_facts(deal_id)
    present = concepts_in_databook(facts)
    documents = _deal_documents(deal_id)
    texts: dict[str, str] | None = None
    gaps = []
    schedule_ids = [schedule_id for schedule_id in by_id if schedule_id != _GAP and (schedule_id in tabs or by_id[schedule_id].get("required_concepts"))]
    for schedule_id in schedule_ids:
        schedule = by_id.get(schedule_id) or {}
        for concept in schedule.get("required_concepts") or []:
            if (schedule_id, concept) in covered or concept in present:
                continue
            if texts is None:
                missing = [
                    concept
                    for schedule_id in schedule_ids
                    for concept in (by_id.get(schedule_id) or {}).get("required_concepts") or []
                    if (schedule_id, concept) not in covered and concept not in present
                ]
                texts = _room_texts(deal_id, documents, missing)
            decision = gap_allowed(concept, facts=facts, documents=documents, texts=texts)
            if not decision["gap"]:
                continue
            gaps.append(_gap(deal_id, schedule_id, concept, decision.get("searches") or []))
    return gaps


def _gap(deal_id: str, schedule_id: str, concept: str, searches: list[str] | None = None) -> dict[str, Any]:
    search_text = "; ".join(searches or []) or concept
    return stamp({
        "record_id": f"gap-{deal_id}-{schedule_id}-{concept}",
        "record_class": "data_gap",
        "schedule_id": _GAP,
        "fields": {
            "severity": "gap",
            "rule": _GAP,
            "issue": (
                f"{concept} is required on {schedule_id} and was not found in the data room. "
                f"Searches: {search_text}"
            ),
            "affected_exhibits": [schedule_id],
            "treatment": "held",
            "request_ref": None,
        },
    })


def _deal_facts(deal_id: str) -> list[dict[str, Any]]:
    from agetic_cdd_api.services_comparisons import comparison_facts

    try:
        return comparison_facts(deal_id)
    except Exception:
        return []


def _deal_documents(deal_id: str) -> list[dict[str, Any]]:
    from agetic_cdd_api.settings import settings

    url = settings.databook_database_url.strip()
    if not url:
        return []
    from agetic_cdd_api.services_databook_migrate import psql

    result = psql(
        url,
        "SELECT coalesce(json_agg(row_to_json(d)), '[]'::json)::text "
        f"FROM document d WHERE d.deal_id = {_sql(deal_id)};",
    )
    if result.returncode != 0:
        return []
    return _json_list(result.stdout)


def _room_texts(
    deal_id: str,
    documents: list[dict[str, Any]],
    concepts: list[str] | None = None,
) -> dict[str, str]:
    """Text of the data-room documents searched before a gap is reported."""
    from agetic_cdd_api.services_document_readers import _document_text

    texts: dict[str, str] = {}
    # The databook deal id is not always the folder slug. Resolve the folder from the register file names.
    root = _documents_root_for(deal_id, documents)
    if root is None:
        return texts
    wanted = {".txt", ".csv", ".md", ".xlsx", ".xlsm", ".xls", ".pdf", ".docx", ".pptx"}

    def _read(name: str) -> str:
        if name in texts:
            return texts[name]
        path = root / name
        if not name or not path.is_file() or path.suffix.lower() not in wanted:
            texts[name] = ""
            return ""
        text, _method, _page = _document_text(path)
        texts[name] = text or ""
        return texts[name]

    pointer_names: list[str] = []
    for row in documents:
        name = str(row.get("file_name") or "")
        doc_type = str(row.get("doc_type") or "")
        if doc_type == "POINTER_NOTE":
            pointer_names.append(name)
            _read(name)
            continue
        _read(name)
    # A pointer is followed by reading the documents it names.
    names = [str(row.get("file_name") or "") for row in documents]
    for pointer in pointer_names:
        blob = (texts.get(pointer) or "").lower()
        for name in names:
            if name and name.lower() in blob:
                _read(name)
    return texts


def _documents_root_for(deal_id: str, documents: list[dict[str, Any]]):
    from agetic_cdd_api.services_deals import deals_root

    names = {str(row.get("file_name") or "") for row in documents}
    if not names:
        return None
    root = deals_root()
    best = None
    best_hits = 0
    if not root.is_dir():
        return None
    for folder in root.iterdir():
        docs = folder / "documents"
        if not docs.is_dir():
            continue
        hits = sum(1 for name in names if (docs / name).is_file())
        if hits > best_hits:
            best_hits = hits
            best = docs
    return best if best_hits else None


def agent_chosen_in_view(deal_id: str) -> list[str]:
    """Selected or derived fact ids in the view whose source is an agent."""
    from agetic_cdd_api.settings import settings

    url = settings.databook_database_url.strip()
    if not url or not str(deal_id or "").strip():
        return []
    from agetic_cdd_api.services_databook_migrate import psql

    result = psql(
        url,
        "SELECT coalesce(json_agg(DISTINCT v.fact_id), '[]'::json)::text "
        "FROM v_databook_fact v "
        "JOIN fact f ON f.fact_id = v.fact_id "
        "LEFT JOIN source_location sl ON sl.location_id = ANY(f.source_location_ids) "
        "LEFT JOIN document d ON d.doc_id = sl.doc_id "
        f"WHERE v.deal_id = {_sql(deal_id)} "
        "AND (upper(coalesce(sl.extraction_method, '')) LIKE 'AGENT%' OR d.doc_type = 'AGENT_OUTPUT');",
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "agent fact read failed")
    return [str(item) for item in _json_list(result.stdout)]


def _view_rows(deal_id: str) -> list[dict[str, Any]]:
    from agetic_cdd_api.settings import settings

    url = settings.databook_database_url.strip()
    if not url:
        return []
    from agetic_cdd_api.services_databook_migrate import psql

    result = psql(
        url,
        "SELECT coalesce(json_agg(row_to_json(v)), '[]'::json)::text "
        f"FROM v_databook_fact v WHERE v.deal_id = {_sql(deal_id)};",
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "databook view read failed")
    return _json_list(result.stdout)


def _store_gaps(deal_id: str, gaps: list[dict[str, Any]]) -> None:
    from agetic_cdd_api.settings import settings

    url = settings.databook_database_url.strip()
    if not url:
        return
    from agetic_cdd_api.services_databook_migrate import psql

    script = f"DELETE FROM record WHERE deal_id = {_sql(deal_id)} AND record_class = 'data_gap'; "
    if gaps:
        script += " ".join(_insert_gap(deal_id, gap) for gap in gaps)
    result = psql(url, script)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "gap write failed")


def _insert_gap(deal_id: str, gap: dict[str, Any]) -> str:
    return (
        "INSERT INTO record (record_id, deal_id, ontology_version, record_class, fields, source_location_ids, evidence_tier, status) "
        "VALUES ("
        f"{_sql(gap['record_id'])}, {_sql(deal_id)}, {_sql(gap['ontology_version'])}, 'data_gap', "
        f"{_sql(json.dumps(gap['fields']))}::jsonb, ARRAY[]::text[], 'C', 'CANDIDATE');"
    )


def _json_list(stdout: str) -> list[dict[str, Any]]:
    start, end = stdout.find("["), stdout.rfind("]")
    if start < 0 or end < start:
        return []
    payload = json.loads(stdout[start:end + 1])
    return payload if isinstance(payload, list) else []


def _sql(value: object) -> str:
    return "'" + str(value).replace("'", "''") + "'"
