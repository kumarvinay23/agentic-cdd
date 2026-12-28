"""P2 print-hygiene checks for Market, IC Memo, and Ops printers."""

from __future__ import annotations

import re
from pathlib import Path

from pptx import Presentation
from pypdf import PdfReader

from agetic_cdd_api.report_builder_base import BuildContext, DealProfile
from agetic_cdd_api.report_ic_memo import (
    ICMemoBuilder,
    _clean as ic_clean,
    readable_claim_sentence,
    sensitivity_interpretation,
)
from agetic_cdd_api.report_market_deck import (
    MarketDeckBuilder,
    _clean as market_clean,
    _key_finding_cards,
    humanize_agent_slugs,
    humanize_spec_labels,
)
from agetic_cdd_api.report_ops_dashboard import (
    MetricFact,
    collapse_source_facts,
    section_coverage,
)
from agetic_cdd_api.report_storyline import default_storyline

LONG_FINDING = (
    "Residential and commercial collection density depends on the municipal contract, "
    "route utilisation, and the processing window at the composting site, and this "
    "finding is written long enough to exceed four hundred characters so the printer "
    "cannot hide the overflow behind an ellipsis cut on the key findings card. "
    "The remaining clause keeps the sentence intact for the notes check as well, "
    "including the last operating detail that must remain visible."
)
assert len(LONG_FINDING) >= 400


def _profile(slug: str) -> DealProfile:
    return DealProfile(deal_slug=slug, company="Northwind Organics", sector="waste")


def _slide_blob(slide) -> str:
    parts: list[str] = []
    for shape in slide.shapes:
        if shape.has_text_frame:
            parts.append(shape.text_frame.text)
        if getattr(shape, "has_table", False) and shape.has_table:
            parts.extend(cell.text for row in shape.table.rows for cell in row.cells)
    try:
        if slide.has_notes_slide:
            parts.append(slide.notes_slide.notes_text_frame.text or "")
    except Exception:
        pass
    return "\n".join(parts)


def _deck_blob(path: Path) -> str:
    prs = Presentation(str(path))
    return "\n".join(_slide_blob(slide) for slide in prs.slides)


def _market_ctx(outputs: dict, slug: str = "p2-market") -> BuildContext:
    return BuildContext(
        deal_slug=slug,
        report_type="market_deck",
        profile=_profile(slug),
        storyline=default_storyline("market_deck"),
        agent_outputs=outputs,
    )


def _ic_ctx(outputs: dict, slug: str = "p2-ic") -> BuildContext:
    return BuildContext(
        deal_slug=slug,
        report_type="ic_memo",
        profile=_profile(slug),
        storyline=default_storyline("ic_memo"),
        agent_outputs=outputs,
    )


def _ops_ctx(outputs: dict, slug: str = "p2-ops") -> BuildContext:
    return BuildContext(
        deal_slug=slug,
        report_type="ops_dashboard",
        profile=_profile(slug),
        storyline=default_storyline("ops_dashboard"),
        agent_outputs=outputs,
    )


def test_market_clean_does_not_shorten_or_append_ellipsis() -> None:
    cleaned = market_clean(LONG_FINDING)
    assert cleaned == LONG_FINDING or LONG_FINDING in cleaned
    assert not cleaned.endswith("…")
    assert "…" not in cleaned


def test_market_recovers_truncated_finding_from_spec() -> None:
    from agetic_cdd_api.report_builder_base import (
        bind_report_print_ctx,
        recover_truncated_report_text,
    )

    full = (
        "Residential and commercial collection density depends on the municipal contract "
        "and the processing window at the composting site."
    )
    ctx = _market_ctx({
        "market_definition": {
            "findings": [full[:80] + "…"],
            "spec": {"perimeter": {"customer_types": full}},
        }
    })
    bind_report_print_ctx(ctx)
    recovered = recover_truncated_report_text("customer_types: " + full[:80] + "…", ctx)
    assert full in recovered
    assert "…" not in market_clean("customer_types: " + full[:80] + "…", ctx=ctx)


def test_market_humanizes_spec_keys() -> None:
    assert "customer_types" not in humanize_spec_labels(
        "customer_types: Commercial businesses and municipal partners"
    )
    assert humanize_spec_labels("customer_types: Commercial").startswith("customer types:")


def test_market_long_finding_survives_on_slide_or_notes(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        "agetic_cdd_api.report_market_deck.report_artifact_dir",
        lambda *_a, **_k: tmp_path,
    )
    outputs = {
        "swot_analysis": {
            "agentName": "SWOT Analysis",
            "findings": [LONG_FINDING],
            "spec": {
                "strengths": [LONG_FINDING],
                "weaknesses": ["Key-person exposure on the founder."],
                "opportunities": ["Mandate-driven commercial conversion."],
                "threats": ["Contract rebid would remove the anchor account."],
            },
        },
        "market_definition": {
            "agentName": "Market Definition",
            "findings": ["customer_types: Commercial restaurants and municipal partners."],
            "spec": {"market_framing": "Organic waste collection for commercial sites."},
        },
        "competitive_differentiation": {
            "spec": {
                "differentiators": ["Integrated collect-compost-return loop."],
                "moat_signals": ["Durable advantage anchored by multi-year municipal contracts."],
            }
        },
        "competitor_identification": {
            "findings": ["Customer doing nothing / in-housing remains the substitute."],
            "spec": {"competitors": [{"name": "Customer doing nothing / in-housing"}]},
        },
    }
    ctx = _market_ctx(outputs)
    MarketDeckBuilder(ctx.deal_slug).export_artifact(ctx)
    path = next(tmp_path.glob("*Market_Intel_Deck.pptx"))
    blob = _deck_blob(path)
    assert LONG_FINDING in blob
    analysis_cuts = [
        line for line in blob.splitlines()
        if line.strip().endswith("…") and " / " not in line
    ]
    assert analysis_cuts == []
    assert "customer_types" not in blob


def test_market_threat_card_is_a_threat_finding() -> None:
    ctx = _market_ctx({
        "competitive_differentiation": {
            "spec": {
                "differentiators": ["Integrated collect-compost-return loop."],
                "moat_signals": ["Durable advantage anchored by multi-year municipal contracts."],
            }
        },
        "swot_analysis": {
            "spec": {
                "threats": ["Contract rebid would remove the anchor account."],
                "strengths": ["Durable advantage anchored by multi-year municipal contracts."],
            }
        },
        "competitor_identification": {
            "findings": ["Customer doing nothing / in-housing remains the substitute."],
        },
    })
    cards = dict(_key_finding_cards(ctx))
    assert cards["RELATIVE STRENGTH"] == "Integrated collect-compost-return loop."
    assert "Contract rebid" in cards["PRIMARY COMP. THREAT"]
    assert "Durable advantage" not in cards["PRIMARY COMP. THREAT"]


def test_market_missing_cagr_slide_does_not_repeat_tam(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        "agetic_cdd_api.report_market_deck.report_artifact_dir",
        lambda *_a, **_k: tmp_path,
    )
    tam_note = "Bottom-up combined current TAM is 100 USD M for the addressable market."
    outputs = {
        "market_volume_and_growth": {
            "findings": [tam_note],
            "spec": {
                "tam": {"value": 100, "unit": "USD M"},
                "cagr_pct": {},
                "unit_volume_notes": [tam_note],
                "growth_notes": [tam_note],
            },
        }
    }
    ctx = _market_ctx(outputs)
    MarketDeckBuilder(ctx.deal_slug).export_artifact(ctx)
    path = next(tmp_path.glob("*Market_Intel_Deck.pptx"))
    prs = Presentation(str(path))
    cagr_slides = [_slide_blob(s) for s in prs.slides if "CAGR benchmarking" in _slide_blob(s)]
    assert cagr_slides
    text = cagr_slides[0]
    assert "CAGR not in the data room" in text
    assert tam_note not in text


def test_ic_clean_does_not_shorten() -> None:
    cleaned = ic_clean(LONG_FINDING)
    assert LONG_FINDING in cleaned
    assert not cleaned.endswith("…")


def test_ic_claim_register_drops_unreadable_rows() -> None:
    assert readable_claim_sentence("Covered: Deal / Strategy")
    assert readable_claim_sentence("Legal entity is the operating company.")
    assert not readable_claim_sentence("")
    assert not readable_claim_sentence("[Hypothesis] N/A N/A 0 0 0 GR-2024-08")
    assert not readable_claim_sentence("N/A N/A 0 0 0")


def test_ic_sensitivity_does_not_claim_software_moat_when_ip_says_none() -> None:
    ctx = _ic_ctx({
        "ip_and_technology": {
            "findings": ["There is no verified proprietary software on this deal."],
            "spec": {"moat_verdict": "FAIL — no owned IP to test"},
        },
        "competitive_differentiation": {
            "spec": {"differentiators": ["Integrated collect-compost-return loop."]},
        },
    })
    text = sensitivity_interpretation(ctx)
    assert "software moat" not in text.lower()
    assert "no verified proprietary software" in text.lower()


def test_ic_toc_recommendation_page_matches_section(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        "agetic_cdd_api.report_ic_memo.report_artifact_dir",
        lambda *_a, **_k: tmp_path,
    )
    outputs = {
        "recommendation": {
            "spec": {"aligned_go_no_go": "Proceed with diligence on stated conditions"},
            "findings": ["Proceed with diligence on stated conditions."],
        },
        "appendices": {
            "spec": {
                "claim_register": [
                    {"claim_id": "CLM-01", "text": "Legal entity is the operating company.", "source_category": "VDR_PRIMARY", "locator": "cim.pptx"},
                    {"claim_id": "CLM-02", "text": "[Hypothesis] N/A N/A 0 0 0", "source_category": "VDR_PRIMARY", "locator": "cim.pptx"},
                    {"claim_id": "CLM-03", "text": "", "source_category": "VDR_PRIMARY", "locator": "cim.pptx"},
                ],
                "citation_check": {"summary": {"claims_checked": 3, "supports": 1, "unverified": 2}},
            }
        },
        "ip_and_technology": {
            "findings": ["There is no verified proprietary software on this deal."],
        },
    }
    ctx = _ic_ctx(outputs)
    ICMemoBuilder(ctx.deal_slug).export_artifact(ctx)
    path = next(tmp_path.glob("*IC_Memo.pdf"))
    reader = PdfReader(str(path))
    pages = [(p.extract_text() or "") for p in reader.pages]
    toc_page = next(text for text in pages if "Table of Contents" in text)
    toc_match = re.search(r"3\.2 Final Recommendation\s*\.+\s*(\d+)", toc_page)
    assert toc_match, toc_page
    toc_num = int(toc_match.group(1))
    body_pages = [
        i for i, text in enumerate(pages, 1)
        if "3.2 Final Recommendation" in text and "Table of Contents" not in text
    ]
    assert body_pages
    assert toc_num == body_pages[0]
    memo = "\n".join(pages)
    assert "…" not in memo
    assert "[Hypothesis] N/A N/A" not in memo
    assert "Legal entity is the operating company." in memo
    assert "Unverified: 2" in memo
    assert "software moat" not in memo.lower()


def test_ops_coverage_gap_when_operating_kpis_missing() -> None:
    ctx = _ops_ctx({
        "operational_risk": {
            "findings": ["3 evidence-derived risk(s)"],
            "spec": {
                "kpi_gaps": [
                    {"kpi": "Vehicle Fleet Count and Utilization Rate", "status": "Not provided in VDR"},
                    {"kpi": "Composting Site Permitted Tonnage Capacity vs. Current Utilization", "status": "Not provided in VDR"},
                ]
            },
        },
        "supplier_dependence": {"findings": ["Supplier facts reconciled"], "spec": {"vendors": []}},
        "supply_chain_resilience": {"findings": ["2 stage(s)"], "spec": {}},
        "cost_structure": {"findings": ["Cost notes"], "spec": {}},
    })
    rows = {title: (coverage, status) for title, coverage, status in section_coverage(ctx)}
    _coverage, status = rows["02 — Operational & Risk"]
    assert status == "Gap"
    assert status != "Covered"


def test_ops_source_data_collapses_duplicate_facts() -> None:
    facts = [
        MetricFact("accounts_payable", "Accounts Payable", 0.0665, year=2022, unit="M", agent_key="databook", agent_name="Databook", sources=["ledger.xlsx"]),
        MetricFact("accounts_payable", "Accounts Payable", 0.0665, year=2022, unit="M", agent_key="historical_performance", agent_name="Historical Performance", sources=["workbook.txt"]),
        MetricFact("accounts_payable", "Accounts Payable", 0.0665, year=2022, unit="", agent_key="historical_performance", agent_name="Historical Performance", sources=["workbook.txt"]),
    ]
    collapsed = collapse_source_facts(facts)
    assert len(collapsed) == 1
    assert collapsed[0].unit
    assert collapsed[0].unit != "-"
    assert collapsed[0].agent_key == "databook"


def test_market_filename_keeps_underscore_tokens() -> None:
    name = "2026-08-31_summary_cap_intermediate_cap_detailed_cap.xlsx"
    assert humanize_agent_slugs(name) == name
    assert "detailed_cap.xlsx" in humanize_agent_slugs(f"Source: {name}")


def test_market_recovers_swot_prefix_and_truncated_slug() -> None:
    from agetic_cdd_api.report_builder_base import bind_report_print_ctx

    spec = (
        "Secured 5-year anchor municipal contract with Washington, D.C., "
        "providing route density and revenue stability (Account 01 represents "
        "22.6% of 2025 total revenue of $13.28M) (DOC: data room financials). "
        "[competitive_differentiation]"
    )
    ctx = _market_ctx({
        "swot_analysis": {
            "findings": [
                "S: Secured 5-year anchor municipal contract with Washington, D.C., "
                "providing route density and revenue stability (Account 01 represents "
                "22.6% of 2025 total revenue"
            ],
            "spec": {"strengths": [spec]},
        },
        "market_volume_and_growth": {"findings": ["Volume notes"]},
    })
    bind_report_print_ctx(ctx)
    recovered = market_clean(
        "S: Secured 5-year anchor municipal contract with Washington, D.C., "
        "providing route density and revenue stability (Account 01 represents "
        "22.6% of 2025 total revenue",
        ctx=ctx,
    )
    assert "13.28M" in recovered
    slug = market_clean(
        "Established integrated loop across 25,546 active locations "
        "(19,195 municipal, 5,495 residential, 856 commercial) [market_volume_and_grow",
        ctx=ctx,
    )
    assert "market_volume_and_grow" not in slug
    assert "[market" not in slug
    assert "25,546 active locations" in slug


def test_market_recovers_truncated_driver_from_document_chunk() -> None:
    from agetic_cdd_api.report_builder_base import bind_report_print_ctx

    stored = (
        "Metro Region’s closed-loop composting leader Long-standing, recurring "
        "relationships with 25,000+ municipal, commercial and residential active "
        "locations Multi-dimensional organic growth strategy provid"
    )
    full = (
        "Metro Region’s closed-loop composting leader Long-standing, recurring "
        "relationships with 25,000+ municipal, commercial and residential active "
        "locations Multi-dimensional organic growth strategy provides path to a "
        "$50 million business by 2030 anchored by long-term DC contract"
    )
    ctx = _market_ctx({
        "strategic_direction": {
            "spec": {"investment_drivers": [stored]},
            "document": full + " Track record of solid financial performance",
        }
    })
    bind_report_print_ctx(ctx)
    recovered = market_clean(stored, ctx=ctx)
    assert "provides path to a $50 million business by 2030" in recovered
    assert "long-term DC contract" in recovered
    assert "Track record" not in recovered
    assert not recovered.endswith("provid")

    from agetic_cdd_api.report_builder_base import bind_report_print_ctx

    acquired_ctx = _market_ctx({
        "strategic_direction": {
            "document": (
                "Closed Series A investment, expanded to 20,000+ active locations, "
                "6 composting sites, acquired Key City in June 2024. "
                "Signed milestone contract."
            )
        }
    })
    bind_report_print_ctx(acquired_ctx)
    acquired = market_clean(
        "Closed Series A investment, expanded to 20,000+ active locations, "
        "6 composting sites, acquired",
        ctx=acquired_ctx,
    )
    assert "acquired Key City in June 2024" in acquired
