"""RL-5 — document-type readers, record insights, databook fallback and searched gaps."""

from __future__ import annotations

from pathlib import Path

import fitz
import openpyxl

from agetic_cdd_api.services_document_readers import document_types, read_typed_document, reader_for
from agetic_cdd_api.services_gap_search import false_gap_rate, gap_allowed, schedule_concepts_ready
from agetic_cdd_api.services_lease_reader import read_lease_terms
from agetic_cdd_api.services_record_insights import (
    _asset_insights,
    _capital_insights,
    _facility_insights,
    _lease_insights,
)
from agetic_cdd_api.services_schedule_fallback import fallback_page, schedule_for_page


def _row(doc_type: str, name: str) -> dict:
    return {"doc_id": "doc-test", "doc_type": doc_type, "file_name": name, "evidence_tier": "B"}


def test_every_ontology_document_type_has_a_reader() -> None:
    types = document_types()
    assert types
    for doc_type in types:
        assert callable(reader_for(doc_type))


def test_lease_reader_writes_rent_term_and_notice(tmp_path: Path) -> None:
    path = tmp_path / "site.pdf"
    pdf = fitz.open()
    page = pdf.new_page(width=720, height=420)
    page.insert_text((36, 48), "Initial lease term is two (2) years, commencing on April 15, 2026 and ending on April 15, 2028.", fontsize=11)
    page.insert_text((36, 72), "Tenant shall pay $1,500.00 per month.", fontsize=11)
    page.insert_text((36, 96), "Either party may terminate upon 60 days written notice.", fontsize=11)
    page.insert_text((36, 120), "Tenant has one option to renew.", fontsize=11)
    pdf.save(path)
    pdf.close()
    terms = read_lease_terms(path, doc_id="doc-lease", currency="USD", period_end="2026-07-31")
    rent = next(fact for fact in terms["facts"] if fact.concept_id == "lease.rent_contractual")
    term = next(fact for fact in terms["facts"] if fact.concept_id == "lease.term_years")
    assert rent.value == 18000.0
    assert term.value == 2.0
    assert rent.source_location_ids
    fields = terms["record"]["fields"]
    assert fields["base_rent"] == 1500.0
    assert fields["term_years"] == 2
    assert fields["start_date"] == "2026-04-15"
    assert fields["end_date"] == "2028-04-15"
    assert fields["notice_days"] == 60
    result = read_typed_document(path, _row("LEASE_AGREEMENT", path.name), as_at="2026-07-31")
    assert result.status == "READ"
    assert result.records and result.records[0]["record_class"] == "lease"


def test_debt_reader_holds_formula_errors_and_writes_facilities(tmp_path: Path) -> None:
    path = tmp_path / "schedule.xlsx"
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Loans"
    sheet.append(["Loan ID", "Lender", "Maturity Date", "Rate", "End Bal", "QBO Actual Balance"])
    sheet.append(["L-1", "Bank", "2027-01-31", 0.05, "#REF!", 1200])
    sheet.append(["L-2", "Bank", "2028-01-31", 0.06, 800, 800])
    book.save(path)
    result = read_typed_document(path, _row("DEBT_SCHEDULE", path.name), as_at="2026-06-30")
    assert result.status in {"READ", "PARTIAL"}
    balances = [fact.value for fact in result.facts if fact.concept_id == "debt.balance" and fact.dimensions]
    assert 1200.0 in balances
    assert 800.0 in balances
    assert 0.0 not in balances
    facilities = [record for record in result.records if record["record_class"] == "facility"]
    assert len(facilities) == 2
    assert any(record["fields"].get("exception") for record in facilities)


def test_debt_reader_does_not_treat_a_loan_id_as_a_balance(tmp_path: Path) -> None:
    path = tmp_path / "loans.xlsx"
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(["Loan ID", "Lender", "QBO GL Acct", "End Bal", "QBO Actual Balance"])
    sheet.append(["105-Ascentium", "Bank", "105 Ms Brown - Ascentium", "#REF!", 1200])
    book.save(path)
    result = read_typed_document(path, _row("DEBT_SCHEDULE", path.name), as_at="2026-06-30")
    balances = [fact.value for fact in result.facts if fact.concept_id == "debt.balance"]
    assert 1200.0 in balances
    assert 105.0 not in balances


def test_debt_reader_writes_investor_note_balances(tmp_path: Path) -> None:
    path = tmp_path / "notes.xlsx"
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(["Investor", "Amt", "Balance", "Date"])
    sheet.append(["Holder A", 200000, 0, "2021-05-19"])
    sheet.append(["Holder B", 50000, 50000, "2021-05-19"])
    book.save(path)
    result = read_typed_document(path, _row("DEBT_SCHEDULE", path.name), as_at="2025-12-31")
    balances = [fact.value for fact in result.facts if fact.concept_id == "debt.balance" and fact.dimensions]
    assert 0.0 in balances
    assert 50000.0 in balances
    assert len([record for record in result.records if record["record_class"] == "facility"]) == 2


def test_debt_reader_writes_principal_from_a_note(tmp_path: Path) -> None:
    path = tmp_path / "note.pdf"
    pdf = fitz.open()
    page = pdf.new_page(width=720, height=420)
    page.insert_text((36, 48), "PROMISSORY NOTE", fontsize=11)
    page.insert_text((36, 72), "Lender: Example Credit LLC", fontsize=11)
    page.insert_text((36, 96), "Principal Amount: $919,408.48", fontsize=11)
    page.insert_text((36, 120), "Interest Rate: 8.590%", fontsize=11)
    pdf.save(path)
    pdf.close()
    result = read_typed_document(path, _row("DEBT_LOAN_AGREEMENT", path.name), as_at="2025-12-31")
    balances = [fact.value for fact in result.facts if fact.concept_id == "debt.balance" and fact.dimensions]
    assert 919408.48 in balances
    assert result.records and result.records[0]["record_class"] == "facility"
    assert result.status in {"READ", "PARTIAL"}


def test_cap_table_reader_writes_issued_and_diluted(tmp_path: Path) -> None:
    path = tmp_path / "cap.xlsx"
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(["Class", "Shares Issued and Outstanding", "Fully Diluted Shares"])
    sheet.append(["Common", 100, 100])
    sheet.append(["Preferred", 40, 40])
    sheet.append(["Totals", None, 160])
    book.save(path)
    result = read_typed_document(path, _row("CAP_TABLE", path.name), as_at="2026-08-31")
    values = {fact.concept_id: fact.value for fact in result.facts}
    assert values["fin.eq.shares_issued"] == 140
    assert values["fin.eq.shares_fully_diluted"] == 160
    assert result.status == "READ"


def test_asset_reader_writes_closing_carrying_value(tmp_path: Path) -> None:
    path = tmp_path / "assets.xlsx"
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(["Asset", "Status", "Net Book Value"])
    sheet.append(["Truck", "Registered", 50])
    sheet.append(["Old", "Disposed", 9])
    sheet.append(["Bin", "Registered", 25])
    book.save(path)
    result = read_typed_document(path, _row("FIN_FIXED_ASSET_REGISTER", path.name), as_at="2026-07-31")
    fact = next(item for item in result.facts if item.concept_id == "fin.fa.closing_nbv")
    assert fact.value == 75
    assert result.status == "READ"


def test_gap_is_not_reported_when_the_databook_or_room_has_the_concept() -> None:
    facts = [{"concept_id": "fin.pl.revenue", "value": 10, "fact_id": "f1"}]
    documents = [{"file_name": "note.txt", "doc_type": "POINTER_NOTE", "status": "READ", "facts_count": 0}]
    texts = {"note.txt": "please see accounts.xlsx", "accounts.xlsx": "total revenue 10"}
    documents.append({"file_name": "accounts.xlsx", "doc_type": "FIN_MGMT_ACCOUNTS", "status": "SKIPPED", "facts_count": 0})
    assert gap_allowed("fin.pl.revenue", facts=facts, documents=documents, texts=texts)["gap"] is False
    missing = gap_allowed("svy.nps", facts=facts, documents=documents, texts={"note.txt": "no survey"})
    assert missing["gap"] is True
    assert missing["searches"]
    assert false_gap_rate(["fin.pl.revenue"], {"fin.pl.revenue"}) == 1.0
    assert false_gap_rate(["svy.nps"], {"fin.pl.revenue"}) == 0.0


def test_answer_key_concepts_are_not_false_gaps() -> None:
    import os

    import pytest
    import yaml

    from agetic_cdd_api.services_gap_search import measure_false_gap_rate
    from agetic_cdd_api.services_published_pages import _deal_id

    key = yaml.safe_load((Path(__file__).parent / "fixtures" / "rl5_gap_answer_key.yaml").read_text())
    for deal in key["deals"]:
        present = set(deal["present"])
        assert present
        assert false_gap_rate([], present) == 0.0
        assert false_gap_rate(["svy.nps"], present) == 0.0
        assert false_gap_rate(["fin.pl.revenue"], present) == 1.0
    if not os.environ.get("AGETIC_CDD_DATABOOK_DATABASE_URL"):
        pytest.skip("databook URL is not set")
    deal = next(item for item in key["deals"] if item["slug"] == "test6")
    room = yaml.safe_load((Path(__file__).parent / "fixtures" / "release" / "test6.yaml").read_text())
    deal_id = str(room.get("deal_id") or "") or _deal_id("test6")
    measured = measure_false_gap_rate(deal_id, set(deal["present"]))
    assert measured["rate"] < 0.02


def test_schedule_is_ready_when_required_concepts_are_stored() -> None:
    facts = [
        {"concept_id": "fin.pl.revenue", "value": 1},
        {"concept_id": "fin.pl.gross_profit", "value": 1},
        {"concept_id": "fin.pl.ebitda", "value": 1},
        {"concept_id": "ops.fte", "value": 1},
        {"concept_id": "ops.sites", "value": 1},
        {"concept_id": "drv.gross_margin_pct", "value": 0.4},
        {"concept_id": "drv.ebitda_margin_pct", "value": 0.1},
    ]
    assert schedule_concepts_ready("CDD-01", facts)
    page = fallback_page("deal", "S009_company_snapshot", section="business", facts=facts)
    assert page is not None
    assert page["fallback"]["schedule_id"] == "CDD-01"
    assert schedule_for_page("S064_price_benchmarking", "competition") == "CDD-09"


def test_record_insights_use_stored_facts() -> None:
    facts = {
        "debt.balance": [
            {"fact_id": "b1", "concept_id": "debt.balance", "value": 100.0, "unit_type": "CURRENCY", "currency": "USD", "status": "SELECTED", "evidence_tier": "B", "period_end": "2026-06-30", "dimensions": {}, "source_location_ids": ["l1"]},
            {"fact_id": "b2", "concept_id": "debt.balance", "value": 40.0, "unit_type": "CURRENCY", "currency": "USD", "status": "SELECTED", "evidence_tier": "B", "period_end": "2026-06-30", "dimensions": {"facility": "L-1"}, "source_location_ids": ["l2"]},
        ],
        "lease.rent_contractual": [
            {"fact_id": "r1", "concept_id": "lease.rent_contractual", "value": 18.0, "unit_type": "CURRENCY", "currency": "USD", "status": "SELECTED", "evidence_tier": "B", "period_end": "2026-07-31", "dimensions": {}, "source_location_ids": ["l3"]},
        ],
        "fin.pl.opex.rent": [
            {"fact_id": "r2", "concept_id": "fin.pl.opex.rent", "value": 20.0, "unit_type": "CURRENCY", "currency": "USD", "status": "SELECTED", "evidence_tier": "B", "period_end": "2025-12-31", "dimensions": {}, "source_location_ids": ["l4"]},
        ],
        "fin.eq.shares_issued": [
            {"fact_id": "s1", "concept_id": "fin.eq.shares_issued", "value": 140.0, "unit_type": "COUNT", "status": "SELECTED", "evidence_tier": "B", "period_end": "2026-08-31", "dimensions": {}, "source_location_ids": ["l5"]},
        ],
        "fin.eq.shares_fully_diluted": [
            {"fact_id": "s2", "concept_id": "fin.eq.shares_fully_diluted", "value": 160.0, "unit_type": "COUNT", "status": "SELECTED", "evidence_tier": "B", "period_end": "2026-08-31", "dimensions": {}, "source_location_ids": ["l6"]},
        ],
        "fin.fa.closing_nbv": [
            {"fact_id": "a1", "concept_id": "fin.fa.closing_nbv", "value": 75.0, "unit_type": "CURRENCY", "currency": "USD", "status": "SELECTED", "evidence_tier": "B", "period_end": "2026-07-31", "dimensions": {}, "source_location_ids": ["l7"]},
        ],
        "fin.bs.ppe_net": [
            {"fact_id": "a2", "concept_id": "fin.bs.ppe_net", "value": 70.0, "unit_type": "CURRENCY", "currency": "USD", "status": "SELECTED", "evidence_tier": "B", "period_end": "2026-07-31", "dimensions": {}, "source_location_ids": ["l8"]},
        ],
    }
    assert _facility_insights("deal", facts)
    assert _lease_insights("deal", facts)
    assert _capital_insights("deal", facts)
    assert _asset_insights("deal", facts)
