"""Excel export/import and freshness status for Databook (DiligenceIQ-parity).

Export includes every Databook screen tab:
Financial history, Needs review, Validation pack, Derived data, Findings.
Import still edits the Derived data sheet only (row_id / fact_id round-trip).
"""

from __future__ import annotations

import csv
import io
import json
import logging
import zipfile
from datetime import datetime, timezone
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font
from openpyxl.worksheet.worksheet import Worksheet

from agetic_cdd_api.models import Deal
from agetic_cdd_api.services_databook_decisions import correct_row
from agetic_cdd_api.services_databook_models import ExtractedRow, RowStatus
from agetic_cdd_api.services_databook_store import load_meta, load_rows
from agetic_cdd_api.services_library import load_library_index
from agetic_cdd_api.services_vdr import documents_dir

logger = logging.getLogger(__name__)

# Keep legacy "Databook" name so older exports still import; UI label is Derived data.
_DERIVED_SHEET_NAMES = ("Derived data", "Databook")

_EDITABLE_HEADERS = [
    "row_id",
    "fact_id",
    "caption",
    "metric_key",
    "fiscal_year",
    "value",
    "unit",
    "currency",
    "scale",
    "status",
    "source_name",
    "assumption",
]

_HISTORY_HEADERS = [
    "metric",
    "fiscal_year",
    "value",
    "currency",
    "unit",
    "source",
    "line_item",
    "statement",
    "fact_id",
    "suspect",
]

_NEEDS_REVIEW_HEADERS = [
    "kind",
    "metric",
    "fiscal_year",
    "chosen",
    "row_id",
    "scope",
    "rule",
    "reason",
    "source",
    "detail",
    "candidates",
]

_VALIDATION_HEADERS = [
    "card_id",
    "kind",
    "metric_key",
    "fiscal_year",
    "status",
    "value",
    "unit",
    "currency",
    "scale",
    "sources",
    "captions",
    "reason",
    "proof_level",
    "dependents",
    "request_id",
    "crop_status",
]

_FINDINGS_HEADERS = [
    "source_name",
    "doc_id",
    "triage",
    "flags",
    "row_count",
    "held_out",
    "promoted",
    "dropped",
    "vouched",
    "conflicts",
    "assumptions",
    "unmapped",
    "checks_passed",
    "checks_failed",
    "checks_total",
    "relevance",
    "role",
    "basis",
    "note",
]

_IMPORT_REASON = "Imported from edited Excel"

_SHEET_CSV_NAMES = {
    "Financial history": "financial-history.csv",
    "Needs review": "needs-review.csv",
    "Validation pack": "validation-pack.csv",
    "Derived data": "derived-data.csv",
    "Findings": "findings.csv",
}


def _parse_iso(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def databook_freshness(deal: Deal) -> dict[str, Any]:
    """Compare last Rescan/Deep vs library ingest and VDR file mtimes."""
    meta = load_meta(deal)
    index = load_library_index(deal) or {}
    library_at = _parse_iso(str(index.get("generated_at") or "") or None)
    last_rescan = _parse_iso(meta.last_rescan_at)
    last_deep = _parse_iso(meta.last_deep_at)
    last = max((t for t in (last_rescan, last_deep) if t is not None), default=None)

    newest_vdr: datetime | None = None
    docs = documents_dir(deal)
    if docs.is_dir():
        for path in docs.iterdir():
            if not path.is_file() or path.name.startswith("."):
                continue
            try:
                mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
            except OSError:
                continue
            if newest_vdr is None or mtime > newest_vdr:
                newest_vdr = mtime

    stale_reason: str | None = None
    if last is None:
        stale_reason = "Never scanned — run Update databook to build from the library."
    elif library_at and library_at > last:
        stale_reason = "Library was updated after the last Rescan."
    elif newest_vdr and newest_vdr > last:
        stale_reason = "VDR files are newer than the last Rescan — reingest or Deep, then Update."

    up_to_date = stale_reason is None
    return {
        "up_to_date": up_to_date,
        "label": "Databook is up to date" if up_to_date else "Update databook",
        "stale_reason": stale_reason,
        "library_generated_at": index.get("generated_at"),
        "last_rescan_at": meta.last_rescan_at,
        "last_deep_at": meta.last_deep_at,
        "action": "none" if up_to_date else "rescan",
    }


def _bold_header(ws: Worksheet) -> None:
    for cell in ws[1]:
        cell.font = Font(bold=True)


def _write_sheet(wb: Workbook, title: str, headers: list[str], rows: list[list[Any]]) -> Worksheet:
    ws = wb.create_sheet(title)
    ws.append(headers)
    _bold_header(ws)
    for row in rows:
        ws.append(list(row))
    if headers:
        ws.column_dimensions["A"].width = 28
        if len(headers) > 1:
            ws.column_dimensions["B"].width = 18
        if len(headers) > 2:
            ws.column_dimensions["C"].width = 18
    return ws


def _json_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, default=str, ensure_ascii=False)
    except TypeError:
        return str(value)


def _history_rows(deal: Deal) -> list[list[Any]]:
    from agetic_cdd_api.services_databook_source import view_for_deal

    view = view_for_deal(deal)
    out: list[list[Any]] = []
    for metric, years in sorted((view.series or {}).items()):
        for year_key, cell in sorted(years.items(), key=lambda item: str(item[0])):
            out.append(
                [
                    metric,
                    year_key,
                    getattr(cell, "value", None),
                    getattr(cell, "currency", "") or "",
                    getattr(cell, "unit", "") or "",
                    getattr(cell, "source", "") or "",
                    getattr(cell, "line_item", "") or "",
                    getattr(cell, "statement", "") or "",
                    getattr(cell, "fact_id", None) or "",
                    "1" if getattr(cell, "suspect", False) else "0",
                ]
            )
    return out


def _needs_review_rows(deal: Deal) -> list[list[Any]]:
    from agetic_cdd_api.services_databook import get_data_quality

    dq = get_data_quality(deal, ensure=False)
    out: list[list[Any]] = []
    for item in dq.items or []:
        if not isinstance(item, dict):
            continue
        candidates = item.get("candidates") or []
        chosen_row_id = ""
        for cand in candidates:
            if not isinstance(cand, dict):
                continue
            if cand.get("chosen") or (
                item.get("chosen") is not None
                and cand.get("value") is not None
                and abs(float(cand["value"]) - float(item["chosen"])) <= 1e-9
            ):
                ids = cand.get("row_ids") or []
                if ids:
                    chosen_row_id = str(ids[0])
                    break
        if not chosen_row_id:
            for cand in candidates:
                if isinstance(cand, dict) and (cand.get("row_ids") or []):
                    chosen_row_id = str(cand["row_ids"][0])
                    break
        cand_text = "; ".join(
            f"{c.get('value')}@{(c.get('sources') or [''])[0]}"
            for c in candidates
            if isinstance(c, dict)
        )
        out.append(
            [
                item.get("kind") or "",
                item.get("metric") or "",
                item.get("fiscal_year") if item.get("fiscal_year") is not None else "",
                item.get("chosen") if item.get("chosen") is not None else "",
                chosen_row_id,
                item.get("scope") or "",
                item.get("rule") or "",
                item.get("reason") or "",
                item.get("source") or "",
                _json_cell(item.get("detail")),
                cand_text,
            ]
        )
    return out


def _validation_rows(deal: Deal) -> list[list[Any]]:
    from agetic_cdd_api.services_databook_pack import build_validation_pack

    pack = build_validation_pack(deal, persist_timestamp=False, render_crops=False)
    out: list[list[Any]] = []
    for card in pack.cards or []:
        kind = card.kind.value if hasattr(card.kind, "value") else str(card.kind)
        status = card.status.value if hasattr(card.status, "value") else str(card.status)
        basis = card.source_basis.value if card.source_basis is not None and hasattr(card.source_basis, "value") else (
            str(card.source_basis) if card.source_basis is not None else ""
        )
        proof = card.proof_level.value if card.proof_level is not None and hasattr(card.proof_level, "value") else (
            str(card.proof_level) if card.proof_level is not None else ""
        )
        out.append(
            [
                card.card_id,
                kind,
                card.metric_key,
                card.fiscal_year,
                status,
                card.value if card.value is not None else "",
                card.unit or "",
                card.currency or "",
                card.scale or "",
                ";".join(card.sources or []),
                ";".join(card.captions or []),
                card.reason or "",
                proof or basis,
                ";".join(card.dependents or []),
                card.request_id or "",
                card.crop_status or "",
            ]
        )
    return out


def _findings_rows(deal: Deal) -> list[list[Any]]:
    from agetic_cdd_api.services_databook import list_databook_findings

    out: list[list[Any]] = []
    for item in list_databook_findings(deal):
        flags = item.get("flags") or []
        out.append(
            [
                item.get("source_name") or "",
                item.get("doc_id") or "",
                item.get("triage") or "",
                ";".join(str(f) for f in flags) if isinstance(flags, list) else str(flags),
                item.get("row_count") if item.get("row_count") is not None else "",
                item.get("held_out") if item.get("held_out") is not None else "",
                item.get("promoted") if item.get("promoted") is not None else "",
                item.get("dropped") if item.get("dropped") is not None else "",
                item.get("vouched") if item.get("vouched") is not None else "",
                item.get("conflicts") if item.get("conflicts") is not None else "",
                item.get("assumptions") if item.get("assumptions") is not None else "",
                item.get("unmapped") if item.get("unmapped") is not None else "",
                item.get("checks_passed") if item.get("checks_passed") is not None else "",
                item.get("checks_failed") if item.get("checks_failed") is not None else "",
                item.get("checks_total") if item.get("checks_total") is not None else "",
                item.get("relevance") or "",
                item.get("role") or "",
                item.get("basis") or "",
                item.get("note") or "",
            ]
        )
    return out


def _derived_rows_from_ontology(deal: Deal) -> list[list[Any]]:
    from agetic_cdd_api.services_databook_view import build_databook_lines

    lines = build_databook_lines(str(deal.id))
    rows: list[list[Any]] = []
    for row in lines.rows:
        fact_id = str(getattr(row, "fact_id", None) or "")
        if not fact_id:
            continue
        rows.append(
            [
                fact_id,
                fact_id,
                getattr(row, "line_item", "") or "",
                getattr(row, "metric", "") or "",
                getattr(row, "period", "") or "",
                getattr(row, "value", ""),
                getattr(row, "unit", "") or "",
                getattr(row, "currency", "") or "",
                "",
                "SELECTED",
                getattr(row, "source", "") or "",
                "0",
            ]
        )
    return rows


def _derived_rows_from_file(deal: Deal) -> list[list[Any]]:
    rows_out: list[list[Any]] = []
    for row in sorted(
        [r for r in load_rows(deal) if r.status != RowStatus.DROPPED],
        key=lambda r: (r.metric_key or "", r.fiscal_year or 0, r.source_name, r.row_id),
    ):
        rows_out.append(
            [
                row.row_id,
                "",
                row.caption,
                row.metric_key or "",
                row.fiscal_year if row.fiscal_year is not None else "",
                row.value,
                row.unit or "",
                row.currency or "",
                row.scale or "",
                row.status.value,
                row.source_name,
                "1" if row.assumption else "0",
            ]
        )
    return rows_out


def _derived_rows(deal: Deal) -> list[list[Any]]:
    """Prefer ontology lines; fall back to the file store when ontology is empty."""
    from agetic_cdd_api.settings import settings

    if settings.databook_source != "file":
        ontology_rows = _derived_rows_from_ontology(deal)
        if ontology_rows:
            return ontology_rows
    return _derived_rows_from_file(deal)


def _readme_sheet(wb: Workbook) -> None:
    guide = wb.create_sheet("README", 0)
    guide["A1"] = "Databook export"
    guide["A1"].font = Font(bold=True, size=14)
    guide["A3"] = (
        "Sheets match the Databook screen: Financial history, Needs review, "
        "Validation pack, Derived data, and Findings."
    )
    guide["A4"] = (
        "Edit values, then use Import edited Excel. Keep row_id / fact_id stable. "
        f"Default import reason: '{_IMPORT_REASON}'."
    )
    guide["A5"] = (
        "Financial history: edit value (matched by fact_id, or metric + year). "
        "Needs review: for conflicts, edit chosen (and optional row_id) to Accept. "
        "Validation pack: edit value (matched by row_id / fact_id / metric + year). "
        "Derived data: edit value, metric_key, unit, currency, scale, or caption (Correct). "
        "Findings: read-only — not applied on import."
    )
    guide.column_dimensions["A"].width = 110


def build_editable_workbook(deal: Deal) -> bytes:
    """Export every Databook tab. Derived data remains the editable import target."""
    wb = Workbook()
    # Remove the default empty sheet; README is inserted at index 0.
    default = wb.active
    wb.remove(default)

    _readme_sheet(wb)
    _write_sheet(wb, "Financial history", _HISTORY_HEADERS, _history_rows(deal))
    _write_sheet(wb, "Needs review", _NEEDS_REVIEW_HEADERS, _needs_review_rows(deal))
    _write_sheet(wb, "Validation pack", _VALIDATION_HEADERS, _validation_rows(deal))
    derived = _write_sheet(wb, "Derived data", _EDITABLE_HEADERS, _derived_rows(deal))
    derived.column_dimensions["A"].width = 28
    derived.column_dimensions["B"].width = 28
    derived.column_dimensions["C"].width = 16
    derived.column_dimensions["J"].width = 28
    _write_sheet(wb, "Findings", _FINDINGS_HEADERS, _findings_rows(deal))

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _csv_bytes(headers: list[str], rows: list[list[Any]]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(headers)
    for row in rows:
        writer.writerow(row)
    return buf.getvalue().encode("utf-8")


def build_databook_export_csv_zip(deal: Deal) -> bytes:
    """Zip of one CSV per Databook screen tab."""
    sections = [
        ("Financial history", _HISTORY_HEADERS, _history_rows(deal)),
        ("Needs review", _NEEDS_REVIEW_HEADERS, _needs_review_rows(deal)),
        ("Validation pack", _VALIDATION_HEADERS, _validation_rows(deal)),
        ("Derived data", _EDITABLE_HEADERS, _derived_rows(deal)),
        ("Findings", _FINDINGS_HEADERS, _findings_rows(deal)),
    ]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for title, headers, rows in sections:
            zf.writestr(_SHEET_CSV_NAMES[title], _csv_bytes(headers, rows))
    return buf.getvalue()


def _apply_fact_edit(
    deal: Deal,
    fact_id: str | None,
    value: float | None,
    actor: str,
    line_no: int,
    applied: list[dict[str, Any]],
    skipped: list[dict[str, Any]],
    *,
    sheet: str = "Derived data",
) -> bool:
    """Update an ontology fact when the sheet names one. False when this id is not a fact."""
    if not fact_id or value is None:
        return False
    from agetic_cdd_api.services_fact_repository import get_fact, update_fact

    fact = get_fact(fact_id)
    if fact is None or str(fact.get("deal_id") or "") != str(deal.id):
        return False
    current = fact.get("value")
    try:
        unchanged = current is not None and abs(float(current) - float(value)) <= 1e-9
    except (TypeError, ValueError):
        unchanged = False
    if unchanged:
        skipped.append({"sheet": sheet, "line": line_no, "fact_id": fact_id, "reason": "unchanged"})
        return True
    update_fact(fact_id, {"value": float(value), "reviewed_by": actor})
    applied.append(
        {
            "sheet": sheet,
            "line": line_no,
            "fact_id": fact_id,
            "row_id": fact_id,
            "value": float(value),
            "action": "correct",
        }
    )
    return True


def _cell_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _cell_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip().replace(",", ""))
    except (TypeError, ValueError):
        return None


def _cell_int(value: Any) -> int | None:
    num = _cell_float(value)
    if num is None:
        return None
    return int(num)


def _norm(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _row_changed(existing: ExtractedRow, patch: dict[str, Any]) -> bool:
    for key, new_val in patch.items():
        old = getattr(existing, key, None)
        if key == "value":
            if new_val is None:
                continue
            try:
                if abs(float(old) - float(new_val)) > 1e-9:
                    return True
            except (TypeError, ValueError):
                return True
        elif _norm(old) != _norm(new_val):
            return True
    return False


def _sheet_rows(ws: Any) -> tuple[dict[str, int], list[tuple[int, tuple[Any, ...]]]]:
    rows_iter = ws.iter_rows(values_only=True)
    try:
        header_row = next(rows_iter)
    except StopIteration as exc:
        raise ValueError(f"Sheet '{ws.title}' has no header row") from exc
    headers = [str(h).strip().lower() if h is not None else "" for h in header_row]
    col = {name: idx for idx, name in enumerate(headers) if name}
    data: list[tuple[int, tuple[Any, ...]]] = []
    for line_no, values in enumerate(rows_iter, start=2):
        if not values or all(v is None or str(v).strip() == "" for v in values):
            continue
        data.append((line_no, values))
    return col, data


def _getter(col: dict[str, int], values: tuple[Any, ...]):
    def get(name: str) -> Any:
        idx = col.get(name)
        if idx is None or idx >= len(values):
            return None
        return values[idx]

    return get


def _current_metric_value(deal: Deal, metric_key: str, fiscal_year: int) -> float | None:
    from agetic_cdd_api.services_databook_store import load_promoted

    for item in load_promoted(deal):
        if item.metric_key == metric_key and item.fiscal_year == fiscal_year:
            try:
                return float(item.value)
            except (TypeError, ValueError):
                return None
    return None


def _values_equal(left: float | None, right: float | None) -> bool:
    if left is None or right is None:
        return False
    try:
        return abs(float(left) - float(right)) <= 1e-9
    except (TypeError, ValueError):
        return False


def _accept_metric_value(
    deal: Deal,
    *,
    metric_key: str,
    fiscal_year: int,
    value: float,
    row_id: str | None,
    reason: str,
    actor: str,
    sheet: str,
    line_no: int,
    applied: list[dict[str, Any]],
    skipped: list[dict[str, Any]],
) -> None:
    from agetic_cdd_api.services_databook_decisions import accept_conflict

    current = _current_metric_value(deal, metric_key, fiscal_year)
    if _values_equal(current, value):
        skipped.append(
            {
                "sheet": sheet,
                "line": line_no,
                "row_id": row_id,
                "metric_key": metric_key,
                "fiscal_year": fiscal_year,
                "reason": "unchanged",
            }
        )
        return

    result = accept_conflict(
        deal,
        metric_key=metric_key,
        fiscal_year=fiscal_year,
        value=value,
        reason=reason,
        actor=actor,
        row_id=row_id,
    )
    applied.append(
        {
            "sheet": sheet,
            "line": line_no,
            "row_id": row_id or result.get("row_id"),
            "metric_key": metric_key,
            "fiscal_year": fiscal_year,
            "value": value,
            "decision_id": result.get("decision_id"),
            "action": "accept",
        }
    )


def _import_derived_sheet(
    deal: Deal,
    ws: Any,
    *,
    actor: str,
    reason: str,
    applied: list[dict[str, Any]],
    skipped: list[dict[str, Any]],
    errors: list[dict[str, Any]],
    by_id: dict[str, ExtractedRow],
) -> None:
    col, data = _sheet_rows(ws)
    if "value" not in col or ("row_id" not in col and "fact_id" not in col):
        raise ValueError(
            "Derived data sheet must include value and row_id or fact_id (export from Databook first)"
        )
    sheet = ws.title
    for line_no, values in data:
        get = _getter(col, values)
        row_id = _cell_str(get("row_id")) or _cell_str(get("fact_id"))
        fact_id = _cell_str(get("fact_id")) or row_id
        if not row_id and not fact_id:
            skipped.append({"sheet": sheet, "line": line_no, "reason": "missing row_id"})
            continue
        if _apply_fact_edit(
            deal,
            fact_id,
            _cell_float(get("value")),
            actor,
            line_no,
            applied,
            skipped,
            sheet=sheet,
        ):
            continue
        if not row_id:
            skipped.append({"sheet": sheet, "line": line_no, "reason": "missing row_id"})
            continue
        existing = by_id.get(row_id)
        if existing is None:
            skipped.append({"sheet": sheet, "line": line_no, "row_id": row_id, "reason": "unknown row_id"})
            continue

        patch: dict[str, Any] = {}
        value = _cell_float(get("value"))
        if value is not None:
            patch["value"] = value
        metric_key = _cell_str(get("metric_key"))
        if metric_key is not None:
            patch["metric_key"] = metric_key
        if "unit" in col:
            patch["unit"] = _cell_str(get("unit"))
        if "currency" in col:
            patch["currency"] = _cell_str(get("currency"))
        if "scale" in col:
            patch["scale"] = _cell_str(get("scale"))
        caption = _cell_str(get("caption"))
        if caption is not None:
            patch["caption"] = caption

        if not patch:
            skipped.append({"sheet": sheet, "line": line_no, "row_id": row_id, "reason": "no editable fields"})
            continue
        if not _row_changed(existing, patch):
            skipped.append({"sheet": sheet, "line": line_no, "row_id": row_id, "reason": "unchanged"})
            continue

        try:
            result = correct_row(
                deal,
                row_id,
                reason=reason,
                actor=actor,
                value=patch.get("value"),
                metric_key=patch.get("metric_key"),
                unit=patch.get("unit") if "unit" in patch else None,
                currency=patch.get("currency") if "currency" in patch else None,
                scale=patch.get("scale") if "scale" in patch else None,
                caption=patch.get("caption"),
                publish_release=False,
            )
            applied.append(
                {
                    "sheet": sheet,
                    "line": line_no,
                    "row_id": row_id,
                    "decision_id": result.get("decision_id"),
                    "value": patch.get("value"),
                    "action": "correct",
                }
            )
            updated = result.get("row") or {}
            if isinstance(updated, dict) and updated.get("row_id"):
                by_id[row_id] = ExtractedRow.model_validate(updated)
        except Exception as exc:
            logger.warning("Excel import failed for row %s: %s", row_id, exc)
            errors.append({"sheet": sheet, "line": line_no, "row_id": row_id, "reason": str(exc)})


def _import_history_sheet(
    deal: Deal,
    ws: Any,
    *,
    actor: str,
    reason: str,
    applied: list[dict[str, Any]],
    skipped: list[dict[str, Any]],
    errors: list[dict[str, Any]],
) -> None:
    col, data = _sheet_rows(ws)
    sheet = ws.title
    for line_no, values in data:
        get = _getter(col, values)
        value = _cell_float(get("value"))
        fact_id = _cell_str(get("fact_id"))
        metric = _cell_str(get("metric"))
        year = _cell_int(get("fiscal_year"))
        if value is None:
            skipped.append({"sheet": sheet, "line": line_no, "reason": "missing value"})
            continue
        try:
            if _apply_fact_edit(deal, fact_id, value, actor, line_no, applied, skipped, sheet=sheet):
                continue
            if metric and year is not None:
                _accept_metric_value(
                    deal,
                    metric_key=metric,
                    fiscal_year=year,
                    value=value,
                    row_id=fact_id,
                    reason=reason,
                    actor=actor,
                    sheet=sheet,
                    line_no=line_no,
                    applied=applied,
                    skipped=skipped,
                )
                continue
            skipped.append({"sheet": sheet, "line": line_no, "reason": "missing fact_id or metric/year"})
        except Exception as exc:
            logger.warning("Excel history import failed line %s: %s", line_no, exc)
            errors.append({"sheet": sheet, "line": line_no, "reason": str(exc)})


def _import_needs_review_sheet(
    deal: Deal,
    ws: Any,
    *,
    actor: str,
    reason: str,
    applied: list[dict[str, Any]],
    skipped: list[dict[str, Any]],
    errors: list[dict[str, Any]],
) -> None:
    col, data = _sheet_rows(ws)
    sheet = ws.title
    for line_no, values in data:
        get = _getter(col, values)
        kind = (_cell_str(get("kind")) or "").lower()
        if kind != "conflict":
            skipped.append({"sheet": sheet, "line": line_no, "reason": f"read-only kind ({kind or 'blank'})"})
            continue
        metric = _cell_str(get("metric"))
        year = _cell_int(get("fiscal_year"))
        chosen = _cell_float(get("chosen"))
        row_id = _cell_str(get("row_id"))
        if not metric or year is None or chosen is None:
            skipped.append({"sheet": sheet, "line": line_no, "reason": "conflict needs metric, year, chosen"})
            continue
        try:
            _accept_metric_value(
                deal,
                metric_key=metric,
                fiscal_year=year,
                value=chosen,
                row_id=row_id,
                reason=reason,
                actor=actor,
                sheet=sheet,
                line_no=line_no,
                applied=applied,
                skipped=skipped,
            )
        except Exception as exc:
            logger.warning("Excel needs-review import failed line %s: %s", line_no, exc)
            errors.append({"sheet": sheet, "line": line_no, "reason": str(exc)})


def _import_validation_sheet(
    deal: Deal,
    ws: Any,
    *,
    actor: str,
    reason: str,
    applied: list[dict[str, Any]],
    skipped: list[dict[str, Any]],
    errors: list[dict[str, Any]],
    by_id: dict[str, ExtractedRow],
) -> None:
    col, data = _sheet_rows(ws)
    sheet = ws.title
    for line_no, values in data:
        get = _getter(col, values)
        value = _cell_float(get("value"))
        row_id = _cell_str(get("row_id"))
        fact_id = _cell_str(get("fact_id")) or row_id
        metric = _cell_str(get("metric_key"))
        year = _cell_int(get("fiscal_year"))
        if value is None:
            skipped.append({"sheet": sheet, "line": line_no, "reason": "missing value"})
            continue
        try:
            if _apply_fact_edit(deal, fact_id, value, actor, line_no, applied, skipped, sheet=sheet):
                continue
            if row_id and row_id in by_id:
                existing = by_id[row_id]
                if not _row_changed(existing, {"value": value}):
                    skipped.append({"sheet": sheet, "line": line_no, "row_id": row_id, "reason": "unchanged"})
                    continue
                result = correct_row(
                    deal,
                    row_id,
                    reason=reason,
                    actor=actor,
                    value=value,
                    publish_release=False,
                )
                applied.append(
                    {
                        "sheet": sheet,
                        "line": line_no,
                        "row_id": row_id,
                        "decision_id": result.get("decision_id"),
                        "value": value,
                        "action": "correct",
                    }
                )
                updated = result.get("row") or {}
                if isinstance(updated, dict) and updated.get("row_id"):
                    by_id[row_id] = ExtractedRow.model_validate(updated)
                continue
            if metric and year is not None:
                _accept_metric_value(
                    deal,
                    metric_key=metric,
                    fiscal_year=year,
                    value=value,
                    row_id=row_id,
                    reason=reason,
                    actor=actor,
                    sheet=sheet,
                    line_no=line_no,
                    applied=applied,
                    skipped=skipped,
                )
                continue
            skipped.append({"sheet": sheet, "line": line_no, "reason": "missing row_id or metric/year"})
        except Exception as exc:
            logger.warning("Excel validation import failed line %s: %s", line_no, exc)
            errors.append({"sheet": sheet, "line": line_no, "reason": str(exc)})


def import_edited_workbook(
    deal: Deal,
    content: bytes,
    *,
    actor: str,
    reason: str | None = None,
) -> dict[str, Any]:
    """Apply Excel edits across Databook tabs (same sheets the export writes)."""
    if not content:
        raise ValueError("Empty workbook")
    try:
        wb = load_workbook(io.BytesIO(content), data_only=True)
    except Exception as exc:  # openpyxl raises various errors for bad files
        raise ValueError(f"Could not read Excel workbook: {exc}") from exc

    applied: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    import_reason = (reason or "").strip() or _IMPORT_REASON
    by_id = {r.row_id: r for r in load_rows(deal)}
    sheets_seen: list[str] = []

    names = set(wb.sheetnames)
    derived_name = next((n for n in _DERIVED_SHEET_NAMES if n in names), None)
    # Legacy single-sheet exports: active sheet is treated as Derived data.
    if derived_name is None and not any(
        n in names for n in ("Financial history", "Needs review", "Validation pack")
    ):
        derived_name = wb.active.title

    if "Financial history" in names:
        sheets_seen.append("Financial history")
        _import_history_sheet(
            deal,
            wb["Financial history"],
            actor=actor,
            reason=import_reason,
            applied=applied,
            skipped=skipped,
            errors=errors,
        )
    if "Needs review" in names:
        sheets_seen.append("Needs review")
        _import_needs_review_sheet(
            deal,
            wb["Needs review"],
            actor=actor,
            reason=import_reason,
            applied=applied,
            skipped=skipped,
            errors=errors,
        )
    if "Validation pack" in names:
        sheets_seen.append("Validation pack")
        _import_validation_sheet(
            deal,
            wb["Validation pack"],
            actor=actor,
            reason=import_reason,
            applied=applied,
            skipped=skipped,
            errors=errors,
            by_id=by_id,
        )
    if derived_name:
        sheets_seen.append(derived_name)
        _import_derived_sheet(
            deal,
            wb[derived_name],
            actor=actor,
            reason=import_reason,
            applied=applied,
            skipped=skipped,
            errors=errors,
            by_id=by_id,
        )
    if "Findings" in names:
        sheets_seen.append("Findings")
        skipped.append({"sheet": "Findings", "reason": "read-only"})

    if not sheets_seen:
        raise ValueError("Workbook has no Databook sheets to import")

    release_info = None
    if applied:
        try:
            from agetic_cdd_api.services_databook_release import create_release, release_summary_dict

            release_info = release_summary_dict(
                create_release(deal, source="import", note="Auto-release after Excel import")
            )
        except Exception as exc:
            logger.warning("Failed to publish release after Excel import: %s", exc)

    by_sheet: dict[str, int] = {}
    for item in applied:
        name = str(item.get("sheet") or "Derived data")
        by_sheet[name] = by_sheet.get(name, 0) + 1

    return {
        "applied": len(applied),
        "skipped": len(skipped),
        "errors": len(errors),
        "items_applied": applied[:50],
        "items_skipped": skipped[:50],
        "items_errors": errors[:50],
        "sheets": sheets_seen,
        "applied_by_sheet": by_sheet,
        "reason": import_reason,
        "release": release_info,
    }
