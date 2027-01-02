"""FDD Report PPTX layouts — Phase B chrome matching Project_Crew_FDD_1.

Layouts emit banner / headline / KPI|table|chart / Observations / Source /
Evidence / page number. Numbers still come from callers (exhibit-bound later).
"""

from __future__ import annotations

import importlib.util
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.oxml.ns import qn
from pptx.util import Emu, Inches, Pt

from agetic_cdd_api.fdd_schemas import (
    FindingRankRow,
    KpiTile,
    PptxChrome,
    SlideSpec,
    SlideTable,
    StubRenderPage,
    TocEntry,
)

# Widescreen 13.33 × 7.5 in (matches expected pack).
SLIDE_W = Inches(13.333)
SLIDE_H = Inches(7.5)

# Palette from Project_Crew_FDD_1 (2).pptx
_COLOR_NAVY = RGBColor(0x14, 0x21, 0x3D)
_COLOR_TEAL = RGBColor(0x0F, 0x7C, 0x80)
_COLOR_MUTED = RGBColor(0x7B, 0x87, 0x94)
_COLOR_TILE = RGBColor(0xEE, 0xF2, 0xF6)
_COLOR_EVIDENCE = RGBColor(0xB7, 0x79, 0x1F)
_COLOR_WHITE = RGBColor(0xFF, 0xFF, 0xFF)
_COLOR_RULE = RGBColor(0xD0, 0xD7, 0xDE)
_COLOR_OBS_CALL = RGBColor(0xF5, 0xF7, 0xFA)

_FONT = "Arial"
_MARGIN_L = Inches(0.45)
_MARGIN_R = Inches(0.45)
_CONTENT_W = Inches(12.43)
_BANNER_TOP = Inches(0.20)
_HEADLINE_TOP = Inches(0.42)
_BODY_TOP = Inches(1.30)
_FOOTER_TOP = Inches(6.90)
_SOURCE_W = Inches(10.60)
_EVIDENCE_L = Inches(11.30)
_PAGE_L = Inches(12.40)
_EMU_PER_PT = 12700
_INSET_W_PT = 14.4
_INSET_H_PT = 7.2


def _load_fit():
    """The text measurement both deck renderers share (tools/cdd-report-builder)."""
    path = Path(__file__).resolve().parents[4] / "tools" / "cdd-report-builder" / "scripts" / "lib" / "fit.py"
    spec = importlib.util.spec_from_file_location("agetic_deck_fit", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_FIT = _load_fit()


def _layout_policy() -> dict[str, Any]:
    from agetic_cdd_api.services_composer import layout_policy

    return layout_policy()


def _fit_pt(text: str, width, height, size_pt: float, min_pt: float, *, bold: bool = False) -> tuple[float, bool]:
    """Largest size from ``size_pt`` down to ``min_pt`` at which the whole text sits in the box."""
    size, ok, _need = _FIT.fit_size(
        [(text, bold)], int(width) / _EMU_PER_PT - _INSET_W_PT, int(height) / _EMU_PER_PT,
        size_pt, min_pt, space_after_pt=0, family="arial",
    )
    return size, ok


def _set_run_font(
    run,
    *,
    size_pt: float,
    bold: bool | None = None,
    color: RGBColor | None = None,
    name: str = _FONT,
) -> None:
    run.font.name = name
    run.font.size = Pt(size_pt)
    if bold is not None:
        run.font.bold = bold
    if color is not None:
        run.font.color.rgb = color
    # Force Arial even when theme latin is set.
    rpr = run._r.get_or_add_rPr()
    for tag in ("a:latin", "a:cs", "a:ea"):
        el = rpr.find(qn(tag))
        if el is None:
            el = rpr.makeelement(qn(tag), {})
            rpr.append(el)
        el.set("typeface", name)


def _add_textbox(
    slide,
    left,
    top,
    width,
    height,
    text: str,
    *,
    size_pt: float = 10,
    bold: bool = False,
    color: RGBColor | None = None,
    align=PP_ALIGN.LEFT,
    anchor=MSO_ANCHOR.TOP,
    word_wrap: bool = True,
):
    box = slide.shapes.add_textbox(left, top, width, height)
    tf = box.text_frame
    tf.word_wrap = word_wrap
    try:
        tf.auto_size = None
    except Exception:
        pass
    tf.paragraphs[0].alignment = align
    try:
        box.text_frame._txBody.bodyPr.set("anchor", {MSO_ANCHOR.TOP: "t", MSO_ANCHOR.MIDDLE: "ctr", MSO_ANCHOR.BOTTOM: "b"}.get(anchor, "t"))
    except Exception:
        pass
    p = tf.paragraphs[0]
    run = p.add_run()
    run.text = text or ""
    _set_run_font(run, size_pt=size_pt, bold=bold, color=color or _COLOR_NAVY)
    return box


def _solid_fill(shape, color: RGBColor) -> None:
    shape.fill.solid()
    shape.fill.fore_color.rgb = color
    shape.line.fill.background()


def _chrome_header(slide, spec: SlideSpec, chrome: PptxChrome) -> None:
    banner = (spec.banner or "").strip().upper() or "FDD"
    # Fix 8 — surface completeness on the banner when not complete.
    # Soft-held stream exhibits keep a visible matrix — never paint · HELD.
    state = str(getattr(spec, "completeness_state", None) or "complete").strip().lower()
    hold_mode = str(
        getattr(getattr(spec, "exhibit_contract", None), "hold_mode", "") or ""
    ).lower()
    if state and state != "complete" and not (
        state == "held" and hold_mode == "soft"
    ):
        banner = f"{banner} · {state.upper()}"
    _add_textbox(
        slide,
        _MARGIN_L,
        _BANNER_TOP,
        Inches(8.0),
        Inches(0.22),
        banner,
        size_pt=8,
        bold=True,
        color=_COLOR_TEAL,
    )
    subtitle = f"{chrome.project_label} | {chrome.basis_short}"
    _add_textbox(
        slide,
        Inches(8.38),
        _BANNER_TOP,
        Inches(4.5),
        Inches(0.22),
        subtitle,
        size_pt=8,
        bold=False,
        color=_COLOR_MUTED,
        align=PP_ALIGN.RIGHT,
    )
    if spec.headline:
        headline = spec.headline
        size, fits = _fit_pt(headline, _CONTENT_W, Inches(0.80), 18, 12, bold=True)
        if not fits:
            for alternate in spec.alternate_headlines or []:
                alt_size, alt_fits = _fit_pt(alternate, _CONTENT_W, Inches(0.80), 18, 12, bold=True)
                if alt_fits or len(alternate) < len(headline):
                    headline, size, fits = alternate, alt_size, alt_fits
                    if alt_fits:
                        break
        box = _add_textbox(
            slide,
            _MARGIN_L,
            _HEADLINE_TOP,
            _CONTENT_W,
            Inches(0.80),
            headline,
            size_pt=size,
            bold=True,
            color=_COLOR_NAVY,
        )


def _chrome_footer(slide, spec: SlideSpec) -> None:
    line = ""
    if spec.source:
        line = spec.source if spec.source.lower().startswith("source") else f"Source: {spec.source}"
    if spec.method_footer:
        line = " ".join([line.rstrip(".") + "." if line else "", *spec.method_footer]).strip()
    if line:
        size, fits = _fit_pt(line, _SOURCE_W, Inches(0.42), 7, 6)
        if not fits:
            line = f"Source and method: {str(_layout_policy().get('see_notes') or '').lower()}"
        _add_textbox(
            slide,
            _MARGIN_L,
            _FOOTER_TOP,
            _SOURCE_W,
            Inches(0.42),
            line,
            size_pt=size,
            bold=False,
            color=_COLOR_MUTED,
        )
    if spec.evidence_tier:
        badge = slide.shapes.add_shape(
            MSO_SHAPE.RECTANGLE,
            _EVIDENCE_L,
            Inches(6.95),
            Inches(1.05),
            Inches(0.24),
        )
        _solid_fill(badge, _COLOR_EVIDENCE)
        tf = badge.text_frame
        tf.word_wrap = False
        p = tf.paragraphs[0]
        p.alignment = PP_ALIGN.CENTER
        run = p.add_run()
        run.text = f"Evidence {spec.evidence_tier}"
        _set_run_font(run, size_pt=7, bold=True, color=_COLOR_WHITE)
    if spec.page_no is not None:
        _add_textbox(
            slide,
            _PAGE_L,
            Inches(6.95),
            Inches(0.50),
            Inches(0.24),
            str(spec.page_no),
            size_pt=8,
            bold=False,
            color=_COLOR_MUTED,
            align=PP_ALIGN.RIGHT,
        )


def _add_table_title(
    slide,
    table: SlideTable,
    *,
    left,
    top,
    width,
) -> Any:
    """Render table title plus optional Phase E basis line; returns next top emu."""
    title_h = Inches(0.24) if table.title else Inches(0)
    if table.title:
        _add_textbox(
            slide,
            left,
            top,
            width,
            title_h,
            table.title,
            size_pt=10,
            bold=True,
            color=_COLOR_NAVY,
        )
    next_top = Emu(int(top) + int(title_h))
    if table.basis:
        basis_h = Inches(0.18)
        raw_basis = str(table.basis).replace("÷", "/").replace("·", ",")
        raw_basis = raw_basis.replace("M2 GP /", "M2 gross profit /")
        basis_text = (
            raw_basis
            if raw_basis.lower().startswith("basis")
            else f"Basis: {raw_basis}"
        )
        _add_textbox(
            slide,
            left,
            next_top,
            width,
            basis_h,
            basis_text,
            size_pt=7,
            bold=False,
            color=_COLOR_MUTED,
        )
        next_top = Emu(int(next_top) + int(basis_h))
    return next_top


def _column_shares(cells: list[list[str]], n_cols: int) -> list[float]:
    lengths = [max(6, min(60, max((len(row[j]) for row in cells if j < len(row)), default=6))) ** 0.8 for j in range(n_cols)]
    return [length / sum(lengths) for length in lengths]


def _table_height_pt(cells: list[list[str]], widths, size: float) -> float:
    total = 0.0
    for row in cells:
        lines = max(
            (_FIT.wrap_lines(value, int(widths[j]) / _EMU_PER_PT - _INSET_W_PT, size, family="arial")
             for j, value in enumerate(row) if value),
            default=1,
        )
        total += lines * size * _FIT.LINE_SPACING + _INSET_H_PT
    return total


def _add_table(
    slide,
    table: SlideTable,
    *,
    left,
    top,
    width,
    height,
) -> Any:
    headers = list(table.headers or [])
    rows = [list(r) for r in (table.rows or [])]
    n_cols = max(len(headers), max((len(r) for r in rows), default=0), 1)
    n_rows = 1 + len(rows) if headers else max(len(rows), 1)
    if headers and len(headers) < n_cols:
        headers = headers + [""] * (n_cols - len(headers))
    shape = slide.shapes.add_table(n_rows, n_cols, left, top, width, height)
    tbl = shape.table
    # Prefer compact row heights.
    for ri in range(n_rows):
        tbl.rows[ri].height = int(height / max(n_rows, 1))
    cells = [[str(value) for value in row] for row in ([headers] if headers else []) + rows]
    room = (int(_FOOTER_TOP) - int(top)) / _EMU_PER_PT
    size = 8.0
    widths = [tbl.columns[j].width for j in range(n_cols)]
    if _table_height_pt(cells, widths, size) > room:
        widths = [int(int(width) * share) for share in _column_shares(cells, n_cols)]
        for j, column_width in enumerate(widths):
            tbl.columns[j].width = column_width
        while size > 6 and _table_height_pt(cells, widths, size) > room:
            size -= 0.5
    start_data = 0
    if headers:
        for ci, h in enumerate(headers[:n_cols]):
            cell = tbl.cell(0, ci)
            cell.text = str(h)
            for p in cell.text_frame.paragraphs:
                for run in p.runs:
                    _set_run_font(run, size_pt=size, bold=True, color=_COLOR_NAVY)
        start_data = 1
    for ri, row in enumerate(rows):
        for ci in range(n_cols):
            val = row[ci] if ci < len(row) else ""
            cell = tbl.cell(start_data + ri, ci)
            cell.text = str(val)
            for p in cell.text_frame.paragraphs:
                for run in p.runs:
                    _set_run_font(run, size_pt=size, bold=ci == 0, color=_COLOR_NAVY)
    return shape


def _bare(line: str) -> str:
    return (line or "").strip().lstrip("•-* ").strip()


def _paragraphs(spec: SlideSpec, lines: Sequence[str]) -> list[dict[str, Any]]:
    """Page lines as fit items: composed ones carry their label and rank, drafted ones keep their order."""
    items = []
    for index, line in enumerate(lines):
        if not _bare(line):
            continue
        meta = spec.observation_meta.get(line) or {}
        items.append({
            "text": _bare(line) if meta.get("label") else f"• {_bare(line)}",
            "label": meta.get("label") or "",
            "rank": meta.get("rank", 100 + index),
            "pin": bool(meta.get("pin")),
        })
    return items


def _exhibit_shown(spec: SlideSpec) -> list[str]:
    """Figures already drawn on the slide exhibit, so a restating paragraph can move first."""
    texts = [str(spec.headline or ""), str(spec.chart_title or "")]
    for tile in spec.kpis or []:
        texts.extend([str(tile.label or ""), str(tile.value or "")])
    table = spec.table
    if table is not None:
        texts.extend(str(item) for item in table.headers or [])
        for row in table.rows or []:
            texts.extend(str(cell) for cell in row)
        if table.title:
            texts.append(str(table.title))
    return [text for text in texts if text]


def _add_paragraphs(
    slide,
    items: list[dict[str, Any]],
    *,
    left,
    top,
    width,
    height,
    size_pt: float,
    min_pt: float,
    color: RGBColor | None = None,
    shown: list[str] | None = None,
) -> None:
    """Labelled paragraphs that fit the box; the rest are left for the notes sweep."""
    size, kept, _moved = _FIT.fit_paragraphs(
        items,
        int(width) / _EMU_PER_PT - _INSET_W_PT,
        int(height) / _EMU_PER_PT - _INSET_H_PT,
        size_pt,
        min_pt,
        max_items=int(_layout_policy().get("max_paragraphs") or 6),
        min_items=int(_layout_policy().get("min_paragraphs") or 3),
        family="arial",
        shown=shown,
    )
    if items and not kept:
        kept = [{"text": str(_layout_policy().get("see_notes") or ""), "label": ""}]
        size = min_pt
    box = slide.shapes.add_textbox(left, top, width, height)
    box.name = "observations"
    tf = box.text_frame
    tf.word_wrap = True
    for i, item in enumerate(kept):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.alignment = PP_ALIGN.LEFT
        p.space_after = Pt(4)
        if item.get("label"):
            run = p.add_run()
            run.text = f"{item['label']}: "
            _set_run_font(run, size_pt=size, bold=True, color=_COLOR_TEAL)
        run = p.add_run()
        run.text = item["text"]
        _set_run_font(run, size_pt=size, bold=False, color=color or _COLOR_NAVY)


def _obs_panel(
    slide,
    spec: SlideSpec,
    observations: Sequence[str],
    *,
    left,
    top,
    width,
    height,
    callout: str | None = None,
) -> None:
    _add_textbox(
        slide,
        left,
        top,
        width,
        Inches(0.26),
        "Observations",
        size_pt=10,
        bold=True,
        color=_COLOR_NAVY,
    )
    callout_size, callout_fits = _fit_pt(callout, width, Inches(0.72) - Inches(0.10), 8, 7) if callout else (8, False)
    body_h = height - Inches(0.30)
    if callout_fits:
        body_h = height - Inches(1.15)
    size_pt, min_pt = (_layout_policy().get("panel_font_pt") or [10.5, 9])[:2]
    _add_paragraphs(
        slide,
        _paragraphs(spec, observations),
        left=left,
        top=top + Inches(0.30),
        width=width,
        height=body_h,
        size_pt=size_pt,
        min_pt=min_pt,
        shown=_exhibit_shown(spec),
    )
    if callout_fits:
        call = slide.shapes.add_shape(
            MSO_SHAPE.RECTANGLE,
            left,
            top + height - Inches(0.78),
            width,
            Inches(0.72),
        )
        _solid_fill(call, _COLOR_OBS_CALL)
        tf = call.text_frame
        tf.word_wrap = True
        p = tf.paragraphs[0]
        run = p.add_run()
        run.text = callout
        _set_run_font(run, size_pt=callout_size, bold=False, color=_COLOR_NAVY)


def _layout_cover(slide, spec: SlideSpec) -> None:
    bg = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(0), Inches(0), SLIDE_W, SLIDE_H)
    _solid_fill(bg, _COLOR_NAVY)
    _add_textbox(
        slide,
        Inches(0.80),
        Inches(1.60),
        Inches(11.50),
        Inches(0.50),
        spec.deal_name or spec.banner or "FDD",
        size_pt=16,
        bold=False,
        color=_COLOR_WHITE,
    )
    _add_textbox(
        slide,
        Inches(0.80),
        Inches(2.20),
        Inches(11.50),
        Inches(1.00),
        spec.engagement or "Financial due diligence",
        size_pt=36,
        bold=True,
        color=_COLOR_WHITE,
    )
    if spec.entity_line:
        _add_textbox(
            slide,
            Inches(0.80),
            Inches(3.70),
            Inches(11.50),
            Inches(0.70),
            spec.entity_line,
            size_pt=14,
            bold=False,
            color=_COLOR_WHITE,
        )
    bits = [b for b in (spec.basis_line, spec.date_line) if b]
    if bits:
        _add_textbox(
            slide,
            Inches(0.80),
            Inches(5.60),
            Inches(11.50),
            Inches(0.70),
            "\n".join(bits),
            size_pt=11,
            bold=False,
            color=_COLOR_WHITE,
        )
    _add_textbox(
        slide,
        Inches(0.80),
        Inches(6.70),
        Inches(11.50),
        Inches(0.30),
        spec.confidentiality,
        size_pt=9,
        bold=False,
        color=RGBColor(0xC5, 0xCD, 0xD6),
    )


def _layout_toc(slide, spec: SlideSpec, chrome: PptxChrome) -> None:
    _chrome_header(slide, spec, chrome)
    entries = list(spec.toc_entries or [])
    y = Inches(1.50)
    step = min(Inches(0.42), int(Inches(5.20) / max(len(entries), 1)))
    for entry in entries:
        _add_textbox(
            slide,
            _MARGIN_L,
            y,
            Inches(0.60),
            Inches(0.36),
            entry.number,
            size_pt=14,
            bold=True,
            color=_COLOR_TEAL,
        )
        _add_textbox(
            slide,
            Inches(1.15),
            y,
            Inches(9.0),
            Inches(0.36),
            entry.title,
            size_pt=14,
            bold=False,
            color=_COLOR_NAVY,
        )
        _add_textbox(
            slide,
            Inches(11.80),
            y,
            Inches(1.0),
            Inches(0.36),
            entry.page,
            size_pt=14,
            bold=False,
            color=_COLOR_MUTED,
            align=PP_ALIGN.RIGHT,
        )
        y = Emu(int(y) + int(step))


def _layout_kpi_strip(slide, spec: SlideSpec, chrome: PptxChrome) -> None:
    _chrome_header(slide, spec, chrome)
    tiles = list(spec.kpis or [])[:6]
    if tiles:
        gap = Inches(0.18)
        tile_w = Inches(1.92)
        x = _MARGIN_L
        for tile in tiles:
            card = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, x, _BODY_TOP, tile_w, Inches(0.97))
            _solid_fill(card, _COLOR_TILE)
            _add_textbox(
                slide,
                Emu(int(x) + int(Inches(0.10))),
                Inches(1.38),
                Inches(1.72),
                Inches(0.14),
                tile.label,
                size_pt=_fit_pt(tile.label, Inches(1.72), Inches(0.14), 7, 5.5)[0],
                bold=False,
                color=_COLOR_MUTED,
            )
            _add_textbox(
                slide,
                Emu(int(x) + int(Inches(0.10))),
                Inches(1.56),
                Inches(1.72),
                Inches(0.33),
                tile.value,
                size_pt=_fit_pt(tile.value, Inches(1.72), Inches(0.33), 16, 9, bold=True)[0],
                bold=True,
                color=_COLOR_NAVY,
            )
            if tile.detail:
                _add_textbox(
                    slide,
                    Emu(int(x) + int(Inches(0.10))),
                    Inches(1.93),
                    Inches(1.72),
                    Inches(0.26),
                    tile.detail,
                    size_pt=_fit_pt(tile.detail, Inches(1.72), Inches(0.26), 7, 5.5)[0],
                    bold=False,
                    color=_COLOR_MUTED,
                )
            x = Emu(int(x) + int(tile_w) + int(gap))

    table_top = Inches(2.45)
    if spec.table and (spec.table.headers or spec.table.rows):
        grid_top = _add_table_title(
            slide,
            spec.table,
            left=_MARGIN_L,
            top=table_top,
            width=Inches(6.32),
        )
        _add_table(
            slide,
            spec.table,
            left=_MARGIN_L,
            top=grid_top,
            width=Inches(6.32),
            height=Inches(2.69),
        )
        _obs_panel(
            slide,
            spec,
            spec.observations,
            left=Inches(7.07),
            top=table_top,
            width=Inches(5.82),
            height=Inches(3.05),
        )
    else:
        _obs_panel(
            slide,
            spec,
            spec.observations,
            left=_MARGIN_L,
            top=table_top,
            width=_CONTENT_W,
            height=Inches(3.90),
        )
    _chrome_footer(slide, spec)


def _layout_section_table_obs(slide, spec: SlideSpec, chrome: PptxChrome) -> None:
    _chrome_header(slide, spec, chrome)
    left_w = Inches(8.06)
    right_l = Inches(8.81)
    right_w = Inches(4.08)
    # Fix 8 — never paint a silent empty grid; show completeness stub instead.
    table = spec.table
    if table is None or not list(table.rows or []):
        state = str(getattr(spec, "completeness_state", None) or "empty")
        detail = str(getattr(spec, "completeness_detail", None) or "No figures for this exhibit")
        try:
            from agetic_cdd_api.services_fdd_deck_gate import held_completeness_table

            table = held_completeness_table(
                title=(spec.table.title if spec.table is not None else "Exhibit"),
                state=state if state in {"complete", "held", "blocked", "empty"} else "empty",
                detail=detail,
            )
        except Exception:
            table = SlideTable(
                headers=["Item", "Status"],
                rows=[["Completeness", state], ["Detail", detail]],
            )
    grid_top = _BODY_TOP
    if table.title or table.basis:
        grid_top = _add_table_title(
            slide,
            table,
            left=_MARGIN_L,
            top=_BODY_TOP,
            width=left_w,
        )
    _add_table(
        slide,
        table,
        left=_MARGIN_L,
        top=grid_top if (table.title or table.basis) else Inches(1.56),
        width=left_w,
        height=Inches(4.50) if table.rows else Inches(2.0),
    )
    callout = spec.footnotes[0] if spec.footnotes else None
    _obs_panel(
        slide,
        spec,
        spec.observations,
        left=right_l,
        top=_BODY_TOP,
        width=right_w,
        height=Inches(4.0),
        callout=callout,
    )
    one_line = [
        (note, size)
        for note in spec.footnotes[1:]
        for size, fits in [_fit_pt(note, _CONTENT_W, Inches(0.14), 7, 6)]
        if fits
    ]
    for i, (note, size) in enumerate(one_line[:2]):
        _add_textbox(
            slide,
            _MARGIN_L,
            Emu(int(Inches(6.60)) + i * int(Inches(0.14))),
            _CONTENT_W,
            Inches(0.14),
            note,
            size_pt=size,
            bold=False,
            color=_COLOR_MUTED,
        )
    _chrome_footer(slide, spec)


def _layout_section_chart_obs(slide, spec: SlideSpec, chrome: PptxChrome) -> None:
    _chrome_header(slide, spec, chrome)
    # Chart placeholder frame (real chart binding comes in later phases).
    frame = slide.shapes.add_shape(
        MSO_SHAPE.RECTANGLE, _MARGIN_L, _BODY_TOP, Inches(8.06), Inches(4.80)
    )
    _solid_fill(frame, _COLOR_TILE)
    label = spec.chart_title or "Chart"
    _add_textbox(
        slide,
        _MARGIN_L,
        Inches(3.40),
        Inches(8.06),
        Inches(0.40),
        label,
        size_pt=12,
        bold=True,
        color=_COLOR_MUTED,
        align=PP_ALIGN.CENTER,
    )
    _obs_panel(
        slide,
        spec,
        spec.observations,
        left=Inches(8.81),
        top=_BODY_TOP,
        width=Inches(4.08),
        height=Inches(4.80),
    )
    _chrome_footer(slide, spec)


def _layout_findings_rank(slide, spec: SlideSpec, chrome: PptxChrome) -> None:
    _chrome_header(slide, spec, chrome)
    # Prefer an authored table (ES depth: Rating / Quantified effect / Tier / Protection).
    if spec.table and (spec.table.headers or spec.table.rows):
        table = spec.table
    else:
        headers = ["#", "Severity", "Finding", "Detail"]
        rows: list[list[str]] = []
        for fr in spec.findings or []:
            rows.append([str(fr.rank), fr.severity, fr.title, fr.detail])
        table = SlideTable(
            title=spec.table.title if spec.table else "",
            headers=headers,
            rows=rows,
        )
    if table.title:
        _add_textbox(
            slide,
            _MARGIN_L,
            _BODY_TOP,
            _CONTENT_W,
            Inches(0.24),
            table.title,
            size_pt=10,
            bold=True,
            color=_COLOR_NAVY,
        )
    _add_table(
        slide,
        table,
        left=_MARGIN_L,
        top=Inches(1.56),
        width=_CONTENT_W,
        height=Inches(4.80),
    )
    _chrome_footer(slide, spec)


def _layout_adj_detail(slide, spec: SlideSpec, chrome: PptxChrome) -> None:
    _chrome_header(slide, spec, chrome)
    title = spec.adj_id or (spec.table.title if spec.table else "Adjustment")
    _add_textbox(
        slide,
        _MARGIN_L,
        _BODY_TOP,
        Inches(8.06),
        Inches(0.30),
        title,
        size_pt=12,
        bold=True,
        color=_COLOR_NAVY,
    )
    has_table = bool(spec.table and (spec.table.headers or spec.table.rows))
    items = _paragraphs(spec, spec.observations)
    if spec.adj_body:
        items.insert(0, {"text": spec.adj_body, "label": "", "rank": -1, "pin": False})
    _add_paragraphs(
        slide,
        items,
        left=_MARGIN_L,
        top=Inches(1.70),
        width=Inches(8.06) if has_table else _CONTENT_W,
        height=Inches(4.90),
        size_pt=11,
        min_pt=9,
        shown=_exhibit_shown(spec),
    )
    if has_table:
        _add_table(
            slide,
            spec.table,
            left=Inches(8.81),
            top=_BODY_TOP,
            width=Inches(4.08),
            height=Inches(3.20),
        )
    _chrome_footer(slide, spec)


def _layout_simple_table(
    slide,
    spec: SlideSpec,
    chrome: PptxChrome,
    *,
    default_title: str,
) -> None:
    _chrome_header(slide, spec, chrome)
    table = spec.table or SlideTable(headers=["Item", "Notes"], rows=[])
    if not table.title:
        table = table.model_copy(update={"title": default_title})
    grid_top = _add_table_title(
        slide,
        table,
        left=_MARGIN_L,
        top=_BODY_TOP,
        width=_CONTENT_W,
    )
    _add_table(
        slide,
        table,
        left=_MARGIN_L,
        top=grid_top,
        width=_CONTENT_W,
        height=Inches(4.80),
    )
    if spec.observations:
        # compact note under table area when present
        _add_paragraphs(
            slide,
            _paragraphs(spec, spec.observations),
            left=_MARGIN_L,
            top=Inches(6.40),
            width=_CONTENT_W,
            height=Inches(0.50),
            size_pt=8,
            min_pt=7,
            color=_COLOR_MUTED,
            shown=_exhibit_shown(spec),
        )


def render_slide(prs: Presentation, spec: SlideSpec, chrome: PptxChrome | None = None):
    """Append one layout slide to ``prs`` and return the slide."""
    chrome = chrome or PptxChrome()
    # Fix 2 — never paint a numeric matrix whose exhibit contract failed footing.
    try:
        from agetic_cdd_api.services_fdd_exhibit_contract import (
            held_table_for_failed_contract,
            slide_may_draw_matrix,
        )

        if (
            not slide_may_draw_matrix(spec)
            and spec.table is not None
            and spec.exhibit_contract is not None
        ):
            held = held_table_for_failed_contract(
                spec.exhibit_contract,
                title=spec.table.title or "Exhibit held",
            )
            spec = spec.model_copy(
                update={
                    "headline": "Exhibit held — totals do not foot",
                    "table": held,
                    "kpis": [],
                }
            )
    except Exception:
        pass
    blank = prs.slide_layouts[6] if len(prs.slide_layouts) > 6 else prs.slide_layouts[5]
    slide = prs.slides.add_slide(blank)
    layout = spec.layout
    if layout == "cover":
        _layout_cover(slide, spec)
    elif layout == "toc":
        _layout_toc(slide, spec, chrome)
    elif layout == "kpi_strip":
        _layout_kpi_strip(slide, spec, chrome)
    elif layout == "section_table_obs":
        _layout_section_table_obs(slide, spec, chrome)
    elif layout == "section_chart_obs":
        _layout_section_chart_obs(slide, spec, chrome)
    elif layout == "findings_rank":
        _layout_findings_rank(slide, spec, chrome)
    elif layout == "adj_detail":
        _layout_adj_detail(slide, spec, chrome)
    elif layout == "request_table":
        _layout_simple_table(slide, spec, chrome, default_title="Information requests")
    elif layout == "ledger_table":
        _layout_simple_table(slide, spec, chrome, default_title="Claims ledger")
    elif layout == "glossary":
        _layout_simple_table(slide, spec, chrome, default_title="Glossary")
    else:
        _layout_section_table_obs(slide, spec, chrome)
    notes = list(spec.notes) + _left_off_page(slide, spec)
    if notes:
        slide.notes_slide.notes_text_frame.text = "\n".join(notes)
    return slide


def _shown_text(slide) -> str:
    parts: list[str] = []
    for shape in slide.shapes:
        if shape.has_text_frame:
            parts.append(shape.text_frame.text)
        if getattr(shape, "has_table", False) and shape.has_table:
            parts.extend(cell.text for row in shape.table.rows for cell in row.cells)
    return "\n".join(parts)


def _left_off_page(slide, spec: SlideSpec) -> list[str]:
    """Whole lines of the spec that no shape shows, lowest rank last."""
    shown = _shown_text(slide)
    wording = str(_layout_policy().get("moved_note") or "{text}")

    def rank(pair: tuple[int, str]) -> tuple[int, int]:
        return (spec.observation_meta.get(pair[1]) or {}).get("rank", 100 + pair[0]), pair[0]

    lines = []
    for _index, line in sorted(enumerate(spec.observations), key=rank):
        label = (spec.observation_meta.get(line) or {}).get("label")
        if _bare(line) and _bare(line) not in shown:
            lines.append(f"{label}: {_bare(line)}" if label else _bare(line))
    lines += [note for note in spec.footnotes if note.strip() and note not in shown]
    if spec.layout == "adj_detail" and spec.adj_body and spec.adj_body not in shown:
        lines.append(spec.adj_body)
    lines += [f"{tile.label}: {tile.value}" for tile in spec.kpis[6:]]
    footer = [spec.source or "", *spec.method_footer]
    lines += [part for part in footer if part.strip() and part.rstrip(".") not in shown]
    return [wording.replace("{text}", line) for line in dict.fromkeys(lines)]


def write_fdd_presentation(
    path: Path | str,
    slides: Sequence[SlideSpec],
    *,
    chrome: PptxChrome | None = None,
) -> Path:
    """Render typed SlideSpec layouts to a widescreen PPTX."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    prs = Presentation()
    prs.slide_width = SLIDE_W
    prs.slide_height = SLIDE_H
    chrome = chrome or PptxChrome()
    if not slides:
        render_slide(
            prs,
            SlideSpec(
                slide_id="empty",
                layout="cover",
                deal_name=chrome.project_label,
                engagement="Financial due diligence",
                basis_line="No slides in report_spec.",
            ),
            chrome,
        )
    else:
        from agetic_cdd_api.services_method_rules import place_fdd_slides

        for spec in place_fdd_slides(slides):
            render_slide(prs, spec, chrome)
    _resolve_rendered_slide_links(prs)
    prs.save(str(out))
    return out


def _resolve_rendered_slide_links(prs: Presentation) -> None:
    """Bind remaining slide tokens to the finished slide order."""
    import re

    pages = {
        str(slide._element.cSld.get("name") or ""): str(index)
        for index, slide in enumerate(prs.slides, start=1)
    }
    token = re.compile(r"\{\{slide:([A-Za-z0-9_.-]+)\}\}")

    def resolve(text: str) -> str:
        return token.sub(lambda match: f"slide {pages[match.group(1)]}" if match.group(1) in pages else match.group(0), text)

    for slide in prs.slides:
        for shape in slide.shapes:
            if not getattr(shape, "has_text_frame", False):
                continue
            for paragraph in shape.text_frame.paragraphs:
                for run in paragraph.runs:
                    if "{{slide:" in (run.text or ""):
                        run.text = resolve(run.text)
        if slide.has_notes_slide:
            notes = slide.notes_slide.notes_text_frame
            if notes is not None and "{{slide:" in (notes.text or ""):
                notes.text = resolve(notes.text)


def stub_pages_to_slides(
    pages: Sequence[StubRenderPage],
    *,
    chrome: PptxChrome | None = None,
    company: str = "",
) -> list[SlideSpec]:
    """Transitional adapter: legacy stub pages → chrome SlideSpecs (Phase B shell)."""
    chrome = chrome or PptxChrome()
    slides: list[SlideSpec] = []
    for i, page in enumerate(pages, start=1):
        title = (page.title or "").strip()
        body_lines = [ln.strip() for ln in (page.body or "").splitlines() if ln.strip()]
        lower = title.lower()
        if page.kind == "cover" or i == 1:
            entity = company or title.replace("FDD —", "").replace("FDD -", "").strip()
            slides.append(
                SlideSpec(
                    slide_id=f"cover_{i}",
                    layout="cover",
                    chapter="cover",
                    deal_name=chrome.project_label,
                    engagement="Financial due diligence",
                    entity_line=entity,
                    basis_line=chrome.basis_short,
                    page_no=i,
                )
            )
            continue
        if "agenda" in lower or "content" in lower:
            entries: list[TocEntry] = []
            for idx, line in enumerate(body_lines, start=1):
                clean = line.lstrip("•-* ").strip()
                if not clean:
                    continue
                entries.append(
                    TocEntry(number=f"{idx:02d}", title=clean, page=str(i + idx))
                )
            slides.append(
                SlideSpec(
                    slide_id=f"toc_{i}",
                    layout="toc",
                    chapter="contents",
                    banner="CONTENTS",
                    headline="Contents",
                    toc_entries=entries,
                    page_no=i,
                )
            )
            continue
        headline = body_lines[0] if body_lines else title
        observations = body_lines[1:] if len(body_lines) > 1 else list(body_lines)
        slides.append(
            SlideSpec(
                slide_id=f"slide_{i}",
                layout="section_table_obs",
                chapter="es",
                banner=title.upper() or "FDD",
                headline=headline,
                table=SlideTable(
                    title="Key figures",
                    headers=["Metric", "Value"],
                    rows=[],
                ),
                observations=observations,
                source="Monthly management accounts for this run.",
                evidence_tier="B",
                page_no=i,
                figure_ids=[page.exhibit_id] if page.exhibit_id else [],
            )
        )
    return slides


def build_phase_b_fixture_slides(*, chrome: PptxChrome | None = None) -> list[SlideSpec]:
    """Hand-built ~8-slide fixture exercising every chrome layout contract."""
    chrome = chrome or PptxChrome(project_label="Project Crew")
    return [
        SlideSpec(
            slide_id="fix_cover",
            layout="cover",
            chapter="cover",
            deal_name="Project Crew",
            engagement="Financial due diligence",
            entity_line="Target entity — Series B",
            basis_line="Basis: unaudited monthly management accounts. Draft for discussion.",
            date_line="23 October 2026",
            page_no=1,
        ),
        SlideSpec(
            slide_id="fix_toc",
            layout="toc",
            chapter="contents",
            banner="CONTENTS",
            headline="Contents",
            toc_entries=[
                TocEntry(number="01", title="Introduction", page="3"),
                TocEntry(number="02", title="Executive summary", page="4"),
                TocEntry(number="03", title="Transaction and business", page="8"),
                TocEntry(number="04", title="Quality of earnings", page="10"),
                TocEntry(number="05", title="Trading", page="16"),
                TocEntry(number="06", title="Cash flow", page="20"),
                TocEntry(number="07", title="Balance sheet, debt and leases", page="22"),
                TocEntry(number="08", title="Deal considerations", page="27"),
                TocEntry(number="09", title="Appendices", page="30"),
            ],
            page_no=2,
        ),
        SlideSpec(
            slide_id="fix_kpi",
            layout="kpi_strip",
            chapter="es",
            banner="EXECUTIVE SUMMARY",
            headline="Diligence EBITDA is $561k in FY25 and $502k for LTM Jul-26, half of FY24",
            kpis=[
                KpiTile(label="Revenue, LTM Jul-26", value="$13.6m", detail="FY25 growth 13.0%"),
                KpiTile(label="Diligence EBITDA, FY25", value="$561k", detail="Margin 4.2%"),
                KpiTile(label="Diligence EBITDA, LTM", value="$502k", detail="Margin 3.7%"),
                KpiTile(label="DC contract share, FY25", value="22.9%", detail="One-year firm term"),
                KpiTile(label="Cash, Jul-26", value="$2.33m", detail="Down since Dec-22"),
                KpiTile(label="Accrued Series A dividends", value="$407k", detail="Proposed debt-like"),
            ],
            table=SlideTable(
                title="Key figures ($k)",
                headers=["Metric", "FY24", "FY25"],
                rows=[
                    ["Revenue", "11,741", "13,282"],
                    ["Diligence EBITDA", "1,115", "561"],
                    ["EBITDA margin %", "9.5", "4.2"],
                ],
            ),
            observations=[
                "Earnings halved in FY25 as SG&A rose faster than revenue.",
                "Growth is concentrated in municipal / DC contract revenue.",
                "Cash funded dividends and debt service.",
            ],
            source="Monthly management accounts; Investor Workbook; Diligence analysis",
            evidence_tier="B",
            page_no=4,
        ),
        SlideSpec(
            slide_id="fix_findings",
            layout="findings_rank",
            chapter="es",
            banner="EXECUTIVE SUMMARY",
            headline="Ten findings ranked — earnings compression and contract concentration lead",
            findings=[
                FindingRankRow(rank="1", severity="High", title="EBITDA halved in FY25", detail="SG&A step-up"),
                FindingRankRow(rank="2", severity="High", title="DC contract concentration", detail="22.9% of revenue"),
                FindingRankRow(rank="3", severity="Moderate", title="Dividend arrears debt-like", detail="$407k"),
            ],
            source="Diligence analysis",
            evidence_tier="A/B/C",
            page_no=5,
        ),
        SlideSpec(
            slide_id="fix_qoe",
            layout="section_table_obs",
            chapter="qoe",
            banner="QUALITY OF EARNINGS",
            headline="Diligence EBITDA is $561k for FY25 after reversing management's bad-debt add-back",
            table=SlideTable(
                title="Quality of earnings summary ($k)",
                headers=["Bridge step", "FY25"],
                rows=[
                    ["Reported / management EBITDA", "572"],
                    ["Bad debt add-back reversed", "(11)"],
                    ["Diligence EBITDA", "561"],
                ],
            ),
            observations=[
                "One change to management's figure: bad debt stays a recurring cost.",
                "Tier B throughout from unaudited management accounts.",
            ],
            footnotes=[
                "Evidence for every row is tier B; nil rows are proposed for validation.",
                "Totals are computed from unrounded figures and may not add due to rounding.",
            ],
            source="Monthly management accounts; Diligence analysis",
            evidence_tier="B",
            page_no=10,
        ),
        SlideSpec(
            slide_id="fix_chart",
            layout="section_chart_obs",
            chapter="trading",
            banner="TRADING",
            headline="Municipal is 35.7% of FY25 revenue; the DC contract alone is 22.9%",
            chart_title="Revenue by stream ($k)",
            observations=[
                "Municipal revenue rose with DC contract billings.",
                "Commercial grew but active accounts fell.",
            ],
            source="Monthly P&L; Investor Workbook; Diligence analysis",
            evidence_tier="B/C",
            page_no=17,
        ),
        SlideSpec(
            slide_id="fix_adj",
            layout="adj_detail",
            chapter="qoe",
            banner="QUALITY OF EARNINGS",
            headline="ADJ-01 and ADJ-02: bad debt stays a cost; other revenue stays in, pending nature",
            adj_id="ADJ-01 / ADJ-02",
            adj_body=(
                "ADJ-01 Bad debt ($11k) — treat as recurring operating cost; reverse "
                "management add-back.\n\n"
                "ADJ-02 Other revenue ($143k) — retain in diligence EBITDA pending "
                "nature; show as downside sensitivity only."
            ),
            observations=[
                "No bridge movement beyond ADJ-01.",
                "Sensitivities remain grey / tier C.",
            ],
            source="Diligence analysis",
            evidence_tier="B/C",
            page_no=13,
        ),
        SlideSpec(
            slide_id="fix_requests",
            layout="request_table",
            chapter="deal",
            banner="DEAL CONSIDERATIONS",
            headline="Information requests — high-priority items led by audited accounts and DC contract",
            table=SlideTable(
                title="Information requests",
                headers=["ID", "Priority", "Request"],
                rows=[
                    ["R01", "High", "Audited or reviewed financial statements"],
                    ["R03", "High", "Series A charter / dividend terms"],
                    ["R05", "High", "Schedule of all leases and site agreements"],
                ],
            ),
            source="Diligence analysis",
            evidence_tier="A/B",
            page_no=28,
        ),
        SlideSpec(
            slide_id="fix_ledger",
            layout="ledger_table",
            chapter="appendix",
            banner="APPENDICES",
            headline="Claims ledger: agent claims tested against the databook",
            table=SlideTable(
                title="Claims ledger",
                headers=["Claim", "Metric", "Period", "Result"],
                rows=[
                    ["cl_001", "revenue", "FY2025", "contradicted"],
                    ["cl_002", "ebitda", "FY2025", "agrees"],
                ],
            ),
            source="Diligence analysis",
            page_no=30,
        ),
        SlideSpec(
            slide_id="fix_glossary",
            layout="glossary",
            chapter="appendix",
            banner="APPENDICES",
            headline="Glossary",
            table=SlideTable(
                title="Glossary",
                headers=["Term", "Definition"],
                rows=[
                    ["QoE", "Quality of earnings; normalisation of reported earnings"],
                    ["LTM", "Last twelve months"],
                    ["NWC", "Net working capital"],
                ],
            ),
            source="Diligence analysis",
            page_no=37,
        ),
    ]


def slide_chrome_inventory(path: Path | str) -> list[dict[str, Any]]:
    """Test helper: extract key chrome strings from a rendered PPTX."""
    prs = Presentation(str(path))
    out: list[dict[str, Any]] = []
    for i, slide in enumerate(prs.slides, start=1):
        texts: list[str] = []
        tables = 0
        for shape in slide.shapes:
            if shape.has_table:
                tables += 1
            if shape.has_text_frame:
                for p in shape.text_frame.paragraphs:
                    t = (p.text or "").strip()
                    if t:
                        texts.append(t)
        blob = "\n".join(texts)
        out.append(
            {
                "page": i,
                "tables": tables,
                "has_observations": "Observations" in blob,
                "has_source": "Source:" in blob or "Source :" in blob,
                "has_evidence": "Evidence" in blob,
                "texts": texts[:12],
            }
        )
    return out
