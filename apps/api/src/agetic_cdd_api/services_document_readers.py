"""Readers for each ontology document type.

A file is routed by its register document type, not by its name. Each reader
writes facts and records with a source location and a READ, PARTIAL or FAILED
status. Spreadsheet errors are held. They are never stored as zero.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

from agetic_cdd_api.services_fact_repository import Fact
from agetic_cdd_api.services_ontology import load_ontology
from agetic_cdd_api.services_statement_reader import SourceLocation, _loc

logger = logging.getLogger(__name__)
READER_MARK = "RL5"
_ERROR = re.compile(r"#REF!|#N/A|#VALUE!|#DIV/0!|#NAME\?|#NULL!", re.I)
_NUMBER = re.compile(r"[-+]?\d[\d,]*(?:\.\d+)?")
_STATUSES = frozenset({"READ", "PARTIAL", "FAILED"})

# Document types whose figures come from the statement reader. The typed pass
# still records a status when that reader stored nothing.
_STATEMENT_TYPES = frozenset(
    {
        "FIN_AUDITED_FS",
        "FIN_REVIEWED_FS",
        "FIN_MGMT_ACCOUNTS",
        "FIN_TRIAL_BALANCE",
        "FIN_GENERAL_LEDGER",
        "FIN_TAX_RETURN",
        "FIN_BUDGET",
        "FIN_MGMT_MODEL",
        "FIN_INVESTOR_WORKBOOK",
        "FIN_QOE_REPORT",
        "FIN_FDD_REPORT",
    }
)


@dataclass
class ReadResult:
    doc_id: str
    doc_type: str
    status: str
    status_reason: str | None = None
    facts: list[Fact] = field(default_factory=list)
    locations: dict[str, SourceLocation] = field(default_factory=dict)
    records: list[dict[str, Any]] = field(default_factory=list)
    held: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.status not in _STATUSES:
            raise ValueError(f"reader status {self.status!r} is not READ, PARTIAL or FAILED")


def document_types() -> list[str]:
    return [str(item["id"]) for item in load_ontology().b.get("document_types") or [] if item.get("id")]


def reader_for(doc_type: str) -> Callable[..., ReadResult]:
    """The reader registered for one ontology document type."""
    key = str(doc_type or "").strip()
    return _READERS.get(key, _read_generic)


def read_typed_document(
    path: Path | str,
    row: dict[str, Any],
    *,
    currency: str = "USD",
    as_at: str | None = None,
) -> ReadResult:
    """Read one register row with the reader for its document type."""
    path = Path(path)
    doc_type = str(row.get("doc_type") or "").strip()
    doc_id = str(row.get("doc_id") or "")
    reader = reader_for(doc_type)
    try:
        result = reader(path, row, currency=currency, as_at=as_at or _as_at(row))
    except Exception as exc:  # noqa: BLE001 - a failed file stays in the register
        return ReadResult(
            doc_id=doc_id,
            doc_type=doc_type,
            status="FAILED",
            status_reason=" ".join(str(exc).split())[:240] or "read failed",
        )
    result.doc_id = doc_id or result.doc_id
    result.doc_type = doc_type or result.doc_type
    if not result.facts and path.suffix.lower() not in {".xlsx", ".xlsm", ".xls", ".csv"}:
        text, _method, _page = _document_text(path)
        if text and _looks_like_debt_instrument(text):
            extracted = _read_debt(path, {**row, "doc_type": doc_type or "DEBT_LOAN_AGREEMENT"}, currency=currency, as_at=as_at or _as_at(row))
            if extracted.facts:
                extracted.doc_id = result.doc_id
                extracted.doc_type = result.doc_type
                return extracted
    return result


def read_typed_room(deal: Any, *, currency: str | None = None, as_at: str | None = None) -> dict[str, Any]:
    """Read every register file with its document-type reader and store the result."""
    from agetic_cdd_api.services_deal_profile import published_databook
    from agetic_cdd_api.services_document_register import register_room
    from agetic_cdd_api.services_vdr import documents_dir

    deal_id = str(getattr(deal, "id", None) or getattr(deal, "slug", None) or "")
    published = published_databook(deal_id) or {}
    currency = currency or str(published.get("reporting_currency") or "USD")
    as_at = as_at or str(published.get("latest_actual_month") or date.today().isoformat())
    root = documents_dir(deal)
    _release_all_reader_facts(deal_id)
    _release_unmarked_reader_concepts(deal_id)
    results: list[ReadResult] = []
    stored_facts = 0
    stored_records = 0
    commercial: dict[str, Any] = {}
    for row in register_room(deal):
        path = root / str(row.get("file_name") or "")
        doc_type = str(row.get("doc_type") or "")
        if doc_type in _STATEMENT_TYPES and str(row.get("status") or "") == "READ" and int(row.get("facts_count") or 0) > 0:
            continue
        if str(row.get("status") or "") == "SKIPPED" and str(row.get("status_reason") or "") == "no text returned":
            continue
        if not path.is_file():
            result = ReadResult(
                doc_id=str(row.get("doc_id") or ""),
                doc_type=doc_type,
                status="FAILED",
                status_reason="file is missing",
            )
        else:
            result = read_typed_document(path, row, currency=currency, as_at=as_at)
        stored_facts += store_read_result(deal_id, row, result)
        stored_records += len(result.records)
        _stamp_register(deal_id, row, result)
        results.append(result)
    _refresh_facility_total(deal_id, currency=currency, as_at=as_at)
    _refresh_lease_total(deal_id, currency=currency, as_at=as_at)
    _prefer_complete_cap_table(deal, deal_id, currency=currency, as_at=as_at)
    try:
        from agetic_cdd_api.services_commercial_reader import read_commercial_room

        commercial = read_commercial_room(deal, currency=currency, as_at=as_at)
        stored_facts += int(commercial.get("facts") or 0)
    except Exception as exc:  # noqa: BLE001 - commercial reads must not drop the typed result
        commercial = {"error": " ".join(str(exc).split())[:240] or "commercial read failed"}
    return {
        "deal_id": deal_id,
        "documents": len(results),
        "facts": stored_facts,
        "records": stored_records,
        "statuses": {item.doc_id: item.status for item in results},
        "commercial": commercial,
    }


def store_read_result(deal_id: str, row: dict[str, Any], result: ReadResult) -> int:
    """Persist reader facts, locations and records. Earlier facts from this reader on the file are replaced."""
    _release_reader_facts(deal_id, str(row.get("doc_id") or result.doc_id), str(row.get("file_name") or ""))
    ensure_reader_concepts(deal_id)
    stored = 0
    dropped = 0
    for fact in result.facts:
        loc = result.locations.get(fact.source_location_ids[0]) if fact.source_location_ids else None
        if loc is None or not loc.cell_range:
            dropped += 1
            continue
        if _save_fact(deal_id, fact, row, loc):
            stored += 1
        else:
            dropped += 1
    try:
        from agetic_cdd_api.services_statement_reader import persist_locations

        persist_locations(result.locations.values())
    except Exception:
        pass
    _replace_reader_records(deal_id, str(row.get("doc_id") or result.doc_id), result.records)
    if dropped:
        logger.warning(
            "reader stored %s of %s facts for %s; %s dropped",
            stored,
            len(result.facts),
            row.get("file_name") or result.doc_id,
            dropped,
        )
    return stored


def ensure_reader_concepts(deal_id: str = "") -> None:
    """Make sure concepts the typed readers write exist for the ontology versions in use."""
    from agetic_cdd_api.settings import settings

    url = settings.databook_database_url.strip()
    if not url:
        return
    onto = load_ontology().b
    wanted = {
        item["id"]: item
        for item in onto.get("concepts") or []
        if str(item.get("id") or "") in _READER_CONCEPTS
    }
    if not wanted:
        return
    from agetic_cdd_api.services_databook_migrate import psql

    versions = psql(url, "SELECT version FROM onto_version;")
    if versions.returncode != 0:
        return
    found = [line.strip() for line in versions.stdout.splitlines() if line.strip() and line.strip()[0].isdigit()]
    script = []
    for version in found:
        for concept in wanted.values():
            script.append(_concept_sql(version, concept))
    if not script:
        return
    psql(url, " ".join(script))


_READER_CONCEPTS = frozenset({"fin.eq.shares_issued", "fin.eq.shares_fully_diluted"})


def _concept_sql(version: str, concept: dict[str, Any]) -> str:
    def text(value: object) -> str:
        return "'" + str(value).replace("'", "''") + "'"

    def array(values: list[Any]) -> str:
        if not values:
            return "ARRAY[]::text[]"
        return "ARRAY[" + ", ".join(text(item) for item in values) + "]::text[]"

    parent = "NULL" if not concept.get("parent_id") else text(concept["parent_id"])
    split = "NULL" if not concept.get("split_dimension") else text(concept["split_dimension"])
    return (
        "INSERT INTO onto_concept ("
        "version, concept_id, label, concept_class, statement, parent_id, weight, signed, "
        "period_nature, unit_type, aggregation, split_dimension, dimensions_allowed, dimensions_required, "
        "synonyms, schedules, evidence_doc_types, definition"
        ") VALUES ("
        f"{text(version)}, {text(concept['id'])}, {text(concept.get('label') or concept['id'])}, "
        f"{text(concept.get('concept_class') or 'line')}, {text(concept.get('statement') or 'EQ')}, "
        f"{parent}, {float(concept.get('weight') or 1)}, {'true' if concept.get('signed') else 'false'}, "
        f"{text(concept.get('period_nature') or 'instant')}, {text(concept.get('unit_type') or 'COUNT')}, "
        f"{text(concept.get('aggregation') or 'last')}, {split}, "
        f"{array(list(concept.get('dimensions_allowed') or []))}, ARRAY[]::text[], "
        f"{array(list(concept.get('synonyms') or []))}, {array(list(concept.get('schedules') or []))}, "
        f"{array(list(concept.get('evidence_doc_types') or []))}, NULL"
        ") ON CONFLICT (version, concept_id) DO NOTHING;"
    )


def _read_lease(path: Path, row: dict[str, Any], *, currency: str, as_at: str) -> ReadResult:
    from agetic_cdd_api.services_lease_reader import read_lease_terms

    doc_id = str(row.get("doc_id") or "")
    terms = read_lease_terms(path, doc_id=doc_id, currency=currency, period_end=as_at)
    facts = list(terms.get("facts") or [])
    lease_key = str(row.get("file_name") or doc_id)
    for fact in facts:
        fact.dimensions = {**(fact.dimensions or {}), "lease": lease_key}
    locations = dict(terms.get("locations") or {})
    record = terms.get("record")
    records = [record] if record else []
    if facts and record and record.get("fields", {}).get("base_rent") is not None:
        status, reason = "READ", None
    elif terms.get("text_found"):
        status, reason = "PARTIAL", "lease text read but contractual rent was not extracted"
    else:
        status, reason = "FAILED", terms.get("reason") or "lease text could not be read"
    return ReadResult(doc_id, str(row.get("doc_type") or "LEASE_AGREEMENT"), status, reason, facts, locations, records)


def _read_debt(path: Path, row: dict[str, Any], *, currency: str, as_at: str) -> ReadResult:
    doc_id = str(row.get("doc_id") or "")
    doc_type = str(row.get("doc_type") or "")
    facilities: list[dict[str, Any]] = []
    held: list[dict[str, Any]] = []
    facts: list[Fact] = []
    locations: dict[str, SourceLocation] = {}
    if path.suffix.lower() not in {".xlsx", ".xlsm", ".xls", ".csv"}:
        one = _facility_from_text(path, doc_id)
        if one is None:
            text, _method, _page = _document_text(path)
            if text:
                return ReadResult(doc_id, doc_type, "PARTIAL", "debt document read but no principal amount was extracted")
            return ReadResult(doc_id, doc_type, "FAILED", "debt document could not be read")
        facilities = [one]
    else:
        sheets = _workbook_sheets(path)
        if sheets is None:
            return ReadResult(doc_id, doc_type, "FAILED", "workbook could not be opened")
        name_hints = ("loan id", "facility", "lender", "investor", "holder", "borrower")
        parsed_by_sheet: list[tuple[str, list[dict[str, Any]]]] = []
        for sheet_name, rows in sheets:
            held.extend(_held_errors(sheet_name, rows))
            header_at, columns = _header_row(
                rows,
                ("loan id", "facility", "lender", "investor", "holder", "maturity", "end bal", "balance", "rate"),
            )
            parsed = []
            report_date = _sheet_report_date(rows) or as_at
            if header_at is not None and _column(columns, name_hints) is not None and _balance_column(columns) is not None:
                started = False
                for offset, raw in enumerate(rows[header_at + 1 :], start=header_at + 2):
                    name_col = _column(columns, name_hints)
                    blank = name_col is None or name_col >= len(raw) or raw[name_col] in (None, "")
                    if blank and started:
                        break
                    facility = _facility_from_row(raw, columns, sheet_name, offset)
                    if facility is None:
                        continue
                    if re.search(r"(?i)loan payable$", str(facility.get("name") or "")):
                        continue
                    facility["as_at"] = report_date
                    parsed.append(facility)
                    started = True
            if not parsed:
                one = _facility_from_schedule_sheet(rows, sheet_name, as_at)
                if one is not None:
                    parsed.append(one)
            parsed_by_sheet.append((sheet_name, parsed))
        summary = [parsed for name, parsed in parsed_by_sheet if parsed and re.search(r"(?i)summary", name)]
        chosen = summary or [parsed for _name, parsed in parsed_by_sheet]
        for parsed in chosen:
            facilities.extend(parsed)
    facilities = _dedupe_facilities(facilities)
    if not facilities:
        if path.suffix.lower() not in {".xlsx", ".xlsm", ".xls", ".csv"}:
            return ReadResult(doc_id, doc_type, "PARTIAL", "debt document read but no principal amount was extracted")
        text_found = any(any(cell not in (None, "") for cell in raw) for _name, rows in sheets for raw in rows)
        status = "PARTIAL" if text_found else "FAILED"
        reason = "debt workbook read but no facility row was extracted" if text_found else "debt workbook is empty"
        return ReadResult(doc_id, doc_type, status, reason, held=held)

    records = []
    total = 0.0
    total_loc = None
    for index, facility in enumerate(facilities, start=1):
        balance = facility.get("reconciled_balance") if facility.get("exception") and facility.get("reconciled_balance") is not None else facility.get("balance")
        as_at_facility = str(facility.get("as_at") or as_at)
        loc_id = _loc(
            locations,
            doc_id,
            str(facility.get("sheet") or ""),
            str(facility.get("cell") or f"A{index}"),
            str(facility.get("name") or "facility"),
            "balance",
            "" if balance is None else str(balance),
            steps=["document_reader", doc_type],
            method="WORKBOOK",
        )
        if balance is not None:
            facts.append(
                _fact(
                    "debt.balance",
                    float(balance),
                    "CURRENCY",
                    as_at_facility,
                    doc_id,
                    loc_id,
                    currency,
                    dimensions={"facility": _facility_key(facility.get("facility_id") or index)},
                )
            )
            total += float(balance)
            total_loc = loc_id
        portion = facility.get("current_portion")
        if portion is not None:
            portion_loc = _loc(
                locations,
                doc_id,
                str(facility.get("sheet") or ""),
                str(facility.get("cell") or f"A{index}"),
                str(facility.get("name") or "facility"),
                "principal due within a year",
                str(portion),
                steps=["document_reader", doc_type, "current portion"],
                method="WORKBOOK",
            )
            facts.append(
                _fact(
                    "debt.maturity_amount",
                    float(portion),
                    "CURRENCY",
                    as_at,
                    doc_id,
                    portion_loc,
                    currency,
                    dimensions={"facility": _facility_key(facility.get("facility_id") or index)},
                )
            )
        if facility.get("rate") is not None:
            rate_loc = _loc(
                locations,
                doc_id,
                str(facility.get("sheet") or ""),
                str(facility.get("rate_cell") or facility.get("cell") or f"A{index}"),
                str(facility.get("name") or "facility"),
                "rate",
                str(facility["rate"]),
                steps=["document_reader", doc_type],
                method="WORKBOOK",
            )
            facts.append(
                _fact(
                    "debt.interest_rate",
                    float(facility["rate"]),
                    "PERCENT",
                    as_at,
                    doc_id,
                    rate_loc,
                    currency,
                    dimensions={"facility": _facility_key(facility.get("facility_id") or index)},
                )
            )
        records.append(
            {
                "record_id": f"fac-{doc_id}-{facility.get('facility_id') or index}",
                "record_class": "facility",
                "source_location_ids": [loc_id],
                "evidence_tier": str(row.get("evidence_tier") or "B"),
                "fields": {
                    "facility_id": _facility_key(facility.get("facility_id")),
                    "lender": facility.get("lender"),
                    "debt_class": facility.get("debt_class"),
                    "description": facility.get("name"),
                    "currency": currency,
                    "original_amount": facility.get("original_amount"),
                    "start_date": facility.get("start_date"),
                    "maturity_date": facility.get("maturity_date"),
                    "interest_rate": facility.get("rate"),
                    "payment": facility.get("payment"),
                    "status": "exception" if facility.get("exception") else "read",
                    "exception": facility.get("exception"),
                    "balance": balance,
                    "reconciled_balance": facility.get("reconciled_balance"),
                },
            }
        )
    if total_loc and total:
        facts.append(_fact("debt.balance", total, "CURRENCY", as_at, doc_id, total_loc, currency, dimensions={}))
    exceptions = sum(1 for item in facilities if item.get("exception"))
    status = "PARTIAL" if exceptions or held else "READ"
    reason = None
    if held:
        reason = f"{sum(item['count'] for item in held)} spreadsheet error cells held"
    elif exceptions:
        reason = f"{exceptions} facilities have a held balance"
    return ReadResult(doc_id, doc_type, status, reason, facts, locations, records, held)


def _read_cap_table(path: Path, row: dict[str, Any], *, currency: str, as_at: str) -> ReadResult:
    doc_id = str(row.get("doc_id") or "")
    doc_type = str(row.get("doc_type") or "CAP_TABLE")
    sheets = _workbook_sheets(path) if path.suffix.lower() in {".xlsx", ".xlsm", ".xls"} else None
    if not sheets:
        return _read_generic(path, row, currency=currency, as_at=as_at)
    issued = None
    diluted = None
    issued_loc = None
    diluted_loc = None
    locations: dict[str, SourceLocation] = {}
    for sheet_name, rows in sheets:
        header_at, columns = _header_row(rows, ("issued", "outstanding", "diluted", "authorized", "authorised"))
        if header_at is None:
            continue
        issued_col = _column(columns, ("issued", "outstanding"))
        diluted_col = _column(columns, ("fully diluted", "diluted"))
        issued_sum = 0.0
        issued_hits = 0
        for offset, raw in enumerate(rows[header_at + 1 :], start=header_at + 2):
            label = " ".join(str(cell) for cell in raw if isinstance(cell, str)).lower()
            if "total" in label and diluted_col is not None:
                value = _number(raw[diluted_col] if diluted_col < len(raw) else None)
                if value is not None and (diluted is None or value > diluted):
                    diluted = value
                    diluted_loc = (sheet_name, _cell(diluted_col, offset), label, str(value))
            if issued_col is None or "total" in label or not label:
                continue
            value = _number(raw[issued_col] if issued_col < len(raw) else None)
            if value is None or value == 0:
                continue
            issued_sum += value
            issued_hits += 1
            issued_loc = (sheet_name, _cell(issued_col, offset), label, str(value))
        if issued_hits and issued is None:
            issued = issued_sum
        # A totals row is the capitalisation figure when the sheet states one.
        for offset, raw in enumerate(rows, start=1):
            label = " ".join(str(cell) for cell in raw[:2] if isinstance(cell, str)).strip().lower()
            if label != "totals" and not label.startswith("total"):
                continue
            issued_value = _number(raw[issued_col]) if issued_col is not None and issued_col < len(raw) else None
            diluted_value = _number(raw[diluted_col]) if diluted_col is not None and diluted_col < len(raw) else None
            share_col = diluted_col if diluted_col is not None else issued_col
            if share_col is None:
                share_col = next((idx for idx, cell in enumerate(raw) if _number(cell) is not None), None)
            share_value = _number(raw[share_col]) if share_col is not None and share_col < len(raw) else None
            if issued_value:
                if "without warrant" in label or ("outstanding" in label and "option" not in label) or label == "totals":
                    issued = issued_value
                    issued_loc = (sheet_name, _cell(issued_col, offset), label, str(issued_value))
            elif (
                share_value
                and issued_col is None
                and ("without warrant" in label or ("outstanding" in label and "option" not in label))
            ):
                issued = share_value
                issued_loc = (sheet_name, _cell(share_col, offset), label, str(share_value))
            if diluted_value and (
                "including" in label or "with issued" in label or "fully diluted" in label or label == "totals" or diluted is None
            ):
                diluted = diluted_value
                diluted_loc = (sheet_name, _cell(diluted_col, offset), label, str(diluted_value))
            elif share_value and diluted is None and "without warrant" not in label:
                diluted = share_value
                diluted_loc = (sheet_name, _cell(share_col, offset), label, str(share_value))
    facts: list[Fact] = []
    if issued is not None and issued_loc is not None:
        loc_id = _loc(locations, doc_id, issued_loc[0], issued_loc[1], issued_loc[2], "issued", issued_loc[3], ["document_reader"], "WORKBOOK")
        facts.append(_fact("fin.eq.shares_issued", issued, "COUNT", as_at, doc_id, loc_id, currency))
    if diluted is not None and diluted_loc is not None:
        loc_id = _loc(locations, doc_id, diluted_loc[0], diluted_loc[1], diluted_loc[2], "fully diluted", diluted_loc[3], ["document_reader"], "WORKBOOK")
        facts.append(_fact("fin.eq.shares_fully_diluted", diluted, "COUNT", as_at, doc_id, loc_id, currency))
    record = {
        "record_id": f"cap-{doc_id}",
        "record_class": "document",
        "source_location_ids": [facts[0].source_location_ids[0]] if facts else [],
        "evidence_tier": str(row.get("evidence_tier") or "B"),
        "fields": {
            "doc_id": doc_id,
            "file_name": row.get("file_name"),
            "doc_type": doc_type,
            "status": "READ" if issued is not None and diluted is not None else "PARTIAL",
            "shares_issued": issued,
            "shares_fully_diluted": diluted,
        },
    }
    if issued is not None and diluted is not None:
        return ReadResult(doc_id, doc_type, "READ", None, facts, locations, [record])
    if issued is not None or diluted is not None or sheets:
        return ReadResult(doc_id, doc_type, "PARTIAL", "capitalisation totals were incomplete", facts, locations, [record])
    return ReadResult(doc_id, doc_type, "FAILED", "capitalisation table could not be read")


def _read_assets(path: Path, row: dict[str, Any], *, currency: str, as_at: str) -> ReadResult:
    doc_id = str(row.get("doc_id") or "")
    doc_type = str(row.get("doc_type") or "FIN_FIXED_ASSET_REGISTER")
    sheets = _workbook_sheets(path) if path.suffix.lower() in {".xlsx", ".xlsm", ".xls"} else None
    if not sheets:
        return _read_generic(path, row, currency=currency, as_at=as_at)
    best = None
    chosen_sheet = _latest_asset_sheet(sheets, as_at)
    for sheet_name, rows in sheets:
        if chosen_sheet and sheet_name != chosen_sheet:
            continue
        header_at, columns = _header_row(rows, ("book value", "nbv", "net book", "carrying", "purchase", "asset"))
        if header_at is None:
            continue
        value_col = _column(columns, ("book value", "nbv", "net book", "net carrying", "carrying value"))
        if value_col is None:
            value_col = _column(columns, ("purchaseprice", "purchase price"))
        if value_col is None:
            continue
        total = 0.0
        hits = 0
        last_cell = _cell(value_col, header_at + 1)
        for offset, raw in enumerate(rows[header_at + 1 :], start=header_at + 2):
            if value_col >= len(raw):
                continue
            value = _number(raw[value_col])
            if value is None:
                continue
            status = " ".join(str(cell) for cell in raw if isinstance(cell, str)).lower()
            if "disposed" in status:
                continue
            total += value
            hits += 1
            last_cell = _cell(value_col, offset)
        if hits and (best is None or hits > best[0]):
            best = (hits, total, sheet_name, last_cell)
    if best is None:
        return ReadResult(doc_id, doc_type, "PARTIAL", "asset register read but no carrying value was extracted")
    locations: dict[str, SourceLocation] = {}
    loc_id = _loc(locations, doc_id, best[2], best[3], "asset register", "carrying value", str(best[1]), ["document_reader"], "WORKBOOK")
    fact = _fact("fin.fa.closing_nbv", best[1], "CURRENCY", as_at, doc_id, loc_id, currency)
    record = {
        "record_id": f"asset-{doc_id}",
        "record_class": "document",
        "source_location_ids": [loc_id],
        "evidence_tier": str(row.get("evidence_tier") or "B"),
        "fields": {
            "doc_id": doc_id,
            "file_name": row.get("file_name"),
            "doc_type": doc_type,
            "status": "READ",
            "closing_nbv": best[1],
            "asset_rows": best[0],
        },
    }
    return ReadResult(doc_id, doc_type, "READ", None, [fact], locations, [record])


def _read_contract(path: Path, row: dict[str, Any], *, currency: str, as_at: str) -> ReadResult:
    text, method, page = _document_text(path)
    doc_id = str(row.get("doc_id") or "")
    doc_type = str(row.get("doc_type") or "")
    if not text:
        return ReadResult(doc_id, doc_type, "FAILED", "contract text could not be read")
    counterparty = _first_match(text, r"(?i)(?:between|counterparty|customer|supplier)[:\s]+([A-Z][^,\n]{2,60})")
    record = {
        "record_id": f"con-{doc_id}",
        "record_class": "contract",
        "source_location_ids": [],
        "evidence_tier": str(row.get("evidence_tier") or "B"),
        "fields": {
            "contract_id": doc_id,
            "counterparty": counterparty,
            "type": doc_type,
            "in_data_room": True,
            "term": _first_match(text, r"(?i)term[^\n]{0,40}"),
        },
    }
    locations: dict[str, SourceLocation] = {}
    if page:
        loc_id = _loc(locations, doc_id, f"page {page}", f"p{page}", "contract", "text", text[:80], ["document_reader"], method or "PDF_TEXT")
        record["source_location_ids"] = [loc_id]
    status = "READ" if counterparty else "PARTIAL"
    reason = None if counterparty else "contract text read but counterparty was not extracted"
    return ReadResult(doc_id, doc_type, status, reason, [], locations, [record])


def _read_pointer(path: Path, row: dict[str, Any], *, currency: str, as_at: str) -> ReadResult:
    text, _method, _page = _document_text(path)
    doc_id = str(row.get("doc_id") or "")
    if not text:
        return ReadResult(doc_id, "POINTER_NOTE", "FAILED", "pointer note is empty")
    record = {
        "record_id": f"ptr-{doc_id}",
        "record_class": "document",
        "source_location_ids": [],
        "evidence_tier": str(row.get("evidence_tier") or "C"),
        "fields": {
            "doc_id": doc_id,
            "file_name": row.get("file_name"),
            "doc_type": "POINTER_NOTE",
            "status": "READ",
            "pointer": text[:240],
        },
    }
    return ReadResult(doc_id, "POINTER_NOTE", "READ", None, [], {}, [record])


def _read_commercial(path: Path, row: dict[str, Any], *, currency: str, as_at: str) -> ReadResult:
    """Spreadsheet commercial evidence. Other formats keep the generic or contract reader."""
    if path.suffix.lower() in {".xlsx", ".xlsm"}:
        from agetic_cdd_api.services_commercial_reader import read_commercial_workbook

        return read_commercial_workbook(path, row, currency=currency, as_at=as_at)
    if str(row.get("doc_type") or "") in {"CONTRACT_CUSTOMER", "CONTRACT_SUPPLIER", "CONTRACT_GRANT", "DEAL_SPA"}:
        return _read_contract(path, row, currency=currency, as_at=as_at)
    return _read_generic(path, row, currency=currency, as_at=as_at)


def _read_cim(path: Path, row: dict[str, Any], *, currency: str, as_at: str) -> ReadResult:
    """Store a claimed saving printed in the CIM, when the page states one."""
    doc_id = str(row.get("doc_id") or "")
    doc_type = str(row.get("doc_type") or "CIM")
    text, method, page = _document_text(path)
    if not text:
        return ReadResult(doc_id, doc_type, "FAILED", "CIM could not be read")
    match = re.search(
        r"(?i)(?:in-?source|claimed saving|cost saving|subcontract margin)[^\n$]{0,80}\$?\s*(\d+(?:\.\d+)?)\s*([mMkK])?",
        text,
    )
    if match is None:
        return _read_generic(path, row, currency=currency, as_at=as_at)
    amount = float(match.group(1))
    scale = {"k": 1_000, "m": 1_000_000}.get((match.group(2) or "").lower(), 1)
    locations: dict[str, SourceLocation] = {}
    loc_id = _loc(
        locations,
        doc_id,
        f"slide {page or 1}",
        "text",
        "claimed saving",
        "claimed saving",
        match.group(0)[:80],
        method=method or "OFFICE",
    )
    fact = Fact(
        "deal.claimed_saving",
        amount * scale,
        "CURRENCY",
        "POINT",
        None,
        as_at,
        0,
        "ACTUAL",
        {},
        doc_id,
        "B",
        [loc_id],
        status="SELECTED",
        currency=currency,
    )
    return ReadResult(doc_id, doc_type, "READ", None, [fact], locations, [])


def _read_generic(path: Path, row: dict[str, Any], *, currency: str, as_at: str) -> ReadResult:
    doc_id = str(row.get("doc_id") or "")
    doc_type = str(row.get("doc_type") or "")
    text, method, page = _document_text(path)
    if not text:
        return ReadResult(doc_id, doc_type, "FAILED", "no text returned")
    if _looks_like_debt_instrument(text):
        debt_row = {**row, "doc_type": doc_type or "DEBT_LOAN_AGREEMENT"}
        extracted = _read_debt(path, debt_row, currency=currency, as_at=as_at)
        if extracted.facts or extracted.records:
            extracted.doc_type = doc_type
            return extracted
    facts, locations = [], {}
    loc_id = _loc(
        locations,
        doc_id,
        f"page {page or 1}",
        f"p{page or 1}",
        doc_type or "document",
        "text",
        text[:80],
        ["document_reader"],
        method or "TEXT",
    )
    record = {
        "record_id": f"doc-{doc_id}",
        "record_class": "document",
        "source_location_ids": [loc_id],
        "evidence_tier": str(row.get("evidence_tier") or "C"),
        "fields": {
            "doc_id": doc_id,
            "file_name": row.get("file_name"),
            "doc_type": doc_type,
            "status": "READ" if facts else "PARTIAL",
            "facts_count": len(facts),
        },
    }
    status = "READ" if facts else "PARTIAL"
    reason = None if facts else "document text read but no schedule figure was extracted"
    return ReadResult(doc_id, doc_type, status, reason, facts, locations, [record])


def _read_statement(path: Path, row: dict[str, Any], *, currency: str, as_at: str) -> ReadResult:
    """Statement types keep the statement reader. A PDF with no text is failed, not skipped."""
    doc_id = str(row.get("doc_id") or "")
    doc_type = str(row.get("doc_type") or "")
    if path.suffix.lower() == ".pdf":
        text, method, page = _document_text(path)
        if not text:
            return ReadResult(doc_id, doc_type, "FAILED", "statement PDF could not be read")
        # Statement figures stay with the statement reader. A synonym hit on a PDF is not a sourced schedule fact.
        locations: dict[str, SourceLocation] = {}
        loc_id = _loc(
            locations,
            doc_id,
            f"page {page or 1}",
            f"p{page or 1}",
            doc_type,
            "text",
            text[:80],
            ["document_reader"],
            method or "PDF_TEXT",
        )
        record = {
            "record_id": f"doc-{doc_id}",
            "record_class": "document",
            "source_location_ids": [loc_id],
            "evidence_tier": str(row.get("evidence_tier") or "B"),
            "fields": {
                "doc_id": doc_id,
                "file_name": row.get("file_name"),
                "doc_type": doc_type,
                "status": "PARTIAL",
            },
        }
        return ReadResult(
            doc_id,
            doc_type,
            "PARTIAL",
            "statement PDF text read; figures stay with the statement reader",
            [],
            locations,
            [record],
        )
    return _read_generic(path, row, currency=currency, as_at=as_at)


def _facts_from_text(
    text: str,
    doc_type: str,
    doc_id: str,
    currency: str,
    as_at: str,
    method: str,
    page: int | None,
) -> tuple[list[Fact], dict[str, SourceLocation]]:
    facts: list[Fact] = []
    locations: dict[str, SourceLocation] = {}
    lowered = text.lower()
    for concept in load_ontology().b.get("concepts") or []:
        types = {str(item) for item in concept.get("evidence_doc_types") or []}
        if doc_type not in types:
            continue
        unit = str(concept.get("unit_type") or "")
        if unit not in {"CURRENCY", "COUNT", "PERCENT", "YEARS"}:
            continue
        hit = _synonym_number(lowered, text, concept.get("synonyms") or [])
        if hit is None:
            continue
        label, raw, value = hit
        loc_id = _loc(
            locations,
            doc_id,
            f"page {page or 1}",
            f"p{page or 1}",
            label,
            str(concept["id"]),
            raw,
            ["document_reader", doc_type],
            method or "TEXT",
        )
        facts.append(_fact(str(concept["id"]), value, unit, as_at, doc_id, loc_id, currency))
        if len(facts) >= 8:
            break
    return facts, locations


def _synonym_number(lowered: str, text: str, synonyms: list[Any]) -> tuple[str, str, float] | None:
    for synonym in synonyms:
        phrase = str(synonym or "").strip().lower()
        if len(phrase) < 4:
            continue
        at = lowered.find(phrase)
        if at < 0:
            continue
        window = text[at : at + len(phrase) + 48]
        match = _NUMBER.search(window[len(phrase) :])
        if not match:
            continue
        value = _number(match.group(0))
        if value is None:
            continue
        return phrase, match.group(0), value
    return None


def _facility_from_row(raw: tuple[Any, ...], columns: dict[str, int], sheet: str, row_no: int) -> dict[str, Any] | None:
    name_col = _column(columns, ("loan id", "facility", "loan", "investor", "holder", "description", "asset"))
    if name_col is None or name_col >= len(raw) or raw[name_col] in (None, ""):
        return None
    name = str(raw[name_col]).strip()
    if name.lower() in {"total", "loan id", "facility"} or name.lower().startswith("total"):
        return None
    if isinstance(raw[name_col], (datetime, date)) or re.fullmatch(r"\d{4}", name):
        return None
    if not re.search(r"[A-Za-z]", name) or len(name) > 80:
        return None
    balance = None
    exception = None
    cell = _cell(name_col, row_no)
    for balance_col in _balance_columns(columns):
        if balance_col >= len(raw):
            continue
        raw_balance = raw[balance_col]
        if isinstance(raw_balance, str) and _ERROR.search(raw_balance):
            if exception is None:
                exception = f"{_cell(balance_col, row_no)} {raw_balance}"
            continue
        value = _number(raw_balance)
        if value is None:
            continue
        balance = 0.0 if abs(value) < 0.01 else value
        cell = _cell(balance_col, row_no)
        break
    reconciled = None
    for reconciled_col in _reconciled_columns(columns):
        if reconciled_col >= len(raw):
            continue
        value = _number(raw[reconciled_col])
        if value is None:
            continue
        reconciled = value
        if balance is None:
            balance = reconciled
            cell = _cell(reconciled_col, row_no)
        break
    rate_col = _rate_column(columns)
    rate = None
    rate_cell = None
    if rate_col is not None and rate_col < len(raw):
        rate = _number(raw[rate_col])
        rate_cell = _cell(rate_col, row_no)
        if rate is not None and rate > 1:
            rate = rate / 100.0
        if rate is not None and (rate < 0 or rate > 1):
            rate = None
    lender_col = _column(columns, ("lender",))
    maturity_col = _column(columns, ("maturity",))
    original_col = _column(columns, ("original amount", "original"))
    if original_col is None:
        original_col = next((index for label, index in columns.items() if label == "amt"), None)
    start_col = _column(columns, ("original date", "start", "date"))
    pay_col = _column(columns, ("monthly", "payment"))
    start_date = _date_text(None if start_col is None or start_col >= len(raw) else raw[start_col])
    original_amount = None if original_col is None or original_col >= len(raw) else _number(raw[original_col])
    facility_id = name
    if start_date or original_amount is not None or balance is not None:
        facility_id = f"{name} | {start_date or ''} | {original_amount if original_amount is not None else balance}"
    return {
        "facility_id": facility_id,
        "name": name,
        "lender": None if lender_col is None or lender_col >= len(raw) else raw[lender_col],
        "maturity_date": _date_text(None if maturity_col is None or maturity_col >= len(raw) else raw[maturity_col]),
        "start_date": start_date,
        "original_amount": original_amount,
        "payment": None if pay_col is None or pay_col >= len(raw) else _number(raw[pay_col]),
        "rate": rate,
        "rate_cell": rate_cell,
        "balance": balance,
        "reconciled_balance": reconciled,
        "exception": exception,
        "sheet": sheet,
        "cell": cell,
        "debt_class": None,
    }


def _latest_asset_sheet(sheets: list[tuple[str, list[tuple[Any, ...]]]], as_at: str) -> str | None:
    """Prefer the register sheet whose book-end date is the latest on or before as-at."""
    best_name = None
    best_date = ""
    for name, rows in sheets:
        if not rows:
            continue
        label = " ".join(str(cell or "") for cell in rows[0][:2]).lower()
        if "book end" not in label:
            continue
        stamp = None
        for cell in rows[0]:
            stamp = _date_text(cell) if isinstance(cell, (datetime, date)) else stamp
        if not stamp or stamp > as_at:
            continue
        if stamp >= best_date:
            best_date = stamp
            best_name = name
    return best_name


_DEBT_PRINCIPAL = re.compile(
    r"(?i)(?:principal amount|principal sum of|financed amount|original principal(?: amount)?|loan amount)"
)
_DEBT_DOLLAR = re.compile(r"\$\s*([\d,]+(?:\.\d+)?)")
_DEBT_RATE = re.compile(r"(?i)interest rate[:\s]*([\d]+(?:\.\d+)?)\s*%")
_DEBT_PARTY = re.compile(
    r"(?i)(?:lender|investor|holder)\s*:\s*([A-Z](?:(?!\s+FOR VALUE|\s+Borrower\b).){2,70})"
)


def _facility_from_text(path: Path, doc_id: str) -> dict[str, Any] | None:
    """One facility from a loan agreement or note when a principal amount is stated."""
    text, method, page = _document_text(path)
    if not text:
        return None
    principal = None
    raw = ""
    for match in _DEBT_PRINCIPAL.finditer(text):
        tail = text[match.end() : match.end() + 48]
        dollar = re.match(r"[\s:]*\$\s*([\d,]+(?:\.\d+)?)", tail)
        if dollar is None and "financed amount" in match.group(0).lower():
            dollar = _DEBT_DOLLAR.search(text[match.end() : match.end() + 400])
        if dollar is None:
            continue
        value = _number(dollar.group(1).replace(",", ""))
        if value is None or value < 100:
            continue
        principal = value
        raw = dollar.group(0)
        break
    if principal is None:
        lead = re.search(
            r"(?i)(?:convertible\s+)?promissory note.{0,80}\$\s*([\d,]+(?:\.\d+)?)",
            text[:2500],
        )
        if lead:
            principal = _number(lead.group(1).replace(",", ""))
            raw = lead.group(0)
    if principal is None or principal < 100:
        return None
    rate_match = _DEBT_RATE.search(text)
    rate = None
    if rate_match:
        rate = float(rate_match.group(1))
        if rate > 1:
            rate = rate / 100.0
        if rate < 0 or rate > 1:
            rate = None
    party = _DEBT_PARTY.search(text)
    party_name = " ".join((party.group(1) if party else path.stem).split())[:60]
    name = f"{party_name} | {path.name}"
    return {
        "facility_id": name,
        "name": name,
        "lender": name,
        "maturity_date": None,
        "start_date": None,
        "original_amount": principal,
        "payment": None,
        "rate": rate,
        "rate_cell": None,
        "balance": principal,
        "reconciled_balance": None,
        "exception": None,
        "sheet": f"page {page or 1}",
        "cell": f"p{page or 1}",
        "debt_class": None,
        "method": method or "PDF_TEXT",
        "raw": raw,
        "doc_id": doc_id,
    }


def _facility_from_schedule_sheet(rows: list[tuple[Any, ...]], sheet: str, as_at: str) -> dict[str, Any] | None:
    """One facility from a per-loan amortization sheet, using the latest balance on or before as-at."""
    lender = None
    maturity = None
    original = None
    rate = None
    name = sheet
    if str(sheet or "").strip().lower().startswith("total"):
        return None
    for raw in rows[:8]:
        labels = [" ".join(str(cell or "").lower().split()) for cell in raw]
        if "lender" in labels:
            lender_at = labels.index("lender")
            # values sit on the next non-empty row
            continue
        if lender is None and any(labels):
            pass
    for index, raw in enumerate(rows[:6]):
        labels = [" ".join(str(cell or "").lower().split()) for cell in raw]
        if "lender" not in labels:
            continue
        values = rows[index + 1] if index + 1 < len(rows) else ()
        lender_at = labels.index("lender")
        if lender_at < len(values):
            lender = values[lender_at]
        if "maturity date" in labels:
            mat_at = labels.index("maturity date")
            if mat_at < len(values):
                maturity = _date_text(values[mat_at])
        if "original amount" in labels:
            amt_at = labels.index("original amount")
            if amt_at < len(values):
                original = _number(values[amt_at])
        break
    header_at, columns = _header_row(rows, ("end bal", "beg bal", "date", "pymt"))
    if header_at is None:
        return None
    bal_col = _column(columns, ("end bal", "ending balance"))
    date_col = _column(columns, ("date",))
    princ_col = _column(columns, ("princ", "principal"))
    if bal_col is None:
        return None
    chosen = None
    chosen_row = header_at + 1
    current_portion = 0.0
    horizon = _plus_one_year(as_at)
    for offset, raw in enumerate(rows[header_at + 1 :], start=header_at + 2):
        if bal_col >= len(raw):
            continue
        value = _number(raw[bal_col])
        if value is None:
            continue
        stamp = _date_text(raw[date_col]) if date_col is not None and date_col < len(raw) else None
        if stamp is None:
            stamp = next((_date_text(cell) for cell in raw if isinstance(cell, (datetime, date))), None)
        if stamp is None:
            continue
        if stamp <= as_at:
            if value < 0:
                continue
            chosen = 0.0 if abs(value) < 0.01 else value
            chosen_row = offset
            continue
        if horizon and stamp <= horizon and princ_col is not None and princ_col < len(raw):
            principal = _number(raw[princ_col])
            if principal is not None and principal > 0:
                current_portion += principal
    if chosen is None:
        return None
    if maturity and horizon and maturity <= horizon:
        current_portion = chosen
    return {
        "facility_id": name,
        "name": name,
        "lender": lender,
        "maturity_date": maturity,
        "start_date": None,
        "original_amount": original,
        "payment": None,
        "rate": rate,
        "rate_cell": None,
        "balance": chosen,
        "current_portion": current_portion,
        "reconciled_balance": None,
        "exception": None,
        "sheet": sheet,
        "cell": _cell(bal_col, chosen_row),
        "debt_class": None,
    }


def _balance_column(columns: dict[str, int]) -> int | None:
    found = _balance_columns(columns)
    return found[0] if found else None


def _balance_columns(columns: dict[str, int]) -> list[int]:
    """Schedule ending-balance columns, then a books balance when the schedule cell is held."""
    ranked: list[tuple[int, int]] = []
    for label, index in columns.items():
        if "prior" in label or "beg bal" in label or "beginning" in label:
            continue
        rank = None
        if "end bal" in label and "qbo" not in label:
            rank = 0
        elif "ending balance" in label or "principal outstanding" in label or label == "outstanding":
            rank = 1
        elif "end bal" in label and "qbo" in label:
            rank = 2
        elif "qbo actual balance" in label or ("qbo" in label and "bal" in label and "prior" not in label):
            rank = 3
        elif label == "balance" or label.endswith(" balance"):
            rank = 4
        if rank is None:
            continue
        ranked.append((rank, index))
    ranked.sort()
    seen: list[int] = []
    for _rank, index in ranked:
        if index not in seen:
            seen.append(index)
    return seen


def _rate_column(columns: dict[str, int]) -> int | None:
    for label, index in columns.items():
        if label == "rate" or label.startswith("rate ") or "interest rate" in label:
            return index
    return None


def _reconciled_columns(columns: dict[str, int]) -> list[int]:
    ranked: list[tuple[int, int]] = []
    for label, index in columns.items():
        if "gl acct" in label or "gl account" in label:
            continue
        rank = None
        if "qbo actual balance" in label:
            rank = 0
        elif "end bal" in label and "qbo" in label:
            rank = 1
        elif "qbo" in label and "bal" in label:
            rank = 2
        elif "reconciled" in label:
            rank = 3
        if rank is None:
            continue
        ranked.append((rank, index))
    ranked.sort()
    return [index for _rank, index in ranked]


def _looks_like_debt_instrument(text: str) -> bool:
    lowered = text.lower()
    return any(
        phrase in lowered
        for phrase in (
            "promissory note",
            "loan agreement",
            "financed amount",
            "facility agreement",
            "equipment finance agreement",
        )
    )


def _lease_group_key(file_name: str) -> str:
    """Collapse duplicate copies and amendments of the same lease."""
    name = Path(str(file_name or "")).stem.lower()
    name = re.sub(r"[\s._-]+\d+$", "", name)
    name = re.sub(r"\b(?:\d+(?:st|nd|rd|th)|first|second|third)\s+amendment\b", " ", name)
    name = re.sub(r"\bamendment\b", " ", name)
    name = re.sub(r"\bfully executed\b", " ", name)
    return " ".join(re.sub(r"[^a-z0-9]+", " ", name).split())


def _lease_rank(row: dict[str, Any]) -> tuple[int, str]:
    name = str((row.get("dimensions") or {}).get("lease") or (row.get("mapping") or {}).get("file_name") or "").lower()
    amendment = 1 if "amendment" in name else 0
    return (amendment, str(row.get("period_end") or ""))


def _facility_total_rank(row: dict[str, Any]) -> tuple[int, int, float]:
    """Prefer a non-zero balance, then a per-loan schedule row."""
    value = float(row.get("value") or 0)
    facility = str((row.get("dimensions") or {}).get("facility") or "")
    schedule_row = 0 if "|" in facility else 1
    return (0 if value == 0 else 1, schedule_row, value)


def _facility_key(value: Any) -> str:
    return " ".join(str(value or "").replace("- ", "-").split())


def _dedupe_facilities(facilities: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep one row per facility, preferring a row that carries a balance."""
    chosen: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for facility in facilities:
        key = _facility_key(facility.get("facility_id") or facility.get("name") or "")
        if not key:
            continue
        current = chosen.get(key)
        if current is None:
            chosen[key] = facility
            order.append(key)
            continue
        current_date = str(current.get("start_date") or "")
        new_date = str(facility.get("start_date") or "")
        if new_date > current_date and facility.get("balance") is not None:
            chosen[key] = facility
        elif current.get("balance") is None and facility.get("balance") is not None:
            chosen[key] = facility
        elif current.get("reconciled_balance") is None and facility.get("reconciled_balance") is not None:
            current["reconciled_balance"] = facility.get("reconciled_balance")
            if current.get("balance") is None:
                current["balance"] = facility.get("balance")
    return [chosen[key] for key in order]


def _header_row(rows: list[tuple[Any, ...]], hints: tuple[str, ...]) -> tuple[int | None, dict[str, int]]:
    best: tuple[int, dict[str, int]] | None = None
    for index, raw in enumerate(rows[:40]):
        labels = {}
        hits = 0
        for col, cell in enumerate(raw):
            label = " ".join(str(cell or "").lower().split())
            if not label:
                continue
            labels[label] = col
            if any(hint in label for hint in hints):
                hits += 1
        if hits >= 1 and (best is None or hits > sum(1 for label in best[1] if any(hint in label for hint in hints))):
            best = (index, labels)
    if best is None:
        return None, {}
    return best


def _column(columns: dict[str, int], hints: tuple[str, ...]) -> int | None:
    for hint in hints:
        for label, index in columns.items():
            if hint in label:
                return index
    return None


def _workbook_sheets(path: Path) -> list[tuple[str, list[tuple[Any, ...]]]] | None:
    try:
        import openpyxl

        values = openpyxl.load_workbook(path, data_only=True, read_only=True)
        formulas = openpyxl.load_workbook(path, data_only=False, read_only=True)
    except Exception:
        return None
    sheets = []
    try:
        for name in values.sheetnames:
            value_rows = [tuple(row) for row in values[name].iter_rows(values_only=True)]
            formula_rows = [tuple(row) for row in formulas[name].iter_rows(values_only=True)]
            merged = []
            for index, raw in enumerate(value_rows):
                formula = formula_rows[index] if index < len(formula_rows) else ()
                cells = []
                width = max(len(raw), len(formula))
                for col in range(width):
                    cached = raw[col] if col < len(raw) else None
                    written = formula[col] if col < len(formula) else None
                    if cached is None and isinstance(written, str) and _ERROR.search(written):
                        cells.append(written)
                    elif isinstance(cached, str) and _ERROR.search(cached):
                        cells.append(cached)
                    elif isinstance(written, str) and _ERROR.search(written) and cached in (None, ""):
                        cells.append(written)
                    else:
                        cells.append(cached if cached is not None else written)
                merged.append(tuple(cells))
            sheets.append((name, merged))
    finally:
        values.close()
        formulas.close()
    return sheets


def _sheet_report_date(rows: list[tuple[Any, ...]]) -> str | None:
    """The report date printed above a facility table, if the sheet carries one."""
    for raw in rows[:8]:
        for cell in raw:
            if isinstance(cell, datetime):
                return cell.date().isoformat()
            if isinstance(cell, date):
                return cell.isoformat()
            text = str(cell or "")
            found = re.search(r"(20\d{2}-\d{2}-\d{2})", text)
            if found:
                return found.group(1)
    return None


def _held_errors(sheet: str, rows: list[tuple[Any, ...]]) -> list[dict[str, Any]]:
    """Count spreadsheet errors in each column, not as one sheet total."""
    header = next((raw for raw in rows if any(cell not in (None, "") for cell in raw)), ())
    counts: dict[int, int] = {}
    for raw in rows:
        for index, cell in enumerate(raw):
            if isinstance(cell, str) and _ERROR.search(cell):
                counts[index] = counts.get(index, 0) + 1
    held = []
    for index, count in sorted(counts.items()):
        label = header[index] if index < len(header) and header[index] not in (None, "") else f"column {index + 1}"
        held.append({"sheet": sheet, "column": str(label), "count": count, "held": True})
    return held


def _document_text(path: Path) -> tuple[str, str, int | None]:
    suffix = path.suffix.lower()
    if suffix in {".txt", ".csv", ".md"}:
        try:
            return path.read_text(encoding="utf-8", errors="replace"), "TEXT", 1
        except OSError:
            return "", "", None
    if suffix == ".pdf":
        return _pdf_text(path)
    if suffix in {".xlsx", ".xlsm", ".xls"}:
        sheets = _workbook_sheets(path) or []
        parts = []
        for name, rows in sheets:
            for raw in rows:
                line = " ".join(str(cell) for cell in raw if cell not in (None, ""))
                if line:
                    parts.append(line)
        return "\n".join(parts), "WORKBOOK", 1
    if suffix in {".pptx", ".docx"}:
        return _office_text(path), "OFFICE", 1
    if suffix in {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp"}:
        from agetic_cdd_api.services_page_ocr import ocr_image_bytes

        text, method = ocr_image_bytes(path.read_bytes())
        return text, method, 1
    return "", "", None


def _pdf_text(path: Path) -> tuple[str, str, int | None]:
    try:
        import pymupdf
    except Exception:
        return "", "", None
    parts: list[str] = []
    method = "PDF_TEXT"
    first_page = None
    try:
        document = pymupdf.open(path)
    except Exception:
        return "", "", None
    try:
        for index, page in enumerate(document):
            text = " ".join((page.get_text("text") or "").split())
            if len(text) < 12:
                from agetic_cdd_api.services_page_ocr import ocr_image_bytes, render_pdf_page

                text, ocr_method = ocr_image_bytes(render_pdf_page(page))
                if text:
                    method = ocr_method or "OCR"
            if text:
                if first_page is None:
                    first_page = index + 1
                parts.append(text)
    finally:
        document.close()
    return "\n".join(parts), method, first_page


def _office_text(path: Path) -> str:
    from zipfile import ZipFile

    try:
        with ZipFile(path) as archive:
            parts = []
            for name in archive.namelist():
                if not name.endswith(".xml"):
                    continue
                xml = archive.read(name).decode("utf-8", errors="replace")
                parts.append(re.sub(r"<[^>]+>", " ", xml))
            return " ".join(" ".join(parts).split())
    except Exception:
        return ""


def _fact(
    concept_id: str,
    value: float,
    unit: str,
    as_at: str,
    doc_id: str,
    loc_id: str,
    currency: str,
    dimensions: dict[str, str] | None = None,
) -> Fact:
    period_type = "AS_AT"
    months = 0
    return Fact(
        concept_id,
        float(value),
        unit,
        period_type,
        None,
        as_at,
        months,
        "ACTUAL",
        dict(dimensions or {}),
        doc_id,
        "B",
        [loc_id],
        status="SELECTED",
        currency=currency if unit == "CURRENCY" else None,
        mapping={"reader": READER_MARK},
    )


def _save_fact(deal_id: str, fact: Fact, row: dict[str, Any], loc: SourceLocation) -> bool:
    from agetic_cdd_api.services_fact_repository import save_fact
    from agetic_cdd_api.services_statement_reader import _persist_location, _row_from_fact

    prepared = _row_from_fact(
        fact,
        deal_id,
        doc_type=row.get("doc_type"),
        file_name=row.get("file_name"),
        loc=loc,
    )
    prepared["mapping"] = {**(prepared.get("mapping") or {}), "reader": READER_MARK}
    try:
        _persist_location(loc)
    except Exception:
        pass
    try:
        save_fact(prepared)
    except (ValueError, RuntimeError) as exc:
        logger.warning("reader fact not stored for %s: %s", fact.concept_id, exc)
        return False
    return True


def _replace_reader_records(deal_id: str, doc_id: str, records: list[dict[str, Any]]) -> None:
    """Drop earlier reader records for this document, then store the new set."""
    from agetic_cdd_api.settings import settings

    memory = _RECORD_MEMORY.setdefault(deal_id, {})
    for record_id in [key for key in memory if doc_id and doc_id in key]:
        memory.pop(record_id, None)
    url = settings.databook_database_url.strip()
    if url and doc_id:
        from agetic_cdd_api.services_databook_migrate import psql

        psql(
            url,
            "DELETE FROM record WHERE deal_id = "
            f"{_sql(deal_id)} AND record_id LIKE {_sql('%' + doc_id + '%')} "
            "AND record_class IN ('facility', 'lease', 'contract', 'document');",
        )
    _store_records(deal_id, records)


def _store_records(deal_id: str, records: list[dict[str, Any]]) -> None:
    if not records:
        return
    from agetic_cdd_api.services_ontology import stamp
    from agetic_cdd_api.settings import settings

    url = settings.databook_database_url.strip()
    memory = _RECORD_MEMORY.setdefault(deal_id, {})
    for record in records:
        memory[str(record["record_id"])] = record
    if not url:
        return
    from agetic_cdd_api.services_databook_migrate import psql

    script = []
    for record in records:
        stamped = stamp({"record_id": record["record_id"]})
        fields = record.get("fields") or {}
        locs = record.get("source_location_ids") or []
        loc_sql = "ARRAY[]::text[]" if not locs else "ARRAY[" + ", ".join(_sql(item) for item in locs) + "]::text[]"
        script.append(
            "INSERT INTO record (record_id, deal_id, ontology_version, record_class, fields, source_location_ids, evidence_tier, status) "
            f"VALUES ({_sql(record['record_id'])}, {_sql(deal_id)}, {_sql(stamped['ontology_version'])}, {_sql(record['record_class'])}, "
            f"{_sql(_json(fields))}::jsonb, {loc_sql}, {_sql(record.get('evidence_tier') or 'B')}, 'CHECKED') "
            "ON CONFLICT (record_id) DO UPDATE SET fields = EXCLUDED.fields, source_location_ids = EXCLUDED.source_location_ids, "
            "evidence_tier = EXCLUDED.evidence_tier, status = EXCLUDED.status;"
        )
    result = psql(url, " ".join(script))
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "record write failed")


def load_records(deal_id: str, record_class: str | None = None) -> list[dict[str, Any]]:
    from agetic_cdd_api.settings import settings

    url = settings.databook_database_url.strip()
    if url:
        from agetic_cdd_api.services_databook_migrate import psql

        where = f"deal_id = {_sql(deal_id)}"
        if record_class:
            where += f" AND record_class = {_sql(record_class)}"
        result = psql(
            url,
            "SELECT coalesce(json_agg(row_to_json(r)), '[]'::json)::text FROM record r "
            f"WHERE {where};",
        )
        if result.returncode == 0:
            start, end = result.stdout.find("["), result.stdout.rfind("]")
            if start >= 0 and end > start:
                import json

                payload = json.loads(result.stdout[start : end + 1])
                if isinstance(payload, list) and payload:
                    return [item for item in payload if isinstance(item, dict)]
    rows = list((_RECORD_MEMORY.get(deal_id) or {}).values())
    if record_class:
        rows = [item for item in rows if item.get("record_class") == record_class]
    return rows


def _prefer_complete_cap_table(deal: Any, deal_id: str, *, currency: str, as_at: str) -> None:
    """Keep the capitalisation facts from a table that states both issued and diluted shares."""
    from agetic_cdd_api.services_document_register import register_room
    from agetic_cdd_api.services_vdr import documents_dir

    root = documents_dir(deal)
    chosen: tuple[int, float, dict[str, Any], ReadResult] | None = None
    for row in register_room(deal):
        if str(row.get("doc_type") or "") not in {"CAP_TABLE", "SECURITIES_LEDGER"}:
            continue
        path = root / str(row.get("file_name") or "")
        if not path.is_file():
            continue
        result = read_typed_document(path, row, currency=currency, as_at=as_at)
        values = {fact.concept_id: float(fact.value) for fact in result.facts if fact.value is not None}
        if "fin.eq.shares_issued" not in values or "fin.eq.shares_fully_diluted" not in values:
            continue
        rank = 1 if str(row.get("doc_type") or "") == "CAP_TABLE" else 0
        diluted = values["fin.eq.shares_fully_diluted"]
        if chosen is None or (rank, diluted) > (chosen[0], chosen[1]):
            chosen = (rank, diluted, row, result)
    if chosen is None:
        return
    _release_reader_concepts(deal_id, ("fin.eq.shares_issued", "fin.eq.shares_fully_diluted"))
    store_read_result(deal_id, chosen[2], chosen[3])


def _release_reader_concepts(deal_id: str, concepts: tuple[str, ...]) -> None:
    from agetic_cdd_api.services_fact_repository import _MEMORY, _forget
    from agetic_cdd_api.settings import settings

    wanted = set(concepts)
    for fact_id, fact in list(_MEMORY.items()):
        if (
            str(fact.get("deal_id")) == deal_id
            and str(fact.get("concept_id") or "") in wanted
            and str((fact.get("mapping") or {}).get("reader") or "") == READER_MARK
        ):
            _forget(fact_id)
    url = settings.databook_database_url.strip()
    if not url or not deal_id or not concepts:
        return
    from agetic_cdd_api.services_databook_migrate import psql

    listed = ", ".join(_sql(item) for item in concepts)
    psql(
        url,
        "DELETE FROM fact WHERE deal_id = "
        f"{_sql(deal_id)} AND concept_id IN ({listed}) AND mapping->>'reader' = '{READER_MARK}';",
    )


def _refresh_lease_total(deal_id: str, *, currency: str, as_at: str) -> None:
    """Store one undimensioned contractual-rent total from the lease facts."""
    from agetic_cdd_api.services_comparisons import comparison_facts
    from agetic_cdd_api.services_fact_repository import _MEMORY, save_fact
    from agetic_cdd_api.services_statement_reader import _row_from_fact
    from agetic_cdd_api.settings import settings

    rows = [
        row
        for row in comparison_facts(deal_id)
        if str(row.get("concept_id") or "") == "lease.rent_contractual"
        and row.get("dimensions")
        and row.get("value") is not None
        and str(row.get("status") or "") in {"SELECTED", "DERIVED"}
    ]
    if not rows:
        return
    by_lease: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = _lease_group_key(str((row.get("dimensions") or {}).get("lease") or row.get("fact_id")))
        current = by_lease.get(key)
        if current is None or _lease_rank(row) >= _lease_rank(current):
            by_lease[key] = row
    sample = next(iter(by_lease.values()))
    locs = list(sample.get("source_location_ids") or [])
    if not locs:
        return
    from agetic_cdd_api.services_fact_repository import _forget

    for fact_id, row in list(_MEMORY.items()):
        if (
            str(row.get("deal_id")) == deal_id
            and str(row.get("concept_id")) == "lease.rent_contractual"
            and not row.get("dimensions")
            and str((row.get("mapping") or {}).get("reader") or "") == READER_MARK
        ):
            _forget(fact_id)
    url = settings.databook_database_url.strip()
    if url:
        from agetic_cdd_api.services_databook_migrate import psql

        psql(
            url,
            "DELETE FROM fact WHERE deal_id = "
            f"{_sql(deal_id)} AND concept_id = 'lease.rent_contractual' AND dimensions = '{{}}'::jsonb "
            f"AND mapping->>'reader' = '{READER_MARK}';",
        )
    fact = _fact(
        "lease.rent_contractual",
        sum(float(row.get("value") or 0) for row in by_lease.values()),
        "CURRENCY",
        str(sample.get("period_end") or as_at),
        str(sample.get("doc_id") or ""),
        str(locs[0]),
        currency,
    )
    fact.period_type = str(sample.get("period_type") or "FY")
    fact.period_start = sample.get("period_start")
    fact.months_covered = sample.get("months_covered") or 12
    prepared = _row_from_fact(fact, deal_id, file_name="lease-total", loc=None)
    prepared["mapping"] = {"reader": READER_MARK, "file_name": "lease-total"}
    prepared["source_location_ids"] = locs
    prepared["dimensions"] = {}
    try:
        save_fact(prepared)
    except (ValueError, RuntimeError):
        return


def _refresh_facility_total(deal_id: str, *, currency: str, as_at: str) -> None:
    """Store one undimensioned facility-balance total from the unique facility facts."""
    from agetic_cdd_api.services_comparisons import comparison_facts
    from agetic_cdd_api.services_fact_repository import save_fact
    from agetic_cdd_api.services_statement_reader import _row_from_fact
    from agetic_cdd_api.settings import settings

    rows = [
        row
        for row in comparison_facts(deal_id)
        if str(row.get("concept_id") or "") == "debt.balance"
        and row.get("dimensions")
        and row.get("value") is not None
        and str(row.get("status") or "") in {"SELECTED", "DERIVED"}
    ]
    if not rows:
        return
    summary_rows = [
        row
        for row in rows
        if "summary" in str((row.get("mapping") or {}).get("sheet") or (row.get("mapping") or {}).get("sheet_or_page") or "").lower()
    ]
    population = summary_rows or rows
    latest = max(str(row.get("period_end") or "") for row in population)
    current = [row for row in population if str(row.get("period_end") or "") == latest]
    workbook_rows = [
        row
        for row in current
        if str((row.get("mapping") or {}).get("file_name") or "").lower().endswith((".xlsx", ".xlsm", ".xls", ".csv"))
    ]
    # A schedule workbook is the facility population when the room has one.
    source_rows = workbook_rows or current
    by_facility: dict[str, dict[str, Any]] = {}
    for row in source_rows:
        facility = str((row.get("dimensions") or {}).get("facility") or row.get("fact_id"))
        key = _facility_key(facility)
        if not workbook_rows:
            key = _lease_group_key(str((row.get("mapping") or {}).get("file_name") or key))
        current_row = by_facility.get(key)
        if current_row is None or _facility_total_rank(row) > _facility_total_rank(current_row):
            by_facility[key] = row
    schedule_keys = {_facility_key(key) for key in by_facility if "|" not in str(key)}
    for key in list(by_facility):
        prefix = _facility_key(str(key).split("|", 1)[0])
        if "|" in str(key) and prefix in schedule_keys:
            by_facility.pop(key, None)
    if not by_facility:
        return
    sample = next(iter(by_facility.values()))
    locs = list(sample.get("source_location_ids") or [])
    if not locs:
        return
    from agetic_cdd_api.services_fact_repository import _MEMORY, _forget

    for fact_id, row in list(_MEMORY.items()):
        if (
            str(row.get("deal_id")) == deal_id
            and str(row.get("concept_id")) == "debt.balance"
            and str((row.get("mapping") or {}).get("reader") or "") == READER_MARK
            and (
                not row.get("dimensions")
                or str((row.get("dimensions") or {}).get("balance_source") or "") in {"BOOK", "SCHEDULE"}
            )
        ):
            _forget(fact_id)
    url = settings.databook_database_url.strip()
    if url:
        from agetic_cdd_api.services_databook_migrate import psql

        psql(
            url,
            "DELETE FROM fact WHERE deal_id = "
            f"{_sql(deal_id)} AND concept_id = 'debt.balance' "
            f"AND mapping->>'reader' = '{READER_MARK}' "
            "AND (dimensions = '{}'::jsonb OR dimensions->>'balance_source' IN ('BOOK', 'SCHEDULE'));",
        )
    fact = _fact(
        "debt.balance",
        sum(float(row.get("value") or 0) for row in by_facility.values()),
        "CURRENCY",
        latest or as_at,
        str(sample.get("doc_id") or ""),
        str(locs[0]),
        currency,
    )
    schedule_total = sum(float(row.get("value") or 0) for row in by_facility.values())
    book_total, book_locs, book_ids = _book_borrowings_total(deal_id)
    prepared = _row_from_fact(fact, deal_id, file_name=str((sample.get("mapping") or {}).get("file_name") or ""), loc=None)
    prepared["mapping"] = {**(sample.get("mapping") or {}), "reader": READER_MARK, "file_name": "facility-total"}
    prepared["source_location_ids"] = locs
    prepared["dimensions"] = {"balance_source": "SCHEDULE"}
    try:
        save_fact(prepared)
    except (ValueError, RuntimeError):
        return
    plain = dict(prepared)
    plain["fact_id"] = None
    plain.pop("fact_id", None)
    plain["dimensions"] = {}
    try:
        save_fact(plain)
    except (ValueError, RuntimeError):
        pass
    if book_total is None:
        return
    book = _fact(
        "debt.balance",
        book_total,
        "CURRENCY",
        latest or as_at,
        str(sample.get("doc_id") or ""),
        str((book_locs or locs)[0]),
        currency,
    )
    book_row = _row_from_fact(book, deal_id, file_name="facility-book", loc=None)
    book_row["dimensions"] = {"balance_source": "BOOK"}
    book_row["status"] = "DERIVED"
    book_row["derived_from"] = book_ids or [str(sample.get("fact_id"))]
    book_row["formula"] = "balance-sheet borrowings used as the book facility total"
    book_row["mapping"] = {"reader": READER_MARK, "file_name": "facility-book", "tied": abs(book_total - schedule_total) <= max(1.0, 0.0001 * abs(book_total))}
    book_row["source_location_ids"] = book_locs or locs
    try:
        save_fact(book_row)
    except (ValueError, RuntimeError):
        return


def _book_borrowings_total(deal_id: str) -> tuple[float | None, list[str], list[str]]:
    from agetic_cdd_api.services_comparisons import comparison_facts

    rows = [
        row for row in comparison_facts(deal_id)
        if str(row.get("concept_id") or "") in {"fin.bs.borrowings_current", "fin.bs.borrowings_non_current"}
        and row.get("value") is not None
        and str(row.get("status") or "") in {"SELECTED", "DERIVED"}
        and not row.get("dimensions")
    ]
    if not rows:
        return None, [], []
    latest = max(str(row.get("period_end") or "") for row in rows)
    current = [row for row in rows if str(row.get("period_end") or "") == latest]
    by_concept: dict[str, dict[str, Any]] = {}
    for row in current:
        by_concept[str(row.get("concept_id"))] = row
    total = sum(float(row.get("value") or 0) for row in by_concept.values())
    locs = [loc for row in by_concept.values() for loc in (row.get("source_location_ids") or [])]
    ids = [str(row.get("fact_id")) for row in by_concept.values() if row.get("fact_id")]
    return total, locs, ids


_READER_OWNED = (
    "lease.rent_contractual",
    "debt.balance",
    "debt.interest_rate",
    "fin.eq.shares_issued",
    "fin.eq.shares_fully_diluted",
    "fin.fa.closing_nbv",
)


def _release_unmarked_reader_concepts(deal_id: str) -> None:
    """Clear earlier selected reader concepts that were stored without the reader mark."""
    from agetic_cdd_api.settings import settings

    url = settings.databook_database_url.strip()
    if not url or not deal_id:
        return
    from agetic_cdd_api.services_databook_migrate import psql

    concepts = ", ".join(_sql(item) for item in _READER_OWNED)
    psql(
        url,
        "DELETE FROM fact WHERE deal_id = "
        f"{_sql(deal_id)} AND concept_id IN ({concepts}) "
        "AND status = 'SELECTED' AND coalesce(mapping->>'reader', '') = '';",
    )


def _release_all_reader_facts(deal_id: str) -> None:
    """Drop every fact this reader wrote for the deal so a re-read can replace them."""
    from agetic_cdd_api.services_fact_repository import _MEMORY, _forget
    from agetic_cdd_api.settings import settings

    for fact_id, fact in list(_MEMORY.items()):
        if str(fact.get("deal_id")) == deal_id and str((fact.get("mapping") or {}).get("reader") or "") == READER_MARK:
            _forget(fact_id)
    url = settings.databook_database_url.strip()
    if not url or not deal_id:
        return
    from agetic_cdd_api.services_databook_migrate import psql

    psql(
        url,
        "DELETE FROM fact WHERE deal_id = "
        f"{_sql(deal_id)} AND mapping->>'reader' = '{READER_MARK}';",
    )


def _release_reader_facts(deal_id: str, doc_id: str, file_name: str = "") -> None:
    from agetic_cdd_api.services_fact_repository import _MEMORY, _forget
    from agetic_cdd_api.settings import settings

    stale = [
        fact_id
        for fact_id, fact in list(_MEMORY.items())
        if str(fact.get("deal_id")) == deal_id
        and str((fact.get("mapping") or {}).get("reader") or "") == READER_MARK
        and (
            str(fact.get("doc_id") or "") == doc_id
            or (file_name and str((fact.get("mapping") or {}).get("file_name") or "") == file_name)
        )
    ]
    for fact_id in stale:
        _forget(fact_id)
    url = settings.databook_database_url.strip()
    if not url or not deal_id or not (doc_id or file_name):
        return
    from agetic_cdd_api.services_databook_migrate import psql

    # Register rewrites can clear fact.doc_id, so the reader mark and file are the stable key.
    file_clause = f" OR mapping->>'file_name' = {_sql(file_name)}" if file_name else ""
    doc_clause = f"doc_id = {_sql(doc_id)}" if doc_id else "false"
    psql(
        url,
        "DELETE FROM fact WHERE deal_id = "
        f"{_sql(deal_id)} AND mapping->>'reader' = '{READER_MARK}' "
        f"AND ({doc_clause}{file_clause});",
    )


def _stamp_register(deal_id: str, row: dict[str, Any], result: ReadResult) -> None:
    from agetic_cdd_api.services_document_register import note_reader_status

    note_reader_status(
        deal_id,
        str(row.get("file_name") or ""),
        result.status,
        result.status_reason,
        facts_count=len(result.facts),
    )


def _as_at(row: dict[str, Any]) -> str:
    raw = str(row.get("period_end") or "")[:10]
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        return raw
    return date.today().isoformat()


_AMOUNT = re.compile(
    r"^\s*[$€£]?\s*(?P<neg>\()?\s*(?P<num>[-+]?\d[\d,]*(?:\.\d+)?)\s*(?(neg)\))\s*%?\s*$"
)


def _number(value: Any) -> float | None:
    """Parse a cell that is itself a number. Identifiers such as a loan id are not amounts."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text or _ERROR.search(text):
        return None
    match = _AMOUNT.match(text)
    if not match:
        return None
    try:
        number = float(match.group("num").replace(",", ""))
    except ValueError:
        return None
    if match.group("neg") or text.startswith("("):
        return -abs(number)
    return number


def _plus_one_year(as_at: str) -> str | None:
    try:
        stamp = date.fromisoformat(str(as_at)[:10])
    except ValueError:
        return None
    try:
        return stamp.replace(year=stamp.year + 1).isoformat()
    except ValueError:
        return stamp.replace(year=stamp.year + 1, day=28).isoformat()


def _date_text(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value or "").strip()
    return text or None


def _cell(col: int, row: int) -> str:
    name = ""
    index = col + 1
    while index:
        index, rem = divmod(index - 1, 26)
        name = chr(65 + rem) + name
    return f"{name}{row}"


def _first_match(text: str, pattern: str) -> str | None:
    match = re.search(pattern, text)
    if not match:
        return None
    return " ".join(match.group(1).split()) if match.lastindex else " ".join(match.group(0).split())


def _sql(value: object) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _json(value: object) -> str:
    import json

    return json.dumps(value, default=str)


_RECORD_MEMORY: dict[str, dict[str, dict[str, Any]]] = {}

_READERS: dict[str, Callable[..., ReadResult]] = {}


def _register_readers() -> None:
    for doc_type in document_types():
        _READERS[doc_type] = _read_generic
    for doc_type in _STATEMENT_TYPES:
        _READERS[doc_type] = _read_statement
    for doc_type in ("LEASE_AGREEMENT", "LEASE_SCHEDULE"):
        _READERS[doc_type] = _read_lease
    for doc_type in ("DEBT_SCHEDULE", "DEBT_LENDER_STATEMENT", "DEBT_LOAN_AGREEMENT"):
        _READERS[doc_type] = _read_debt
    for doc_type in ("CAP_TABLE", "SECURITIES_LEDGER"):
        _READERS[doc_type] = _read_cap_table
    _READERS["FIN_FIXED_ASSET_REGISTER"] = _read_assets
    for doc_type in ("CONTRACT_CUSTOMER", "CONTRACT_SUPPLIER", "CONTRACT_GRANT", "DEAL_SPA"):
        _READERS[doc_type] = _read_contract
    _READERS["POINTER_NOTE"] = _read_pointer
    for doc_type in (
        "KPI_SYSTEM_EXTRACT",
        "KPI_CUSTOMER_LIST",
        "KPI_MGMT_REPORT",
        "HR_PAYROLL_EXTRACT",
        "MKT_SIZING_MODEL",
        "MKT_THIRD_PARTY_REPORT",
        "MKT_PUBLIC_DATA",
        "MKT_SURVEY_DATA",
        "FIN_INVESTOR_WORKBOOK",
        "FIN_BUDGET",
        "FIN_MGMT_MODEL",
    ):
        _READERS[doc_type] = _read_commercial
    _READERS["CIM"] = _read_cim


_register_readers()
