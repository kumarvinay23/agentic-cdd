"""Remaining GATE-4 print and figure checks for Ops, Market, and IC."""

from __future__ import annotations

from pathlib import Path

from pptx import Presentation
from pypdf import PdfReader

from agetic_cdd_api.report_builder_base import (
    BuildContext,
    DealProfile,
    bind_report_print_ctx,
    recover_truncated_report_text,
)
from agetic_cdd_api.report_cdd_calcs import cim_logo_names_from_descrs
from agetic_cdd_api.report_ic_memo import (
    ICMemoBuilder,
    _clean as ic_clean,
    comps_metrics_present,
    readable_claim_sentence,
    strip_agent_class_markup,
)
from agetic_cdd_api.report_market_deck import (
    MarketDeckBuilder,
    compact_fy_series,
    market_competitor_records,
    repair_parse_junk,
    strip_spec_finding_prefix,
)
from agetic_cdd_api.report_ops_dashboard import (
    ops_finding_unusable,
    ops_print_findings,
    revenue_ebitda_summary_rows,
)
from agetic_cdd_api.report_storyline import default_storyline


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


def test_ops_summary_uses_grid_revenue_when_release_cells_are_doubtful() -> None:
    rows, note = revenue_ebitda_summary_rows(
        pl_lines=[
            {
                "line_item": "Revenue",
                "fy2024_value": None,
                "fy2025_value": None,
                "fy_status": {"2024": "doubtful", "2025": "doubtful"},
                "doubtful_years": [2024, 2025],
            },
            {
                "line_item": "EBITDA",
                "fy2024_value": 1.115,
                "fy2025_value": 0.572,
                "fy_status": {"2024": "proven", "2025": "proven"},
            },
        ],
        fy_cols=[(2025, "fy2025_value"), (2024, "fy2024_value")],
        grid_by_family={
            "revenue": {2024: 11.739, 2025: 13.269},
            "ebitda": {2024: 1.115, 2025: 0.572},
        },
        closed_fy=2025,
    )
    by_year = {row[0]: row for row in rows}
    assert str(by_year["FY2025"][1]) == "13.269"
    assert str(by_year["FY2024"][1]) == "11.739"
    assert str(by_year["FY2025"][2]) == "0.572"
    assert by_year["FY2025"][3] == "13.0%"
    assert "Full Metric Grid" in note
    assert by_year["FY2025"][1] != "-"


def test_ops_findings_skip_count_stubs_and_hypothesis_dumps() -> None:
    assert ops_finding_unusable("4 register row(s)")
    assert ops_finding_unusable("3 evidence-derived risk(s)")
    assert ops_finding_unusable("[Hypothesis] N/A N/A 0 0 0 GR-2024-08 Data Warnings")
    printed = ops_print_findings(
        {
            "findings": [
                "3 evidence-derived risk(s)",
                "Quality PASS · Reliance BLOCKED",
                "Runway ~12.5 months",
            ],
            "spec": {
                "risk_items": [
                    {"risk": "Fleet downtime", "evidence": "No maintenance logs in the data room."},
                ]
            },
        },
        limit=2,
    )
    assert printed == ["Runway ~12.5 months"]
    fallback = ops_print_findings(
        {
            "findings": ["1 key-person exposure(s)", "4 register row(s)"],
            "spec": {
                "risk_register": [
                    {
                        "risk": "Single-point key person",
                        "root_cause": "Leadership is concentrated in one named officer.",
                    }
                ]
            },
        },
        limit=2,
    )
    assert fallback
    assert "register row" not in fallback[0].lower()
    assert "key person" in fallback[0].lower()
    assert ops_finding_unusable(
        "$20.4M of the $22.2M Contract potential: is recurring collection revenue "
        "Contract potential: Model assumption: 12,000 homes today"
    )
    paste_fallback = ops_print_findings(
        {
            "findings": [
                "Target: Northwind Organics",
                "$8.1M of the $9.0M Contract potential: recurring collection Contract potential:",
            ],
            "spec": {
                "insight_snapshot": "The municipal contract is the main near-term growth driver.",
            },
        },
        limit=2,
    )
    assert paste_fallback == ["The municipal contract is the main near-term growth driver."]


def test_market_repairs_parse_junk_and_spec_key_leaks() -> None:
    repaired = repair_parse_junk(
        "State organics mandate'] | Inelastic baseline demand driven by statutory compliance."
    )
    assert "'] |" not in repaired
    assert "Inelastic baseline demand" in repaired
    assert strip_spec_finding_prefix(
        "customer types: Commercial kitchens and municipal routes"
    ) == "Commercial kitchens and municipal routes"
    compacted = compact_fy_series(
        "FY2023=-0.744; FY2024=1.115; FY2025=0.5717606999; FY2026=1.8",
        closed_fy=2025,
    )
    assert "0.5717606999" not in compacted
    assert "FY2025=0.572" in compacted
    assert "FY2026" not in compacted
    assert compact_fy_series(
        "FY2026=14.3; FY2027=18.066000000000003",
        closed_fy=2025,
        history_only=True,
    ) == "closed-year values not on this released row"


def test_cim_logo_names_keep_named_peers_and_skip_path_logos() -> None:
    names = cim_logo_names_from_descrs(
        [
            "clogos/client.png",
            "File:Northwind Haul logo.svg - Wikimedia Commons",
            "Leafmill Organics logo",
            "Acme Waste Logo, symbol, meaning, history, PNG, brand",
        ],
        "Northwind Organics",
    )
    assert "Northwind Haul" in names
    assert "Leafmill Organics" in names
    assert "Acme Waste" in names
    assert all("client" not in name.lower() for name in names)


def test_market_competitor_slides_include_cim_named_peers(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "agetic_cdd_api.report_market_deck.report_artifact_dir",
        lambda *_a, **_k: tmp_path,
    )
    monkeypatch.setattr(
        "agetic_cdd_api.report_cdd_calcs.load_cim_competitor_names",
        lambda *_a, **_k: ["Northwind Haul", "Leafmill Organics"],
    )
    ctx = BuildContext(
        deal_slug="gate4-market",
        report_type="market_deck",
        profile=_profile("gate4-market"),
        storyline=default_storyline("market_deck"),
        agent_outputs={
            "competitor_identification": {
                "findings": ["Customer doing nothing / in-housing (substitute)"],
                "spec": {
                    "competitors": [
                        {
                            "name": "Customer doing nothing / in-housing (substitute)",
                            "market_share_pct": None,
                            "trend": "Decreasing",
                        }
                    ]
                },
            },
            "demand_drivers": {
                "findings": [
                    "State organics mandate'] | Inelastic baseline demand driven by statutory compliance."
                ],
                "spec": {
                    "demand_drivers": ["State organics mandate"],
                    "drivers": [
                        {
                            "driver": "State organics mandate",
                            "mechanism": "Covered generators must divert organics from landfill.",
                        }
                    ],
                    "cycle_risks": ["Vacancy risk"],
                },
            },
            "market_definition": {
                "findings": ["customer_types: Commercial kitchens and municipal routes"],
                "spec": {"market_framing": "Commercial kitchens and municipal routes"},
            },
        },
    )
    records = market_competitor_records(ctx)
    names = [str(row.get("name")) for row in records]
    assert "Northwind Haul" in names
    assert "Leafmill Organics" in names
    MarketDeckBuilder(ctx.deal_slug).export_artifact(ctx)
    path = next(tmp_path.glob("*Market_Intel_Deck.pptx"))
    blob = "\n".join(_slide_blob(slide) for slide in Presentation(str(path)).slides)
    assert "Northwind Haul" in blob
    assert "Leafmill Organics" in blob
    assert "'] |" not in blob
    assert "customer types:" not in blob.lower()
    assert "customer_types:" not in blob.lower()


def test_ic_recovers_multi_cut_thesis_and_labels_missing_comps(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "agetic_cdd_api.report_ic_memo.report_artifact_dir",
        lambda *_a, **_k: tmp_path,
    )
    thesis = (
        "Northwind Organics generated 13.3 USD M in FY2025 revenue across commercial collection… "
        "Financial performance deteriorated in FY2025 and cash declining from… "
        "The transaction remains at diligence."
    )
    cash = "Cash balance declined from 3.22 USD M in FY2024 to 2.67 USD M in FY2025."
    ctx = BuildContext(
        deal_slug="gate4-ic",
        report_type="ic_memo",
        profile=_profile("gate4-ic"),
        storyline=default_storyline("ic_memo"),
        agent_outputs={
            "ic_synthesis": {
                "spec": {
                    "go_no_go": "Proceed with diligence on stated conditions",
                    "value_creation_thesis": thesis,
                    "confidence": "blocked",
                }
            },
            "cash_flow": {
                "spec": {"liquidity": {"pressure": cash}},
                "findings": [
                    cash,
                    "Questions and Inputs Required - Reconcile cash flow into actions — records: cash_flow; QA PASS",
                ],
            },
            "trading_comps": {
                "spec": {
                    "subject_peer": {},
                    "peer_medians": {
                        "ev_ebitda_x": None,
                        "ev_revenue_x": None,
                        "revenue_growth_pct": None,
                        "gross_margin_pct": None,
                    },
                    "metrics": {
                        "subject_ev_revenue_x": None,
                        "median_ev_revenue_x": None,
                    },
                    "ipo_implied_ev_usd_b": None,
                },
                "findings": ["Peer set was not provided."],
            },
        },
    )
    bind_report_print_ctx(ctx)
    recovered = recover_truncated_report_text(thesis, ctx)
    assert "…" not in recovered
    assert "cash declining from." not in recovered.lower()
    assert "3.22" in recovered or "declined from" in recovered.lower()
    assert "Questions and Inputs Required" not in recovered
    cleaned = ic_clean(thesis, ctx=ctx)
    assert "…" not in cleaned
    assert not readable_claim_sentence("4 external risk(s)")
    assert "Agent:" not in strip_agent_class_markup(
        "Keep synergies out of stand-alone price.** - Class: `contractual_protection` · Agent: `market_risk`"
    )
    assert not comps_metrics_present(ctx.agent_outputs["trading_comps"]["spec"])
    ICMemoBuilder(ctx.deal_slug).export_artifact(ctx)
    path = next(tmp_path.glob("*IC_Memo.pdf"))
    text = "\n".join(page.extract_text() or "" for page in PdfReader(str(path)).pages)
    assert "cash declining from" not in text.lower() or "3.22" in text or "declined from" in text.lower()
    assert "Trading comps are not in the data room" in text
    assert "Peer median EV/Rev" not in text
    assert "Questions and Inputs Required" not in text
    assert "Class:" not in text
