"""Text-fit estimation with real font metrics (Carlito == Calibri, Liberation Sans == Arial).

Used by both deck renderers to (a) choose the largest font size between the preferred and the
minimum readable size that fits a box, and (b) decide which paragraphs move to the slide notes
instead of shrinking text below the readable minimum. Nothing here cuts a string.
"""
from __future__ import annotations

import functools
import os

from PIL import ImageFont

_STYLES = ((False, False), (True, False), (False, True), (True, True))
_OFFICE = "/Applications/Microsoft PowerPoint.app/Contents/Resources/DFonts/"
_MAC = "/System/Library/Fonts/Supplemental/"
_LINUX = "/usr/share/fonts/truetype/"
_WINDOWS = "C:/Windows/Fonts/"


def _files(*templates: tuple[str, tuple[str, str, str, str]]) -> dict:
    """Candidate files per (bold, italic), in order of preference."""
    return {style: [stem + names[i] for stem, names in templates] for i, style in enumerate(_STYLES)}


_CARLITO = (_LINUX + "crosextra/Carlito-", ("Regular.ttf", "Bold.ttf", "Italic.ttf", "BoldItalic.ttf"))
_CALIBRI_MAC = (_OFFICE + "Calibri", (".ttf", "b.ttf", "i.ttf", "z.ttf"))
_CALIBRI_WIN = (_WINDOWS + "calibri", (".ttf", "b.ttf", "i.ttf", "z.ttf"))
_LIBERATION = (_LINUX + "liberation/LiberationSans-", ("Regular.ttf", "Bold.ttf", "Italic.ttf", "BoldItalic.ttf"))
_ARIAL_MAC = (_MAC + "Arial", (".ttf", " Bold.ttf", " Italic.ttf", " Bold Italic.ttf"))
_ARIAL_WIN = (_WINDOWS + "arial", (".ttf", "bd.ttf", "i.ttf", "bi.ttf"))

# Arial is wider than Calibri, so it is a safe stand-in for it and never the reverse.
FONT_FILES = {
    "calibri": _files(_CARLITO, _CALIBRI_MAC, _CALIBRI_WIN, _LIBERATION, _ARIAL_MAC, _ARIAL_WIN),
    "arial": _files(_LIBERATION, _ARIAL_MAC, _ARIAL_WIN),
}
LINE_SPACING = 1.2
# Average glyph width as a share of the font size, used when no font file is installed.
_ESTIMATE = {False: 0.55, True: 0.60}
_WIDTH_SAFETY = 0.97


@functools.lru_cache(maxsize=512)
def _font(size_pt: float, bold=False, italic=False, family="calibri"):
    for path in FONT_FILES[family][(bold, italic)]:
        if os.path.exists(path):
            # 1 pt == 1 px at 72 dpi; scale by 4 for sub-pixel accuracy
            return ImageFont.truetype(path, int(round(size_pt * 4)))
    return None


def text_width_pt(text, size_pt, bold=False, italic=False, family="calibri"):
    f = _font(size_pt, bold, italic, family)
    if f is None:
        return len(text) * size_pt * _ESTIMATE[bool(bold)]
    return f.getlength(text) / 4.0


def wrap_lines(text, width_pt, size_pt, bold=False, italic=False, family="calibri"):
    lines = 0
    for para in str(text).split("\n"):
        words = para.split()
        if not words:
            lines += 1
            continue
        cur = ""
        n = 1
        for w in words:
            trial = (cur + " " + w).strip()
            if text_width_pt(trial, size_pt, bold, italic, family) <= width_pt:
                cur = trial
            else:
                if cur:
                    n += 1
                cur = w
                # a single word longer than the line wraps by characters
                while text_width_pt(cur, size_pt, bold, italic, family) > width_pt and len(cur) > 1:
                    n += 1
                    cur = cur[max(int(len(cur) * width_pt / max(text_width_pt(cur, size_pt, bold, italic, family), 1)), 1):]
        lines += n
    return lines


def block_height_pt(paragraphs, width_pt, size_pt, space_after_pt=4, indent_pt=0.0, family="calibri"):
    """paragraphs: list of (text, bold) tuples."""
    h = 0.0
    width = (width_pt - indent_pt) * _WIDTH_SAFETY
    for text, bold in paragraphs:
        n = wrap_lines(text, width, size_pt, bold, family=family)
        h += n * size_pt * LINE_SPACING + space_after_pt
    return h


def fit_size(paragraphs, box_w_pt, box_h_pt, pref_pt, min_pt, space_after_pt=4, indent_pt=0.0, step=0.5,
             family="calibri"):
    """Largest size in [min_pt, pref_pt] that fits; returns (size, fits, needed_height_at_min)."""
    s = pref_pt
    while s >= min_pt - 1e-6:
        if block_height_pt(paragraphs, box_w_pt, s, space_after_pt, indent_pt, family) <= box_h_pt:
            return s, True, None
        s -= step
    return min_pt, False, block_height_pt(paragraphs, box_w_pt, min_pt, space_after_pt, indent_pt, family)


def paragraph_text(item) -> str:
    label = str(item.get("label") or "")
    return f"{label}: {item['text']}" if label else str(item["text"])


def fit_paragraphs(items, box_w_pt, box_h_pt, pref_pt, min_pt, *, space_after_pt=4, indent_pt=0.0,
                   max_items=6, family="calibri"):
    """Which paragraphs stay on the page and which move to the notes. No text is ever shortened.

    ``items`` are dicts with ``text`` and optionally ``label``, ``rank`` (lower matters more;
    position by default) and ``pin`` (never moved). Returns ``(size, kept, moved)``: ``kept`` in
    the order given, ``moved`` in rank order.
    """
    kept = list(range(len(items)))
    moved: list[int] = []

    def rank(i):
        value = items[i].get("rank")
        return (i if value is None else value, i)

    def drop_lowest() -> bool:
        loose = [i for i in kept if not items[i].get("pin")]
        if not loose:
            return False
        worst = max(loose, key=rank)
        kept.remove(worst)
        moved.append(worst)
        return True

    while len(kept) > max_items and drop_lowest():
        pass
    while True:
        paragraphs = [(paragraph_text(items[i]), False) for i in kept]
        size, ok, _ = fit_size(paragraphs, box_w_pt, box_h_pt, pref_pt, min_pt, space_after_pt,
                               indent_pt, family=family)
        if ok or not drop_lowest():
            break
    return size, [items[i] for i in kept], [items[i] for i in sorted(moved, key=rank)]
