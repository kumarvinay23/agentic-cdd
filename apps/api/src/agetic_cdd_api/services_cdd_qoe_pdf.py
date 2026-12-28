"""O5 — QoE PDF / slide readers with READ/PARTIAL status and bbox lineage.

Gates CDD QoE figures on FIN_QOE document status. SKIPPED/FAILED packs
cannot supply boxed EBITDA facts.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable


QOE_DOC_TYPES = frozenset({"FIN_QOE", "FIN_QOE_REPORT", "QOE_REPORT"})


@dataclass
class QoEPdfFact:
    label: str
    value: float
    fact_id: str
    bbox: list[float] | None = None
    page: int | None = None
    status: str = "READ"


@dataclass
class QoEPdfRead:
    doc_id: str
    status: str  # READ | PARTIAL | SKIPPED | FAILED
    status_reason: str | None = None
    facts: list[QoEPdfFact] = field(default_factory=list)

    @property
    def usable(self) -> bool:
        return self.status in {"READ", "PARTIAL"} and bool(self.facts)


def gate_qoe_document(doc: dict[str, Any] | None) -> str | None:
    """Return a block reason when FIN_QOE is SKIPPED/FAILED; else None."""
    row = doc or {}
    doc_type = str(row.get("doc_type") or "").upper()
    if doc_type not in QOE_DOC_TYPES and "QOE" not in doc_type:
        return None
    status = str(row.get("status") or row.get("read_status") or "").upper()
    if status in {"SKIPPED", "FAILED"}:
        return f"O5: QoE document {row.get('doc_id') or ''} status={status}"
    return None


def boxed_ebitda_facts(read: QoEPdfRead) -> list[QoEPdfFact]:
    """Return EBITDA facts that carry bbox lineage (O5 done-when)."""
    if not read.usable:
        return []
    out: list[QoEPdfFact] = []
    for fact in read.facts:
        if "ebitda" not in fact.label.lower():
            continue
        if not fact.bbox or len(fact.bbox) != 4:
            continue
        out.append(fact)
    return out


def parse_qoe_pdf_result(payload: dict[str, Any]) -> QoEPdfRead:
    """Normalize a statement-reader / PDF extract payload into QoEPdfRead."""
    status = str(payload.get("status") or "SKIPPED").upper()
    facts: list[QoEPdfFact] = []
    for raw in payload.get("facts") or []:
        if not isinstance(raw, dict):
            continue
        value = raw.get("value")
        try:
            num = float(value)
        except (TypeError, ValueError):
            continue
        bbox = raw.get("bbox")
        if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
            bbox_f = [float(x) for x in bbox]
        else:
            bbox_f = None
        facts.append(
            QoEPdfFact(
                label=str(raw.get("label") or raw.get("concept_id") or ""),
                value=num,
                fact_id=str(raw.get("fact_id") or raw.get("id") or ""),
                bbox=bbox_f,
                page=raw.get("page"),
                status=status,
            )
        )
    return QoEPdfRead(
        doc_id=str(payload.get("doc_id") or ""),
        status=status,
        status_reason=payload.get("status_reason"),
        facts=facts,
    )


def assert_qoe_readable(docs: Iterable[dict[str, Any]]) -> None:
    """Fail when every FIN_QOE pack is SKIPPED/FAILED (no usable QoE read)."""
    qoe_docs = [
        d for d in docs
        if isinstance(d, dict)
        and (
            str(d.get("doc_type") or "").upper() in QOE_DOC_TYPES
            or "QOE" in str(d.get("doc_type") or "").upper()
        )
    ]
    if not qoe_docs:
        return
    if all(gate_qoe_document(d) for d in qoe_docs):
        raise ValueError("O5: all FIN_QOE documents are SKIPPED/FAILED")
