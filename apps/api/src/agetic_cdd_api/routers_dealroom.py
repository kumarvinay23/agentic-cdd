"""Deal room dashboard and VDR routes."""

from __future__ import annotations

import mimetypes
from enum import Enum

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from agetic_cdd_api.db import get_db
from agetic_cdd_api.deps import AuthContext, get_current_auth
from agetic_cdd_api.pipeline_catalog import total_agent_count
from agetic_cdd_api.services_analyze import (
    run_phase1_analyze_background,
    schedule_analyze,
)
from agetic_cdd_api.services_databook import (
    deep_databook,
    get_data_quality,
    get_databook_summary,
    get_file_register,
    list_databook_findings,
    list_databook_rows,
    rescan_databook,
    reread_databook_document,
)
from agetic_cdd_api.services_databook_source import lines_for_deal, view_for_deal
from agetic_cdd_api.services_databook_consume import (
    filter_material_promoted,
    load_promoted_metrics,
)
from agetic_cdd_api.services_databook_release import create_release, list_releases
from agetic_cdd_api.services_databook_store import load_current_release
from agetic_cdd_api.services_databook_excel import (
    build_databook_export_csv_zip,
    build_editable_workbook,
    import_edited_workbook,
)
from agetic_cdd_api.services_databook_decisions import (
    accept_conflict,
    confirm_row,
    correct_row,
    drop_row,
    exclude_row,
    load_decisions,
    remap_row,
    vouch_row,
)
from agetic_cdd_api.services_databook_models import RowStatus
from agetic_cdd_api.services_deals import deal_to_dict, get_deal
from agetic_cdd_api.services_evidence import analyze_vdr, load_evidence_graph
from agetic_cdd_api.services_library import library_index_stats, reingest_deal_library
from agetic_cdd_api.services_pipeline import ingestion_status, merge_roadmap_with_runs
from agetic_cdd_api.services_vdr import (
    delete_vdr_file,
    list_vdr_docs,
    preview_vdr_file,
    sync_vdr_from_disk,
    upload_vdr_file,
    vdr_file_for_download,
    vdr_health,
)

router = APIRouter(tags=["dealroom"])


class DatabookRowStatusFilter(str, Enum):
    """Allowed ``status`` query values for databook rows (subset of RowStatus)."""

    candidate = RowStatus.CANDIDATE.value
    held_out = RowStatus.HELD_OUT.value
    dropped = RowStatus.DROPPED.value
    promoted = RowStatus.PROMOTED.value
    vouched = RowStatus.VOUCHED.value


@router.get("/deal-rooms/{deal_id}/dashboard")
def deal_dashboard(
    deal_id: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    """Sync handler so VDR scan + roadmap queries run in FastAPI's threadpool."""
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    deal = sync_vdr_from_disk(db, deal)
    roadmap = merge_roadmap_with_runs(db, deal_id=deal.id)
    total = max(0, int(total_agent_count() or 0))
    completed = sum(p.get("completedAgents", 0) for p in roadmap)
    ready_docs = sum(1 for d in list_vdr_docs(deal) if d.get("status") == "ready")
    return {
        "success": True,
        "data": {
            "dealRoom": {
                "uuid": deal.id,
                "id": deal.id,
                "name": deal.name,
                "status": deal.status,
                "slug": deal.slug,
                "sector": deal.sector,
            },
            "deal": deal_to_dict(deal),
            "workflowCompletion": {
                "totalAgents": total,
                "completedAgents": completed,
                "completionPercentage": round((completed / total) * 100) if total else 0,
            },
            "dataRoomStatus": {
                "processedDocuments": ready_docs,
                "totalDocuments": deal.docs_count,
                "totalSizeBytes": deal.vdr_bytes,
            },
            "assignedTeams": [],
            "workflowRoadmap": roadmap,
            "recentActivity": [],
            "reportStatus": {
                "hasReports": deal.reports_ready > 0,
                "generatedReports": [],
            },
        },
    }


@router.get("/portfolios/{deal_id}/cdd/health")
def cdd_health(
    deal_id: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    """Lightweight VDR health after a disk sync (file counts / ready status)."""
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    deal = sync_vdr_from_disk(db, deal)
    return vdr_health(deal)


@router.get("/portfolios/{deal_id}/cdd/vdr")
def cdd_vdr_list(
    deal_id: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    deal = sync_vdr_from_disk(db, deal)
    docs = list_vdr_docs(deal)
    ingestion = ingestion_status(db, deal=deal)
    return {
        "vdr": [d["filename"] for d in docs],
        "data": docs,
        "ingestion": ingestion,
    }


@router.get("/portfolios/{deal_id}/cdd/ingestion")
def cdd_ingestion_status(
    deal_id: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    return {"success": True, "data": ingestion_status(db, deal=deal)}


@router.get("/portfolios/{deal_id}/cdd/library/stats")
def cdd_library_stats(
    deal_id: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    return {"success": True, "data": library_index_stats(deal)}


@router.post("/portfolios/{deal_id}/cdd/library/reingest")
def cdd_library_reingest(
    deal_id: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    """Rebuild library chunks + FTS search index from VDR files on disk."""
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    return reingest_deal_library(db, deal=deal)


@router.post("/portfolios/{deal_id}/cdd/vdr/analyze")
def cdd_vdr_analyze(
    deal_id: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    return analyze_vdr(db, org_id=auth.organization.id, deal_id=deal_id)


@router.get("/portfolios/{deal_id}/cdd/vdr/graph")
def cdd_vdr_graph(
    deal_id: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    return load_evidence_graph(db, org_id=auth.organization.id, deal_id=deal_id)


@router.post("/portfolios/{deal_id}/cdd/analyze", status_code=status.HTTP_202_ACCEPTED)
def cdd_analyze(
    deal_id: str,
    background_tasks: BackgroundTasks,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    """Queue Phase-1 VDR classify. Background worker opens a fresh DB session."""
    payload = schedule_analyze(db, org_id=auth.organization.id, deal_id=deal_id)
    background_tasks.add_task(
        run_phase1_analyze_background,
        org_id=auth.organization.id,
        deal_id=deal_id,
    )
    return {"success": True, "data": payload}


@router.get("/portfolios/{deal_id}/cdd/vdr/files/{filename}/preview")
def cdd_vdr_preview(
    deal_id: str,
    filename: str,
    sheet: str | None = Query(default=None, max_length=200),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    """Sheet or text preview of a data-room file cited by a databook figure."""
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    return {"success": True, "data": preview_vdr_file(deal, filename, sheet=sheet)}


@router.get("/portfolios/{deal_id}/cdd/vdr/files/{filename}")
def cdd_vdr_download(
    deal_id: str,
    filename: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> FileResponse:
    """Download a VDR file. ``filename`` is a single path segment (no ``/``); traversal is rejected."""
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    path = vdr_file_for_download(deal, filename)
    media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return FileResponse(path, media_type=media_type, filename=path.name)


@router.post("/portfolios/{deal_id}/cdd/vdr/upload")
async def cdd_vdr_upload(
    deal_id: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
    file: UploadFile = File(...),
) -> dict:
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    deal = await upload_vdr_file(db, deal, file)
    docs = list_vdr_docs(deal)
    return {
        "success": True,
        "data": {
            "deal": deal_to_dict(deal),
            "vdr": docs,
        },
    }


@router.post("/portfolios/{deal_id}/cdd/sync")
def cdd_sync(
    deal_id: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    """Explicit VDR resync from disk (same payload shape as health after sync)."""
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    deal = sync_vdr_from_disk(db, deal)
    return {"success": True, "data": vdr_health(deal)}


@router.delete("/portfolios/{deal_id}/cdd/vdr/{filename}")
async def cdd_vdr_delete(
    deal_id: str,
    filename: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    """Delete a VDR file. ``filename`` is a single path segment; traversal is rejected."""
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    deal = await delete_vdr_file(db, deal, filename)
    return {
        "success": True,
        "data": {"vdr": list_vdr_docs(deal), "deal": deal_to_dict(deal)},
    }


@router.get("/portfolios/{deal_id}/cdd/databook")
def cdd_databook_summary(
    deal_id: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    summary = get_databook_summary(deal, ensure=False)
    return {"success": True, "data": summary.model_dump(mode="json")}


@router.get("/portfolios/{deal_id}/cdd/databook/view")
def cdd_databook_view(
    deal_id: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    """Financial history + DQ chips. Source follows databook_ui_source."""
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    view = view_for_deal(deal)
    return {"success": True, "data": view.model_dump(mode="json")}


@router.get("/portfolios/{deal_id}/cdd/databook/lines")
def cdd_databook_lines(
    deal_id: str,
    q: str = Query(default="", max_length=400),
    unmapped: bool = Query(default=False),
    issue: str | None = Query(default=None, max_length=40),
    limit: int | None = Query(default=None, ge=0),
    offset: int = Query(default=0, ge=0),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    """All line items inventory — body key is ``rows``. Source follows databook_ui_source."""
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    lines = lines_for_deal(
        deal,
        q=q,
        unmapped=unmapped,
        issue=issue,
        limit=limit,
        offset=offset,
    )
    return {"success": True, "data": lines.model_dump(mode="json")}


@router.get("/portfolios/{deal_id}/cdd/vdr/databook")
def cdd_vdr_databook_view(
    deal_id: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    """Shim for remote DiligenceIQ URL pattern → ontology `/view`."""
    return cdd_databook_view(deal_id, auth=auth, db=db)


@router.get("/portfolios/{deal_id}/cdd/vdr/databook/lines")
def cdd_vdr_databook_lines(
    deal_id: str,
    q: str = Query(default="", max_length=400),
    unmapped: bool = Query(default=False),
    issue: str | None = Query(default=None, max_length=40),
    limit: int | None = Query(default=None, ge=0),
    offset: int = Query(default=0, ge=0),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    """Shim for remote DiligenceIQ URL pattern → ontology `/lines`."""
    return cdd_databook_lines(
        deal_id,
        q=q,
        unmapped=unmapped,
        issue=issue,
        limit=limit,
        offset=offset,
        auth=auth,
        db=db,
    )


@router.post("/portfolios/{deal_id}/cdd/databook/rescan")
def cdd_databook_rescan(
    deal_id: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    summary = rescan_databook(deal)
    return {"success": True, "data": summary.model_dump(mode="json")}


@router.post("/portfolios/{deal_id}/cdd/databook/deep")
def cdd_databook_deep(
    deal_id: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    """Re-extract all VDR originals into the library, then Rescan (decision replay)."""
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    summary = deep_databook(db, deal)
    return {"success": True, "data": summary.model_dump(mode="json")}


@router.get("/portfolios/{deal_id}/cdd/databook/rows")
def cdd_databook_rows(
    deal_id: str,
    status: DatabookRowStatusFilter | None = None,
    metric: str | None = Query(default=None, max_length=120),
    material: bool = Query(default=False, description="Only headline FY metrics (revenue, ebitda, …)"),
    min_abs: float | None = Query(default=None, ge=0, description="Drop absolute values below this floor"),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    status_value = status.value if status is not None else None
    rows = list_databook_rows(
        deal,
        status=status_value,
        metric=metric,
        material_only=material,
        min_abs=min_abs,
    )
    return {"success": True, "data": {"items": rows, "total": len(rows)}}


@router.get("/portfolios/{deal_id}/cdd/databook/findings")
def cdd_databook_findings(
    deal_id: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    findings = list_databook_findings(deal)
    return {"success": True, "data": {"items": findings, "total": len(findings)}}


@router.get("/portfolios/{deal_id}/cdd/databook/file-register")
def cdd_databook_file_register(
    deal_id: str,
    rebuild: bool = Query(default=False),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    """Phase 1 file register (relevance, basis, source ladder, set-aside)."""
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    register = get_file_register(deal, ensure=rebuild or True)
    return {"success": True, "data": register}


@router.get("/portfolios/{deal_id}/cdd/databook/release")
def cdd_databook_current_release(
    deal_id: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    """Current immutable released databook (proven / doubtful / missing cells)."""
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    release = load_current_release(deal)
    return {
        "success": True,
        "data": release.model_dump(mode="json") if release else None,
    }


@router.get("/portfolios/{deal_id}/cdd/databook/releases")
def cdd_databook_releases(
    deal_id: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    items = list_releases(deal)
    return {"success": True, "data": {"items": items, "total": len(items)}}


class DatabookReleaseBody(BaseModel):
    note: str | None = None


@router.post("/portfolios/{deal_id}/cdd/databook/release")
def cdd_databook_create_release(
    deal_id: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
    body: DatabookReleaseBody = DatabookReleaseBody(),
) -> dict:
    """Publish a new immutable release from the working store (manual)."""
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    note = (body.note or "").strip() or None
    release = create_release(deal, source="manual", note=note)
    summary = get_databook_summary(deal, ensure=False)
    return {
        "success": True,
        "data": {
            "release": release.model_dump(mode="json"),
            "summary": summary.model_dump(mode="json"),
        },
    }


@router.get("/portfolios/{deal_id}/cdd/databook/promoted")
def cdd_databook_promoted(
    deal_id: str,
    material: bool = Query(default=False),
    min_abs: float | None = Query(default=None, ge=0),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    metrics = filter_material_promoted(
        load_promoted_metrics(deal),
        material_only=material,
        min_abs=min_abs,
    )
    return {
        "success": True,
        "data": {"metrics": [m.model_dump(mode="json") for m in metrics], "total": len(metrics)},
    }


@router.get("/portfolios/{deal_id}/cdd/databook/promoted.csv")
def cdd_databook_promoted_csv(
    deal_id: str,
    material: bool = Query(default=False),
    min_abs: float | None = Query(default=None, ge=0),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    """CSV export of every Databook tab as a zip (legacy path name kept).

    ``material`` / ``min_abs`` remain accepted for API compatibility; the zip
    always includes Financial history, Needs review, Validation pack,
    Derived data and Findings.
    """
    from fastapi.responses import Response

    _ = (material, min_abs)  # retained for callers; full pack is exported
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    body = build_databook_export_csv_zip(deal)
    return Response(
        content=body,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{deal.slug or deal_id}-databook.csv.zip"',
        },
    )


@router.get("/portfolios/{deal_id}/cdd/databook/export.xlsx")
def cdd_databook_export_xlsx(
    deal_id: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    from fastapi.responses import Response

    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    body = build_editable_workbook(deal)
    return Response(
        content=body,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{deal.slug or deal_id}-databook.xlsx"',
        },
    )


@router.post("/portfolios/{deal_id}/cdd/databook/import.xlsx")
async def cdd_databook_import_xlsx(
    deal_id: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
    file: UploadFile = File(...),
    reason: str | None = Query(default=None, max_length=500),
) -> dict:
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    name = (file.filename or "").lower()
    if not (name.endswith(".xlsx") or name.endswith(".xlsm")):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Upload an .xlsx workbook")
    content = await file.read()
    if not content:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Empty file")
    try:
        result = import_edited_workbook(
            deal,
            content,
            actor=auth.user.email,
            reason=reason,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    summary = get_databook_summary(deal, ensure=False)
    return {"success": True, "data": {**result, "summary": summary.model_dump(mode="json")}}


@router.get("/portfolios/{deal_id}/cdd/data-quality")
def cdd_data_quality(
    deal_id: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    """DiligenceIQ-compatible data-quality projection for Databook verification."""
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    dq = get_data_quality(deal, ensure=True)
    return dq.model_dump(mode="json")


class DatabookCorrectBody(BaseModel):
    reason: str
    value: float | None = None
    metric_key: str | None = None
    unit: str | None = None
    currency: str | None = None
    scale: str | None = None
    caption: str | None = None


class DatabookReasonBody(BaseModel):
    reason: str


class DatabookAcceptBody(BaseModel):
    reason: str
    metric_key: str
    fiscal_year: int
    value: float
    row_id: str | None = None


class DatabookRereadBody(BaseModel):
    filename: str


class FinDiscoveryAcceptBody(BaseModel):
    filename: str
    doc_type: str | None = None


class FinDiscoveryRejectBody(BaseModel):
    filename: str
    reason: str | None = None


@router.post("/portfolios/{deal_id}/cdd/databook/rows/{row_id}/correct")
def cdd_databook_correct(
    deal_id: str,
    row_id: str,
    body: DatabookCorrectBody,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    result = correct_row(
        deal,
        row_id,
        reason=body.reason,
        actor=auth.user.email,
        value=body.value,
        metric_key=body.metric_key,
        unit=body.unit,
        currency=body.currency,
        scale=body.scale,
        caption=body.caption,
    )
    return {"success": True, "data": result}


@router.post("/portfolios/{deal_id}/cdd/databook/rows/{row_id}/drop")
def cdd_databook_drop(
    deal_id: str,
    row_id: str,
    body: DatabookReasonBody,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    result = drop_row(deal, row_id, reason=body.reason, actor=auth.user.email)
    return {"success": True, "data": result}


@router.post("/portfolios/{deal_id}/cdd/databook/rows/{row_id}/vouch")
def cdd_databook_vouch(
    deal_id: str,
    row_id: str,
    body: DatabookReasonBody,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    result = vouch_row(deal, row_id, reason=body.reason, actor=auth.user.email)
    return {"success": True, "data": result}


@router.post("/portfolios/{deal_id}/cdd/databook/rows/{row_id}/confirm")
def cdd_databook_confirm(
    deal_id: str,
    row_id: str,
    body: DatabookReasonBody,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    """OL-3 confirm alias — vouch a doubtful / calibration card."""
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    result = confirm_row(deal, row_id, reason=body.reason, actor=auth.user.email)
    return {"success": True, "data": result}


@router.post("/portfolios/{deal_id}/cdd/databook/rows/{row_id}/exclude")
def cdd_databook_exclude(
    deal_id: str,
    row_id: str,
    body: DatabookReasonBody,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    """OL-3 exclude alias — drop a row from the statement."""
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    result = exclude_row(deal, row_id, reason=body.reason, actor=auth.user.email)
    return {"success": True, "data": result}


class DatabookRemapBody(BaseModel):
    reason: str
    metric_key: str
    value: float | None = None


@router.post("/portfolios/{deal_id}/cdd/databook/rows/{row_id}/remap")
def cdd_databook_remap(
    deal_id: str,
    row_id: str,
    body: DatabookRemapBody,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    """OL-3 remap — correct metric_key and seed mapping memory."""
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    result = remap_row(
        deal,
        row_id,
        reason=body.reason,
        actor=auth.user.email,
        metric_key=body.metric_key,
        value=body.value,
    )
    return {"success": True, "data": result}


@router.get("/portfolios/{deal_id}/cdd/databook/validation-pack")
def cdd_databook_validation_pack(
    deal_id: str,
    calibration: int = Query(5, ge=0, le=12),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    """OL-1/OL-2/OL-4 — post-run validation cards (doubtful + calibration sample)."""
    from agetic_cdd_api.services_databook_pack import build_validation_pack

    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    pack = build_validation_pack(deal, calibration_limit=calibration)
    return {"success": True, "data": pack.model_dump(mode="json")}


@router.get("/portfolios/{deal_id}/cdd/databook/crops/{crop_ref}")
def cdd_databook_crop(
    deal_id: str,
    crop_ref: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> FileResponse:
    """AC-5 / G4 — serve a rendered page crop PNG/PDF for a validation card."""
    from agetic_cdd_api.services_databook_crops import resolve_crop_path

    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    path = resolve_crop_path(deal, crop_ref)
    if path is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Crop not found")
    media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return FileResponse(path, media_type=media_type, filename=path.name)


@router.get("/portfolios/{deal_id}/cdd/databook/decisions")
def cdd_databook_decisions(
    deal_id: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    """OL-5 — decision audit + release lineage."""
    from agetic_cdd_api.services_databook_learn import load_lineage

    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    decisions = load_decisions(deal)
    lineage = [x.model_dump(mode="json") for x in load_lineage(deal)]
    return {
        "success": True,
        "data": {
            "decisions": decisions[-200:],
            "lineage": lineage[-200:],
            "count": len(decisions),
        },
    }


@router.get("/portfolios/{deal_id}/cdd/databook/mapping-memory")
def cdd_databook_mapping_memory(
    deal_id: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    """OL-7 — learned caption → metric remaps."""
    from agetic_cdd_api.services_databook_learn import load_mapping_memory

    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    entries = load_mapping_memory(deal)
    return {
        "success": True,
        "data": {
            "entries": [e.model_dump(mode="json") for e in entries],
            "count": len(entries),
        },
    }


@router.get("/portfolios/{deal_id}/cdd/databook/traps")
def cdd_databook_traps(
    deal_id: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    """OL-6 — traps seeded from HITL decisions (feeds P7 harness)."""
    from agetic_cdd_api.services_databook_learn import load_traps

    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    traps = load_traps(deal)
    return {
        "success": True,
        "data": {
            "traps": [t.model_dump(mode="json") for t in traps],
            "count": len(traps),
        },
    }


@router.post("/portfolios/{deal_id}/cdd/databook/conflicts/accept")
def cdd_databook_accept_conflict(
    deal_id: str,
    body: DatabookAcceptBody,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    result = accept_conflict(
        deal,
        metric_key=body.metric_key,
        fiscal_year=body.fiscal_year,
        value=body.value,
        reason=body.reason,
        actor=auth.user.email,
        row_id=body.row_id,
    )
    return {"success": True, "data": result}


@router.post("/portfolios/{deal_id}/cdd/databook/reread")
def cdd_databook_reread(
    deal_id: str,
    body: DatabookRereadBody,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    summary = reread_databook_document(db, deal, body.filename)
    return {"success": True, "data": summary.model_dump(mode="json")}


@router.get("/portfolios/{deal_id}/cdd/databook/fin-discovery/candidates")
def cdd_fin_discovery_candidates(
    deal_id: str,
    status_filter: str | None = Query("pending", alias="status"),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    """List Gate-2 fin-discovery HITL suggestions (default: pending only)."""
    from agetic_cdd_api.services_fin_discovery_hitl import list_fin_discovery_hitl

    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    data = list_fin_discovery_hitl(deal, status=status_filter)
    return {"success": True, "data": data}


@router.get("/portfolios/{deal_id}/cdd/databook/fin-discovery/audit")
def cdd_fin_discovery_audit(
    deal_id: str,
    limit: int = Query(50, ge=1, le=500),
    event: str | None = Query(None, description="Optional event filter, e.g. discovery_run"),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    """List durable fin-discovery audit events (newest first)."""
    from agetic_cdd_api.services_fin_discovery_audit import list_fin_discovery_audit

    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    data = list_fin_discovery_audit(deal, limit=limit, event=event)
    return {"success": True, "data": data}


@router.post("/portfolios/{deal_id}/cdd/databook/fin-discovery/accept")
def cdd_fin_discovery_accept(
    deal_id: str,
    body: FinDiscoveryAcceptBody,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    """Accept a skipped FIN discovery candidate → promote + sheet-aware reread."""
    from agetic_cdd_api.services_fin_discovery_hitl import accept_fin_discovery_candidate

    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    try:
        data = accept_fin_discovery_candidate(
            deal,
            filename=body.filename,
            db=db,
            actor=auth.user.email,
            doc_type=body.doc_type,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return {"success": True, "data": data}


@router.post("/portfolios/{deal_id}/cdd/databook/fin-discovery/reject")
def cdd_fin_discovery_reject(
    deal_id: str,
    body: FinDiscoveryRejectBody,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict:
    """Reject a skipped FIN discovery candidate (no promote)."""
    from agetic_cdd_api.services_fin_discovery_hitl import reject_fin_discovery_candidate

    deal = get_deal(db, org_id=auth.organization.id, deal_id=deal_id)
    try:
        data = reject_fin_discovery_candidate(
            deal,
            filename=body.filename,
            actor=auth.user.email,
            reason=body.reason,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return {"success": True, "data": data}
