"""Unit-aware figures, post-render inspection, rendered recall and comparison coverage."""

from __future__ import annotations

import ast
import json
import operator
import os
import re
import subprocess
import sys
import warnings
from pathlib import Path

import pytest
import yaml

import test_comparisons_rl2 as rl2
from agetic_cdd_api import services_release, services_review
from agetic_cdd_api.fdd_schemas import SlideSpec, SlideTable
from agetic_cdd_api.services_comparisons import comparison_coverage_report, comparison_reason_codes
from agetic_cdd_api.services_composer import apply_to_cdd_pages, apply_to_fdd_slides, compose_deal, composer_policy
from agetic_cdd_api.services_deck_inspector import inspect_deck, read_deck, truncation
from agetic_cdd_api.services_fdd_bridge import GateBlockedError
from agetic_cdd_api.services_fdd_pptx import write_fdd_presentation
from agetic_cdd_api.services_figures import (
    CURRENCY, DAYS, MULTIPLE, NUMBER, PERCENT, Expected, insight_expected, label_text, matches, parse_figures,
    text_has, unsupported,
)
from agetic_cdd_api.services_insights import format_value, insight_kinds
from agetic_cdd_api.services_release import _text_has_figure, inspect_release_deck, load_answer_key, score_deal

_API = Path(__file__).resolve().parents[1]
_ROOT = _API.parents[1]
_KEYS = _API / "tests" / "fixtures" / "release"
_SKILL = _ROOT / "tools" / "cdd-report-builder"
_URL = os.environ.get("AGETIC_CDD_DATABOOK_DATABASE_URL", "").strip() or os.environ.get("DATABOOK_URL", "").strip()


@pytest.fixture(scope="module")
def composed():
    deal = rl2._rich_deal()
    from agetic_cdd_api.services_deck_pages import primary_pages

    pages = {**primary_pages("FDD"), **primary_pages("CDD")}
    return compose_deal(deal.deal_id, deal.rows, pages=pages, sector_packs=["recurring_collection"],
                        materiality_threshold=20.0)


# ------------------------------------------------------------------ figures


def test_an_unrelated_number_does_not_match():
    text = "Revenue was USD 10m in FY25."
    assert not _text_has_figure(text, 0.03)
    assert not _text_has_figure(text, 0.03, "PERCENT")
    assert not _text_has_figure(text, 10, "COUNT")
    assert _text_has_figure(text, 10_200_000, "CURRENCY")
    assert not _text_has_figure(text, 10_600_000, "CURRENCY")


@pytest.mark.parametrize("text,value,unit", [
    ("USD 1.5m", 1.5e6, CURRENCY),
    ("$864k", 864e3, CURRENCY),
    ("GBP 2.1bn", 2.1e9, CURRENCY),
    ("(USD 197k)", -197e3, CURRENCY),
    ("-USD 560.3k", -560.3e3, CURRENCY),
    ("13.0%", 0.13, PERCENT),
    ("4.2 points", 0.042, PERCENT),
    ("250 bps", 0.025, PERCENT),
    ("70.2x", 70.2, MULTIPLE),
    ("43 days", 43, DAYS),
    ("32 vehicles", 32, NUMBER),
])
def test_figures_carry_their_unit(text, value, unit):
    [figure] = parse_figures(text)
    assert figure.unit == unit
    assert figure.value == pytest.approx(value)


def test_dates_periods_and_ids_are_not_figures():
    text = ("In FY25, the LTM to Jul-26, 7M25 and 2026P (R04; slide 029; ADJ-01; ins-028198d8e4db) "
            "from 2026-04-15 and 21 September 2026.")
    assert parse_figures(text) == []
    assert [f.text for f in parse_figures("Margin 4.2% in May 2026")] == ["4.2%"]


def test_ranges_share_their_unit():
    low, high = parse_figures("$15.4–24.5m")
    assert (low.unit, high.unit) == (CURRENCY, CURRENCY)
    assert (low.value, high.value) == (pytest.approx(15.4e6), pytest.approx(24.5e6))
    low, high = parse_figures("10–12%")
    assert (low.value, high.value) == (pytest.approx(0.10), pytest.approx(0.12))
    difference, left, right = parse_figures("Revenue sources differ by GBP 10 — GBP 1.30k against GBP 1.29k")
    assert (difference.value, difference.scaled) == (pytest.approx(10.0), False)
    assert (left.value, right.value) == (pytest.approx(1300.0), pytest.approx(1290.0))


def test_matching_uses_unit_currency_and_printed_precision():
    [figure] = parse_figures("USD 1.5m")
    assert matches(figure, Expected(1_542_690.37, "CURRENCY", "USD"))
    assert not matches(figure, Expected(1_560_000, "CURRENCY", "USD"))
    assert not matches(figure, Expected(1_542_690.37, "CURRENCY", "GBP"))
    assert not matches(figure, Expected(1_542_690.37, "COUNT"))
    assert text_has("57%", 0.5703, "PERCENT") and not text_has("57.5%", 0.5703, "PERCENT")


@pytest.mark.parametrize("value,unit,currency", [
    (13_411_505.67, "CURRENCY", "USD"), (-560_282.21, "CURRENCY", "GBP"), (412.0, "CURRENCY", "USD"),
    (29.19, "CURRENCY_PER_UNIT", "USD"), (0.1300, "PERCENT", None), (-0.497, "PERCENT", None),
    (1.234, "RATIO", None), (3.5, "MULTIPLE", None), (42.98, "DAYS", None), (2.0, "YEARS", None),
    (19_195, "COUNT", None), (1_500_000, "CURRENCY", None),
])
def test_every_formatted_value_reads_back(value, unit, currency):
    printed = format_value(value, unit, currency)
    assert unsupported(printed, [Expected(value, unit, currency or "")]) == [], printed


def test_composed_sentences_are_fully_bound(composed):
    by_id = {item.insight_id: item for item in composed.insights}
    faults = []
    for page in composed.pages.values():
        for sentence in ([page.title] if page.title else []) + [*page.sentences, *page.overflow]:
            cited = [by_id[i] for i in sentence.insight_ids]
            support = [value for item in cited for value in insight_expected(item, composed.facts)]
            faults += [(f.text, sentence.text) for f in
                       unsupported(sentence.text, support, labels=label_text(cited, composed.facts))]
    assert faults == []


def test_review_logs_unbound_figures_and_enforces_only_when_asked(composed, monkeypatch):
    page = composed.pages["ch_es_kpi"]
    view = services_review.view_from_draft(page, composed, report_type="FDD")
    assert services_review.review_page(view)[1].unbound_figures == []
    view.lines = [*view.lines, "Margin was 0.03."]
    _, scored = services_review.review_page(view)
    assert "0.03" in scored.as_dict()["unbound_figures"]
    monkeypatch.setattr(services_review, "strict_figures_enforced", lambda: True)
    assert "0.03" in services_review._unmatched_figures("", view)


# ------------------------------------------------------------------ inspection


def _fdd_slide(slide_id="ch_es_kpi", **kwargs):
    base = dict(slide_id=slide_id, layout="section_table_obs", chapter="es", headline="Old headline",
                table=SlideTable(title="Key figures", headers=["Metric", "FY24"], rows=[["Revenue", "1,300"]]),
                observations=[])
    base.update(kwargs)
    return SlideSpec(**base)


def _render_fdd(tmp_path, slides):
    path = write_fdd_presentation(tmp_path / "deck.pptx", slides)
    return path, read_deck(path, "FDD", slides=slides)


def test_inspector_reads_a_composed_fdd_slide(tmp_path, composed):
    slides = apply_to_fdd_slides([_fdd_slide()], composed)
    _, deck = _render_fdd(tmp_path, slides)
    [slide] = deck.slides
    page = composed.pages["ch_es_kpi"]
    assert slide.page_id == "ch_es_kpi" and slide.analysis and slide.schedule_ids == ["FDD-02"]
    assert slide.title == page.title.text
    assert slide.paragraphs[0].kind == page.sentences[0].kind
    report = inspect_deck(deck, composition=composed)
    ids = {fault.test_id for fault in report.faults}
    assert not ids & {"number_recompute", "truncated", "overflow", "panel_missing", "unlabelled_paragraph"}, report.as_dict()


def test_inspector_flags_what_the_slide_shows(tmp_path, composed):
    [slide] = apply_to_fdd_slides([_fdd_slide()], composed)
    slide = slide.model_copy(update={
        "headline": "Revenue overview",
        "observations": ["Revenue was GBP 9,999m and the", "Costs fell to GBP 4k…", "See R77 (slide 048)."],
        "partial_reason": "no comparison could be run",
    })
    _, deck = _render_fdd(tmp_path, [slide])
    ids = {fault.test_id for fault in inspect_deck(deck, composition=composed).faults}
    assert {"title_claim", "truncated", "number_recompute", "partial_marker", "page_coverage", "ids"} <= ids


def test_inspector_measures_overflow(tmp_path, composed):
    lines = [f"Line {n} " + "with a long explanation of the movement " * 8 for n in range(6)]
    slide = _fdd_slide(observations=lines, observation_meta={line: {"pin": True} for line in lines})
    _, deck = _render_fdd(tmp_path, [slide])
    assert [row["element"] for row in deck.overflow] == ["observations"]


def test_truncation_finds_a_cut_decimal(tmp_path):
    from agetic_cdd_api.services_deck_inspector import _Corpus

    (tmp_path / "agent.json").write_text(json.dumps({"text": "747.63 224.289"}), encoding="utf-8")
    corpus = _Corpus(tmp_path)
    assert truncation("Share is 747.63. 224.", corpus=corpus) == "cuts a decimal number short"
    assert truncation("Revenue rose 13.0% to USD 13.4m.", corpus=corpus) == ""
    assert truncation("The largest contract is 23.2%", sources=[
        "The largest contract is 23.2%", "The largest contract is 23.2% of revenue."]) == ""


def _render_cdd(tmp_path, slides):
    content = {"project": {"name": "Room"}, "slides": slides}
    (tmp_path / "content.json").write_text(json.dumps(content), encoding="utf-8")
    (tmp_path / "evidence.json").write_text(json.dumps({"facts": []}), encoding="utf-8")
    out = tmp_path / "cdd.pptx"
    subprocess.run([sys.executable, str(_SKILL / "scripts" / "render_deck.py"), "--content", str(tmp_path / "content.json"),
                    "--work", str(tmp_path), "--out", str(out)], check=True, capture_output=True, cwd=str(_SKILL))
    log = json.loads((tmp_path / "render_log.json").read_text(encoding="utf-8"))
    return read_deck(out, "CDD", content=content, render_log=log), log


@pytest.fixture(scope="module")
def cdd_deck(tmp_path_factory, composed):
    slides = {
        "S009_company_snapshot": {"title": {"text": "Snapshot"}, "elements": {
            "left": {"type": "bullets", "items": []}, "kpis": {"type": "kpis", "items": []}}},
        "S011_value_chain": {"title": {"text": "Value chain"}, "elements": {
            "table": {"type": "table", "columns": ["A"], "rows": [["x"]]},
            "ask": {"type": "text", "text": "Provide support (R01)."}}},
    }
    apply_to_cdd_pages(slides, composed)
    return _render_cdd(tmp_path_factory.mktemp("cdd"), slides), slides


def test_inspector_reads_a_cdd_deck(cdd_deck, composed):
    (deck, log), slides = cdd_deck
    slide = next(s for s in deck.slides if s.page_id == "S009_company_snapshot")
    page = composed.pages["S009_company_snapshot"]
    assert slide.analysis and slide.schedule_ids == ["CDD-01"]
    assert slide.title in {t.text for t in [page.title, *page.alternate_titles]}
    assert slide.paragraphs[0].insight_ids == page.sentences[0].insight_ids
    assert "ask" not in slides["S011_value_chain"]["elements"]
    assert slides["S011_value_chain"]["elements"]["right"]["type"] == "bullets"
    assert not any(row.get("error") == "ELEMENT_NOT_IN_TEMPLATE" for row in log["items"])
    report = inspect_deck(deck, composition=composed)
    assert not any(f.test_id == "panel_not_rendered" and f.page_id == "S011_value_chain" for f in report.faults)
    assert not any(f.test_id == "number_recompute" and f.page_id == "S009_company_snapshot" for f in report.faults)


def test_inspection_is_report_only_until_enforced(tmp_path, composed, monkeypatch):
    slides = [_fdd_slide()]
    path, _ = _render_fdd(tmp_path, slides)
    kwargs = dict(deal_key="no-such-room", report_type="FDD", slides=slides, composition=composed)
    monkeypatch.setattr(services_release, "strict_checks_enforced", lambda: False)
    assert not inspect_release_deck(path, **kwargs).passed
    assert inspect_release_deck(tmp_path / "missing.pptx", **kwargs) is None
    monkeypatch.setattr(services_release, "strict_checks_enforced", lambda: True)
    with pytest.raises(GateBlockedError):
        inspect_release_deck(path, **kwargs)


# ------------------------------------------------------------------ recall


def _key_for(composed):
    page = composed.pages["ch_es_kpi"]
    sentence = next(s for s in page.sentences if parse_figures(s.text))
    figure = parse_figures(sentence.text)[0]
    unit = {CURRENCY: "CURRENCY", PERCENT: "PERCENT", MULTIPLE: "MULTIPLE"}.get(figure.unit, "COUNT")
    return {"golden_insights": [{"id": "one", "schedule_id": "FDD-02", "kind": sentence.kind,
                                 "figures": [{"value": figure.value, "unit": unit, "currency": figure.currency}]}]}


def test_recall_is_scored_on_the_rendered_slide(tmp_path, composed):
    key = _key_for(composed)
    slides = apply_to_fdd_slides([_fdd_slide()], composed)
    _, deck = _render_fdd(tmp_path, slides)
    assert score_deal(composed, key, [deck]).by_schedule["FDD-02"]["recall"] == 1.0

    overwritten = [slides[0].model_copy(update={"headline": "Overview", "observations": ["Nothing to add."]})]
    _, deck = _render_fdd(tmp_path, overwritten)
    scored = score_deal(composed, key, [deck])
    assert scored.recall == 0.0 and "missing" in scored.hits[0].detail
    assert score_deal(composed, key).recall == 1.0

    _, empty = _render_fdd(tmp_path, [_fdd_slide("ch_other")])
    assert score_deal(composed, key, [empty]).hits[0].detail == "the schedule has no rendered slide"


def test_recall_needs_the_comparison_kind(composed):
    key = _key_for(composed)
    key["golden_insights"][0]["kind"] = "no-such-kind"
    scored = score_deal(composed, key)
    assert not scored.hits[0].found and "no-such-kind paragraph" in scored.hits[0].detail


# ------------------------------------------------------------------ coverage


def test_comparison_coverage_names_reason_and_concept():
    deal = rl2._rich_deal()
    report = comparison_coverage_report(deal.deal_id, deal.rows, sector_packs=["recurring_collection"])
    assert report["computed"] + report["not_computable_count"] == report["required"]
    assert report["not_computable"]
    codes = comparison_reason_codes()
    for item in report["not_computable"]:
        assert item["reason_code"] in codes and item["reason"]
        assert item["missing_concepts"] and item["schedule_id"]


# ------------------------------------------------------------------ answer key


def test_answer_key_holds_the_spec_items():
    key = load_answer_key(_KEYS / "test6.yaml")
    items = key["golden_insights"]
    assert len(items) == 15 and len({item["id"] for item in items}) == 15
    mapped = {schedule for pages in composer_policy()["pages"].values() for schedule in pages}
    for item in items:
        assert item["schedule_id"] in mapped
        assert item["kind"] and set(item["kind"]) <= set(insight_kinds())
        for figure in item["figures"]:
            assert figure["unit"] and figure["source"]
            for alias in re.findall(r"\b([a-z]+)!", figure["source"]):
                assert alias in key["sources"]


_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.Pow: operator.pow}
_REF = re.compile(r"\b([a-z]+)!([A-Z]+\d+(?::[A-Z]+\d+)?|[a-z_]+)")


class _Sources:
    def __init__(self, key, folder):
        self.sources, self.folder, self.books = key["sources"], folder, {}

    def sheet(self, alias):
        import openpyxl

        spec = self.sources[alias]
        if spec["file"] not in self.books:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                self.books[spec["file"]] = openpyxl.load_workbook(self.folder / spec["file"], data_only=True)
        return self.books[spec["file"]][spec["sheet"]]

    def read(self, alias, ref):
        spec = self.sources[alias]
        if "record" in spec:
            return spec["record"]["fields"][ref]
        if "research" in spec:
            data = yaml.safe_load((_ROOT / spec["research"]).read_text(encoding="utf-8"))
            item = next(i for i in data["items"] if i["id"] == spec["id"])
            assert item["url"] == spec["url"] and str(data["retrieved"]) == spec["retrieved"]
            return float(re.search(r"\d+(?:\.\d+)?", item["cells"][spec["cell"]]).group(0))
        cell = self.sheet(alias)[ref]
        return [c.value for row in cell for c in row] if ":" in ref else cell.value

    def value(self, formula):
        refs = []

        def hold(match):
            refs.append(match.groups())
            return f"r{len(refs) - 1}"

        tree = ast.parse(_REF.sub(hold, formula), mode="eval")

        def walk(node):
            if isinstance(node, ast.Constant):
                return node.value
            if isinstance(node, ast.Name):
                return self.read(*refs[int(node.id[1:])])
            if isinstance(node, ast.BinOp):
                return _OPS[type(node.op)](walk(node.left), walk(node.right))
            if isinstance(node, ast.UnaryOp):
                return -walk(node.operand)
            if isinstance(node, ast.Call):
                args = [walk(arg) for arg in node.args]
                name = node.func.id
                if name == "sum":
                    return sum(v for v in args[0] if v is not None)
                if name == "errors":
                    return sum(1 for v in args[0] if isinstance(v, str) and v.startswith("#"))
                if name == "text":
                    return float(re.search(args[1], str(args[0])).group(1))
            raise ValueError(f"unsupported formula {formula}")

        return float(walk(tree.body))


def _frozen_tolerance(value, unit):
    if unit == "PERCENT":
        return 0.00005
    return 0.005


def test_answer_key_figures_reconcile_to_their_sources():
    key = load_answer_key(_KEYS / "test6.yaml")
    folder = _API / "data" / "deals" / key["documents"] / "documents"
    if not folder.is_dir():
        pytest.skip("source documents are not in this checkout")
    sources = _Sources(key, folder)
    faults = []
    for item in key["golden_insights"]:
        for figure in item["figures"]:
            for reading in [figure, *(figure.get("alternatives") or [])]:
                found = sources.value(reading["source"])
                if abs(found - reading["value"]) > _frozen_tolerance(reading["value"], figure["unit"]) + 1e-6:
                    faults.append(f"{item['id']} {figure['label']}: {reading['value']} != {found}")
            if figure.get("ties_to"):
                assert sources.value(figure["ties_to"]) == pytest.approx(figure["value"], abs=0.01)
        for alias in item.get("context") or []:
            from pptx import Presentation

            spec = key["sources"][alias]
            slide = Presentation(str(folder / spec["file"])).slides[spec["slide"] - 1]
            text = " ".join(s.text_frame.text for s in slide.shapes if s.has_text_frame)
            assert spec["contains"] in text
    assert faults == []


@pytest.mark.skipif(not _URL, reason="databook URL not set")
def test_scanned_sources_match_their_databook_records():
    from agetic_cdd_api.services_document_readers import load_records

    key = load_answer_key(_KEYS / "test6.yaml")
    for spec in key["sources"].values():
        if "record" not in spec:
            continue
        wanted = spec["record"]["fields"]
        records = load_records(key["deal_id"], spec["record"]["class"])
        assert any(all((r.get("fields") or {}).get(k) == v for k, v in wanted.items()) for r in records)
