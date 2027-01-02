"""One databook document row for every file in the data room.

Document type, evidence tier, and basis come from the ontology document
types. The file id, and the page, sheet, block, and cell ids, stay the
ids from the document graph. A file that is not read stays in the register
with the reason.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from agetic_cdd_api.services_ontology import stamp

_ONTOLOGY = Path(__file__).resolve().parent / "databook_sql" / "DiligenceIQ_Databook_Ontology_v1.json"
_READABLE = {
    "pdf", "docx", "pptx", "xlsx", "xlsm", "xls", "csv", "txt", "md", "log",
    "png", "jpg", "jpeg", "tif", "tiff", "bmp", "webp", "gif",
}
_FORMAT = {
    "xlsx": "xlsx", "xlsm": "xlsx", "xls": "xls", "csv": "csv", "pdf": "pdf",
    "pptx": "pptx", "docx": "docx", "txt": "txt", "md": "txt", "log": "txt",
    "png": "image", "jpg": "image", "jpeg": "image", "tif": "image", "tiff": "image",
    "bmp": "image", "webp": "image", "gif": "image",
}
_BASIS = {"ACTUAL", "BUDGET", "FORECAST", "MGMT_CASE", "PRO_FORMA", "ADJUSTED", "MARKET_ESTIMATE", "SURVEY"}
_VERSION = re.compile(r"(?i)[\s._-]+(?:v(?:ersion)?[\s._-]*\d+|draft|final|copy)\b.*$")
_VERSION_NO = re.compile(r"(?i)\bv(?:ersion)?[\s._-]*(\d+)\b")
_ROOMS: dict[str, list[dict[str, Any]]] = {}
_TYPES: list[dict[str, Any]] | None = None


def document_type(doc_id: str) -> str | None:
    """The ontology document type recorded for a file."""
    row = document_row(doc_id)
    if row is None:
        return None
    return str(row.get("doc_type") or "") or None


def document_row(doc_id: str) -> dict[str, Any] | None:
    """The register row for one document id."""
    wanted = str(doc_id or "")
    if not wanted:
        return None
    for rows in _ROOMS.values():
        for row in rows:
            if row.get("doc_id") == wanted:
                return row
    return None


def update_document_type(
    deal: Any,
    file_name: str,
    doc_type: str,
    *,
    confidence: float | None = None,
    source: str = "fin_discovery",
    preferred_sheets: list[str] | tuple[str, ...] | None = None,
    suggested_sheet: str | None = None,
) -> dict[str, Any] | None:
    """Promote / retarget a register row's ontology ``doc_type`` (in-memory + SQL).

    Does not wipe facts — unlike a full register rebuild. Returns the updated
    row snapshot, or ``None`` when the file is not registered.
    """
    deal_id = _deal_id(deal)
    name = str(file_name or "").strip()
    type_id = str(doc_type or "").strip()
    if not deal_id or not name or not type_id:
        return None
    kind = _type_by_id(type_id)
    if kind is None:
        raise ValueError(f"unknown document type: {type_id}")

    rows = _ROOMS.get(deal_id)
    if not rows:
        rows = register_room(deal)
    row = next((item for item in rows if item.get("file_name") == name), None)
    if row is None:
        return None

    previous = str(row.get("doc_type") or "") or None
    conf = float(confidence) if confidence is not None else float(kind.get("confidence") or 0.9)
    conf = max(0.0, min(1.0, conf))
    row["doc_type"] = type_id
    row["doc_type_confidence"] = conf
    row["evidence_tier"] = str(kind.get("evidence_tier") or row.get("evidence_tier") or "C")
    basis = kind.get("basis")
    row["basis_default"] = basis if basis in _BASIS else row.get("basis_default")
    row["doc_type_source"] = str(source or "fin_discovery")
    row["doc_type_previous"] = previous
    sheets = [str(s).strip() for s in (preferred_sheets or []) if str(s).strip()]
    if sheets:
        row["preferred_sheets"] = sheets
    hint = str(suggested_sheet or (sheets[0] if sheets else "")).strip()
    if hint:
        row["suggested_sheet"] = hint
    _ROOMS[deal_id] = rows
    _update_doc_type(row)
    return dict(row)


def note_unread(deal_id: str, file_name: str, reason: str) -> None:
    """Keep an unread file in the register and record why.

    Fix 7 — prefer PARTIAL/FAILED when the reason names that outcome, instead of
    always collapsing to SKIPPED.
    """
    for row in _ROOMS.get(deal_id, []):
        if row.get("file_name") != file_name:
            continue
        text = " ".join(str(reason or "").split())
        upper = text.upper()
        if upper.startswith("FAILED") or " READ FAILED" in f" {upper}":
            status = "FAILED"
        elif upper.startswith("PARTIAL") or "UNREADABLE" in upper or "OCR GAP" in upper:
            status = "PARTIAL"
        else:
            status = "SKIPPED"
        row["status"] = status
        row["status_reason"] = text or "unread"
        _update_status(row)
        return


def note_reader_status(
    deal_id: str,
    file_name: str,
    status: str,
    reason: str | None,
    *,
    facts_count: int = 0,
) -> None:
    """Record the READ, PARTIAL or FAILED outcome of a document-type reader."""
    allowed = {"READ", "PARTIAL", "FAILED"}
    chosen = status if status in allowed else "FAILED"
    for row in _ROOMS.get(deal_id, []):
        if row.get("file_name") != file_name:
            continue
        row["status"] = chosen
        row["status_reason"] = None if not reason else " ".join(str(reason).split())
        row["facts_count"] = int(facts_count)
        _update_status(row)
        return


def register_room(deal: Any) -> list[dict[str, Any]]:
    """Write the register. The row count equals the file count, including skipped files."""
    files = _files(deal)
    deal_id = _deal_id(deal)
    hashed = [(path, hashlib.sha256(path.read_bytes()).hexdigest()) for path in files]
    cached = _ROOMS.get(deal_id)
    if cached and _hashes_match(cached, hashed) and _ontology_current(cached):
        return cached
    loaded = _load_sql_rows(deal_id)
    if loaded and _hashes_match(loaded, hashed):
        if not _ontology_current(loaded):
            loaded = _reclassify_rows(deal, loaded, hashed)
            _persist_reclassification(deal_id, loaded)
        else:
            refreshed = _reclassify_spreadsheet_rows(deal, loaded, hashed)
            if any(
                str(before.get("doc_type") or "") != str(after.get("doc_type") or "")
                for before, after in zip(loaded, refreshed)
            ):
                loaded = refreshed
                _persist_reclassification(deal_id, loaded)
        _ROOMS[deal_id] = loaded
        return loaded
    ranked = _ranks(files)
    rows = [
        stamp(_row(deal, path, data, doc_id, ranked[path.name]))
        for path, data, doc_id in _identify(hashed)
    ]
    _ROOMS[deal_id] = rows
    _persist(deal_id, rows)
    return rows


def _files(deal: Any) -> list[Path]:
    from agetic_cdd_api.services_vdr import documents_dir

    root = documents_dir(deal)
    files = [path for path in root.iterdir() if path.is_file() and not path.name.startswith(".")]
    return sorted(files, key=lambda path: path.name)


def _hashes_match(rows: list[dict[str, Any]], hashed: list[tuple[Path, str]]) -> bool:
    left = {(str(row.get("file_name") or ""), str(row.get("sha256") or "")) for row in rows}
    right = {(path.name, digest) for path, digest in hashed}
    return left == right and len(rows) == len(hashed)


def _load_sql_rows(deal_id: str) -> list[dict[str, Any]] | None:
    """Reuse a persisted register when the on-disk file set has not changed."""
    from agetic_cdd_api.settings import settings

    url = settings.databook_database_url.strip()
    if not url or not deal_id or not _deal_exists(url, deal_id):
        return None
    from agetic_cdd_api.services_databook_migrate import psql

    result = psql(
        url,
        "SELECT COALESCE(json_agg(row_to_json(document) ORDER BY file_name), '[]'::json) "
        f"FROM document WHERE deal_id = {_text(deal_id)};",
    )
    if result.returncode != 0:
        return None
    payload = result.stdout.strip()
    if not payload:
        return None
    try:
        raw = json.loads(payload.splitlines()[-1] if "\n" in payload else payload)
    except json.JSONDecodeError:
        # psql may wrap aligned output; try the last non-empty line that looks like JSON.
        for line in reversed(payload.splitlines()):
            text = line.strip()
            if text.startswith("["):
                try:
                    raw = json.loads(text)
                    break
                except json.JSONDecodeError:
                    continue
        else:
            return None
    if not isinstance(raw, list) or not raw:
        return None
    rows: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        rows.append(
            {
                "doc_id": str(item.get("doc_id") or ""),
                "deal_id": str(item.get("deal_id") or deal_id),
                "file_name": str(item.get("file_name") or ""),
                "path": str(item.get("path") or item.get("file_name") or ""),
                "format": str(item.get("format") or ""),
                "doc_type": str(item.get("doc_type") or ""),
                "doc_type_confidence": float(item.get("doc_type_confidence") or 0),
                "version_group": str(item.get("version_group") or ""),
                "version_rank": int(item.get("version_rank") or 1),
                "is_primary": bool(item.get("is_primary")),
                "in_data_room": True,
                "basis_default": item.get("basis_default"),
                "evidence_tier": str(item.get("evidence_tier") or "C"),
                "status": str(item.get("status") or "READ"),
                "status_reason": item.get("status_reason"),
                "facts_count": int(item.get("facts_count") or 0),
                "sha256": str(item.get("sha256") or ""),
                "part_ids": [],
                "ontology_version": str(item.get("ontology_version") or ""),
            }
        )
    return rows or None


def _identify(hashed: list[tuple[Path, str]]) -> list[tuple[Path, bytes, str]]:
    """Use the content id. A second file with the same bytes keeps its own row."""
    identified: list[tuple[Path, bytes, str]] = []
    used: set[str] = set()
    for path, digest in hashed:
        data = path.read_bytes()
        doc_id = "doc_" + digest[:16]
        if doc_id in used:
            doc_id = f"{doc_id}_{hashlib.sha256(path.name.encode()).hexdigest()[:8]}"
        used.add(doc_id)
        identified.append((path, data, doc_id))
    return identified


def _row(deal: Any, path: Path, data: bytes, doc_id: str, rank: tuple[str, int]) -> dict[str, Any]:
    graph, error = _graph(path)
    parts = list(graph.get("parts") or [])
    if not parts:
        parts = [{"id": doc_id, "level": "document", "text": "", "usable_as_source": False}]
    suffix = path.suffix.lower().lstrip(".")
    status, reason = _status(path, suffix, parts, error)
    kind = _kind(path, parts, _text_of(parts))
    group, version_rank = rank
    return {
        "doc_id": doc_id,
        "deal_id": _deal_id(deal),
        "file_name": path.name,
        "path": path.name,
        "format": _FORMAT.get(suffix, "other"),
        "doc_type": kind["id"],
        "doc_type_confidence": kind["confidence"],
        "version_group": group,
        "version_rank": version_rank,
        "is_primary": version_rank == 1,
        "in_data_room": True,
        "basis_default": kind["basis"] if kind["basis"] in _BASIS else None,
        "evidence_tier": kind["evidence_tier"],
        "status": status,
        "status_reason": reason,
        "facts_count": 0,
        "sha256": hashlib.sha256(data).hexdigest(),
        "part_ids": [str(part.get("id")) for part in parts],
    }


def _graph(path: Path) -> tuple[dict[str, Any], str | None]:
    from agetic_cdd_api.services_document_graph import read_document

    try:
        return read_document(path), None
    except Exception as exc:
        return {}, " ".join(str(exc).split())[:240] or "read failed"


def _status(path: Path, suffix: str, parts: list[dict[str, Any]], error: str | None) -> tuple[str, str | None]:
    """Fix 7 — honest PARTIAL/FAILED for OCR gaps and unreadable page images."""
    if error:
        return "FAILED", error
    if path.stat().st_size == 0:
        return "SKIPPED", "file is empty"
    if suffix not in _READABLE:
        return "SKIPPED", "format is not read"

    usable = [p for p in parts if p.get("usable_as_source") and (p.get("text") or "").strip()]
    ocr_parts = [
        p
        for p in parts
        if p.get("level") in {"block", "cell"}
        and (
            str((p.get("locator") or {}).get("extraction") or "").upper() in {"OCR", "PAGE_IMAGE"}
            or p.get("image_kind")
            or p.get("ocr")
        )
    ]
    attempted_ocr = any(p.get("ocr_attempted") for p in parts) or bool(ocr_parts)

    if usable and ocr_parts and any(not (p.get("text") or "").strip() for p in parts if p.get("ocr_attempted")):
        return "PARTIAL", "OCR gaps on some pages"
    if usable and attempted_ocr and suffix in {"pdf", "png", "jpg", "jpeg", "tif", "tiff", "bmp", "webp", "gif"}:
        # Text recovered via OCR/page image — treat as partial when bbox missing on OCR blocks.
        missing_bbox = [
            p
            for p in usable
            if (p.get("image_kind") or str((p.get("locator") or {}).get("extraction") or "").upper() in {"OCR", "PAGE_IMAGE"})
            and not (p.get("locator") or {}).get("bbox")
        ]
        if missing_bbox:
            return "PARTIAL", "OCR text without full page bbox"
        if ocr_parts:
            return "PARTIAL", "source text from OCR / page image"
    if usable:
        return "READ", None
    if attempted_ocr or suffix in {"pdf", "png", "jpg", "jpeg", "tif", "tiff", "bmp", "webp", "gif"}:
        return "FAILED", "unreadable — OCR returned no usable text"
    return "SKIPPED", "no text returned"


def _kind(path: Path, parts: list[dict[str, Any]], text: str) -> dict[str, Any]:
    blocks = [part for part in parts if part.get("level") in {"block", "cell"} and part.get("text")]
    if blocks and all(part.get("pointer") for part in blocks):
        pointer = _type_by_id("POINTER_NOTE")
        if pointer:
            return {**pointer, "confidence": 0.9}
    sheets = _sheet_names(parts)
    shaped = _kind_from_shape(path, sheets, text)
    haystack = f" {_norm_name(path.stem)} {_norm_name(text)} {' '.join(_norm_name(name) for name in sheets)} "
    best: dict[str, Any] | None = None
    best_score = (0, 0)
    for kind in _document_types():
        hits = [hint for hint in kind["hints"] if _hint_hit(haystack, hint)]
        score = (len(hits), sum(len(hint) for hint in hits))
        if score[0] and score > best_score:
            best, best_score = kind, score
    if shaped is not None:
        chosen = _type_by_id(str(shaped["id"]))
        if chosen:
            return {**chosen, "confidence": float(shaped.get("confidence") or 0.8)}
    if best is None:
        fallback = _type_by_id("CORPORATE_DOCS") or _document_types()[0]
        return {**fallback, "confidence": 0.2}
    return {**best, "confidence": round(min(1.0, best_score[0] / max(len(best["hints"]), 1)), 2)}


def _hint_hit(haystack: str, hint: str) -> bool:
    needle = hint.lower().strip()
    if len(needle) <= 3:
        return re.search(rf"(?<![a-z0-9]){re.escape(needle)}(?![a-z0-9])", haystack) is not None
    return needle in haystack


def _text_of(parts: list[dict[str, Any]]) -> str:
    texts = [str(part.get("text") or "") for part in parts if part.get("level") in {"block", "cell"}]
    texts.extend(_sheet_names(parts))
    return " ".join(texts)


def _norm_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()


def _sheet_names(parts: list[dict[str, Any]]) -> list[str]:
    names: list[str] = []
    for part in parts:
        locator = part.get("locator") or {}
        sheet = str(locator.get("sheet") or "").strip()
        if sheet and sheet not in names:
            names.append(sheet)
        if part.get("level") == "sheet" and str(part.get("text") or "").strip():
            title = str(part.get("text") or "").strip()
            if title not in names:
                names.append(title)
    return names


def _kind_from_shape(path: Path, sheets: list[str], text: str) -> dict[str, Any] | None:
    """Prefer a document type when the file name or sheet shape is decisive."""
    name = _norm_name(path.stem)
    sheet_blob = " ".join(_norm_name(item) for item in sheets)
    names = f"{name} {sheet_blob}"
    blob = f"{names} {_norm_name(text[:4000])}"
    if re.search(r"\b(tam|sam|som|market sizing|addressable market)\b", names):
        return {"id": "MKT_SIZING_MODEL", "rank": 3, "confidence": 0.86}
    if "investor workbook" in name or "investor workbook" in blob:
        return {"id": "FIN_INVESTOR_WORKBOOK", "rank": 3, "confidence": 0.88}
    if re.search(r"\bmonthly\b", name) and re.search(r"\b(p l|pnl|balance sheet|cash flow|financials)\b", f"{name} {sheet_blob}"):
        return {"id": "FIN_MGMT_ACCOUNTS", "rank": 3, "confidence": 0.86}
    if re.search(r"\b(forecast|projection|financial model)\b", name):
        return {"id": "FIN_MGMT_MODEL", "rank": 2, "confidence": 0.8}
    if re.search(r"\b(customer list|revenue by customer|concentration)\b", names):
        return {"id": "KPI_CUSTOMER_LIST", "rank": 2, "confidence": 0.74}
    if re.search(r"\b(headcount|employee census|payroll)\b", names):
        return {"id": "HR_PAYROLL_EXTRACT", "rank": 2, "confidence": 0.74}
    if re.search(r"\b(budget)\b", name):
        return {"id": "FIN_BUDGET", "rank": 2, "confidence": 0.8}
    return None


def _ontology_current(rows: list[dict[str, Any]]) -> bool:
    from agetic_cdd_api.services_ontology import load_ontology

    version = load_ontology().version
    return bool(rows) and all(str(row.get("ontology_version") or "") == version for row in rows)


def _reclassify_spreadsheet_rows(deal: Any, rows: list[dict[str, Any]], hashed: list[tuple[Path, str]]) -> list[dict[str, Any]]:
    """Refresh spreadsheet types after the classifier changes, without wiping lineage."""
    by_name = {path.name: path for path, _digest in hashed}
    refreshed: list[dict[str, Any]] = []
    for row in rows:
        path = by_name.get(str(row.get("file_name") or ""))
        updated = dict(row)
        if path is not None and path.suffix.lower() in {".xlsx", ".xlsm", ".xls", ".csv"}:
            graph, _error = _graph(path)
            parts = list(graph.get("parts") or [])
            kind = _kind(path, parts, _text_of(parts))
            updated["doc_type"] = kind["id"]
            updated["doc_type_confidence"] = kind["confidence"]
            updated["basis_default"] = kind["basis"] if kind["basis"] in _BASIS else None
            updated["evidence_tier"] = kind["evidence_tier"]
        refreshed.append(stamp(updated))
    return refreshed


def _reclassify_rows(deal: Any, rows: list[dict[str, Any]], hashed: list[tuple[Path, str]]) -> list[dict[str, Any]]:
    """Refresh document type and ontology version without deleting stored lineage."""
    by_name = {path.name: path for path, _digest in hashed}
    refreshed: list[dict[str, Any]] = []
    for row in rows:
        path = by_name.get(str(row.get("file_name") or ""))
        updated = dict(row)
        if path is not None and path.suffix.lower() in {".xlsx", ".xlsm", ".xls", ".csv", ".pptx", ".docx", ".txt"}:
            graph, _error = _graph(path)
            parts = list(graph.get("parts") or [])
            kind = _kind(path, parts, _text_of(parts))
            updated["doc_type"] = kind["id"]
            updated["doc_type_confidence"] = kind["confidence"]
            updated["basis_default"] = kind["basis"] if kind["basis"] in _BASIS else None
            updated["evidence_tier"] = kind["evidence_tier"]
        elif path is not None:
            kind = _kind(path, [], "")
            if kind["confidence"] >= 0.7:
                updated["doc_type"] = kind["id"]
                updated["doc_type_confidence"] = kind["confidence"]
                updated["basis_default"] = kind["basis"] if kind["basis"] in _BASIS else None
                updated["evidence_tier"] = kind["evidence_tier"]
        refreshed.append(stamp(updated))
    return refreshed


def _persist_reclassification(deal_id: str, rows: list[dict[str, Any]]) -> None:
    from agetic_cdd_api.settings import settings

    url = settings.databook_database_url.strip()
    if not url or not _deal_exists(url, deal_id):
        return
    from agetic_cdd_api.services_databook_migrate import psql

    statements = []
    for row in rows:
        basis = row.get("basis_default")
        basis_sql = "NULL" if not basis else _text(basis)
        statements.append(
            "UPDATE document SET "
            f"doc_type = {_text(row['doc_type'])}, "
            f"doc_type_confidence = {float(row.get('doc_type_confidence') or 0)}, "
            f"evidence_tier = {_text(row.get('evidence_tier') or 'C')}, "
            f"basis_default = {basis_sql}, "
            f"ontology_version = {_text(row.get('ontology_version') or '')} "
            f"WHERE doc_id = {_text(row['doc_id'])};"
        )
    if not statements:
        return
    result = psql(url, " ".join(statements))
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "document reclassification failed")


def _ranks(files: list[Path]) -> dict[str, tuple[str, int]]:
    groups: dict[str, list[Path]] = {}
    for path in files:
        groups.setdefault(_group_key(path.name), []).append(path)
    ranked: dict[str, tuple[str, int]] = {}
    for key, members in groups.items():
        ordered = sorted(members, key=lambda path: (_version_number(path.name), path.name), reverse=True)
        for index, path in enumerate(ordered, start=1):
            ranked[path.name] = (key, index)
    return ranked


def _group_key(name: str) -> str:
    stem = Path(name).stem
    return (_VERSION.sub("", stem) or stem).strip().lower()


def _version_number(name: str) -> int:
    match = _VERSION_NO.search(Path(name).stem)
    return int(match.group(1)) if match else 0


def _document_types() -> list[dict[str, Any]]:
    global _TYPES
    if _TYPES is None:
        payload = json.loads(_ONTOLOGY.read_text(encoding="utf-8"))
        _TYPES = [_public_type(item) for item in payload.get("document_types") or [] if item.get("id")]
    return list(_TYPES)


def _public_type(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(item["id"]),
        "evidence_tier": str(item.get("evidence_tier") or "C"),
        "basis": item.get("default_basis"),
        "hints": [str(hint) for hint in item.get("recognition_hints") or [] if str(hint).strip()],
    }


def _type_by_id(type_id: str) -> dict[str, Any] | None:
    return next((kind for kind in _document_types() if kind["id"] == type_id), None)


def _deal_id(deal: Any) -> str:
    return str(getattr(deal, "id", None) or getattr(deal, "slug", None) or "")


def _update_status(row: dict[str, Any]) -> None:
    from agetic_cdd_api.settings import settings

    url = settings.databook_database_url.strip()
    if not url or not _deal_exists(url, str(row["deal_id"])):
        return
    from agetic_cdd_api.services_databook_migrate import psql

    reason = "NULL" if not row.get("status_reason") else _text(row["status_reason"])
    sql = (
        f"UPDATE document SET status = {_text(row.get('status') or 'SKIPPED')}, "
        f"status_reason = {reason}, facts_count = {int(row.get('facts_count') or 0)} "
        f"WHERE doc_id = {_text(row['doc_id'])};"
    )
    result = psql(url, sql)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "document status update failed")


def _update_doc_type(row: dict[str, Any]) -> None:
    """Persist a single-row doc_type change without deleting facts."""
    from agetic_cdd_api.settings import settings

    url = settings.databook_database_url.strip()
    if not url or not _deal_exists(url, str(row["deal_id"])):
        return
    from agetic_cdd_api.services_databook_migrate import psql

    basis = row.get("basis_default")
    basis_sql = "NULL" if not basis else _text(basis)
    sql = (
        "UPDATE document SET "
        f"doc_type = {_text(row['doc_type'])}, "
        f"doc_type_confidence = {float(row.get('doc_type_confidence') or 0)}, "
        f"evidence_tier = {_text(row.get('evidence_tier') or 'C')}, "
        f"basis_default = {basis_sql} "
        f"WHERE doc_id = {_text(row['doc_id'])};"
    )
    result = psql(url, sql)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "document type update failed")


def _persist(deal_id: str, rows: list[dict[str, Any]]) -> None:
    from agetic_cdd_api.settings import settings

    url = settings.databook_database_url.strip()
    if not url or not _deal_exists(url, deal_id):
        return
    from agetic_cdd_api.services_databook_migrate import psql

    quoted = _text(deal_id)
    keep = ", ".join(_text(row["doc_id"]) for row in rows) or "NULL"
    script = (
        f"DELETE FROM mapping_decision WHERE deal_id = {quoted}; "
        f"DELETE FROM source_location WHERE doc_id IN ("
        f"SELECT doc_id FROM document WHERE deal_id = {quoted} AND doc_id NOT IN ({keep})); "
        f"UPDATE fact SET doc_id = NULL WHERE deal_id = {quoted} AND doc_id IN ("
        f"SELECT doc_id FROM document WHERE deal_id = {quoted} AND doc_id NOT IN ({keep})); "
        f"DELETE FROM document WHERE deal_id = {quoted} AND doc_id NOT IN ({keep}); "
        + " ".join(_insert_sql(row) for row in rows)
        + f" UPDATE fact SET doc_id = document.doc_id FROM document "
        f"WHERE fact.deal_id = {quoted} AND document.deal_id = {quoted} "
        f"AND fact.mapping->>'file_name' = document.file_name "
        f"AND (fact.doc_id IS NULL OR fact.doc_id <> document.doc_id); "
        f"UPDATE document SET facts_count = ("
        f"SELECT COUNT(*) FROM fact WHERE fact.deal_id = {quoted} AND fact.doc_id = document.doc_id"
        f") WHERE document.deal_id = {quoted};"
    )
    result = psql(url, script)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "document register failed")


def restamp_document_facts(deal_id: str) -> None:
    """Rebind fact provenance and restamp each document's stored fact count."""
    from agetic_cdd_api.settings import settings

    url = settings.databook_database_url.strip()
    if not url or not deal_id or not _deal_exists(url, deal_id):
        return
    from agetic_cdd_api.services_databook_migrate import psql

    quoted = _text(deal_id)
    result = psql(
        url,
        f"UPDATE fact SET doc_id = document.doc_id FROM document "
        f"WHERE fact.deal_id = {quoted} AND document.deal_id = {quoted} "
        f"AND fact.mapping->>'file_name' = document.file_name "
        f"AND (fact.doc_id IS NULL OR fact.doc_id <> document.doc_id); "
        f"UPDATE document SET facts_count = ("
        f"SELECT COUNT(*) FROM fact WHERE fact.deal_id = {quoted} AND fact.doc_id = document.doc_id"
        f") WHERE document.deal_id = {quoted};",
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "document fact restamp failed")


def _deal_exists(url: str, deal_id: str) -> bool:
    from agetic_cdd_api.services_databook_migrate import psql

    result = psql(url, f"SELECT deal_id FROM deal WHERE deal_id = {_text(deal_id)}")
    return result.returncode == 0 and deal_id in result.stdout


def _insert_sql(row: dict[str, Any]) -> str:
    reason = "NULL" if not row.get("status_reason") else _text(row["status_reason"])
    basis = "NULL" if not row.get("basis_default") else _text(row["basis_default"])
    return (
        "INSERT INTO document ("
        "doc_id, deal_id, ontology_version, file_name, path, format, doc_type, doc_type_confidence, "
        "version_group, version_rank, is_primary, in_data_room, basis_default, evidence_tier, "
        "status, status_reason, facts_count, sha256"
        ") VALUES ("
        f"{_text(row['doc_id'])}, {_text(row['deal_id'])}, {_text(row['ontology_version'])}, "
        f"{_text(row['file_name'])}, {_text(row['path'])}, {_text(row['format'])}, {_text(row['doc_type'])}, "
        f"{float(row['doc_type_confidence'])}, {_text(row['version_group'])}, {int(row['version_rank'])}, "
        f"{'true' if row['is_primary'] else 'false'}, true, {basis}, {_text(row['evidence_tier'])}, "
        f"{_text(row['status'])}, {reason}, {int(row.get('facts_count') or 0)}, {_text(row['sha256'])}"
        ") ON CONFLICT (doc_id) DO UPDATE SET "
        "ontology_version = EXCLUDED.ontology_version, "
        "file_name = EXCLUDED.file_name, "
        "path = EXCLUDED.path, "
        "format = EXCLUDED.format, "
        "doc_type = EXCLUDED.doc_type, "
        "doc_type_confidence = EXCLUDED.doc_type_confidence, "
        "version_group = EXCLUDED.version_group, "
        "version_rank = EXCLUDED.version_rank, "
        "is_primary = EXCLUDED.is_primary, "
        "in_data_room = EXCLUDED.in_data_room, "
        "basis_default = EXCLUDED.basis_default, "
        "evidence_tier = EXCLUDED.evidence_tier, "
        "status = EXCLUDED.status, "
        "status_reason = EXCLUDED.status_reason, "
        "sha256 = EXCLUDED.sha256;"
    )


def _text(value: object) -> str:
    return "'" + str(value).replace("'", "''") + "'"
