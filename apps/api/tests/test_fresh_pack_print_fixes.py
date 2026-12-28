"""Print fixes for the fresh Test6 pack defects on Market, IC, Ops, and Strategy."""

from __future__ import annotations

from pathlib import Path

from docx import Document
from openpyxl import load_workbook
from pptx import Presentation
from pypdf import PdfReader

from agetic_cdd_api.report_builder_base import (
    BuildContext,
    DealProfile,
    bind_report_print_ctx,
    recover_truncated_report_text,
)
from agetic_cdd_api.report_ic_memo import ICMemoBuilder, _clean as ic_clean
from agetic_cdd_api.report_market_deck import MarketDeckBuilder
from agetic_cdd_api.report_ops_dashboard import (
    OpsDashboardBuilder,
    humanize_kpi_status,
    ops_segment_print_rows,
    section_coverage,
)
from agetic_cdd_api.report_storyline import default_storyline
from agetic_cdd_api.report_strategy import (
    StrategyReportBuilder,
    _clean_prose,
    _findings as strategy_findings,
    printable_entity_type,
)
from agetic_cdd_api.services_metric_hygiene import scrub_insight_text
from agetic_cdd_api.services_pack_basis import (
    align_market_size_note,
    market_size_note_conflicts,
    structured_tam_verdict,
)


def _profile(slug: str) -> DealProfile:
    return DealProfile(deal_slug=slug, company="Northwind Organics", sector="waste")


def _slide_blob(slide) -> str:
    parts: list[str] = []
    for shape in slide.shapes:
        if shape.has_text_frame:
            parts.append(shape.text_frame.text)
        if getattr(shape, "has_table", False) and shape.has_table:
            parts.extend(cell.text for row in shape.table.rows for cell in row.cells)
    return "\n".join(parts)


def test_scrub_keeps_labelled_earnings_gap_and_drops_zero_pollution() -> None:
    kept = scrub_insight_text(
        "Northwind Organics collects organics across the metro. "
        "Earnings (registered): N/A (data room did not provide it). Proposed: buyout."
    )
    assert "Earnings (registered): N/A" in kept
    assert "Proposed: buyout" in kept
    dropped = scrub_insight_text(
        "Useful operating sentence. Earnings (registered): Earnings basis: Revenue 0.0 USD | USD M."
    )
    assert "Revenue 0.0" not in dropped
    assert "Useful operating sentence" in dropped


def test_recovery_does_not_append_document_headers_to_go_label() -> None:
    go = "Proceed with diligence on stated conditions — not invest"
    ctx = BuildContext(
        deal_slug="fresh-ic",
        report_type="ic_memo",
        profile=_profile("fresh-ic"),
        storyline=default_storyline("ic_memo"),
        agent_outputs={
            "ic_synthesis": {
                "document": (
                    "# Executive Summary\n"
                    f"{go}\n\n"
                    "**Sector:** waste_route\n"
                    "**Geography:** United States\n\n"
                    "## 1. Opening\n"
                ),
                "spec": {"go_no_go": go, "overall_label": go},
            }
        },
    )
    bind_report_print_ctx(ctx)
    recovered = recover_truncated_report_text(go, ctx)
    cleaned = ic_clean(go, ctx=ctx)
    assert recovered == go
    assert "waste_route" not in cleaned
    assert "## 1" not in cleaned
    assert "Sector:" not in cleaned


def test_recovery_keeps_earnings_clause_after_mid_string_cut() -> None:
    thesis = (
        "Northwind Organics is a regional organics collector serving the metro and Northern Belt…"
        " Earnings (registered): N/A (data room did not provide it). Proposed: buyout — revenue scale"
    )
    full = (
        "Northwind Organics is a regional organics collector serving the metro and Northern Beltway."
    )
    ctx = BuildContext(
        deal_slug="fresh-thesis",
        report_type="ic_memo",
        profile=_profile("fresh-thesis"),
        storyline=default_storyline("ic_memo"),
        agent_outputs={
            "company_background": {"findings": [full], "spec": {"insight_snapshot": full}},
            "ic_synthesis": {"spec": {"value_creation_thesis": thesis}},
        },
    )
    bind_report_print_ctx(ctx)
    recovered = recover_truncated_report_text(thesis, ctx)
    cleaned = ic_clean(thesis, ctx=ctx)
    assert "…" not in recovered
    assert "Northern Beltway" in recovered
    assert "Earnings (registered): N/A" in cleaned
    assert "Proposed: buyout" in cleaned


def test_structured_tam_relabels_narrower_perimeter() -> None:
    spec = {
        "tam": {"value": 820.0, "unit": "USD", "scale": "million"},
        "sam": {"value": 246.0, "unit": "USD", "scale": "million"},
        "som": {"value": 73.8, "unit": "USD", "scale": "million"},
    }
    note = "Bottom-up: $211.4M USD (Current Residential Logistics TAM)"
    assert market_size_note_conflicts(note, spec)
    aligned = align_market_size_note(note, spec)
    assert "Structured TOTAL TAM is 820 USD M" in aligned
    assert "not the structured TOTAL TAM" in aligned
    assert structured_tam_verdict(spec).startswith("Structured TOTAL TAM is 820")
    matching = "Structured TOTAL TAM is 820 USD M across residential and commercial routes."
    assert not market_size_note_conflicts(matching, spec)
    again = align_market_size_note(aligned, spec)
    assert again == aligned
    assert again.count("Structured TOTAL TAM is 820") == 1
    sources = "TAM_SAM_SOM Data.xlsx, 2026-08-31_summary_cap.xlsx"
    assert not market_size_note_conflicts(sources, spec)
    assert align_market_size_note(sources, spec) == sources


def test_market_deck_uses_structured_tam_on_findings_and_sizing(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "agetic_cdd_api.report_market_deck.report_artifact_dir",
        lambda *_a, **_k: tmp_path,
    )
    ctx = BuildContext(
        deal_slug="fresh-market",
        report_type="market_deck",
        profile=_profile("fresh-market"),
        storyline=default_storyline("market_deck"),
        agent_outputs={
            "market_volume_and_growth": {
                "agentName": "Market Volume & Growth",
                "findings": [
                    "Bottom-up: $211.4M USD (Current Residential Logistics TAM); "
                    "$318.2M USD (Expanded Residential Logistics TAM)"
                ],
                "spec": {
                    "tam": {"value": 820.0, "unit": "USD", "scale": "million"},
                    "sam": {"value": 246.0, "unit": "USD", "scale": "million"},
                    "som": {"value": 73.8, "unit": "USD", "scale": "million"},
                },
            },
            "market_definition": {
                "findings": ["Commercial kitchens and municipal routes"],
                "spec": {"market_framing": "Commercial kitchens and municipal routes"},
            },
        },
    )
    MarketDeckBuilder(ctx.deal_slug).export_artifact(ctx)
    blob = "\n".join(_slide_blob(slide) for slide in Presentation(str(next(tmp_path.glob("*.pptx")))).slides)
    assert "820" in blob
    assert "Structured TOTAL TAM is 820" in blob
    assert blob.count("A narrower stored perimeter is also on file") == blob.count(
        "That narrower perimeter is not the structured TOTAL TAM"
    ) or "not the structured TOTAL TAM" in blob
    assert "Bottom-up: $211.4M USD (Current Residential Logistics TAM)" not in blob or (
        "not the structured TOTAL TAM" in blob
    )
    assert "A narrower stored perimeter is also on file: Structured TOTAL TAM" not in blob


def test_ops_falls_back_to_workbook_shares_and_humanizes_missing_kpis(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "agetic_cdd_api.report_ops_dashboard.report_artifact_dir",
        lambda *_a, **_k: tmp_path,
    )
    ctx = BuildContext(
        deal_slug="fresh-ops",
        report_type="ops_dashboard",
        profile=_profile("fresh-ops"),
        storyline=default_storyline("ops_dashboard"),
        agent_outputs={
            "customer_segmentation": {
                "spec": {
                    "segments": [
                        {"name": "Collection", "share_pct": None, "use_case": "Routes"},
                        {"name": "Processing", "share_pct": None, "use_case": "Sites"},
                    ]
                }
            },
            "company_background": {
                "spec": {
                    "revenue_by_customer_type": [
                        {"label": "Commercial accounts", "share": "61.0%"},
                        {"label": "Municipal partners", "share": "39.0%"},
                    ]
                }
            },
            "operational_risk": {
                "spec": {
                    "kpi_gaps": [
                        {"kpi": "Fleet utilisation", "status": "NOT_PROVIDED"},
                        {"kpi": "Site capacity", "status": "NOT_PROVIDED"},
                    ]
                },
                "findings": ["Operating KPIs were not in the data room."],
            },
            "supplier_dependence": {"findings": ["Supplier facts incomplete"], "spec": {}},
            "supply_chain_resilience": {"findings": ["Stage coverage incomplete"], "spec": {}},
            "cost_structure": {"findings": ["Cost notes"], "spec": {}},
        },
    )
    rows = ops_segment_print_rows(ctx)
    assert [row["name"] for row in rows] == ["Commercial accounts", "Municipal partners"]
    assert rows[0]["share_pct"] == 61.0
    assert humanize_kpi_status("NOT_PROVIDED") == "Not provided in VDR"
    coverage = {title: status for title, _note, status in section_coverage(ctx)}
    assert coverage["02 — Operational & Risk"] == "Gap"
    OpsDashboardBuilder(ctx.deal_slug).export_artifact(ctx)
    path = next(tmp_path.glob("*.xlsx"))
    wb = load_workbook(path)
    customer = "\n".join(
        str(cell.value or "")
        for row in wb["Customer Analysis"].iter_rows()
        for cell in row
    )
    ops = "\n".join(
        str(cell.value or "")
        for row in wb["Operational & Risk"].iter_rows()
        for cell in row
    )
    executive = "\n".join(
        str(cell.value or "")
        for row in wb["Executive Dashboard"].iter_rows()
        for cell in row
    )
    assert "61" in customer
    assert "39" in customer
    assert "NOT_PROVIDED" not in ops
    assert "Not provided in VDR" in ops
    assert "Gap" in executive


def test_ic_memo_prints_clean_go_and_usable_thesis(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "agetic_cdd_api.report_ic_memo.report_artifact_dir",
        lambda *_a, **_k: tmp_path,
    )
    go = "Proceed with diligence on stated conditions — not invest"
    thesis = (
        "Northwind Organics is a regional organics collector serving the metro and Northern Belt…"
        " Earnings (registered): N/A (data room did not provide it). Proposed: buyout — revenue scale"
    )
    full = (
        "Northwind Organics is a regional organics collector serving the metro and Northern Beltway."
    )
    ctx = BuildContext(
        deal_slug="fresh-ic-memo",
        report_type="ic_memo",
        profile=_profile("fresh-ic-memo"),
        storyline=default_storyline("ic_memo"),
        agent_outputs={
            "ic_synthesis": {
                "document": f"{go}\n\n**Sector:** waste_route\n**Geography:** United States\n\n## 1. Opening\n",
                "spec": {
                    "go_no_go": go,
                    "overall_label": go,
                    "confidence": "blocked",
                    "value_creation_thesis": thesis,
                    "opening_lines": [
                        thesis.split(" Earnings")[0],
                        "Earnings (registered): N/A (data room did not provide it).",
                        "Proposed: buyout — revenue scale",
                    ],
                    "financial_picture": {
                        "headline": "Net earnings reversed after the prior-year peak."
                    },
                },
            },
            "company_background": {"findings": [full], "spec": {"insight_snapshot": full}},
            "recommendation": {"spec": {"aligned_go_no_go": go}},
            "market_volume_and_growth": {
                "findings": ["Bottom-up: $211.4M USD (Current Residential Logistics TAM)"],
                "spec": {
                    "tam": {"value": 820.0, "unit": "USD", "scale": "million"},
                    "sam": {"value": 246.0, "unit": "USD", "scale": "million"},
                    "som": {"value": 73.8, "unit": "USD", "scale": "million"},
                },
            },
            "cash_flow": {
                "findings": ["Cash declined from 4.10 USD M to 2.95 USD M in the closed year."]
            },
        },
    )
    ICMemoBuilder(ctx.deal_slug).export_artifact(ctx)
    text = "\n".join(page.extract_text() or "" for page in PdfReader(str(next(tmp_path.glob("*.pdf")))).pages)
    assert go in text
    assert "waste_route" not in text
    assert "## 1" not in text
    compact = " ".join(text.split())
    assert "Earnings (registered): N/A" in compact
    assert "Net earnings reversed after the prior-year peak." in compact
    assert "Cash declined from 4.10" in compact
    assert "Structured TOTAL TAM is 820" in compact
    assert "A narrower stored perimeter is also on file: Structured TOTAL TAM" not in compact


def test_strategy_keeps_full_sentences_and_skips_count_stubs(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "agetic_cdd_api.report_strategy.report_artifact_dir",
        lambda *_a, **_k: tmp_path,
    )
    long_line = (
        "The municipal contract, route density, and processing window determine whether "
        "the upside case can be underwritten without a second operating site."
    )
    assert _clean_prose(long_line + " Additional operating detail remains visible.") == (
        long_line + " Additional operating detail remains visible."
    )
    assert "…" not in _clean_prose(long_line[:80] + "…")
    assert "Not provided in VDR" in _clean_prose("Fleet age: NOT_PROVIDED")
    assert "NOT_PROVIDED" not in _clean_prose("Fleet age: NOT_PROVIDED")
    printed = strategy_findings(
        {
            "findings": ["4 growth option(s)", "Quality PASS · Reliance LIMITED"],
            "summary": "The municipal expansion is the main evidenced growth lever.",
            "spec": {
                "growth_levers": [
                    {"option": "Municipal contract expansion", "fit_rationale": long_line}
                ]
            },
        }
    )
    assert printed
    assert all("growth option(s)" not in line for line in printed)
    assert printable_entity_type(
        {"entity_type": "public", "legal_name": "Northwind Organics"},
        {"findings": ["Public recognition from local government partners."]},
    ) is None
    ctx = BuildContext(
        deal_slug="fresh-strategy",
        report_type="strategy_report",
        profile=_profile("fresh-strategy"),
        storyline=default_storyline("strategy_report"),
        agent_outputs={
            "ic_synthesis": {
                "spec": {
                    "go_no_go": "Proceed with diligence on stated conditions — not invest",
                    "confidence": "blocked",
                    "value_creation_thesis": (
                        "Northwind Organics is a regional organics collector serving the metro "
                        "and Northern Belt… Earnings (registered): N/A (data room did not provide it)."
                    ),
                    "opening_lines": [
                        "Earnings (registered): N/A (data room did not provide it)."
                    ],
                    "financial_picture": {
                        "headline": "Net earnings reversed after the prior-year peak."
                    },
                }
            },
            "company_background": {
                "findings": [
                    "Northwind Organics is a regional organics collector serving the metro and Northern Beltway."
                ],
                "spec": {
                    "legal_name": "Northwind Organics",
                    "entity_type": "public",
                    "insight_snapshot": (
                        "Northwind Organics is a regional organics collector serving the metro "
                        "and Northern Beltway."
                    ),
                },
            },
            "growth_opportunities": {
                "findings": ["4 growth option(s)"],
                "summary": "The municipal expansion is the main evidenced growth lever.",
                "spec": {
                    "growth_levers": [{"option": "Municipal contract expansion"}],
                    "insight_snapshot": "The municipal expansion is the main evidenced growth lever.",
                },
            },
            "recommendation": {
                "spec": {"aligned_go_no_go": "Proceed with diligence on stated conditions — not invest"}
            },
        },
    )
    StrategyReportBuilder(ctx.deal_slug).export_artifact(ctx)
    doc = Document(str(next(tmp_path.glob("*.docx"))))
    text = "\n".join(p.text for p in doc.paragraphs)
    for table in doc.tables:
        for row in table.rows:
            text += "\n" + " | ".join(cell.text for cell in row.cells)
    assert "…" not in text
    assert "4 growth option(s)" not in text
    assert "Northern Beltway" in text
    assert "public" not in text.lower() or "Public recognition" in text
    entity_rows = [
        cell.text
        for table in doc.tables
        for row in table.rows
        for cell in row.cells
        if "Entity type" in cell.text or cell.text.strip().lower() == "public"
    ]
    assert not any(cell.strip().lower() == "public" for cell in entity_rows)
