"""Fix 7 — lease / contract PDF reader with page bbox lineage.

Reads annual contractual rent from lease PDFs (native text or OCR/page image)
and emits ontology facts with ``source_location.bbox``. Unreadable files return
an empty fact list plus a status reason — never invent zero rent.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from agetic_cdd_api.services_fact_repository import Fact
from agetic_cdd_api.services_statement_reader import SourceLocation, _loc

_RENT_PATTERNS = (
    re.compile(
        r"(?i)(?:annual(?:ly)?|per year|yearly)\s*(?:rent|base rent)?[^\d$]{0,24}"
        r"\$\s*([\d,]+(?:\.\d+)?)"
    ),
    re.compile(
        r"(?i)\$\s*([\d,]+(?:\.\d+)?)\s*(?:per year|/year|annually|per annum)"
    ),
    re.compile(
        r"(?i)(?:base rent|annual rent|minimum rent)[^\d$]{0,32}"
        r"\$\s*([\d,]+(?:\.\d+)?)"
    ),
)
_MONTHLY_RENT = re.compile(
    r"(?i)(?:USD\s*)?\$\s*([\d,]+(?:\.\d+)?)\s*(?:per month|/month|a month|monthly)"
)
_RATE_TAIL = re.compile(r"(?i)^\s*(?:per\s+)?(?:rentable\s+)?(?:square\s+foot|sq\.?\s*ft|psf)")
_MONTHLY_BASE_TABLE = re.compile(r"(?i)monthly (?:base|gross) rent")
_DOLLAR = re.compile(r"(?:USD\s*)?\$\s*([\d,]+(?:\.\d+)?)")


def read_lease_document(
    path: Path | str,
    *,
    doc_id: str,
    currency: str = "USD",
    period_end: str | None = None,
) -> tuple[list[Fact], dict[str, SourceLocation]]:
    """Extract lease.rent_contractual (and optional term) with bbox lineage."""
    path = Path(path)
    locs: dict[str, SourceLocation] = {}
    pages = _lease_pages(path)
    if not pages:
        return [], locs

    hit = _find_rent(pages)
    if hit is None:
        return [], locs

    page_no, text, bbox, raw, method = hit
    amount = _to_currency_units(raw)
    if amount is None:
        return [], locs

    lid = _loc(
        locs,
        doc_id,
        f"page {page_no}",
        f"p{page_no}",
        "annual rent",
        "contractual",
        raw,
        steps=["lease_reader"],
        method=method,
        bbox=bbox,
    )
    end = period_end or "2025-12-31"
    facts = [
        Fact(
            "lease.rent_contractual",
            amount,
            "CURRENCY",
            "FY",
            end[:4] + "-01-01",
            end,
            12,
            "ACTUAL",
            {},
            doc_id,
            "B",
            [lid],
            status="SELECTED",
            currency=currency or "USD",
            mapping={"extraction": method, "file": path.name},
        )
    ]
    term = _find_term(pages)
    if term is not None:
        t_page, t_text, t_bbox, years, t_method = term
        t_lid = _loc(
            locs,
            doc_id,
            f"page {t_page}",
            f"p{t_page}",
            "lease term",
            "years",
            str(years),
            steps=["lease_reader"],
            method=t_method,
            bbox=t_bbox,
        )
        facts.append(
            Fact(
                "lease.term_years",
                float(years),
                "YEARS",
                "AS_AT",
                None,
                end,
                0,
                "ACTUAL",
                {},
                doc_id,
                "B",
                [t_lid],
                status="SELECTED",
                mapping={"extraction": t_method, "file": path.name},
            )
        )
    return facts, locs


def read_lease_terms(
    path: Path | str,
    *,
    doc_id: str,
    currency: str = "USD",
    period_end: str | None = None,
) -> dict[str, Any]:
    """Lease facts plus a lease record: rent, term, dates, renewal and notice."""
    path = Path(path)
    pages = _lease_pages(path)
    facts, locs = read_lease_document(path, doc_id=doc_id, currency=currency, period_end=period_end)
    record = _lease_record(pages, doc_id=doc_id, facts=facts) if pages else None
    return {
        "facts": facts,
        "locations": locs,
        "record": record,
        "text_found": bool(pages),
        "reason": None if pages else "FAILED — unreadable lease / no OCR text",
    }


def lease_status_reason(facts: list[Fact], *, attempted: bool) -> str | None:
    """Honest register reason when lease read yields no publishable rent."""
    if facts:
        return None
    if attempted:
        return "PARTIAL — lease PDF readable but contractual rent not extracted"
    return "FAILED — unreadable lease / no OCR text"


def extract_evidenced_rent_m(path: Path | str) -> tuple[float | None, str | None, list[float] | None]:
    """Deck helper — annual rent in $m, label, and bbox when found."""
    path = Path(path)
    pages = _lease_pages(path)
    hit = _find_rent(pages) if pages else None
    if hit is None:
        return None, None, None
    _page, _text, bbox, raw, _method = hit
    amount = _to_currency_units(raw)
    if amount is None:
        return None, None, bbox
    return amount / 1_000_000.0, path.name[:40], bbox


def _lease_pages(path: Path) -> list[dict[str, Any]]:
    """Return [{page, text, bbox, method}, ...] using PyMuPDF + OCR fallback."""
    try:
        import fitz
    except Exception:
        return _lease_pages_pypdf(path)

    out: list[dict[str, Any]] = []
    try:
        with fitz.open(path) as pdf:
            for index, page in enumerate(pdf):
                blocks = []
                for block in page.get_text("blocks") or []:
                    if len(block) < 5:
                        continue
                    text = " ".join(str(block[4]).split())
                    if not text:
                        continue
                    rect = fitz.Rect(block[0], block[1], block[2], block[3])
                    blocks.append(
                        {
                            "page": index + 1,
                            "text": text,
                            "bbox": _norm_bbox(page, rect),
                            "method": "PDF_TEXT",
                        }
                    )
                if sum(len(b["text"]) for b in blocks) <= 12:
                    from agetic_cdd_api.services_page_ocr import ocr_image_bytes, render_pdf_page

                    text, method = ocr_image_bytes(render_pdf_page(page))
                    if text:
                        blocks.append(
                            {
                                "page": index + 1,
                                "text": text,
                                "bbox": [0.0, 0.0, 1.0, 1.0],
                                "method": method or "OCR",
                            }
                        )
                out.extend(blocks)
    except Exception:
        return _lease_pages_pypdf(path)
    return out


def _lease_pages_pypdf(path: Path) -> list[dict[str, Any]]:
    try:
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        out = []
        for index, page in enumerate(reader.pages[:12]):
            text = " ".join((page.extract_text() or "").split())
            if text:
                out.append(
                    {
                        "page": index + 1,
                        "text": text,
                        "bbox": [0.0, 0.0, 1.0, 1.0],
                        "method": "PDF_TEXT",
                    }
                )
        return out
    except Exception:
        return []


def _norm_bbox(page: Any, rect: Any) -> list[float]:
    try:
        w = float(page.rect.width) or 1.0
        h = float(page.rect.height) or 1.0
        x0 = max(0.0, min(1.0, float(rect.x0) / w))
        y0 = max(0.0, min(1.0, float(rect.y0) / h))
        x1 = max(0.0, min(1.0, float(rect.x1) / w))
        y1 = max(0.0, min(1.0, float(rect.y1) / h))
        if x1 <= x0:
            x1 = min(1.0, x0 + 0.02)
        if y1 <= y0:
            y1 = min(1.0, y0 + 0.02)
        return [round(x0, 6), round(y0, 6), round(x1, 6), round(y1, 6)]
    except Exception:
        return [0.0, 0.0, 1.0, 1.0]


def _find_rent(pages: list[dict[str, Any]]) -> tuple[int, str, list[float], str, str] | None:
    joined = _joined_pages(pages)
    hit = _rent_in_blocks(pages)
    if hit is not None:
        return hit
    return _rent_in_blocks(joined)


def _joined_pages(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_page: dict[int, list[dict[str, Any]]] = {}
    for block in pages:
        by_page.setdefault(int(block.get("page") or 1), []).append(block)
    joined = []
    for page, blocks in by_page.items():
        joined.append(
            {
                "page": page,
                "text": " ".join(str(block.get("text") or "") for block in blocks),
                "bbox": list(blocks[0].get("bbox") or [0.0, 0.0, 1.0, 1.0]),
                "method": str(blocks[0].get("method") or "PDF_TEXT"),
            }
        )
    return joined


def _rent_in_blocks(pages: list[dict[str, Any]]) -> tuple[int, str, list[float], str, str] | None:
    for block in pages:
        text = block.get("text") or ""
        for pattern in _RENT_PATTERNS:
            m = pattern.search(text)
            if m and not _RATE_TAIL.search(text[m.end() : m.end() + 32]):
                return (
                    int(block["page"]),
                    text,
                    list(block.get("bbox") or [0.0, 0.0, 1.0, 1.0]),
                    m.group(1),
                    str(block.get("method") or "PDF_TEXT"),
                )
        table = _MONTHLY_BASE_TABLE.search(text)
        if table:
            window = text[table.end() : table.end() + 180]
            if "operating expense" in window.lower():
                table = None
            amounts = []
        if table:
            for match in _DOLLAR.finditer(window):
                amount = _to_currency_units(match.group(1))
                if amount is not None and amount >= 100 and not _RATE_TAIL.search(window[match.end() : match.end() + 32]):
                    amounts.append(amount)
            if amounts:
                annual = f"{amounts[0] * 12:.2f}"
                return (
                    int(block["page"]),
                    text,
                    list(block.get("bbox") or [0.0, 0.0, 1.0, 1.0]),
                    annual,
                    str(block.get("method") or "PDF_TEXT"),
                )
        monthly = _MONTHLY_RENT.search(text)
        if monthly and not _RATE_TAIL.search(text[monthly.end() : monthly.end() + 32]):
            amount = _to_currency_units(monthly.group(1))
            if amount is None:
                continue
            annual = f"{amount * 12:.2f}"
            return (
                int(block["page"]),
                text,
                list(block.get("bbox") or [0.0, 0.0, 1.0, 1.0]),
                annual,
                str(block.get("method") or "PDF_TEXT"),
            )
    return None


def _lease_record(pages: list[dict[str, Any]], *, doc_id: str, facts: list[Fact]) -> dict[str, Any]:
    blob = " ".join(str(page.get("text") or "") for page in pages)
    rent = next((fact.value for fact in facts if fact.concept_id == "lease.rent_contractual"), None)
    monthly = _MONTHLY_RENT.search(blob)
    base_rent = _to_currency_units(monthly.group(1)) if monthly else (None if rent is None else float(rent) / 12.0)
    term = _find_term(pages)
    term_years = None if term is None else term[3]
    if term_years is None:
        spoken = re.search(r"(?i)(?:initial lease term is|term is|term of)\s+(?:\w+\s*)?\(?(\d{1,2})\)?\s*years?", blob)
        if spoken:
            term_years = float(spoken.group(1))
    start, end = _term_dates(blob)
    renewal = _first(blob, r"(?i)(\d+|one|two|three)\s*(?:\(\d+\)\s*)?option to renew[^\.]{0,40}")
    notice = _first(blob, r"(?i)terminat\w+[^\.]{0,40}?(\d+)\s*days")
    if notice is None:
        notice = _first(blob, r"(?i)(\d+)\s*days.{0,12}notice")
    locations = []
    for fact in facts:
        locations.extend(fact.source_location_ids)
    return {
        "record_id": f"lease-{doc_id}",
        "record_class": "lease",
        "source_location_ids": locations,
        "evidence_tier": "B",
        "fields": {
            "lease_id": doc_id,
            "base_rent": base_rent,
            "term_years": term_years,
            "start_date": start,
            "end_date": end,
            "renewal_options": renewal,
            "notice_days": None if notice is None else int(notice),
            "escalator": _first(blob, r"(?i)increase by\s*([\d.]+)\s*%"),
            "status": "executed" if rent is not None else "missing",
        },
    }


def _term_dates(blob: str) -> tuple[str | None, str | None]:
    match = re.search(
        r"(?i)commencing on\s+([A-Za-z]+ \d{1,2}, \d{4})\s+and ending on\s+([A-Za-z]+ \d{1,2}, \d{4})",
        blob,
    )
    if not match:
        return None, None
    return _parse_date(match.group(1)), _parse_date(match.group(2))


def _parse_date(text: str) -> str | None:
    from datetime import datetime

    try:
        return datetime.strptime(text, "%B %d, %Y").date().isoformat()
    except ValueError:
        return None


def _first(blob: str, pattern: str) -> str | None:
    match = re.search(pattern, blob)
    if not match:
        return None
    return match.group(1)


def _find_term(pages: list[dict[str, Any]]) -> tuple[int, str, list[float], float, str] | None:
    term_re = re.compile(
        r"(?i)(?:initial\s+lease\s+term|lease\s+term|initial\s+term|term(?:\s+is|\s+of)?)"
        r"[^\d]{0,32}\(?(\d{1,2})\)?\s*(?:years?|yrs?)"
    )
    for block in [*pages, *_joined_pages(pages)]:
        text = block.get("text") or ""
        m = term_re.search(text)
        if m:
            return (
                int(block["page"]),
                text,
                list(block.get("bbox") or [0.0, 0.0, 1.0, 1.0]),
                float(m.group(1)),
                str(block.get("method") or "PDF_TEXT"),
            )
    return None


def _to_currency_units(raw: str) -> float | None:
    try:
        value = float(str(raw).replace(",", ""))
    except ValueError:
        return None
    if value < 0:
        return None
    # Store absolute currency units (not $m).
    return value
