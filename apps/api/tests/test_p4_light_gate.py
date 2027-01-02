"""P4 — light hygiene gate for Market / IC / Ops and CDD release after fallback."""

from __future__ import annotations

from pathlib import Path

import pytest
from openpyxl import Workbook
from pptx import Presentation
from pptx.util import Inches, Pt
from reportlab.pdfgen import canvas as pdf_canvas

import test_comparisons_rl2 as rl2
from agetic_cdd_api.report_builder_base import BuildContext, DealProfile
from agetic_cdd_api.report_market_deck import MarketDeckBuilder
from agetic_cdd_api.report_ops_dashboard import _ops_finding_prose
from agetic_cdd_api.report_storyline import default_storyline
from agetic_cdd_api.services_composer import compose_deal
from agetic_cdd_api.services_deals import deals_root
from agetic_cdd_api.services_fdd_bridge import GateBlockedError
from agetic_cdd_api.services_release import assert_reasoning_release, deck_faults
from agetic_cdd_api.services_schedule_fallback import fallback_page
from agetic_cdd_api.services_ungated_hygiene import (
    assert_ungated_hygiene,
    evaluate_ungated_hygiene,
    text_faults,
)


def _write_pptx(path: Path, lines: list[str]) -> None:
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    box = slide.shapes.add_textbox(Inches(0.5), Inches(0.5), Inches(9), Inches(5))
    frame = box.text_frame
    frame.text = lines[0]
    for line in lines[1:]:
        para = frame.add_paragraph()
        para.text = line
        para.font.size = Pt(14)
    prs.save(str(path))


def _write_pdf(path: Path, lines: list[str]) -> None:
    doc = pdf_canvas.Canvas(str(path))
    y = 750
    for line in lines:
        doc.drawString(72, y, line)
        y -= 18
    doc.save()


def _write_ops(path: Path, *, latest: str, finding: str) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Executive Dashboard"
    ws.append(["KPI", "Latest (period)", "YoY", "RAG Status"])
    ws.append(["Revenue Growth (YoY)", latest, "1.0%", "Monitor"])
    ws.append(["Workbook Contents"])
    ws.append(["Agent", "Finding", "Source document(s)", "Status"])
    ws.append(["Deal Context", finding, "source.txt", "Monitor"])
    wb.save(str(path))


def test_text_fixture_flags_truncation_none_tokens_and_blank_confirmed():
    faults = {item.test_id for item in text_faults(
        "Growth is still being written…\n"
        "None% of accounts\n"
        "Nonex margin\n"
        "—\n"
        "CONFIRMED\n"
        "Market sizing...................... 07\n"
    )}
    assert faults == {"truncated", "none_token", "confirmed_blank"}


def test_toc_leaders_and_confirmed_values_are_not_faults():
    faults = text_faults(
        "Contents...................... 07\n"
        "1,546.2 USD M\n"
        "CONFIRMED\n"
        "CAGR not in the data room\n"
        "ASSUMED\n"
    )
    assert faults == []


def test_market_fixture_with_bad_tokens_fails_the_hygiene_gate(tmp_path: Path):
    path = tmp_path / "market.pptx"
    _write_pptx(path, ["Share is None%", "The finding still ends here…"])
    report = evaluate_ungated_hygiene("market_deck", path)
    assert not report.passed
    with pytest.raises(GateBlockedError, match="ungated hygiene gate failed"):
        assert_ungated_hygiene("market_deck", path)


def test_ic_fixture_with_blank_confirmed_fails_the_hygiene_gate(tmp_path: Path):
    path = tmp_path / "memo.pdf"
    _write_pdf(path, ["Penetration %", "—", "CONFIRMED", "Nonex coverage"])
    with pytest.raises(GateBlockedError, match="ungated hygiene gate failed"):
        assert_ungated_hygiene("ic_memo", path)


def test_ops_fixture_fails_on_ellipsis_and_open_year(tmp_path: Path):
    path = tmp_path / "ops.xlsx"
    _write_ops(path, latest="4.1% (FY2026)", finding="Contract support still printing…")
    report = evaluate_ungated_hygiene("ops_dashboard", path, closed_fy=2025)
    ids = {item.test_id for item in report.faults}
    assert "truncated" in ids
    assert "ops_latest_period" in ids
    with pytest.raises(GateBlockedError, match="ungated hygiene gate failed"):
        assert_ungated_hygiene("ops_dashboard", path, closed_fy=2025)


def test_ops_findings_do_not_keep_ellipsis_marks():
    ctx = BuildContext(
        deal_slug="p4-ops",
        report_type="ops_dashboard",
        profile=DealProfile(deal_slug="p4-ops", company="Northwind Organics", sector="waste"),
        storyline=default_storyline("ops_dashboard"),
        agent_outputs={},
    )
    cleaned = _ops_finding_prose(
        "Municipal contract support from 12,000 homes is still being written….",
        ctx,
        company="Northwind Organics",
        sources=[],
    )
    assert "…" not in cleaned
    assert "..." not in cleaned
    assert cleaned


def test_market_generation_refuses_a_fixture_with_hygiene_tokens(monkeypatch: pytest.MonkeyPatch):
    slug = "p4-hygiene-fixture"
    builder = MarketDeckBuilder(slug)
    monkeypatch.setattr(builder, "discover_workflows", lambda: {"count": 0})
    monkeypatch.setattr(builder, "ingest_data_room", lambda: {"docs": 0})
    monkeypatch.setattr(
        builder,
        "build_profile",
        lambda: DealProfile(deal_slug=slug, company="Northwind Organics", sector="waste"),
    )
    monkeypatch.setattr(builder, "build_sources", lambda: {"cited_files": [], "agent_keys": []})
    monkeypatch.setattr(builder, "resolve_storyline", lambda: [])
    monkeypatch.setattr(builder, "build_sections", lambda ctx: iter(()))
    monkeypatch.setattr(
        "agetic_cdd_api.services_export_consistency.run_export_consistency",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("skip")),
    )

    def _export(ctx: BuildContext) -> str:
        out_dir = deals_root() / slug / "reports" / "market_deck"
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / "fixture.pptx"
        _write_pptx(path, ["None% share", "Analysis still ends here…"])
        return str(path.relative_to(deals_root() / slug))

    monkeypatch.setattr(builder, "export_artifact", _export)
    with pytest.raises(GateBlockedError, match="ungated hygiene gate failed"):
        list(builder.generate())


def _compose_rich():
    deal = rl2._rich_deal("p4-cdd-release")
    return compose_deal(
        deal.deal_id,
        deal.rows,
        sector_packs=["recurring_collection"],
        materiality_threshold=20.0,
    )


def test_fallback_page_does_not_print_a_databook_title():
    facts = [
        {"concept_id": "fin.pl.revenue", "value": 1, "fact_id": "f1", "period_end": "2025-12-31"},
        {"concept_id": "fin.pl.gross_profit", "value": 1, "fact_id": "f2", "period_end": "2025-12-31"},
        {"concept_id": "fin.pl.ebitda", "value": 1, "fact_id": "f3", "period_end": "2025-12-31"},
        {"concept_id": "ops.fte", "value": 1, "fact_id": "f4", "period_end": "2025-12-31"},
        {"concept_id": "ops.sites", "value": 1, "fact_id": "f5", "period_end": "2025-12-31"},
        {"concept_id": "drv.gross_margin_pct", "value": 0.4, "fact_id": "f6", "period_end": "2025-12-31"},
        {"concept_id": "drv.ebitda_margin_pct", "value": 0.1, "fact_id": "f7", "period_end": "2025-12-31"},
        {"concept_id": "drv.revenue_growth_pct", "value": 0.1, "fact_id": "f8", "period_end": "2025-12-31"},
        {"concept_id": "drv.revenue_cagr", "value": 0.2, "fact_id": "f9", "period_end": "2025-12-31"},
    ]
    page = fallback_page("deal", "S023_h1_growth_drivers", section="highlights", facts=facts)
    assert page is not None
    title = page["title"]["text"]
    assert "on the databook" not in title.lower()
    assert " — " in title


def test_cdd_release_refuses_a_databook_title_on_a_fallback_composer_page():
    composition = _compose_rich()
    assert deck_faults(composition).passed
    slides = {
        "S023_h1_growth_drivers": {
            "title": {"text": "Growth drivers is on the databook", "kind": "fact"},
            "elements": {"table": {"type": "table", "columns": ["Concept"], "rows": [["revenue"]]}},
            "fallback": {"schedule_id": "CDD-02"},
        }
    }
    report = deck_faults(composition, report_type="CDD", slides=slides)
    assert any(
        item.page_id == "S023_h1_growth_drivers" and "on the databook" in item.detail
        for item in report.faults
    )
    with pytest.raises(GateBlockedError, match="reasoning-layer release tests failed"):
        assert_reasoning_release(
            composition.deal_id,
            report_type="CDD",
            slides=slides,
            composition=composition,
        )


def test_cdd_release_runs_after_fallback_and_the_second_review_pass():
    source = Path(__file__).resolve().parents[1] / "src" / "agetic_cdd_api" / "report_cdd_skill.py"
    text = source.read_text(encoding="utf-8")
    fallback_at = text.index("from agetic_cdd_api.services_schedule_fallback import fallback_page")
    pipeline_at = text.index("run_cdd_pipeline(")
    release_at = text.index('report_type="CDD"')
    assert fallback_at < pipeline_at < release_at
    from pathlib import Path as _Path

    pipeline = (_Path(__file__).resolve().parents[1] / "src" / "agetic_cdd_api" / "services_deck_pipeline.py").read_text(encoding="utf-8")
    assert pipeline.index('run.step("apply_fallback"') < pipeline.index('run.step("compose"') < pipeline.index('run.step("review"')
