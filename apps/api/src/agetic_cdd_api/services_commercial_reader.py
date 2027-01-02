"""Read plan, KPI, customer, contract, headcount and market sheets into databook facts.

Each sheet of a mixed workbook is classified on its own. Figures are stored with
the source cell. Plan columns keep a FORECAST, BUDGET or MGMT_CASE basis. Market
totals stay undimensioned so share comparisons can use them. Nothing here names
a company or a deal figure.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from pathlib import Path
from typing import Any

from agetic_cdd_api.services_document_readers import READER_MARK, ReadResult, store_read_result
from agetic_cdd_api.services_fact_repository import Fact
from agetic_cdd_api.services_ontology import load_ontology
from agetic_cdd_api.services_statement_reader import SourceLocation, _loc, detect_units_text, parse_year_header

_PLAN_BASES = {"BUDGET", "FORECAST", "MGMT_CASE"}
_EXCEL = {".xlsx", ".xlsm"}
_SKIP_SHEET = re.compile(r"(?i)^(data|raw|lookup|list|dropdown|sources|guide|intro|cover|index|contents|notes|map)\b|_data$|>>$")
_YEAR_TOKEN = re.compile(
    r"(?i)(?:fy\s*'?)?(20\d{2}|\d{2})\s*([pf]|plan|forecast|budget|proj(?:ection)?|a|act|actual)?"
)
_H1 = re.compile(r"(?i)(20\d{2})\s*(?:h1|at\s+30[- ]jun|ytd)")
_AS_AT = re.compile(r"(?i)(?:at|as[- ]at|as of)\s+(\d{1,2})[- ]([A-Za-z]{3,9})[- ]?(20\d{2})")
_MONEY = re.compile(r"[-+]?\d[\d,]*(?:\.\d+)?")
_PRICE = re.compile(r"\$\s*(\d[\d,]*(?:\.\d+)?)")
_PCT = re.compile(r"(\d+(?:\.\d+)?)\s*%")
_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9, "oct": 10,
    "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_PLAN_LABELS = (
    ("total revenue", "fin.pl.revenue"),
    ("revenue", "fin.pl.revenue"),
    ("gross profit", "fin.pl.gross_profit"),
    ("ebitda", "fin.pl.ebitda"),
)
_KPI_ROWS = (
    ("active locations", "kpi.customers_active", "COUNT"),
    ("active accounts", "kpi.customers_active", "COUNT"),
    ("active customers", "kpi.customers_active", "COUNT"),
    ("ending subscriptions", "kpi.customers_active", "COUNT"),
    ("ending arr", "kpi.arr", "CURRENCY"),
    ("arr", "kpi.arr", "CURRENCY"),
    ("ending mrr", "kpi.mrr", "CURRENCY"),
    ("mrr", "kpi.mrr", "CURRENCY"),
    ("arpu", "kpi.arpu", "CURRENCY_PER_UNIT"),
    ("arpa", "kpi.arpu", "CURRENCY_PER_UNIT"),
    ("logo retention", "kpi.logo_retention_pct", "PERCENT"),
    ("gross revenue retention", "kpi.grr_pct", "PERCENT"),
    ("gross dollar retention", "kpi.grr_pct", "PERCENT"),
    ("net revenue retention", "kpi.nrr_pct", "PERCENT"),
    ("net dollar retention", "kpi.nrr_pct", "PERCENT"),
    ("new logos", "kpi.customers_new", "COUNT"),
    ("churned logos", "kpi.customers_churned", "COUNT"),
    ("headcount", "ops.fte", "COUNT"),
    ("fte", "ops.fte", "COUNT"),
    ("employees", "ops.fte", "COUNT"),
)
_KPI_SHEET = re.compile(
    r"\b(arr|mrr|arpu|arpa|nrr|grr|logo retention|unit econ(?:omics)?|"
    r"active (?:locations|accounts|customers)|ending subscriptions)\b",
    re.I,
)
_MARKET_HEADERS = {
    "tam": "mkt.tam",
    "sam": "mkt.sam",
    "som": "mkt.som",
}


def read_commercial_room(deal: Any, *, currency: str | None = None, as_at: str | None = None) -> dict[str, Any]:
    """Read commercial sheets and governed web benchmarks for one deal."""
    from agetic_cdd_api.services_deal_profile import published_databook
    from agetic_cdd_api.services_document_register import register_room
    from agetic_cdd_api.services_vdr import documents_dir
    from agetic_cdd_api.settings import settings

    deal_id = str(getattr(deal, "id", None) or getattr(deal, "slug", None) or "")
    published = published_databook(deal_id) or {}
    currency = currency or str(published.get("reporting_currency") or "USD")
    as_at = as_at or str(published.get("latest_actual_month") or date.today().isoformat())
    fye_month = int(str(published.get("fiscal_year_end") or "12-31").split("-")[0])
    try:
        from agetic_cdd_api.services_databook_migrate import ensure_ontology_concepts

        ensure_ontology_concepts(settings.databook_database_url)
    except Exception:
        pass
    root = documents_dir(deal)
    stored = 0
    documents = 0
    for row in register_room(deal):
        path = root / str(row.get("file_name") or "")
        if path.suffix.lower() not in _EXCEL or not path.is_file():
            continue
        result = read_commercial_workbook(
            path,
            row,
            currency=currency,
            as_at=as_at,
            fye_month=fye_month,
        )
        # A workbook with no commercial sheet must not release another reader's facts or records.
        if not result.facts and not result.records:
            continue
        stored_here = store_read_result(deal_id, row, result)
        if result.facts and stored_here == 0:
            raise RuntimeError(
                f"commercial facts from {row.get('file_name') or path.name} were extracted and none were stored"
            )
        stored += stored_here
        documents += 1
    stored += store_web_market_facts(deal, currency=currency, as_at=as_at)
    return {"deal_id": deal_id, "documents": documents, "facts": stored}


def read_commercial_workbook(
    path: Path | str,
    row: dict[str, Any],
    *,
    currency: str = "USD",
    as_at: str,
    fye_month: int = 12,
) -> ReadResult:
    """Read one workbook sheet by sheet."""
    import openpyxl

    path = Path(path)
    doc_id = str(row.get("doc_id") or "")
    doc_type = str(row.get("doc_type") or "")
    facts: list[Fact] = []
    locations: dict[str, SourceLocation] = {}
    try:
        probe = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 - a failed file stays unread
        return ReadResult(doc_id, doc_type, "FAILED", " ".join(str(exc).split())[:240] or "workbook read failed")
    try:
        wanted = _commercial_sheet_titles(probe.worksheets)
    finally:
        probe.close()
    if not wanted:
        return ReadResult(doc_id, doc_type, "PARTIAL", "no commercial sheet on this workbook")
    try:
        values = openpyxl.load_workbook(path, data_only=True)
    except Exception as exc:  # noqa: BLE001 - a failed file stays unread
        return ReadResult(doc_id, doc_type, "FAILED", " ".join(str(exc).split())[:240] or "workbook read failed")
    try:
        market_sheets = _market_sheet_order(values.worksheets)
        for sheet in values.worksheets:
            title = str(sheet.title or "")
            if title not in wanted:
                continue
            kind = wanted[title]
            if kind == "market" and market_sheets and title != market_sheets[0]:
                continue
            reader = {
                "market": _read_market_sheet,
                "plan": _read_plan_sheet,
                "kpi": _read_kpi_sheet,
                "customers": _read_customer_sheet,
                "contracts": _read_contract_sheet,
                "segments": _read_segment_sheet,
                "headcount": _read_headcount_sheet,
            }.get(kind)
            if reader is None:
                continue
            found, locs = reader(
                sheet,
                doc_id,
                currency=currency,
                as_at=as_at,
                fye_month=fye_month,
            )
            facts.extend(found)
            locations.update(locs)
    finally:
        values.close()
    facts = _uniquify_selected_facts(facts, locations)
    status = "READ" if facts else "PARTIAL"
    reason = None if facts else "commercial sheets read but no schedule figure was extracted"
    return ReadResult(doc_id, doc_type, status, reason, facts, locations, [])


def _commercial_sheet_titles(sheets: Any) -> dict[str, str]:
    found: dict[str, str] = {}
    for sheet in sheets:
        title = str(getattr(sheet, "title", "") or "")
        if _SKIP_SHEET.search(title.strip()):
            continue
        kind = classify_sheet(sheet)
        if kind:
            found[title] = kind
    return found


def classify_sheet(sheet: Any) -> str | None:
    """Classify one worksheet from its name and table shape."""
    title = str(getattr(sheet, "title", "") or "")
    rows = _sheet_rows(sheet, max_row=20, max_col=12)
    blob = " ".join([title, *(_cell_text(cell) for row in rows for cell in row)]).lower()
    market_headers = _market_columns(rows)
    if "mkt.tam" in market_headers and ({"mkt.sam", "mkt.som"} & set(market_headers)):
        return "market"
    if _looks_like_plan(title, rows):
        return "plan"
    header_index, name_col, value_col, _year = _customer_columns(rows)
    if header_index is not None and name_col is not None and value_col is not None:
        return "customers"
    if re.search(r"\b(contract schedule|contract matrix|municipal contracts?)\b", blob) and _year_headers(rows):
        return "contracts"
    if re.search(r"\brevenue by segment\b", title, re.I) and _year_headers(rows):
        return "segments"
    if _looks_like_headcount(title, rows):
        return "headcount"
    if any(_kpi_concept(_row_label(row)) for row in rows):
        return "kpi"
    return None


def _looks_like_plan(title: str, rows: list[list[Any]]) -> bool:
    if not _year_headers(rows):
        return False
    concepts = {_plan_concept(_row_label(row)) for row in rows}
    concepts.discard(None)
    if {"fin.pl.ebitda", "fin.pl.gross_profit"} & concepts:
        return True
    return "fin.pl.revenue" in concepts and bool(
        re.search(r"(?i)\b(p\s*&?\s*l|model inputs|financial summary|forecast|budget)\b", title)
    )


def _looks_like_headcount(title: str, rows: list[list[Any]]) -> bool:
    lead = " ".join([title, *(_cell_text(cell) for row in rows[:3] for cell in row)])
    if re.search(r"(?i)\bpto\b", lead):
        return False
    if re.search(r"(?i)\b(headcount|employee census|payroll extract|payroll register)\b", lead):
        return True
    for row in rows[:6]:
        headers = [_cell_text(cell).strip().lower() for cell in row if _cell_text(cell).strip()]
        joined = " ".join(headers)
        name_col = any(
            item in {"name", "employee", "employee name", "employee id", "first name", "last name"}
            or item.startswith("employee ")
            for item in headers
        )
        role_col = any(re.search(r"\b(title|role|salary|compensation|pay rate|department)\b", item) for item in headers)
        if name_col and role_col:
            return True
        if any(item in {"employee id", "employee"} for item in headers) and any(item in {"last name", "first name", "name"} for item in headers):
            return True
    return False


def store_web_market_facts(deal: Any, *, currency: str, as_at: str) -> int:
    """Store dated governed web prices as market facts."""
    path = _research_path(deal)
    if path is None:
        return 0
    try:
        import yaml
    except Exception:
        return 0
    payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    retrieved = str(payload.get("retrieved") or as_at)[:10]
    items = list(payload.get("items") or [])
    if not items:
        return 0
    deal_id = str(getattr(deal, "id", None) or getattr(deal, "slug", None) or "")
    doc_id = _ensure_web_document(deal_id, path)
    row = {
        "doc_id": doc_id,
        "file_name": path.name,
        "doc_type": "MKT_WEB_RESEARCH",
        "evidence_tier": "C",
    }
    facts: list[Fact] = []
    locations: dict[str, SourceLocation] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        cells = item.get("cells") or {}
        if not isinstance(cells, dict):
            continue
        item_id = str(item.get("id") or "web")
        url = str(item.get("url") or "")
        competitor = str(cells.get("Competitor") or item.get("title") or "").strip()
        for label, raw in cells.items():
            price = _published_price(raw)
            if price is None:
                continue
            loc_id = _loc(
                locations,
                doc_id,
                "research",
                item_id,
                str(label),
                retrieved,
                str(raw),
                [f"retrieved {retrieved}", url] if url else [f"retrieved {retrieved}"],
                method="WEB_RESEARCH",
            )
            price_type = "LIST" if re.search(r"(?i)\blist\b", str(label)) else "COMPETITOR"
            facts.append(
                _make_fact(
                    "kpi.price_per_unit",
                    price,
                    "CURRENCY_PER_UNIT",
                    "AS_AT",
                    None,
                    as_at,
                    0,
                    "MARKET_ESTIMATE",
                    {"price_type": price_type},
                    doc_id,
                    loc_id,
                    currency,
                    mapping={"reader": READER_MARK, "retrieved": retrieved, "url": url, "competitor": competitor},
                )
            )
            # Competitor list prices stay on kpi.price_per_unit so they do not
            # replace the sizing model's market price driver.
    if not facts:
        return 0
    result = ReadResult(doc_id, "MKT_WEB_RESEARCH", "READ", None, facts, locations, [])
    return store_read_result(deal_id, row, result)


def _read_plan_sheet(sheet, doc_id, *, currency, as_at, fye_month):
    rows = _sheet_rows(sheet)
    headers = _year_headers(rows)
    if not headers:
        return [], {}
    scale = _sheet_scale(rows)
    latest = _parse_date(as_at)
    facts: list[Fact] = []
    locations: dict[str, SourceLocation] = {}
    label_col = _label_col(rows)
    for row in rows:
        label = _cell_text(row[label_col] if label_col < len(row) else None).strip()
        concept = _plan_concept(label)
        if not concept:
            continue
        dims = {}
        if concept == "fin.pl.revenue" and not re.search(r"(?i)^total\b", label) and label.lower() not in {"revenue", "total revenue"}:
            dims = {"segment": label}
        for col, header, year, marker in headers:
            if col >= len(row):
                continue
            value = _number(row[col])
            if value is None:
                continue
            basis = _basis_for_year(year, marker, latest, fye_month)
            if basis not in _PLAN_BASES:
                continue
            if dims and concept != "fin.pl.revenue":
                continue
            scaled = value * scale if concept.startswith("fin.") else value
            end = _fy_end(year, fye_month)
            loc_id = _loc(
                locations,
                doc_id,
                sheet.title,
                f"{_col_letter(col)}{row[0].row if hasattr(row[0], 'row') else ''}",
                label,
                header,
                value,
                [f"scale x{scale}"] if scale != 1 else None,
                method="COMMERCIAL_READER",
            )
            # Location needs a real cell coordinate.
            cell = row[col]
            locations[loc_id].cell_range = getattr(cell, "coordinate", locations[loc_id].cell_range)
            facts.append(
                _make_fact(
                    concept,
                    scaled,
                    "CURRENCY",
                    "FY",
                    f"{year if fye_month == 12 else year - 1}-{((fye_month % 12) + 1):02d}-01",
                    end,
                    12,
                    basis,
                    dims,
                    doc_id,
                    loc_id,
                    currency,
                    scale_applied=scale,
                )
            )
    return facts, locations


def _read_kpi_sheet(sheet, doc_id, *, currency, as_at, fye_month):
    rows = _sheet_rows(sheet)
    facts: list[Fact] = []
    locations: dict[str, SourceLocation] = {}
    scale = _sheet_scale(rows)
    year_headers = _year_headers(rows)
    segment_headers = _segment_headers(rows)
    latest = _parse_date(as_at) or date.today()
    realised_price = None
    for row in rows:
        label = _row_label(row)
        mapped = _kpi_concept(label)
        if mapped is None:
            continue
        concept, unit = mapped
        columns = year_headers or segment_headers
        if not columns:
            continue
        for item in columns:
            col = item[0]
            if col >= len(row):
                continue
            value = _number(row[col])
            if value is None:
                continue
            header = item[1]
            period_type, period_start, period_end, months, basis = _kpi_period(header, latest, fye_month)
            dims: dict[str, str] = {}
            if segment_headers and not year_headers and len(item) > 2 and item[2]:
                if str(item[2]).lower() not in {"total", "metric"}:
                    dims["segment"] = str(item[2])
            stored = value
            cell = row[col]
            if unit == "CURRENCY":
                stored = value * (scale if _header_is_millions(header) or scale != 1 and abs(value) < 10000 else 1)
                if _row_is_millions(label):
                    stored = value * 1_000_000
            if unit == "PERCENT":
                stored = _store_percent(stored, cell)
            loc_id = _loc(
                locations,
                doc_id,
                sheet.title,
                getattr(cell, "coordinate", f"{_col_letter(col)}"),
                label,
                header,
                value,
                method="COMMERCIAL_READER",
            )
            use_dims = dict(dims)
            facts.append(
                _make_fact(
                    concept,
                    stored,
                    unit,
                    period_type,
                    period_start,
                    period_end,
                    months,
                    basis,
                    use_dims,
                    doc_id,
                    loc_id,
                    currency,
                )
            )
            if concept == "kpi.arpu" and unit == "CURRENCY_PER_UNIT":
                header_l = header.lower()
                prefer = "residential" in header_l or (realised_price is None and header_l in {"total", ""})
                if realised_price is None or prefer:
                    realised_price = (stored, loc_id, period_end)
    if realised_price is not None:
        value, loc_id, period_end = realised_price
        facts.append(
            _make_fact(
                "kpi.price_per_unit",
                value,
                "CURRENCY_PER_UNIT",
                "AS_AT",
                None,
                as_at,
                0,
                "ACTUAL",
                {"price_type": "REALISED"},
                doc_id,
                loc_id,
                currency,
            )
        )
    return facts, locations


def _read_customer_sheet(sheet, doc_id, *, currency, as_at, fye_month):
    rows = _sheet_rows(sheet, max_row=400)
    header_index, name_col, value_col, year = _customer_columns(rows)
    if header_index is None or name_col is None or value_col is None:
        return [], {}
    facts: list[Fact] = []
    locations: dict[str, SourceLocation] = {}
    period_end = _fy_end(year or (_parse_date(as_at) or date.today()).year, fye_month)
    for row in rows[header_index + 1 :]:
        if name_col >= len(row) or value_col >= len(row):
            continue
        name = _cell_text(row[name_col]).strip()
        value = _number(row[value_col])
        if re.search(r"(?i)^total\b", name):
            break
        if not name or value is None or re.search(r"(?i)^(rank|account)$", name) or "%" in name:
            continue
        cell = row[value_col]
        loc_id = _loc(
            locations,
            doc_id,
            sheet.title,
            getattr(cell, "coordinate", ""),
            name,
            str(year or ""),
            value,
            method="COMMERCIAL_READER",
        )
        facts.append(
            _make_fact(
                "kpi.customer_revenue",
                value,
                "CURRENCY",
                "FY",
                f"{(year or int(period_end[:4]))}-01-01",
                period_end,
                12,
                "ACTUAL",
                {"customer": name},
                doc_id,
                loc_id,
                currency,
            )
        )
        if len(facts) >= 250:
            break
    return facts, locations


def _read_contract_sheet(sheet, doc_id, *, currency, as_at, fye_month):
    rows = _sheet_rows(sheet, max_row=80)
    headers = _year_headers(rows)
    if not headers:
        return [], {}
    latest = _parse_date(as_at)
    facts: list[Fact] = []
    locations: dict[str, SourceLocation] = {}
    scale = _sheet_scale(rows)
    for row in rows:
        label = _row_label(row)
        if not label or re.search(r"(?i)^(segment|note)", label) or "%" in label:
            continue
        for col, header, year, marker in headers:
            if col >= len(row):
                continue
            value = _number(row[col])
            if value is None:
                continue
            basis = _basis_for_year(year, marker, latest, fye_month)
            cell = row[col]
            loc_id = _loc(
                locations,
                doc_id,
                sheet.title,
                getattr(cell, "coordinate", ""),
                label,
                header,
                value,
                method="COMMERCIAL_READER",
            )
            half = str(marker or "").lower() == "h1"
            facts.append(
                _make_fact(
                    "kpi.customer_revenue",
                    value * scale,
                    "CURRENCY",
                    "YTD" if half else "FY",
                    f"{year}-01-01",
                    f"{year}-06-30" if half else _fy_end(year, fye_month),
                    6 if half else 12,
                    "ACTUAL" if basis == "ACTUAL" else basis,
                    {"customer": label},
                    doc_id,
                    loc_id,
                    currency,
                    scale_applied=scale,
                )
            )
    return facts, locations


def _read_segment_sheet(sheet, doc_id, *, currency, as_at, fye_month):
    rows = _sheet_rows(sheet, max_row=80)
    headers = _year_headers(rows)
    if not headers:
        return [], {}
    latest = _parse_date(as_at)
    facts: list[Fact] = []
    locations: dict[str, SourceLocation] = {}
    scale = _sheet_scale(rows)
    for row in rows:
        label = _row_label(row)
        if not label or re.search(r"(?i)^(segment|note|total)", label):
            continue
        for col, header, year, marker in headers:
            if col >= len(row):
                continue
            value = _number(row[col])
            if value is None:
                continue
            basis = _basis_for_year(year, marker, latest, fye_month)
            cell = row[col]
            loc_id = _loc(
                locations,
                doc_id,
                sheet.title,
                getattr(cell, "coordinate", ""),
                label,
                header,
                value,
                method="COMMERCIAL_READER",
            )
            half = str(marker or "").lower() == "h1"
            facts.append(
                _make_fact(
                    "fin.pl.revenue",
                    value * scale,
                    "CURRENCY",
                    "YTD" if half else "FY",
                    f"{year}-01-01",
                    f"{year}-06-30" if half else _fy_end(year, fye_month),
                    6 if half else 12,
                    basis,
                    {"segment": label},
                    doc_id,
                    loc_id,
                    currency,
                    scale_applied=scale,
                )
            )
    return facts, locations


def _read_headcount_sheet(sheet, doc_id, *, currency, as_at, fye_month):
    rows = _sheet_rows(sheet, max_row=500)
    facts: list[Fact] = []
    locations: dict[str, SourceLocation] = {}
    printed = None
    for row in rows[:20]:
        label = _row_label(row).lower()
        if re.search(r"\b(total|headcount|fte|employees)\b", label):
            for cell in row[1:]:
                value = _number(cell)
                if value is not None and value >= 1:
                    printed = (value, cell, _row_label(row))
                    break
        if printed:
            break
    if printed is None:
        names = 0
        sample = None
        for row in rows[1:]:
            text = _row_label(row)
            if text and not re.search(r"(?i)total|headcount", text):
                names += 1
                sample = row[0]
        if names:
            printed = (float(names), sample, "headcount rows")
    if printed is None:
        return [], {}
    value, cell, label = printed
    loc_id = _loc(
        locations,
        doc_id,
        sheet.title,
        getattr(cell, "coordinate", "A1"),
        label,
        as_at,
        value,
        method="COMMERCIAL_READER",
    )
    facts.append(
        _make_fact(
            "ops.fte",
            float(value),
            "COUNT",
            "AS_AT",
            None,
            as_at,
            0,
            "ACTUAL",
            {},
            doc_id,
            loc_id,
            currency,
        )
    )
    return facts, locations


def _read_market_sheet(sheet, doc_id, *, currency, as_at, fye_month):
    rows = _sheet_rows(sheet, max_row=80, max_col=12)
    headers = _market_columns(rows)
    if not headers:
        return [], {}
    scale = 1
    header_blob = " ".join(
        _cell_text(cell) for row in rows[:8] for cell in row
    ).lower()
    if "million" in header_blob:
        scale = 1_000_000
    facts: list[Fact] = []
    locations: dict[str, SourceLocation] = {}
    current_totals: dict[str, list[tuple[float, Any, str]]] = {concept: [] for concept in _MARKET_HEADERS.values()}
    scope_totals: dict[str, dict[str, list[tuple[float, Any, str]]]] = {
        "CURRENT": {concept: [] for concept in _MARKET_HEADERS.values()},
        "EXPANDED": {concept: [] for concept in _MARKET_HEADERS.values()},
    }
    segment = ""
    territory = ""
    total_block = False
    for row in rows:
        labels = [_cell_text(cell).strip() for cell in row]
        joined = " ".join(labels).lower()
        if "residential" in joined and "tam" in joined:
            segment = "residential"
            total_block = False
        if "commercial" in joined and "tam" in joined:
            segment = "commercial"
            total_block = False
        name = next((text for text in labels if text), "")
        is_total = any(text.upper() == "TOTAL" for text in labels)
        if is_total:
            total_block = True
        elif not any(labels):
            total_block = False
        if name and not is_total and not total_block and not re.search(r"(?i)tam|segment|assumption", name):
            if any(_number(cell) is None for cell in row[3:6]):
                segment = name
        terr = next((text for text in labels if re.search(r"(?i)^(current|expanded)\b", text)), "")
        if terr:
            territory = terr
        scope = _market_scope(territory or terr)
        has_measure = any(col < len(row) and _number(row[col]) is not None for col in headers.values())
        is_scope_total = is_total or (total_block and bool(terr) and has_measure)
        if not is_scope_total or scope not in scope_totals:
            # Still capture assumption drivers from any current row.
            _store_assumption_facts(
                row, sheet, doc_id, currency, as_at, facts, locations,
                segment=segment, territory=territory or terr,
            )
            continue
        for concept, col in headers.items():
            if col >= len(row):
                continue
            value = _number(row[col])
            if value is None:
                continue
            part = (value * scale, row[col], name)
            scope_totals[scope][concept].append(part)
            if scope == "CURRENT":
                current_totals[concept].append(part)
        _store_assumption_facts(
            row, sheet, doc_id, currency, as_at, facts, locations,
            segment=segment, territory=territory or terr,
        )
    for scope, by_concept in scope_totals.items():
        for concept, parts in by_concept.items():
            if not parts:
                continue
            total = sum(item[0] for item in parts)
            loc_ids = []
            for _value, cell, label in parts:
                loc_ids.append(
                    _loc(
                        locations,
                        doc_id,
                        sheet.title,
                        getattr(cell, "coordinate", ""),
                        label,
                        concept,
                        getattr(cell, "value", ""),
                        [f"scale x{scale}"] if scale != 1 else None,
                        method="COMMERCIAL_READER",
                    )
                )
            facts.append(
                _make_fact(
                    concept,
                    total,
                    "CURRENCY",
                    "AS_AT",
                    None,
                    as_at,
                    0,
                    "MARKET_ESTIMATE",
                    {"market_scope": scope},
                    doc_id,
                    loc_ids[0],
                    currency,
                    extra_locations=loc_ids,
                    scale_applied=scale,
                    formula="sum of printed scope totals" if len(parts) > 1 else None,
                )
            )
    for concept, parts in current_totals.items():
        if not parts:
            continue
        total = sum(item[0] for item in parts)
        loc_ids = []
        for _value, cell, label in parts:
            loc_ids.append(
                _loc(
                    locations,
                    doc_id,
                    sheet.title,
                    getattr(cell, "coordinate", ""),
                    label,
                    concept,
                    getattr(cell, "value", ""),
                    [f"scale x{scale}"] if scale != 1 else None,
                    method="COMMERCIAL_READER",
                )
            )
        facts.append(
            _make_fact(
                concept,
                total,
                "CURRENCY",
                "AS_AT",
                None,
                as_at,
                0,
                "MARKET_ESTIMATE",
                {},
                doc_id,
                loc_ids[0],
                currency,
                extra_locations=loc_ids,
                scale_applied=scale,
                formula="sum of printed current totals" if len(parts) > 1 else None,
            )
        )
    return facts, locations


def _market_scope(territory: str) -> str:
    text = str(territory or "").strip().upper()
    if text.startswith("EXPANDED"):
        return "EXPANDED"
    if text.startswith("CURRENT"):
        return "CURRENT"
    return ""


def _assumption_driver(text: str) -> str:
    """Name the priced unit from the assumption sentence, without a deal label."""
    blob = str(text or "")
    if re.search(r"(?i)\b(?:single-family\s+)?homes\s*[×x]\s*\$", blob):
        return "HOME"
    if re.search(r"(?i)business(?:es)?\s*[×x]\s*\$", blob):
        return "BUSINESS"
    if re.search(r"(?i)cyds?|cubic\s+yards?", blob):
        return "VOLUME_UNIT"
    if re.search(r"(?i)\bAOV\b|orders?", blob):
        return "ORDER"
    return ""


def _assumption_dims(*, segment: str, territory: str, cell: str, driver: str = "") -> dict[str, str]:
    dims: dict[str, str] = {}
    if segment:
        dims["segment"] = str(segment)
    scope = _market_scope(territory)
    if scope:
        dims["market_scope"] = scope
    if driver:
        dims["driver"] = str(driver)
    if cell:
        dims["line"] = str(cell)
    return dims


def _store_assumption_facts(
    row, sheet, doc_id, currency, as_at, facts, locations, *, segment: str = "", territory: str = "",
) -> None:
    text = " ".join(_cell_text(cell) for cell in row)
    if not text:
        return
    cell = next((item for item in row if _cell_text(item)), None)
    if cell is None:
        return
    volume = re.search(r"(\d{1,3}(?:,\d{3})+|\d+)\s+(?:single-family homes|homes|businesses)", text, re.I)
    asp = re.search(r"\$\s*(\d[\d,]*(?:\.\d+)?)\s*ASP", text, re.I)
    participation = re.search(r"(\d+(?:\.\d+)?)\s*%\s*participation", text, re.I)
    share = re.search(r"(\d+(?:\.\d+)?)\s*%\s*share", text, re.I)
    mapping = [
        (volume, "mkt.volume_driver", "COUNT", 1.0),
        (asp, "mkt.price_driver", "CURRENCY_PER_UNIT", 1.0),
        (participation, "mkt.participation_pct", "PERCENT", 0.01),
        (share, "mkt.market_share_pct", "PERCENT", 0.01),
    ]
    dims = _assumption_dims(
        segment=segment,
        territory=territory,
        cell=str(getattr(cell, "coordinate", "") or ""),
        driver=_assumption_driver(text),
    )
    for match, concept, unit, factor in mapping:
        if match is None:
            continue
        raw = float(match.group(1).replace(",", ""))
        loc_id = _loc(
            locations,
            doc_id,
            sheet.title,
            getattr(cell, "coordinate", ""),
            concept,
            as_at,
            match.group(0),
            method="COMMERCIAL_READER",
        )
        facts.append(
            _make_fact(
                concept,
                raw * factor,
                unit,
                "AS_AT",
                None,
                as_at,
                0,
                "MARKET_ESTIMATE",
                dims,
                doc_id,
                loc_id,
                currency,
            )
        )


def _market_sheet_order(sheets) -> list[str]:
    ranked: list[tuple[int, str]] = []
    for sheet in sheets:
        if classify_sheet(sheet) != "market":
            continue
        rows = _sheet_rows(sheet, max_row=6, max_col=10)
        blob = " ".join(_cell_text(cell) for row in rows for cell in row).lower()
        rank = 1 if "million" in blob else 0
        ranked.append((rank, str(sheet.title)))
    ranked.sort()
    return [name for _rank, name in ranked]


def _market_columns(rows) -> dict[str, int]:
    found: dict[str, int] = {}
    for row in rows[:8]:
        for index, cell in enumerate(row):
            text = _cell_text(cell).lower().replace("\n", " ")
            for token, concept in _MARKET_HEADERS.items():
                if concept in found:
                    continue
                if re.match(rf"^{token}\b", text) or re.search(rf"\b{token}\s*\(", text):
                    found[concept] = index
        if len(found) == 3:
            return found
    return found


def _research_path(deal: Any) -> Path | None:
    from agetic_cdd_api.services_deals import deals_root

    slug = str(getattr(deal, "slug", None) or "")
    direct = deals_root() / slug / "research.yaml"
    if direct.is_file():
        return direct
    company = str(getattr(deal, "company", None) or "")
    if not company:
        index = deals_root() / slug / "library" / "index.json"
        if index.is_file():
            try:
                import json

                payload = json.loads(index.read_text(encoding="utf-8"))
                company = str(payload.get("company") or payload.get("name") or "")
            except Exception:
                company = ""
    folder = re.sub(r"[^a-z0-9]+", "_", company.lower()).strip("_")
    if not folder:
        return None
    example = Path(__file__).resolve().parents[4] / "tools" / "cdd-report-builder" / "examples" / folder / "research.yaml"
    return example if example.is_file() else None


def _ensure_web_document(deal_id: str, path: Path) -> str:
    doc_id = "doc_web_" + deal_id[:12]
    try:
        from agetic_cdd_api.services_databook_migrate import psql
        from agetic_cdd_api.services_ontology import load_ontology
        from agetic_cdd_api.settings import settings

        url = settings.databook_database_url.strip()
        if not url:
            return doc_id
        version = load_ontology().version
        psql(
            url,
            "INSERT INTO document (doc_id, deal_id, ontology_version, file_name, path, format, doc_type, "
            "doc_type_confidence, version_group, version_rank, is_primary, in_data_room, basis_default, "
            "evidence_tier, status, facts_count, sha256) VALUES ("
            f"'{doc_id}', '{deal_id}', '{version}', 'research.yaml', 'research.yaml', 'txt', 'MKT_WEB_RESEARCH', "
            "1, 'web-research', 1, true, false, 'MARKET_ESTIMATE', 'C', 'READ', 0, 'web') "
            "ON CONFLICT (doc_id) DO NOTHING;",
        )
    except Exception:
        return doc_id
    return doc_id


def _allowed_dimensions(concept_id: str) -> set[str]:
    concept = load_ontology().concepts.get(concept_id) or {}
    return {str(item) for item in (concept.get("dimensions_allowed") or [])}


def _uniquify_selected_facts(facts: list[Fact], locations: dict[str, SourceLocation]) -> list[Fact]:
    """Give colliding selected rows a distinguishing allowed dimension so they can store."""
    seen: dict[tuple[Any, ...], int] = {}
    out: list[Fact] = []
    for fact in facts:
        key = fact.key()
        if key not in seen:
            seen[key] = 1
            out.append(fact)
            continue
        allowed = _allowed_dimensions(fact.concept_id)
        dims = dict(fact.dimensions or {})
        loc = locations.get(fact.source_location_ids[0]) if fact.source_location_ids else None
        cell = str(getattr(loc, "cell_range", "") or "")
        label = str(getattr(loc, "row_label_as_read", "") or "")
        if "line" in allowed and cell and dims.get("line") != cell:
            dims["line"] = cell
        elif "segment" in allowed and label and dims.get("segment") != label:
            dims["segment"] = label
        elif "line" in allowed and label:
            dims["line"] = label
        elif "segment" in allowed and cell:
            dims["segment"] = cell
        else:
            # Keep the first selected row for this key; later copies cannot be stored.
            continue
        fact.dimensions = dims
        new_key = fact.key()
        if new_key in seen:
            continue
        seen[new_key] = 1
        out.append(fact)
    return out


def _make_fact(
    concept,
    value,
    unit,
    period_type,
    period_start,
    period_end,
    months,
    basis,
    dims,
    doc_id,
    loc_id,
    currency,
    *,
    scale_applied=1,
    mapping=None,
    extra_locations=None,
    formula=None,
) -> Fact:
    locations = list(extra_locations or [loc_id])
    return Fact(
        concept,
        float(value),
        unit,
        period_type,
        period_start,
        str(period_end)[:10],
        months,
        basis,
        dict(dims or {}),
        doc_id,
        "B",
        locations,
        status="SELECTED",
        currency=currency if unit in {"CURRENCY", "CURRENCY_PER_UNIT"} else None,
        scale_applied=scale_applied,
        formula=formula,
        derived_from=[],
        mapping={"reader": READER_MARK, **(mapping or {})},
    )


def _sheet_rows(sheet, max_row: int = 80, max_col: int = 16) -> list[list[Any]]:
    rows = []
    for row in sheet.iter_rows(max_row=max_row, max_col=max_col):
        rows.append(list(row))
    return rows


def _cell_text(cell: Any) -> str:
    value = getattr(cell, "value", cell)
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _store_percent(value: float, cell: Any = None) -> float:
    """Store a PERCENT cell as a ratio.

    Excel percentage formats already hold a ratio, including retention above 100%.
    A percent-point print such as 87.3 is divided by 100. A ratio above 1 stays a ratio.
    """
    stored = float(value)
    fmt = str(getattr(cell, "number_format", "") or "")
    if "%" in fmt:
        return stored
    if abs(stored) > 2:
        return stored / 100.0
    return stored


def _number(cell: Any) -> float | None:
    value = getattr(cell, "value", cell)
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "")
    if not text or text.startswith("#"):
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _row_label(row: list[Any]) -> str:
    for cell in row[:4]:
        text = _cell_text(cell).strip()
        if text and _number(cell) is None:
            return text
    return ""


def _label_col(rows) -> int:
    return 0


def _year_headers(rows) -> list[tuple[int, str, int, str]]:
    best: list[tuple[int, str, int, str]] = []
    for row in rows[:8]:
        found = []
        for index, cell in enumerate(row):
            parsed = _parse_year_token(_cell_text(cell) if not isinstance(getattr(cell, "value", None), (int, float)) else getattr(cell, "value"))
            if parsed is None and isinstance(getattr(cell, "value", None), (int, float)):
                year = parse_year_header(getattr(cell, "value"))
                parsed = (year, "") if year else None
            if parsed:
                found.append((index, _cell_text(cell) or str(parsed[0]), parsed[0], parsed[1]))
        if len(found) > len(best):
            best = found
    return best if len(best) >= 2 else []


def _parse_year_token(value: Any) -> tuple[int, str] | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if 1990 <= float(value) <= 2100 and float(value).is_integer():
            return int(value), ""
        return None
    text = str(value or "").strip()
    if not text:
        return None
    half = _H1.search(text)
    if half:
        return int(half.group(1)), "h1"
    match = _YEAR_TOKEN.fullmatch(text.replace("'", ""))
    if not match:
        year = parse_year_header(text)
        return (year, "") if year else None
    year = int(match.group(1))
    marker = str(match.group(2) or "").lower()
    if year < 100:
        if not re.search(r"(?i)fy", text) and not marker:
            return None
        year += 2000
    return year, marker


def _segment_headers(rows) -> list[tuple[int, str, str]]:
    for row in rows[:6]:
        labels = [(index, _cell_text(cell).strip()) for index, cell in enumerate(row) if _cell_text(cell).strip()]
        names = [text for _index, text in labels if text.lower() not in {"metric", ""}]
        if len(names) >= 2 and not _year_headers([row]):
            return [(index, text, text) for index, text in labels if text.lower() != "metric"]
    return []


def _looks_like_customer_table(rows) -> bool:
    blob = " ".join(_cell_text(cell) for row in rows[:6] for cell in row).lower()
    return ("rank" in blob or "account" in blob or "customer" in blob) and "revenue" in blob


def _customer_columns(rows):
    for index, row in enumerate(rows[:8]):
        labels = [_cell_text(cell).lower() for cell in row]
        name_col = next((i for i, text in enumerate(labels) if text in {"account", "customer", "name", "contract"}), None)
        value_col = next((i for i, text in enumerate(labels) if "revenue" in text), None)
        year = None
        for text in labels:
            parsed = _parse_year_token(text)
            if parsed is None:
                found = re.search(r"(20\d{2})", text)
                parsed = (int(found.group(1)), "") if found else None
            if parsed:
                year = parsed[0]
                break
        if name_col is not None and value_col is not None:
            return index, name_col, value_col, year
    return None, None, None, None


def _plan_concept(label: str) -> str | None:
    text = re.sub(r"\s+", " ", label.lower()).strip()
    if "margin" in text or "%" in text:
        return None
    for needle, concept in _PLAN_LABELS:
        if text == needle or text.startswith(needle + " "):
            return concept
    return None


def _kpi_concept(label: str) -> tuple[str, str] | None:
    text = re.sub(r"[^a-z0-9% /]+", " ", label.lower())
    text = re.sub(r"\s+", " ", text).strip()
    for needle, concept, unit in _KPI_ROWS:
        if re.search(rf"\b{re.escape(needle)}\b", text):
            return concept, unit
    return None


def _basis_for_year(year: int, marker: str, latest: date | None, fye_month: int) -> str:
    token = str(marker or "").lower()
    if token in {"budget"}:
        return "BUDGET"
    if token in {"p", "f", "plan", "forecast", "proj", "projection"}:
        return "FORECAST"
    if latest is None:
        return "ACTUAL"
    if str(marker or "").lower() == "h1":
        end = date(year, 6, 30)
    else:
        end = date.fromisoformat(_fy_end(year, fye_month))
    if end > latest:
        return "FORECAST"
    return "ACTUAL"


def _kpi_period(header: str, latest: date, fye_month: int) -> tuple[str, str | None, str, int, str]:
    text = str(header or "")
    as_at = _AS_AT.search(text)
    if as_at:
        month = _MONTHS.get(as_at.group(2).lower()[:3], latest.month)
        end = date(int(as_at.group(3)), month, min(int(as_at.group(1)), 28)).isoformat()
        return "AS_AT", None, end, 0, "ACTUAL"
    half = _H1.search(text)
    if half:
        year = int(half.group(1))
        return "YTD", f"{year}-01-01", f"{year}-06-30", 6, "ACTUAL"
    parsed = _parse_year_token(text)
    if parsed:
        year, marker = parsed
        basis = _basis_for_year(year, marker, latest, fye_month)
        return "FY", f"{year}-01-01", _fy_end(year, fye_month), 12, basis
    return "AS_AT", None, latest.isoformat(), 0, "ACTUAL"


def _sheet_scale(rows) -> int:
    text = " ".join(_cell_text(cell) for row in rows[:6] for cell in row)
    scale, _currency = detect_units_text(text, load_ontology())
    if re.search(r"\(\s*\$?\s*m\s*\)|\$m\b|\$mn\b|\$ million", text, re.I):
        return 1_000_000
    return int(scale or 1)


def _header_is_millions(header: str) -> bool:
    return bool(re.search(r"(?i)\$m|million|\$mn", str(header or "")))


def _row_is_millions(label: str) -> bool:
    return bool(re.search(r"(?i)\$m|\$mn|million", str(label or "")))


def _published_price(raw: Any) -> float | None:
    text = str(raw or "")
    if re.search(r"(?i)not published|no residential|unknown|n/?a", text):
        return None
    match = _PRICE.search(text)
    if not match:
        return None
    return float(match.group(1).replace(",", ""))


def _fy_end(year: int, fye_month: int) -> str:
    month = int(fye_month or 12)
    if month == 12:
        return f"{year}-12-31"
    # Fiscal year ending in month M of `year`.
    day = 30 if month in {4, 6, 9, 11} else 31
    if month == 2:
        day = 28
    return f"{year}-{month:02d}-{day:02d}"


def _parse_date(value: Any) -> date | None:
    text = str(value or "")[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _col_letter(index: int) -> str:
    index += 1
    letters = ""
    while index:
        index, rem = divmod(index - 1, 26)
        letters = chr(65 + rem) + letters
    return letters
