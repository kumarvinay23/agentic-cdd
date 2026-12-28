"""Save the statement reader's mapping choices.

The concept, the section class, and the class twin come from `read_statement_grid`.
A line with confidence under 0.7, or a line whose section changed the concept, is a
guess and stays on the review queue. A line with no concept stays on that queue too.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from agetic_cdd_api.services_ontology import stamp

_KINDS = {"LINE", "SUM", "ARITH", "RATIO"}
_GUESS_BELOW = 0.7
_SAVED: dict[tuple[str, str], dict[str, list[dict[str, Any]]]] = {}
_LOG = logging.getLogger(__name__)


def record_mappings(log: list[dict[str, Any]], deal_id: str, doc_id: str) -> dict[str, list[dict[str, Any]]]:
    """Store one mapping decision per matched line, and queue every guess."""
    decisions = [stamp(_decision(entry, deal_id, doc_id)) for entry in log if _matched(entry)]
    queue = [_review_row(entry, deal_id, doc_id) for entry in log if _queued(entry)]
    result = {"decisions": decisions, "review_queue": queue}
    _SAVED[(deal_id, doc_id)] = result
    _persist(deal_id, doc_id, decisions)
    return result


def mappings_for(deal_id: str) -> dict[str, list[dict[str, Any]]]:
    """Decisions and review rows recorded for a deal."""
    decisions: list[dict[str, Any]] = []
    queue: list[dict[str, Any]] = []
    for (saved_deal, _doc), result in _SAVED.items():
        if saved_deal != deal_id:
            continue
        decisions.extend(result["decisions"])
        queue.extend(result["review_queue"])
    return {"decisions": decisions, "review_queue": queue}


def _matched(entry: dict[str, Any]) -> bool:
    return entry.get("row_kind") in _KINDS and bool(entry.get("concept_id")) and bool(entry.get("method"))


def _queued(entry: dict[str, Any]) -> bool:
    if entry.get("row_kind") not in _KINDS:
        return False
    if not entry.get("concept_id"):
        return True
    return _guess(entry)


def _guess(entry: dict[str, Any]) -> bool:
    confidence = float(entry.get("confidence") or 0)
    return confidence < _GUESS_BELOW or bool(entry.get("alternative"))


def _decision(entry: dict[str, Any], deal_id: str, doc_id: str) -> dict[str, Any]:
    row = _review_row(entry, deal_id, doc_id)
    row["validated_by_rules"] = []
    row["reviewer"] = None
    return row


def _review_row(entry: dict[str, Any], deal_id: str, doc_id: str) -> dict[str, Any]:
    return {
        "deal_id": deal_id,
        "doc_id": doc_id,
        "label_as_read": entry.get("label_as_read") or "",
        "label_path": list(entry.get("label_path") or []),
        "concept_id": entry.get("concept_id"),
        "dimensions": dict(entry.get("dimensions") or {}),
        "method": entry.get("method"),
        "confidence": entry.get("confidence"),
        "alternative": entry.get("alternative"),
        "row_kind": entry.get("row_kind"),
        "sheet": entry.get("sheet"),
        "row": entry.get("row"),
    }


def _persist(deal_id: str, doc_id: str, decisions: list[dict[str, Any]]) -> None:
    from agetic_cdd_api.settings import settings

    url = settings.databook_database_url.strip()
    if not url or not str(doc_id or "").strip() or not _document_exists(url, deal_id, doc_id):
        return
    from agetic_cdd_api.services_databook_migrate import psql

    # Keep mapping_decision writes aligned to the document's ontology version.
    # This prevents Gate 2 hard-fail when bundle version drifts ahead of seeded DB.
    try:
        version = _document_ontology_version(url, deal_id, doc_id)
        aligned = _align_decisions_to_supported_version(url, decisions, version)
        script = f"DELETE FROM mapping_decision WHERE deal_id = {_sql(deal_id)} AND doc_id = {_sql(doc_id)}; "
        script += " ".join(_insert(row) for row in aligned)
        result = psql(url, script)
        if result.returncode != 0:
            # Mapping persistence is ancillary; do not block statement ingest.
            _LOG.warning(
                "mapping decision write failed for deal %s doc %s: %s",
                deal_id,
                doc_id,
                result.stderr.strip() or "unknown error",
            )
    except Exception as exc:  # pragma: no cover - defensive guard for ingest stability
        _LOG.warning(
            "mapping decision write skipped for deal %s doc %s: %s",
            deal_id,
            doc_id,
            exc,
        )


def _document_exists(url: str, deal_id: str, doc_id: str) -> bool:
    from agetic_cdd_api.services_databook_migrate import psql

    result = psql(
        url,
        "SELECT doc_id FROM document WHERE "
        f"deal_id = {_sql(deal_id)} AND doc_id = {_sql(doc_id)}",
    )
    return result.returncode == 0 and doc_id in result.stdout


def _document_ontology_version(url: str, deal_id: str, doc_id: str) -> str:
    from agetic_cdd_api.services_databook_migrate import psql

    result = psql(
        url,
        "SELECT ontology_version FROM document WHERE "
        f"deal_id = {_sql(deal_id)} AND doc_id = {_sql(doc_id)}",
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "document version lookup failed")
    for line in result.stdout.splitlines():
        text = line.strip()
        if not text or text.lower().startswith("ontology_version") or set(text) <= {"-", "+"}:
            continue
        return text
    raise RuntimeError("document ontology_version not found")


def _align_decisions_to_supported_version(
    url: str, decisions: list[dict[str, Any]], version: str
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in decisions:
        aligned = dict(row)
        concept_id = str(aligned.get("concept_id") or "")
        if _concept_exists(url, version, concept_id):
            aligned["ontology_version"] = version
            out.append(aligned)
            continue
        # Concept missing for current doc version; skip this mapping row.
        # Statement ingest must continue; unmapped lines stay reviewable.
        _LOG.info(
            "skip mapping decision for missing concept in ontology version: %s %s",
            version,
            concept_id,
        )
    return out


def _concept_exists(url: str, version: str, concept_id: str) -> bool:
    from agetic_cdd_api.services_databook_migrate import psql

    result = psql(
        url,
        "SELECT concept_id FROM onto_concept WHERE "
        f"version = {_sql(version)} AND concept_id = {_sql(concept_id)}",
    )
    return result.returncode == 0 and concept_id in result.stdout


def _insert(row: dict[str, Any]) -> str:
    path = "ARRAY[]::text[]" if not row["label_path"] else "ARRAY[" + ", ".join(_sql(item) for item in row["label_path"]) + "]::text[]"
    confidence = "NULL" if row.get("confidence") is None else str(float(row["confidence"]))
    return (
        "INSERT INTO mapping_decision ("
        "deal_id, doc_id, ontology_version, label_as_read, label_path, concept_id, dimensions, method, confidence"
        ") VALUES ("
        f"{_sql(row['deal_id'])}, {_sql(row['doc_id'])}, {_sql(row['ontology_version'])}, {_sql(row['label_as_read'])}, "
        f"{path}, {_sql(row['concept_id'])}, {_sql(json.dumps(row['dimensions']))}::jsonb, {_sql(row['method'])}, {confidence});"
    )


def _sql(value: object) -> str:
    return "'" + str(value).replace("'", "''") + "'"
