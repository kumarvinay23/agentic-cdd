"""Statement readers.

`read_statement_grid` and the helpers it uses are copied from the reference
implementation. Excel and PDF tables both call that function. A line is the
chosen value. A spreadsheet error is held, with the source cell, and is not
stored as zero.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import re
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

from agetic_cdd_api.services_fact_repository import Fact, get_fact, save_fact
from agetic_cdd_api.services_ontology import Ontology, load_ontology, norm

_BS_STATEMENT_TOTALS = {
    "fin.bs.current_assets",
    "fin.bs.non_current_assets",
    "fin.bs.total_assets",
    "fin.bs.current_liabilities",
    "fin.bs.non_current_liabilities",
    "fin.bs.total_liabilities",
    "fin.bs.equity",
    "fin.bs.total_liabilities_and_equity",
}


def _bs_statement_total(concept_id: str, label: str, concept_class: str | None) -> bool:
    """True for a balance-sheet total that ends a section, not a component subtotal."""
    if concept_id in _BS_STATEMENT_TOTALS:
        return True
    return concept_class == "subtotal" and norm(label).startswith("total ")


def _percent_label(label) -> bool:
    text = str(label or "")
    lowered = text.lower()
    return "%" in text or "margin" in lowered or lowered.strip().startswith("% of ")


def _ebitda_view(label) -> str:
    text = str(label or "").lower()
    if "diligence" in text:
        return "DILIGENCE"
    if "pro forma" in text or "proforma" in text or "pro-forma" in text:
        return "PRO_FORMA"
    # A bridge step that mentions reported EBITDA is not the reported total.
    if text.strip().startswith(("+", "-", "add", "less")):
        return "MANAGEMENT"
    if "reported" in text:
        return "REPORTED"
    return "MANAGEMENT"


def _adjustment_view(label) -> str:
    """Stamp the EBITDA view a printed adjustment belongs to."""
    text = str(label or "").lower()
    if "diligence" in text:
        return "DILIGENCE"
    if "pro forma" in text or "proforma" in text or "pro-forma" in text:
        return "PRO_FORMA"
    if "management" in text:
        return "MANAGEMENT"
    return "MANAGEMENT"


def fiscal_year(d, fye_month: int) -> int:
    """Fiscal years are named by the calendar year in which they end."""
    return d.year if d.month <= fye_month else d.year + 1

def parse_year_header(v):
    """2025, 'FY25', 'FY2025', '2025A', '2026P' -> 2025/2026. Anything else -> None."""
    if isinstance(v, (int, float)) and not isinstance(v, bool) and 1990 <= v <= 2100 and float(v).is_integer(): return int(v)
    if isinstance(v, str):
        m = re.fullmatch(r"\s*(?:fy\s*'?)?(\d{2}|\d{4})\s*(?:fy)?\s*(?:a|act|actual|ytd|p|f|e|plan|forecast|budget|proj(?:ection)?)?\s*", v.lower())
        if m: y = int(m.group(1)); return y + 2000 if y < 100 else (y if 1990 <= y <= 2100 else None)
    return None

MONTH_END = lambda d: (d.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
MONTHS = {m: i for i, ms in enumerate([("jan", "january"), ("feb", "february"), ("mar", "march"), ("apr", "april"), ("may",), ("jun", "june"),
                                       ("jul", "july"), ("aug", "august"), ("sep", "sept", "september"), ("oct", "october"), ("nov", "november"), ("dec", "december")], 1) for m in ms}
dkey = lambda d: tuple(sorted(d.items()))

@dataclass
class SourceLocation:
    location_id: str; doc_id: str; sheet_or_page: str; cell_range: str; row_label_as_read: str; column_label_as_read: str
    value_as_read: str; extraction_method: str; transform_steps: list = field(default_factory=list)
    # Fix 7 — page-normalized PDF/OCR box [x0, y0, x1, y1] in 0..1 when known.
    bbox: list[float] | None = None

def _loc(locs, doc_id, sheet, rng, rowlab, collab, val, steps=None, method="STATEMENT_READER", bbox=None):
    lid = "loc-" + uuid.uuid4().hex[:10]
    locs[lid] = SourceLocation(
        lid, doc_id, sheet, rng, str(rowlab), str(collab), str(val), method, list(steps or []),
        bbox=list(bbox) if bbox else None,
    )
    return lid

# ------------------------------------------------------------------ READ 1: row kind from the formula
def strip_round(f: str) -> str:
    f = f.strip().upper()
    while True:
        m = re.fullmatch(r"=\s*ROUND\((.*),\s*-?\d+\s*\)", f)
        if not m: return f
        f = "=" + m.group(1)

def row_kind(formula) -> str:
    """LINE: typed value, or a link to another sheet. SUM / ARITH: subtotal over rows of this sheet. RATIO: a division."""
    if not isinstance(formula, str) or not formula.startswith("="): return "LINE"
    f = strip_round(formula)
    if "!" in f: return "LINE"
    if re.search(r"[A-Z]{1,3}\$?\d+\s*/", f): return "RATIO"
    if re.fullmatch(r"=SUM\(\$?[A-Z]{1,3}\$?\d+:\$?[A-Z]{1,3}\$?\d+\)", f): return "SUM"
    if len(re.findall(r"SUM\([^)]*\)|[A-Z]{1,3}\$?\d+", f)) >= 2 and re.search(r"[-+]", f): return "ARITH"   # two or more operands combined
    return "LINE"

def sum_range(formula):
    m = re.fullmatch(r"=SUM\(\$?[A-Z]{1,3}\$?(\d+):\$?[A-Z]{1,3}\$?(\d+)\)", strip_round(formula or "")) if isinstance(formula, str) else None
    return (int(m.group(1)), int(m.group(2))) if m else None

def first_ref_row(formula):
    m = re.search(r"(?<![A-Z!])[A-Z]{1,3}\$?(\d+)", strip_round(formula)[1:]) if isinstance(formula, str) else None
    return int(m.group(1)) if m else None

# ------------------------------------------------------------------ READ 2: statement grid reader (labels x months)
def detect_units(ws, onto: Ontology):
    """Scale and currency stated in the sheet's title rows ("GBP'000", "$m"). Proposals only: the deal profile confirms them."""
    text = " ".join(str(c.value) for r in ws.iter_rows(max_row=6) for c in r if isinstance(c.value, str))
    return detect_units_text(text, onto)


def detect_units_text(text: str, onto: Ontology):
    """Scale and currency stated in a block of source text."""
    lowered = str(text or "").lower()
    scale = next((int(k) for k, ms in sorted(onto.scale_markers.items(), key=lambda x: -int(x[0])) if any(m in lowered for m in ms)), 1)
    cur = next((v for k, v in onto.currency_symbols.items() if k in lowered), None)
    return scale, cur

def _col(cell) -> str | None:
    """Column letter for a real cell. Merged fill cells have none."""
    return getattr(cell, "column_letter", None)


def _col_index(letter: str) -> int:
    index = 0
    for char in letter:
        index = index * 26 + ord(char) - 64
    return index


def _column_scopes(rows, header_index, month_cols, onto) -> dict[str, dict[str, Any]]:
    """Map repeated statement columns to the banner above or below the date header.

    A consolidated banner stays the deal total. Other banners become legal entities.
    Percent and year-over-year banners are not amounts.
    """
    if header_index is None or not month_cols:
        return {}
    consolidated_words = onto.roles.get("consolidated_scope") or ["consolidated"]
    skip_words = onto.roles.get("non_amount_column") or ["%", "year-over-year"]
    partial_words = onto.roles.get("partial_scope") or ["ttm only"]
    window = rows[max(0, header_index - 3): header_index + 4]
    banner_row = None
    for row in window:
        labels = []
        for cell in row:
            letter = _col(cell)
            value = getattr(cell, "value", None)
            if not letter or not isinstance(value, str) or not value.strip():
                continue
            labels.append((letter, value.strip()))
        texts = [norm(label) for _, label in labels]
        if any(any(word in text for word in consolidated_words) for text in texts) and len(labels) >= 2:
            banner_row = labels
            break
    if not banner_row:
        return {}
    starts = sorted(((_col_index(letter), letter, label) for letter, label in banner_row), key=lambda item: item[0])
    scopes: dict[str, dict[str, Any]] = {}
    for col in month_cols:
        col_index = _col_index(col)
        chosen = None
        for start, _letter, label in starts:
            if start <= col_index:
                chosen = label
            else:
                break
        if not chosen:
            continue
        text = norm(chosen)
        partial = any(word in text for word in partial_words)
        scopes[col] = {
            "label": chosen,
            "consolidated": (not partial) and any(word in text for word in consolidated_words),
            "skip": any(word in text or word in chosen.lower() for word in skip_words),
        }
    return scopes


def _scoped_dimensions(base, col, scopes, concept) -> dict[str, Any] | None:
    dims = dict(base or {})
    scope = scopes.get(col)
    if not scope:
        return dims
    if scope.get("skip"):
        return None
    if scope.get("consolidated"):
        return dims
    allowed = concept.get("dimensions_allowed") or []
    if "legal_entity" not in allowed:
        return None
    dims["legal_entity"] = scope["label"]
    return dims


def read_statement_grid(
    ws_v,
    ws_f,
    doc_id,
    onto: Ontology,
    currency,
    scale,
    locs,
    fye_month=12,
    basis: str = "ACTUAL",
    statement: str | None = None,
    as_of=None,
):
    """Returns statement, facts, mapping log, R-SRC-01 checks and row items. ws_v holds cached values, ws_f the formulas.
    scale=None means: use the scale the sheet states (default 1).
    Currency: sheet symbol wins when present; otherwise the deal reporting currency is used and flagged assumed.
    """
    if is_non_statement_sheet(getattr(ws_v, "title", None)):
        return None, [], [], [], []
    rows = list(ws_v.iter_rows())
    sheet_scale, sheet_currency = detect_units(ws_v, onto)
    if scale is None or int(scale or 1) == 1:
        scale = sheet_scale or 1
    currency_source = "sheet" if sheet_currency else ("assumed" if currency else "")
    effective_currency = sheet_currency or currency or None
    fact_basis = basis_for_sheet(getattr(ws_v, "title", None), basis if basis in _PLAN_BASIS or basis == "ACTUAL" else "ACTUAL")
    months, annual = [], []
    header_index = None
    monthly_series = False
    header_labels: dict[str, str] = {}
    # A title row can repeat a few year-end dates. The statement header is the
    # row with the most date columns, which is the monthly series when both exist.
    best_header = None
    for index, r in enumerate(rows[:12]):
        ds = [(_col(c), _as_datetime(c.value)) for c in r if _col(c) and _full_date(c.value)]
        if len(ds) >= 6 and (best_header is None or len(ds) > len(best_header[1])):
            best_header = (index, ds, r)
    if best_header:
        header_index, ds, r = best_header
        months = [(col, MONTH_END(v.date())) for col, v in ds]
        annual = [(_col(c), parse_year_header(c.value)) for c in r if _col(c) and parse_year_header(c.value)]
        monthly_series = True
        header_labels = {col: str(getattr(cell, "value", "") or "") for cell in r if (col := _col(cell))}
    if not months:
        for index, r in enumerate(rows[:12]):
            years = [(_col(c), parse_year_header(c.value)) for c in r if _col(c) and parse_year_header(c.value)]
            if len(years) >= 2:
                months = [(col, MONTH_END(dt.date(year, fye_month, 1))) for col, year in years]
                annual = []
                header_index = index
                header_labels = {col: str(year) for col, year in years}
                break
    if not months:
        for index, r in enumerate(rows[:12]):
            ds = [(_col(c), _as_datetime(c.value)) for c in r if _col(c) and _full_date(c.value)]
            if ds:
                months = [(col, MONTH_END(v.date())) for col, v in ds]
                annual = []
                header_index = index
                header_labels = {col: str(v.date()) for col, v in ds}
                break
    if not months:
        for index, r in enumerate(rows[:12]):
            ds = [(_col(c), _as_datetime(c.value)) for c in r if _col(c) and _as_datetime(c.value)]
            if ds:
                months = [(col, MONTH_END(v.date())) for col, v in ds]
                annual = []
                header_index = index
                header_labels = {col: str(v.date()) for col, v in ds}
                break
    if not months:
        for index, r in enumerate(rows[:12]):
            years = [(_col(c), parse_year_header(c.value)) for c in r if _col(c) and parse_year_header(c.value)]
            if years:
                months = [(col, MONTH_END(dt.date(year, fye_month, 1))) for col, year in years]
                annual = []
                header_index = index
                header_labels = {col: str(year) for col, year in years}
                break
    if not months: return None, [], [], [], []
    months = _retarget_period_columns(rows, header_index, months)
    snapshot_columns = (not monthly_series) or _annual_snapshot_columns(months, fye_month)
    mcols = {col for col, _ in months} | {col for col, _ in annual}
    scopes = _column_scopes(rows, header_index, mcols, onto)
    sheet_basis = _basis_from_banner(rows, header_index, fact_basis)
    cutoff = as_of
    if isinstance(cutoff, str):
        try:
            cutoff = dt.date.fromisoformat(cutoff[:10])
        except ValueError:
            cutoff = None
    plan_grid = (not monthly_series) and cutoff is not None and any(mend > cutoff for _col, mend in months)
    labelled = []
    for r in rows:
        lab = next((c.value for c in r[:4] if _col(c) and _col(c) not in mcols and isinstance(c.value, str) and c.value.strip()), None)
        if lab: labelled.append((r, lab.strip()))
    stmt = statement or onto.detect_statement([l for _, l in labelled])
    if not stmt: return None, [], [], [], []

    # ---- pass 0: row kinds
    items = []
    for r, lab in labelled:
        rn = r[0].row
        cells = {_col(c): c.value for c in r if _col(c)}
        vals = [cells.get(col) for col, _ in months]
        has = any(
            ((isinstance(v, (int, float)) and not isinstance(v, bool) and parse_year_header(v) is None) or (isinstance(v, str) and v.startswith("#")))
            for v in vals
        )
        kinds = Counter(row_kind(ws_f[f"{col}{rn}"].value) for col, _ in months if cells.get(col) is not None)
        kind = kinds.most_common(1)[0][0] if has and kinds else "HEADER"
        formula = next((ws_f[f"{col}{rn}"].value for col, _ in months if cells.get(col) is not None), None)
        # O2: phrase-anywhere match — labels ending in "check" must be CHECK, never SELECTED.
        from agetic_cdd_api.services_ontology import has_phrase
        if has and any(has_phrase(norm(lab), w) for w in onto.roles["check"]): kind = "CHECK"
        if has and kind == "LINE" and lab.endswith(":") and not any(v for v in vals if isinstance(v, (int, float))): kind = "GROUP"
        items.append(dict(rn=rn, lab=lab, cells=cells, kind=kind, formula=formula, doc_id=doc_id, sheet=ws_v.title))

    # ---- pass 1: sections and mapping
    top = sec = grp = None; sec_open = False; sec_first = None; sec_anchor = grp_anchor = None; sec_cls = None
    for i, it in enumerate(items):
        k, lab = it["kind"], it["lab"]
        it.update(cid=None, dims={}, how=None, conf=0.0, alt=None, cls=None, path=[x for x in (top, sec, grp) if x], sec_key=(top, sec) if sec_open else None)
        if k == "HEADER":
            if _percent_label(lab):
                it["role"] = "NOTE"
                continue
            nxt = items[i + 1]["kind"] if i + 1 < len(items) else None
            if nxt == "HEADER" and not sec_open:
                top, sec, grp, sec_open, sec_anchor, grp_anchor, sec_cls = lab, None, None, False, None, None, None; it["role"] = "TOP"
            elif sec_open and sec_first is not None and not (onto.section_class(stmt, lab) not in (None, sec_cls)) and not (
                    onto.candidates(lab, (stmt,), "SUM") and (not sec_anchor or onto.candidates(lab, (stmt,), "SUM")[0][0] not in onto.composition(sec_anchor))):
                # a header inside an open section that names nothing outside it is a group within the section
                grp = lab; c = onto.candidates(lab, (stmt,), "SUM"); grp_anchor = c[0][0] if c else None; it["role"] = "GROUP"
            else:
                sec, grp, sec_open, sec_first, grp_anchor = lab, None, True, None, None
                sec_cls = onto.section_class(stmt, lab)
                c = onto.candidates(lab, (stmt,), "SUM")
                sec_anchor = onto.class_anchor.get(sec_cls) if sec_cls else (c[0][0] if c else None)
                it["role"] = "SECTION"
            it["cls"] = sec_cls; continue
        if k == "GROUP":
            grp = lab; c = onto.candidates(lab, (stmt,), "SUM"); grp_anchor = c[0][0] if c else None; it["role"] = "GROUP"; continue
        if k == "CHECK": it["role"] = "CHECK"; continue
        if k in ("SUM", "ARITH"):
            c = onto.candidates(lab, (stmt,), k)
            if c: it.update(cid=c[0][0], how=c[0][2], conf=c[0][1])
            elif sec_open and sec_anchor and norm(lab).startswith("total"): it.update(cid=sec_anchor, how="SECTION_TOTAL", conf=0.7)
            rng = sum_range(it["formula"])
            it["range"] = rng
            if sec_anchor and it["cid"]:
                closes = it["cid"] == sec_anchor or it["cid"] not in onto.composition(sec_anchor)
            elif sec_anchor:
                closes = False                                   # an unmapped intermediate subtotal ("cash generated from operations")
            else:
                closes = k == "ARITH" or bool(rng and sec_first is not None and rng[0] <= sec_first)
            if closes: sec_open, grp, grp_anchor = False, None, None
            else: grp, grp_anchor = None, None
            it["cls"] = sec_cls if (sec_open and sec_cls) else (onto.default_class(it["cid"]) if it["cid"] else None)
            if it.get("cid") == "fin.pl.ebitda":
                it["dims"]["view"] = _ebitda_view(lab)
            if it.get("cid") == "qoe.adjustment_amount" and "view" not in it["dims"]:
                it["dims"]["view"] = _adjustment_view(lab)
            continue
        if k == "RATIO":
            c = onto.candidates(lab, ("DERIVED",), "LINE")
            if c: it.update(cid=c[0][0], how=c[0][2], conf=c[0][1])
            continue
        # LINE
        if sec_open and sec_first is None: sec_first = it["rn"]
        c = onto.candidates(lab, (stmt,), "LINE")
        if stmt in ("PL", "CF") and sec_open and sec_anchor:
            comp_s, comp_g = onto.composition(sec_anchor), onto.composition(grp_anchor) if grp_anchor else set()
            by_src = [x for x in c if stmt == "CF" and onto.concepts[x[0]].get("section_by_source")]
            in_g = [x for x in c if x[0] in comp_g]; in_s = [x for x in c if x[0] in comp_s] + by_src
            pick = in_g[0] if in_g else (in_s[0] if in_s else None)
            revenue_line = stmt == "PL" and sec_anchor == "fin.pl.revenue" and "revenue" in norm(lab)
            if c and c[0][2] == "EXACT" and c[0][0] not in comp_s and c[0][0] != sec_anchor and not revenue_line:
                # A line that belongs to another section stays in the open section.
                # Only a later statement total closes the section.
                if onto.concepts[c[0][0]].get("concept_class") == "subtotal":
                    pick = c[0]
                    sec_open, grp, grp_anchor = False, None, None
            if pick:
                it.update(cid=pick[0], how=pick[2], conf=pick[1])
                if not in_g and grp_anchor: grp, grp_anchor = None, None          # a line that belongs elsewhere in the section ends the group
            else:
                outside = _concept_outside_section(onto, lab, stmt, comp_s, sec_anchor)
                if outside:
                    it.update(cid=outside[0], how=outside[2], conf=outside[1])
                else:
                    tgt = grp_anchor or onto.residual(sec_anchor) or sec_anchor
                    it.update(cid=tgt, how="GROUP_DEFAULT" if grp_anchor else "SECTION_DEFAULT", conf=0.5)
            if c and c[0][0] != it["cid"]: it["alt"] = dict(concept=c[0][0], method=c[0][2], reason="section precedence: the line sits inside a section that rolls into " + sec_anchor)
        elif c:
            it.update(cid=c[0][0], how=c[0][2], conf=c[0][1])
        elif stmt == "BS" and sec_open and sec_anchor and norm(lab).startswith("total"):
            it.update(cid=sec_anchor, how="SECTION_TOTAL", conf=0.7)
        if it.get("cid") and _percent_label(lab) and (onto.concepts.get(it["cid"]) or {}).get("unit_type") == "CURRENCY":
            it.update(cid=None, how=None, conf=0.0)
        if it.get("cid") == "fin.pl.revenue" and "deferred" in norm(lab):
            it.update(cid=None, how=None, conf=0.0)
        # A balance-sheet statement total closes the open section. A component
        # subtotal such as gross PPE stays inside the section.
        closes_section = False
        concept = onto.concepts.get(it.get("cid") or "") or {}
        if stmt == "BS" and it.get("cid") and sec_open and _bs_statement_total(it["cid"], lab, concept.get("concept_class")):
            in_section = bool(sec_anchor) and (
                it["cid"] == sec_anchor or it["cid"] in onto.composition(sec_anchor)
            )
            if not in_section:
                sec_open, grp, grp_anchor = False, None, None
            elif it["cid"] == sec_anchor:
                closes_section = True
        it["cls"] = sec_cls if (sec_open and sec_cls) else (onto.default_class(it["cid"]) if it["cid"] else None)
        if closes_section:
            sec_open, grp, grp_anchor = False, None, None
        twin = (onto.concepts[it["cid"]].get("class_twins") or {}).get(it["cls"]) if it["cid"] else None
        if twin:                                                 # the source's section decides current vs non-current
            it["alt"] = dict(concept=it["cid"], method=it["how"], reason=f"class twin: the line sits in a {it['cls']} section")
            it.update(cid=twin, how=(it["how"] or "") + "+CLASS_TWIN")
            if it["cid"] == "fin.pl.ebitda":
                it["dims"]["view"] = _ebitda_view(lab)
            if it["cid"] == "qoe.adjustment_amount" and "view" not in it["dims"]:
                it["dims"]["view"] = _adjustment_view(lab)

    # A cost-of-goods total printed immediately above gross profit is cost of sales,
    # even when the same words also name the product-cost line.
    if stmt == "PL" and any(it.get("cid") == "fin.pl.gross_profit" for it in items):
        for it in items:
            label = norm(it.get("lab") or "")
            if it.get("kind") in {"LINE", "SUM", "ARITH"} and label in {"total cost of goods sold", "total cogs", "cost of goods sold"}:
                it["cid"] = "fin.pl.cost_of_sales"
                it["how"] = (it.get("how") or "") + "+COGS_TOTAL"

    # A printed operating-expense total that sits under a D&A line includes D&A.
    for i, it in enumerate(items):
        if it.get("cid") != "fin.pl.opex":
            continue
        if not norm(it["lab"]).startswith("total"):
            continue
        window = []
        for prev in reversed(items[:i]):
            if prev["kind"] == "HEADER":
                break
            window.append(prev)
        if any(prev.get("cid") == "fin.pl.da" for prev in window):
            it["alt"] = dict(concept="fin.pl.opex", method=it.get("how"), reason="the printed total includes the D&A line in the same section")
            it.update(cid="fin.pl.opex_incl_da", how=(it.get("how") or "") + "+INCL_DA")

    # ---- pass 1b: contra context. A section holding a contra line (accumulated depreciation) states its other lines at cost,
    #      so lines mapped to the NET concept are re-pointed to the GROSS concept the contra reduces.
    for skey in {it["sec_key"] for it in items if it["sec_key"]}:
        sec_items = [it for it in items if it["sec_key"] == skey and it["kind"] == "LINE" and it["cid"]]
        for g in {onto.concepts[it["cid"]].get("contra_of") for it in sec_items} - {None}:
            nets = {k["target"] for k in onto.calcs if g in k["expr"] and " - " in k["expr"] and not k["expr"].startswith(("CLASSIFIED", "CHILDREN"))}
            for it in sec_items:
                if it["cid"] in nets:
                    it["alt"] = dict(concept=it["cid"], method=it["how"], reason="contra context: the section also holds the contra line, so this line is stated at cost")
                    it.update(cid=g, how=(it["how"] or "") + "+CONTRA_CONTEXT")

    # A printed total with no formula is still a total when sibling lines share its concept.
    by_concept = defaultdict(list)
    for it in items:
        if it["kind"] == "LINE" and it.get("cid"):
            by_concept[it["cid"]].append(it)
    for cid, rows_for_concept in by_concept.items():
        if len(rows_for_concept) < 2:
            continue
        concept_label = norm(onto.concepts[cid].get("label") or "")
        for it in rows_for_concept:
            label = norm(it["lab"])
            if label == concept_label or label.startswith("total ") or label.startswith("gross "):
                it["kind"] = "SUM"

    # ---- pass 2: several LINE rows on one concept become members of its split dimension
    by_c = defaultdict(list)
    for it in items:
        if it["cid"] and it["kind"] == "LINE": by_c[(it["cid"], dkey(it["dims"]))].append(it)
    for (cid, _), its in by_c.items():
        if len(its) > 1:
            dim = onto.concepts[cid].get("split_dimension", "line")
            for it in its: it["dims"][dim] = it["lab"]
    rowmap = {it["rn"]: it for it in items}
    for it in items:                                            # a ratio takes the view of its numerator row
        if it["kind"] == "RATIO" and it["cid"]:
            num = rowmap.get(first_ref_row(it["formula"]))
            if num and "view" in num["dims"] and "view" in onto.concepts[it["cid"]].get("dimensions_allowed", []): it["dims"]["view"] = num["dims"]["view"]

    # ---- pass 3: facts
    facts, log, checks = [], [], []
    for it in items:                                            # sign convention, decided per row from the row's own values
        it["flip"] = False
        if it["cid"] and it["kind"] in ("LINE", "SUM", "ARITH"):
            c = onto.concepts[it["cid"]]
            if not c.get("signed") and c["unit_type"] == "CURRENCY":
                nz = [v for col, _ in months for v in [it["cells"].get(col)] if isinstance(v, (int, float)) and not isinstance(v, bool) and v]
                it["flip"] = bool(nz) and sum(1 for v in nz if v < 0) > len(nz) / 2
    for it in items:
        k, cid = it["kind"], it["cid"]
        log.append(dict(statement=stmt, sheet=ws_v.title, row=it["rn"], label_as_read=it["lab"], label_path=it["path"], row_kind=k, role=it.get("role"),
                        concept_id=cid, dimensions=it["dims"], method=it["how"], confidence=round(it["conf"], 2), classification=it["cls"],
                        alternative=it["alt"], source_formula=it["formula"] if isinstance(it["formula"], str) else None))
        if not cid or k in ("HEADER", "GROUP", "CHECK"): continue
        if header_index is not None and it["rn"] == header_index + 1: continue
        c = onto.concepts[cid]
        status, reason = ("SELECTED", None) if k == "LINE" else ("COMPARATIVE", "SOURCE_SUBTOTAL" if k in ("SUM", "ARITH") else "COMPUTED_IN_CODE")
        inst = c["period_nature"] == "instant"
        it["facts"] = {}
        for col, mend in months:
            v = it["cells"].get(col)
            if v is None: continue
            dims = _scoped_dimensions(it["dims"], col, scopes, c)
            if dims is None: continue
            row_currency = effective_currency if c["unit_type"] == "CURRENCY" else None
            if isinstance(v, str) and v.startswith("#"):
                loc = _loc(locs, doc_id, ws_v.title, f"{col}{it['rn']}", it["lab"], mend.isoformat(), v)
                period_type, period_start, months_covered = _duration_stamp(mend, inst, snapshot_columns, fye_month)
                held_basis = _row_basis(it["lab"], _column_basis(col, scopes, sheet_basis, header_labels.get(col), mend, cutoff))
                if plan_grid and held_basis == "ACTUAL":
                    continue
                facts.append(Fact(cid, None, c["unit_type"], period_type, period_start, mend.isoformat(), months_covered,
                                  held_basis, dims, doc_id, "B", [loc], status="HELD", currency=row_currency,
                                  reason_code="FORMULA_ERROR", reason_detail=f"source cell holds {v}")); continue
            if not isinstance(v, (int, float)) or isinstance(v, bool): continue
            if parse_year_header(v) is not None: continue
            # Never invent a CURRENCY amount without an ISO code (DB refuses empty currency).
            if c["unit_type"] == "CURRENCY" and not row_currency:
                continue
            steps, val = [], float(v)
            if c["unit_type"] == "CURRENCY" and scale != 1: val *= scale; steps.append(f"scale x{scale}")
            if it["flip"]:
                val = -val; steps.append("sign: the source shows this row mostly negative; the concept is stored as a positive magnitude (cost, contra or outflow) and its weight carries the sign")
            loc = _loc(locs, doc_id, ws_v.title, f"{col}{it['rn']}", it["lab"], mend.isoformat(), v, steps)
            scale_source = "sheet" if (scale != 1 or sheet_scale != 1) else ""
            if c["unit_type"] == "CURRENCY" and currency_source == "assumed" and not scale_source:
                scale_source = "assumed"
            mapping = dict(
                classification=it["cls"],
                row_kind=k,
                row=it["rn"],
                sheet_or_page=ws_v.title,
                row_label_as_read=it["lab"],
                method=it["how"],
                confidence=round(it["conf"], 2),
                currency_source=currency_source if c["unit_type"] == "CURRENCY" else "",
                scale_source=scale_source,
            )
            period_type, period_start, months_covered = _duration_stamp(mend, inst, snapshot_columns, fye_month)
            col_basis = _row_basis(it["lab"], _column_basis(col, scopes, sheet_basis, header_labels.get(col), mend, cutoff))
            if plan_grid and col_basis == "ACTUAL":
                continue
            f = Fact(cid, val, c["unit_type"], period_type, period_start, mend.isoformat(), months_covered, col_basis,
                     dims, doc_id, "B", [loc], status=status, reason_code=reason, currency=row_currency,
                     scale_applied=scale, mapping=mapping)
            facts.append(f); it["facts"][mend.isoformat()] = f
        for col, yr in annual:                                   # annual columns: COMPARATIVE, tested by R-SRC-03
            v = it["cells"].get(col)
            if not isinstance(v, (int, float)) or isinstance(v, bool) or inst or k == "RATIO": continue
            dims = _scoped_dimensions(it["dims"], col, scopes, c)
            if dims is None: continue
            ms = [me for _, me in months if fiscal_year(me, fye_month) == yr]
            n = len(ms)
            if not n: continue
            row_currency = effective_currency if c["unit_type"] == "CURRENCY" else None
            if c["unit_type"] == "CURRENCY" and not row_currency:
                continue
            # Contract: FY is exactly 12 months; YTD is a partial year (1–11).
            if n == 12:
                period_type = "FY"
            elif 1 <= n <= 11:
                period_type = "YTD"
            else:
                continue
            loc = _loc(locs, doc_id, ws_v.title, f"{col}{it['rn']}", it["lab"], str(yr), v, [f"column headed {yr}; covers {n} months"] + (["sign flipped as for the row"] if it["flip"] else []))
            av = (-float(v) if it["flip"] else float(v)) * (scale if c["unit_type"] == "CURRENCY" else 1)
            annual_basis = _row_basis(it["lab"], _column_basis(col, scopes, sheet_basis, header_labels.get(col) or str(yr), ms[-1], cutoff))
            if plan_grid and annual_basis == "ACTUAL":
                continue
            facts.append(Fact(cid, av, c["unit_type"], period_type, ms[0].replace(day=1).isoformat(), ms[-1].isoformat(), n, annual_basis,
                              dims, doc_id, "B", [loc], status="COMPARATIVE", currency=row_currency, reason_code="DUPLICATE",
                              reason_detail=f"source annual column headed {yr} covers {n} months; the {period_type} fact is derived from months",
                              mapping=dict(
                                  row_kind="ANNUAL_COLUMN",
                                  row=it["rn"],
                                  sheet_or_page=ws_v.title,
                                  row_label_as_read=it["lab"],
                                  currency_source=currency_source,
                              )))
    # ---- R-SRC-01 and the composition of every SUM subtotal
    for it in items:
        if it["kind"] == "SUM" and it.get("range"):
            lo, hi = it["range"]
            kids = [rowmap[n] for n in range(lo, hi + 1) if n in rowmap and rowmap[n]["kind"] in ("LINE", "GROUP")]
            lines = [x for x in kids if x["kind"] == "LINE"]
            unmapped = [x["lab"] for x in lines if not x["cid"]]
            canon = onto.composition(it["cid"]) if it["cid"] else set()
            outside = sorted({x["cid"] for x in lines if x["cid"] and x["cid"] not in canon})
            it["composition_outside"] = [dict(x, contra=bool(onto.concepts[x["cid"]].get("contra_of"))) for x in lines if x["cid"] in outside]
            for fact in (it.get("facts") or {}).values():
                fact.mapping["covers_rows"] = [lo, hi]
            checks.append(dict(rule="R-SRC-01", statement=stmt, row=it["rn"], subtotal=it["lab"], concept=it["cid"], lines_in_range=len(lines), unmapped_lines=unmapped,
                               concepts_in_range=sorted({x["cid"] for x in lines if x["cid"]}), outside_canonical_composition=outside, passed=not unmapped))
    return stmt, facts, log, checks, items


_CHOSEN = {"SELECTED", "HELD"}
# Source subtotals for Financial-history series stay COMPARATIVE for R-SRC checks but
# must still land in the fact table so the UI series can fill when no LINE/DERIVED exists.
_SERIES_CONCEPTS = {
    "fin.pl.revenue",
    "fin.pl.cost_of_sales",
    "fin.pl.cos.goods",
    "fin.pl.gross_profit",
    "fin.pl.ebitda",
    "fin.pl.operating_income",
    "fin.pl.net_income",
    "fin.bs.cash",
    "fin.bs.total_assets",
    "fin.bs.equity",
}
# Public alias for Gate 2 / Financial history consumers.
SERIES_CONCEPT_IDS = frozenset(_SERIES_CONCEPTS)
_EXCEL = {".xlsx", ".xlsm"}
_GAP = 14
_PLAN_BASIS = {"BUDGET", "FORECAST", "MGMT_CASE"}
# Skip these types in Financial history. Mis-typed workbooks often land in
# CORPORATE_DOCS / FIN_* and must still be read; contracts and market packs must not.
_NON_STATEMENT_DOC_TYPES = {
    "MKT_SIZING_MODEL",
    "MKT_THIRD_PARTY_REPORT",
    "MKT_PUBLIC_DATA",
    "MKT_SURVEY_DATA",
    "MKT_INTERVIEW_NOTES",
    "MKT_COMPETITOR_INFO",
    "MKT_WEB_RESEARCH",
    "ESG_REPORT",
    "CAP_TABLE",
    "POINTER_NOTE",
    "CONTRACT_CUSTOMER",
    "DEBT_LOAN_AGREEMENT",
    "LEASE_AGREEMENT",
    "HR_PAYROLL_EXTRACT",
    "SECURITIES_LEDGER",
    "KPI_CUSTOMER_LIST",
    "KPI_SYSTEM_EXTRACT",
    "KPI_MGMT_REPORT",
    "MARKETING_MATERIAL",
    "DEAL_SPA",
    "APPRAISAL",
    "AGENT_OUTPUT",
}
_FORMAT_PRIORITY = {"xlsx": 0, "xls": 1, "csv": 1, "pdf": 2}
_STATEMENT_XLSX_NAME = re.compile(
    r"(?i)(qoe|quality\s+of\s+earnings|financials?|nwc|net\s+working|"
    r"balance\s*sheet|p\s*&\s*l|income\s+statement|trial\s+balance|"
    r"mgmt\s+accounts|management\s+accounts|databook|data\s*book|"
    r"forecast|budget|pnl|p\.l\.|p_l|statement)"
)
_STATEMENT_FIN_TYPES = {
    "FIN_AUDITED_FS",
    "FIN_REVIEWED_FS",
    "FIN_MGMT_ACCOUNTS",
    "FIN_TRIAL_BALANCE",
    "FIN_GENERAL_LEDGER",
    "FIN_QOE_REPORT",
    "FIN_FDD_REPORT",
    "FIN_INVESTOR_WORKBOOK",
    "CIM",
}
_MAX_XLSX_BYTES = 5_000_000
# Sheet titles that look like market / ESG / cap-table grids even inside a financial workbook.
_NON_STATEMENT_SHEET = re.compile(
    r"(?i)\b("
    r"tam|sam|som|market\s*siz|addressable\s+market|"
    r"esg|ghg|emission|diversion\s+rate|"
    r"cap(?:itali[sz]ation)?\s*table|fully\s+diluted|"
    r"org(?:ani[sz]ation)?\s*chart|headcount\s+plan|"
    r"unit\s*econ|concentration|cohort|retention|"
    r"comparable|comps?\b|valuation\s*bridge|waterfall"
    r")\b"
)


def is_non_statement_sheet(title: str | None) -> bool:
    """True when a workbook tab should not be read as a P&L / BS / CF grid."""
    text = str(title or "").strip()
    if not text:
        return False
    return _NON_STATEMENT_SHEET.search(text) is not None


def _read_priority(row: dict[str, Any]) -> tuple[int, str]:
    """Spreadsheets first so Financial history can fill before slow PDFs."""
    fmt = str(row.get("format") or "").lower()
    return (_FORMAT_PRIORITY.get(fmt, 9), str(row.get("file_name") or ""))


def is_non_statement_document(doc_type: str | None) -> bool:
    """True when the file should not feed P&L / BS / CF statement concepts."""
    return str(doc_type or "").strip() in _NON_STATEMENT_DOC_TYPES


def basis_for_document(doc_type: str | None, basis_default: str | None) -> str:
    """Actual vs plan/forecast basis from the register row — never invent history from a model."""
    basis = str(basis_default or "").strip().upper()
    if basis in _PLAN_BASIS:
        return basis
    if str(doc_type or "").strip() in {"FIN_MGMT_MODEL", "FIN_BUDGET", "DEAL_MODEL"}:
        return "FORECAST"
    return "ACTUAL"


def _basis_from_banner(rows, header_index, basis: str) -> str:
    """A banner above the date header can state that the block is adjusted or pro forma."""
    if header_index is None:
        return basis
    labels = []
    for row in rows[max(0, header_index - 3): header_index]:
        for cell in row:
            value = getattr(cell, "value", None)
            if isinstance(value, str) and value.strip():
                labels.append(value.strip())
    return basis_for_sheet(" ".join(labels), basis)


def _column_basis(col, scopes, basis: str, header: str | None = None, period_end=None, as_of=None) -> str:
    label = (scopes.get(col) or {}).get("label")
    chosen = basis_for_sheet(label, basis) if label else basis
    return basis_for_period_column(chosen, header, period_end, as_of)


def basis_for_period_column(basis: str, header: str | None, period_end=None, as_of=None) -> str:
    """Plan headers and years after the latest actual month are FORECAST."""
    text = str(header or "")
    if re.search(r"(?i)\b(budget)\b", text):
        return "BUDGET"
    if re.search(r"(?i)\b(forecast|plan|proj(?:ection|ected)?)\b", text) or re.search(r"(?i)\d{2,4}\s*[pfe]\b", text):
        return "FORECAST" if basis not in _PLAN_BASIS else basis
    if basis in _PLAN_BASIS:
        return basis
    end = period_end
    if hasattr(end, "isoformat"):
        end_date = end
    else:
        try:
            end_date = dt.date.fromisoformat(str(end)[:10]) if end else None
        except ValueError:
            end_date = None
    cutoff = as_of
    if isinstance(cutoff, str):
        try:
            cutoff = dt.date.fromisoformat(cutoff[:10])
        except ValueError:
            cutoff = None
    if end_date is not None and cutoff is not None and end_date > cutoff:
        return "FORECAST"
    return basis


def _row_basis(label: str | None, basis: str) -> str:
    """A row that states it is pro forma keeps that basis."""
    text = str(label or "").lower()
    if "pro forma" in text or "proforma" in text:
        return "PRO_FORMA"
    return basis


def _concept_outside_section(onto: Ontology, label: str, statement: str, composition: set, anchor: str | None):
    """A line may leave the open section only for a concept on another statement."""
    for candidate in onto.candidates(label, ("PL", "BS", "CF", "QOE"), "LINE"):
        concept_id, score, method, _src = candidate
        if concept_id in composition or concept_id == anchor:
            continue
        concept_statement = (onto.concepts.get(concept_id) or {}).get("statement")
        if concept_statement == statement:
            continue
        if method in {"EXACT", "CONTAINS"} and score >= 0.6:
            return candidate
    return None


def basis_for_sheet(title: str | None, basis: str) -> str:
    """Adjusted and pro-forma sheets keep their own basis so they do not replace reported totals."""
    if basis != "ACTUAL":
        return basis
    text = str(title or "").lower()
    if "pro forma" in text or "proforma" in text or re.search(r"(^|[^a-z])pf([^a-z]|$)", text):
        return "PRO_FORMA"
    if "adjust" in text or re.search(r"(^|[^a-z])adj([^a-z]|$)", text):
        return "ADJUSTED"
    if "forecast" in text or "budget" in text or re.search(r"\d{4}f\b", text):
        return "FORECAST"
    return basis


def authority_type_for(doc_type: str | None, file_name: str | None) -> str:
    """Rank a statement by what the file is, not only by a mistyped register label."""
    name = str(file_name or "")
    typed = str(doc_type or "").strip()
    statement_name = bool(_STATEMENT_XLSX_NAME.search(name))
    if statement_name and re.search(r"(?i)audit", name):
        return "FIN_AUDITED_FS"
    if statement_name:
        return typed if typed in _STATEMENT_FIN_TYPES else "FIN_MGMT_ACCOUNTS"
    if name.lower().endswith(".pdf") and typed in {"FIN_AUDITED_FS", "FIN_REVIEWED_FS", "FIN_MGMT_ACCOUNTS", "FIN_QOE_REPORT"}:
        return "CIM"
    return typed


def _annual_snapshot_columns(months, fye_month: int) -> bool:
    """True when the date header is year-end columns, not a monthly series."""
    ends = sorted({mend for _col, mend in months})
    if len(ends) < 2:
        return False
    gaps = [(later.year - earlier.year) * 12 + (later.month - earlier.month) for earlier, later in zip(ends, ends[1:])]
    return all(gap >= 6 for gap in gaps)


def _fiscal_year_start(mend, fye_month: int):
    end_year = mend.year if mend.month <= fye_month else mend.year + 1
    start_month = 1 if fye_month == 12 else fye_month + 1
    start_year = end_year if start_month == 1 else end_year - 1
    return dt.date(start_year, start_month, 1)


def _duration_stamp(mend, instant: bool, snapshot_columns: bool, fye_month: int):
    if instant:
        return "AS_AT", None, 0
    if not snapshot_columns:
        return "FM", mend.replace(day=1).isoformat(), 1
    start = _fiscal_year_start(mend, fye_month)
    months = (mend.year - start.year) * 12 + (mend.month - start.month) + 1
    if mend.month == fye_month and months == 12:
        return "FY", start.isoformat(), 12
    if 1 <= months <= 11:
        return "YTD", start.isoformat(), months
    return "FM", mend.replace(day=1).isoformat(), 1


def preferred_workbook_sheets(
    worksheets: list[Any],
    preferred_sheets: list[str] | tuple[str, ...] | None,
) -> tuple[list[Any], str]:
    """Select worksheets for a preferred-sheet hint.

    Returns ``(sheets, mode)`` where mode is ``preferred`` when at least one
    requested sheet exists, else ``all`` (caller still applies non-statement skips).
    """
    sheets = list(worksheets or [])
    names = [str(n).strip() for n in (preferred_sheets or []) if str(n).strip()]
    if not names or not sheets:
        return sheets, "all"
    by_lower = {str(ws.title).lower(): ws for ws in sheets}
    selected: list[Any] = []
    seen: set[int] = set()
    for name in names:
        ws = by_lower.get(name.lower())
        if ws is None:
            continue
        key = id(ws)
        if key in seen:
            continue
        seen.add(key)
        selected.append(ws)
    if selected:
        return selected, "preferred"
    return sheets, "all"


def read_excel(
    path,
    doc_id,
    onto,
    currency,
    locs,
    scale=1,
    fye_month=12,
    logs=None,
    items_out=None,
    basis: str = "ACTUAL",
    preferred_sheets: list[str] | tuple[str, ...] | None = None,
    as_of=None,
):
    """Read statement sheets through the grid. Non-statement tabs (TAM/ESG/cap table, …) are skipped.

    When ``preferred_sheets`` is set and at least one name matches, only those
    sheets are read (discovery / promote hint). Missing hints fall back to all tabs.
    """
    import openpyxl

    values = openpyxl.load_workbook(path, data_only=True)
    formulas = openpyxl.load_workbook(path, data_only=False)
    facts: list[Fact] = []
    try:
        target_sheets, sheet_mode = preferred_workbook_sheets(
            list(values.worksheets), preferred_sheets
        )
        if logs is not None and preferred_sheets:
            logs.append(
                {
                    "event": "sheet_preference",
                    "preferred_sheets": list(preferred_sheets),
                    "mode": sheet_mode,
                    "selected": [str(ws.title) for ws in target_sheets],
                }
            )
        for sheet in target_sheets:
            if is_non_statement_sheet(sheet.title):
                continue
            try:
                found, log, items = _grid_facts(
                    sheet, formulas[sheet.title], doc_id, onto, currency, locs, scale, fye_month, basis=basis, as_of=as_of
                )
            except Exception:
                continue
            facts.extend(found)
            if logs is not None:
                logs.extend(log)
            if items_out is not None:
                items_out.extend(items)
    finally:
        values.close()
        formulas.close()
    return facts


def read_pdf(path, doc_id, onto, currency, locs, scale=1, fye_month=12, logs=None, items_out=None, basis: str = "ACTUAL", as_of=None) -> dict[str, Any]:
    """Read PDF tables through the same statement grid. An image-only PDF stays unread."""
    import fitz

    document = fitz.open(path)
    try:
        pages = list(document)
        if not any((page.get_text("text") or "").strip() for page in pages):
            return {"status": "SKIPPED", "status_reason": "no text returned", "facts": []}
        facts: list[Fact] = []
        page_grids = [(page_number, page, _page_grids(page)) for page_number, page in enumerate(pages, start=1)]
        for index, (page_number, page, grids) in enumerate(page_grids):
            page_scale, _page_currency = detect_units_text(page.get_text("text") or "", onto)
            grid_scale = page_scale if (scale is None or int(scale or 1) == 1) and page_scale != 1 else scale
            neighbor = page_grids[index + 1][2] if index + 1 < len(page_grids) else []
            next_statement = _grid_statement(neighbor[0], onto) if neighbor else None
            for grid in grids:
                title = f"page {page_number}"
                blank = _Grid(_blank(grid), title)
                statement = _grid_statement(grid, onto)
                if statement is None and neighbor:
                    combined = _grid_statement(list(grid) + list(neighbor[0]), onto)
                    if combined and next_statement in (None, combined):
                        statement = combined
                found, log, items = _grid_facts(
                    _Grid(grid, title), blank, doc_id, onto, currency, locs, grid_scale, fye_month, basis=basis, statement=statement, as_of=as_of
                )
                facts.extend(found)
                if logs is not None:
                    logs.extend(log)
                if items_out is not None:
                    items_out.extend(items)
    finally:
        document.close()
    return {"status": "READ" if facts else "PARTIAL", "status_reason": None, "facts": facts}


def read_confirmed_room(deal) -> dict[str, Any] | None:
    """Read statement grids once the confirmed profile has a deal row."""
    from agetic_cdd_api.settings import settings
    from agetic_cdd_api.services_deal_profile import published_databook

    if not settings.databook_database_url.strip():
        return None
    deal_id = str(getattr(deal, "id", None) or getattr(deal, "slug", None) or "")
    published = published_databook(deal_id)
    if not published:
        return None
    from agetic_cdd_api.services_fact_repository import release_deal

    release_deal(deal_id)
    year_end = str(published.get("fiscal_year_end") or "12-31")
    return read_room(deal, currency=str(published["reporting_currency"]), fye_month=int(year_end.split("-")[0]))


def read_room(deal, currency: str, fye_month: int = 12, scale: int = 1) -> dict[str, Any]:
    """Read the room's workbooks and PDF tables. Store lines and held errors."""
    from agetic_cdd_api.services_document_register import register_room
    from agetic_cdd_api.services_vdr import documents_dir

    rows = sorted(register_room(deal), key=_read_priority)
    onto = load_ontology()
    deal_id = str(getattr(deal, "id", None) or getattr(deal, "slug", None) or "")
    try:
        from agetic_cdd_api.services_databook_migrate import ensure_ontology_concepts
        from agetic_cdd_api.settings import settings

        ensure_ontology_concepts(settings.databook_database_url)
    except Exception:
        pass
    root = documents_dir(deal)
    stored: list[dict[str, Any]] = []
    read_facts = []
    read_items = []
    as_of = None
    try:
        from agetic_cdd_api.services_deal_profile import published_databook

        published = published_databook(deal_id) or {}
        as_of = published.get("latest_actual_month")
    except Exception:
        as_of = None
    for row in rows:
        found, locs, items = _file_facts(root / row["file_name"], row, onto, currency, scale, fye_month, deal_id, as_of=as_of)
        if found is None:
            continue
        persist_locations(locs.values())
        for fact in found:
            mapping = dict(fact.mapping or {})
            mapping.setdefault("file_name", row.get("file_name"))
            mapping.setdefault("doc_type", authority_type_for(row.get("doc_type"), row.get("file_name")))
            fact.mapping = mapping
        stored.extend(
            store_lines(
                found,
                locs,
                deal_id,
                doc_type=authority_type_for(row.get("doc_type"), row.get("file_name")),
                file_name=row.get("file_name"),
            )
        )
        # Lease facts are owned by the typed reader, which dimensions them per lease.
        if str(row.get("doc_type") or "") not in {"LEASE_AGREEMENT", "LEASE_SCHEDULE"} and not (
            str(row.get("file_name") or "").lower().endswith(".pdf") and "lease" in str(row.get("file_name") or "").lower()
        ):
            read_facts.extend(found)
        read_items.extend(items)
    from agetic_cdd_api.services_mapper import mappings_for
    from agetic_cdd_api.services_rule_checker import check_rules
    from agetic_cdd_api.services_series_canonical import canonicalize_financial_history

    # Gate 3: one canonical SELECTED/DERIVED cell per Financial history metric×year.
    series_canonical = canonicalize_financial_history(deal_id)
    if stored and series_canonical.get("demoted"):
        from agetic_cdd_api.services_fact_repository import facts_for

        by_id = {
            str(fact.get("fact_id") or ""): fact
            for fact in facts_for(deal_id)
            if fact.get("fact_id")
        }
        stored = [by_id.get(str(fact.get("fact_id") or ""), fact) for fact in stored]

    # Gate 4: stamp eight labels onto material series and refresh the release.
    series_labels: dict[str, Any] = {}
    try:
        from agetic_cdd_api.services_series_labels import sync_material_series_labels

        series_labels = sync_material_series_labels(deal)
    except Exception:
        series_labels = {"synced": 0, "error": "series_label_sync_failed"}

    print("PERIODS", deal_id, "facts", len(read_facts), flush=True)
    periods = _periods(deal_id, read_facts, read_items)
    # Identities run after authority selection and derived totals, which is the
    # databook the schedules read. Checking the raw lines flags figures that
    # the period engine later replaces.
    checked_facts = read_facts
    if isinstance(periods, dict):
        checked_facts = periods.pop("working", None) or read_facts
    checked = check_rules(checked_facts, deal_id) if checked_facts else {"flags": [], "publish_set": [], "blocked_tabs": []}
    result = {
        "facts": stored,
        "rows": rows,
        "mappings": mappings_for(deal_id),
        "periods": periods,
        "flags": checked["flags"],
        "publish_set": checked["publish_set"],
        "series_canonical": series_canonical,
        "series_labels": series_labels,
    }
    try:
        from agetic_cdd_api.services_series_ingest import assess_statement_series_ingest

        result["statement_ingest"] = assess_statement_series_ingest(deal, result).as_dict()
    except Exception:
        pass
    try:
        from agetic_cdd_api.services_document_readers import read_typed_room
        from agetic_cdd_api.services_insights import store_materiality
        from agetic_cdd_api.services_record_insights import generate_record_insights

        print("TYPED", deal_id, flush=True)
        result["typed_reads"] = read_typed_room(deal, currency=currency)
        try:
            from agetic_cdd_api.services_commercial_reader import read_commercial_room

            result["commercial_reads"] = read_commercial_room(deal, currency=currency)
        except Exception as exc:  # noqa: BLE001 - commercial reads must not drop the statement result
            result["commercial_reads"] = {"error": " ".join(str(exc).split())[:240]}
        result["materiality"] = store_materiality(deal_id)
        result["record_insights"] = [
            item.insight_id for item in generate_record_insights(deal_id, store=True)
        ]
    except Exception as exc:  # noqa: BLE001 - typed reads must not drop the statement result
        result["typed_reads"] = {"error": " ".join(str(exc).split())[:240]}
    try:
        from agetic_cdd_api.services_document_register import restamp_document_facts

        restamp_document_facts(deal_id)
    except Exception:
        pass
    return result


def store_lines(
    facts,
    locs,
    deal_id: str,
    doc_type: str | None = None,
    file_name: str | None = None,
) -> list[dict[str, Any]]:
    """Store chosen lines, held errors, and series-mapped source subtotals."""
    persist_locations(locs.values() if isinstance(locs, dict) else locs)
    stored = []
    pending: list[dict[str, Any]] = []
    for fact in facts:
        if not _should_store(fact):
            continue
        loc = _source(fact, locs)
        if loc is None or not loc.cell_range:
            continue
        from agetic_cdd_api.services_resolver import resolve_fact

        prepared = _row_from_fact(
            fact, deal_id, doc_type=doc_type, file_name=file_name, loc=loc
        )
        row = resolve_fact(prepared) if prepared.get("status") in _CHOSEN else prepared
        pending.append(row)
    accepted: list[dict[str, Any]] = []
    for row in pending:
        try:
            from agetic_cdd_api.services_fact_repository import _prepare, check_fact_contract, schema_errors, _as_fact, _reject_duplicate

            prepared = _prepare(row)
            errors = check_fact_contract(_as_fact(prepared)) + schema_errors(prepared)
            if errors:
                continue
            _reject_duplicate(prepared)
            accepted.append(prepared)
        except (ValueError, RuntimeError):
            continue
    if accepted:
        from agetic_cdd_api.services_fact_repository import save_facts

        try:
            save_facts(accepted)
        except (ValueError, RuntimeError):
            for row in accepted:
                try:
                    save_fact(row)
                except (ValueError, RuntimeError):
                    continue
        stored.extend(get_fact(row["fact_id"]) for row in accepted if get_fact(row["fact_id"]))
    return stored


def _should_store(fact) -> bool:
    # Financial history only needs series concepts; storing every workbook line
    # from a QoE pack can take tens of minutes via per-row SQL writes.
    if fact.concept_id not in _SERIES_CONCEPTS:
        return False
    return fact.status in _CHOSEN or fact.status == "COMPARATIVE"


def _preferred_sheets_from_row(
    row: dict[str, Any] | None,
    preferred_sheets: list[str] | tuple[str, ...] | None = None,
) -> list[str] | None:
    """Resolve sheet hints from an explicit arg or register-row fields."""
    if preferred_sheets:
        names = [str(n).strip() for n in preferred_sheets if str(n).strip()]
        return names or None
    if not isinstance(row, dict):
        return None
    raw = row.get("preferred_sheets")
    if isinstance(raw, (list, tuple)):
        names = [str(n).strip() for n in raw if str(n).strip()]
        if names:
            return names
    single = str(row.get("suggested_sheet") or "").strip()
    return [single] if single else None


def _file_facts(
    path,
    row,
    onto,
    currency,
    scale,
    fye_month,
    deal_id,
    preferred_sheets: list[str] | tuple[str, ...] | None = None,
    as_of=None,
):
    locs: dict[str, SourceLocation] = {}
    logs: list[dict[str, Any]] = []
    items: list[dict[str, Any]] = []
    doc_type = str(row.get("doc_type") or "").strip()
    # Fix 7 — lease / contract PDFs use the lease reader (bbox + honest status).
    if doc_type in {"LEASE_AGREEMENT", "LEASE_SCHEDULE"} or (
        path.suffix.lower() == ".pdf" and "lease" in path.name.lower()
    ):
        try:
            from agetic_cdd_api.services_lease_reader import read_lease_document

            found, lease_locs = read_lease_document(
                path,
                doc_id=str(row.get("doc_id") or ""),
                currency=currency,
            )
            locs.update(lease_locs)
            if found:
                return found, locs, []
            _note_skip(
                deal_id,
                row,
                "PARTIAL — lease PDF readable but contractual rent not extracted",
            )
            return None, locs, []
        except Exception as exc:
            _note_skip(deal_id, row, f"FAILED — lease read: {exc}")
            return None, locs, []
    statement_pdf = path.suffix.lower() == ".pdf" and bool(_STATEMENT_XLSX_NAME.search(path.name))
    if is_non_statement_document(row.get("doc_type")) and not statement_pdf:
        _note_skip(deal_id, row, "non-statement document type")
        return None, locs, []
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        basis = basis_for_document(row.get("doc_type"), row.get("basis_default"))
        try:
            outcome = read_pdf(
                path,
                row["doc_id"],
                onto,
                currency,
                locs,
                scale,
                fye_month,
                logs=logs,
                items_out=items,
                basis=basis,
                as_of=as_of,
            )
        except Exception as exc:
            _note_skip(deal_id, row, f"FAILED — pdf read: {exc}")
            return None, locs, []
        if outcome.get("status") == "SKIPPED":
            _note_skip(deal_id, row, outcome.get("status_reason") or "no text returned")
            return None, locs, []
        found = outcome.get("facts") or []
        if not found:
            _note_skip(deal_id, row, "PARTIAL — pdf statement text read but no figures extracted")
            return None, locs, []
        return found, locs, items
    if suffix not in _EXCEL:
        _note_skip(deal_id, row, "format is not an Excel workbook")
        return None, locs, []
    skip = xlsx_skip_reason(path, row)
    if skip:
        _note_skip(deal_id, row, skip)
        return None, locs, []
    basis = basis_for_document(row.get("doc_type"), row.get("basis_default"))
    sheets = _preferred_sheets_from_row(row, preferred_sheets)
    try:
        found = read_excel(
            path,
            row["doc_id"],
            onto,
            currency,
            locs,
            scale,
            fye_month,
            logs,
            items,
            basis=basis,
            preferred_sheets=sheets,
            as_of=as_of,
        )
    except Exception as exc:
        _note_skip(deal_id, row, f"workbook read failed: {exc}")
        return None, locs, []
    _record(logs, deal_id, row["doc_id"])
    return found, locs, items


def _note_skip(deal_id: str, row: dict[str, Any], reason: str) -> None:
    """Record why a register file did not feed Financial history."""
    try:
        from agetic_cdd_api.services_document_register import note_unread

        note_unread(deal_id, str(row.get("file_name") or ""), reason)
    except Exception:
        return


def is_fin_typed_workbook(row: dict[str, Any] | None) -> bool:
    """True when the register typed the file as a financial statement pack (FIN_*).

    Gate 5: these packs must be read even when the filename is opaque
    (e.g. a deal-named workbook without FIN_ in the stem), so Gates 2–4 can
    fill Financial history.
    """
    doc_type = str((row or {}).get("doc_type") or "").strip()
    return doc_type.startswith("FIN_")


def xlsx_skip_reason(path, row: dict[str, Any]) -> str | None:
    """Skip comps / ops workbooks and oversized models that are not statement-shaped.

    Gate 5: ``FIN_*``-typed workbooks are never skipped for an opaque filename
    (or size budget keyed off that filename). Non-FIN packs still need a
    statement-shaped name.
    """
    name = str(row.get("file_name") or path.name)
    fin_typed = is_fin_typed_workbook(row)
    if not fin_typed and not _STATEMENT_XLSX_NAME.search(name):
        return "workbook file name is not statement-shaped"
    try:
        size = path.stat().st_size
    except OSError:
        return "workbook is unreadable"
    if size > _MAX_XLSX_BYTES and not fin_typed and not re.search(
        r"(?i)(qoe|quality\s+of\s+earnings|financials?|nwc|databook|data\s*book)",
        name,
    ):
        return "workbook exceeds statement size budget"
    return None


def _xlsx_skip_reason(path, row: dict[str, Any]) -> str | None:
    """Backward-compatible alias for :func:`xlsx_skip_reason`."""
    return xlsx_skip_reason(path, row)


def _record(logs, deal_id: str, doc_id: str) -> None:
    from agetic_cdd_api.services_mapper import record_mappings

    if logs:
        record_mappings(logs, deal_id, doc_id)


def _periods(deal_id: str, facts, items):
    from agetic_cdd_api.services_deal_profile import published_databook
    from agetic_cdd_api.services_period_engine import run_period_engine

    published = published_databook(deal_id)
    if not published or not facts:
        return None
    latest = dt.date.fromisoformat(str(published["latest_actual_month"]))
    year_end = int(str(published["fiscal_year_end"]).split("-")[0])
    return run_period_engine(
        facts,
        deal_id=deal_id,
        policy=dict(published.get("ebitda_policy") or {}),
        latest_actual=latest,
        fye_month=year_end,
        items_by_stmt=index_statement_items(items),
    )


def _grid_facts(values, formulas, doc_id, onto, currency, locs, scale, fye_month, basis: str = "ACTUAL", statement: str | None = None, as_of=None):
    _statement, facts, log, _checks, items = read_statement_grid(
        values, formulas, doc_id, onto, currency, scale, locs, fye_month=fye_month, basis=basis, statement=statement, as_of=as_of
    )
    return facts, log, items


def _source(fact, locs):
    if not fact.source_location_ids:
        return None
    return locs.get(fact.source_location_ids[0])


def _row_from_fact(
    fact,
    deal_id: str,
    doc_type: str | None = None,
    file_name: str | None = None,
    loc: Any = None,
) -> dict[str, Any]:
    mapping = dict(fact.mapping or {})
    if loc is not None:
        if getattr(loc, "sheet_or_page", None):
            mapping.setdefault("sheet_or_page", loc.sheet_or_page)
        if getattr(loc, "cell_range", None):
            mapping.setdefault("cell_range", loc.cell_range)
        if getattr(loc, "row_label_as_read", None):
            mapping.setdefault("row_label_as_read", loc.row_label_as_read)
    if file_name:
        mapping.setdefault("file_name", str(file_name))
    row = {
        "fact_id": fact.fact_id,
        "deal_id": deal_id,
        "entity_id": fact.entity_id,
        "concept_id": fact.concept_id,
        "value": fact.value,
        "unit_type": fact.unit_type,
        "currency": fact.currency,
        "scale_applied": fact.scale_applied or 1,
        "period_type": fact.period_type,
        "period_start": fact.period_start,
        "period_end": fact.period_end,
        "months_covered": fact.months_covered,
        "basis": fact.basis,
        "dimensions": dict(fact.dimensions or {}),
        "doc_id": fact.doc_id,
        "evidence_tier": fact.evidence_tier,
        "source_location_ids": list(fact.source_location_ids),
        "status": fact.status,
        "reason_code": fact.reason_code,
        "reason_detail": fact.reason_detail,
        "derived_from": list(fact.derived_from or []),
        "formula": fact.formula,
        "mapping": mapping,
    }
    if doc_type:
        row["doc_type"] = str(doc_type)
    if file_name:
        row["file_name"] = str(file_name)
    return row


_DOC_EXISTS: dict[tuple[str, str], bool] = {}
_LOCATION_BATCH = 200


def persist_locations(locations) -> None:
    """Write source locations in batches so a room ingest stays fast."""
    rows = [loc for loc in locations if loc is not None and getattr(loc, "cell_range", None)]
    if not rows:
        return
    from agetic_cdd_api.settings import settings

    url = settings.databook_database_url.strip()
    if not url:
        return
    from agetic_cdd_api.services_databook_migrate import psql

    ready = [loc for loc in rows if _document_exists(url, loc.doc_id)]
    for start in range(0, len(ready), _LOCATION_BATCH):
        chunk = ready[start:start + _LOCATION_BATCH]
        sql = " ".join(_location_sql(loc) for loc in chunk)
        result = psql(url, sql)
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or "source location write failed")


def index_statement_items(items) -> dict[Any, dict[str, Any]]:
    """Key statement rows by document, sheet and row. Coarser keys stay only when unique."""
    indexed: dict[Any, dict[str, Any]] = {}
    doc_row_hits: dict[tuple[str, Any], int] = {}
    row_hits: dict[Any, int] = {}
    for item in items:
        rn = item.get("rn")
        if rn is None:
            continue
        doc_id = item.get("doc_id")
        sheet = item.get("sheet") or item.get("sheet_or_page")
        if doc_id and sheet:
            indexed[(str(doc_id), str(sheet), rn)] = item
        if doc_id:
            doc_row_hits[(str(doc_id), rn)] = doc_row_hits.get((str(doc_id), rn), 0) + 1
        row_hits[rn] = row_hits.get(rn, 0) + 1
    for item in items:
        rn = item.get("rn")
        if rn is None:
            continue
        doc_id = item.get("doc_id")
        if doc_id and doc_row_hits.get((str(doc_id), rn)) == 1:
            indexed[(str(doc_id), rn)] = item
        if row_hits.get(rn) == 1:
            indexed.setdefault(rn, item)
    return indexed


def _location_sql(loc: SourceLocation) -> str:
    steps = _steps(loc.transform_steps)
    bbox_sql = _bbox_sql(getattr(loc, "bbox", None))
    return (
        "INSERT INTO source_location ("
        "location_id, doc_id, sheet_or_page, cell_range, row_label_as_read, column_label_as_read, "
        "value_as_read, extraction_method, transform_steps, bbox"
        ") VALUES ("
        f"{_sql(loc.location_id)}, {_sql(loc.doc_id)}, {_sql(loc.sheet_or_page)}, {_sql(loc.cell_range)}, "
        f"{_sql(loc.row_label_as_read)}, {_sql(loc.column_label_as_read)}, {_sql(loc.value_as_read)}, "
        f"{_sql(loc.extraction_method)}, {steps}, {bbox_sql}"
        ") ON CONFLICT (location_id) DO NOTHING;"
    )


def _persist_location(loc: SourceLocation) -> None:
    persist_locations([loc])


def _bbox_sql(bbox: list[float] | None) -> str:
    if not bbox or len(bbox) != 4:
        return "NULL"
    nums = ", ".join(f"{float(x):.6f}" for x in bbox[:4])
    return f"ARRAY[{nums}]::numeric[]"


def _document_exists(url: str, doc_id: str) -> bool:
    key = (url, doc_id)
    cached = _DOC_EXISTS.get(key)
    if cached is not None:
        return cached
    from agetic_cdd_api.services_databook_migrate import psql

    result = psql(url, f"SELECT doc_id FROM document WHERE doc_id = {_sql(doc_id)}")
    found = result.returncode == 0 and doc_id in result.stdout
    _DOC_EXISTS[key] = found
    return found


def _steps(steps) -> str:
    if not steps:
        return "ARRAY[]::text[]"
    return "ARRAY[" + ", ".join(_sql(step) for step in steps) + "]::text[]"


def _sql(value: object) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _page_grids(page) -> list[list[list[Any]]]:
    words = _word_grid(page)
    tables = [_table_grid(table) for table in page.find_tables().tables]
    tables = [grid for grid in tables if grid]
    chosen = tables
    if words and _period_header_count(words) >= _period_header_count(tables[0] if tables else []):
        chosen = [words]
    elif not chosen and words:
        chosen = [words]
    return [_align_year_columns(grid) for grid in chosen if grid]


def _table_grid(table) -> list[list[Any]]:
    grid = [[_parse_cell(cell) if cell else None for cell in row] for row in (table.extract() or [])]
    if any(cell is not None for row in grid for cell in row):
        return grid
    return []


def _word_grid(page) -> list[list[Any]]:
    words = page.get_text("words") or []
    if not words:
        return []
    return _align([_cells(line) for line in _lines(words)])


def _lines(words):
    ordered = sorted(words, key=lambda word: (word[1], word[0]))
    lines = []
    for word in ordered:
        if lines and abs(word[1] - lines[-1][0][1]) <= 3:
            lines[-1].append(word)
        else:
            lines.append([word])
    return lines


def _cells(line):
    ordered = sorted(line, key=lambda word: word[0])
    groups = [[ordered[0]]]
    for word in ordered[1:]:
        if word[0] - groups[-1][-1][2] > _GAP:
            groups.append([word])
        else:
            groups[-1].append(word)
    return [(group[0][0], " ".join(word[4] for word in group)) for group in groups]


def _align(rows):
    anchors: list[float] = []
    for row in rows:
        for x_pos, _text in row:
            if all(abs(x_pos - anchor) > 8 for anchor in anchors):
                anchors.append(x_pos)
    anchors.sort()
    grid = []
    for row in rows:
        line: list[Any] = [None] * len(anchors)
        for x_pos, text in row:
            index = min(range(len(anchors)), key=lambda item: abs(anchors[item] - x_pos))
            _place(line, index, text)
        grid.append(line)
    return grid


def _place(line, index: int, text: str) -> None:
    current = line[index]
    if current is None:
        line[index] = _parse_cell(text)
        return
    if isinstance(current, str):
        line[index] = _parse_cell(f"{current} {text}")


def _blank(grid):
    return [[None for _cell in row] for row in grid]


def _parse_cell(text):
    cleaned = str(text).strip()
    if not cleaned or cleaned in {"$", "£", "€", "-"}:
        return None
    if cleaned.startswith("#"):
        return cleaned
    negative = cleaned.startswith("(") and cleaned.endswith(")")
    compact = cleaned.strip("()").replace(",", "").replace("$", "").replace("£", "").replace("€", "").strip()
    if re.fullmatch(r"-?\d+", compact):
        value = int(compact)
        return -value if negative else value
    if re.fullmatch(r"-?\d+\.\d+", compact):
        value = float(compact)
        return -value if negative else value
    dated = _parse_date(cleaned) or _parse_date(cleaned.replace(" ", ""))
    if dated is None:
        compact_date = re.fullmatch(r"(\d{1,2})([A-Za-z]{3,9})(\d{4})", cleaned.replace(" ", ""))
        if compact_date:
            month = MONTHS.get(compact_date.group(2)[:3].lower())
            if month:
                dated = dt.datetime(int(compact_date.group(3)), month, int(compact_date.group(1)))
    return cleaned if dated is None else dated


def _period_header_count(grid) -> int:
    count = 0
    for row in grid or []:
        for cell in row:
            if _as_datetime(cell) or parse_year_header(cell):
                count += 1
    return count


def _align_year_columns(grid):
    """Put each statement row's figures under the year headers when PDF columns drift."""
    header_index = None
    year_cols = []
    for minimum in (2, 1):
        for index, row in enumerate(grid[:12]):
            found = [col for col, cell in enumerate(row) if parse_year_header(cell) or _full_date(cell)]
            if len(found) >= minimum:
                header_index = index
                year_cols = found
                break
        if year_cols:
            break
    if not year_cols:
        for index, row in enumerate(grid[:12]):
            if any(_as_datetime(cell) and not _full_date(cell) for cell in row):
                header_index = index
                break
        if header_index is not None:
            year_cols = _figure_columns(grid, header_index)
            if len(year_cols) > 1:
                year_cols = [_primary_figure_column(grid, header_index)]
    if header_index is None or not year_cols:
        return grid
    if not _columns_have_numbers(grid, header_index, year_cols):
        figures = _figure_columns(grid, header_index)
        if len(year_cols) == 1 and figures:
            year_cols = [_primary_figure_column(grid, header_index)]
        elif figures:
            year_cols = figures
    aligned = [list(row) for row in grid]
    width = max(len(row) for row in aligned)
    for row in aligned:
        row.extend([None] * (width - len(row)))
    for row in aligned[header_index + 1:]:
        numbered = [
            (col, cell)
            for col, cell in enumerate(row)
            if isinstance(cell, (int, float)) and not isinstance(cell, bool) and not parse_year_header(cell)
        ]
        numbers = [cell for _col, cell in numbered]
        if not numbered or len(numbers) > len(year_cols):
            continue
        if len(year_cols) == 1 and len(numbers) != 1:
            continue
        label = next((cell for cell in row if isinstance(cell, str) and cell.strip()), None)
        rebuilt = [None] * width
        rebuilt[0] = label
        if len(numbers) == len(year_cols):
            for col, value in zip(year_cols, numbers):
                rebuilt[col] = value
        else:
            unused = list(year_cols)
            for col, value in numbered:
                target = min(unused, key=lambda year_col: (abs(year_col - col), year_col))
                unused.remove(target)
                rebuilt[target] = value
        row[:] = rebuilt
    return aligned


def _figure_columns(grid, header_index: int) -> list[int]:
    columns: list[int] = []
    for row in grid[header_index + 1:]:
        for col, cell in enumerate(row):
            if isinstance(cell, (int, float)) and not isinstance(cell, bool) and parse_year_header(cell) is None:
                if col not in columns:
                    columns.append(col)
    return columns


def _primary_figure_column(grid, header_index: int) -> int:
    counts: dict[int, int] = {}
    for row in grid[header_index + 1:]:
        for col, cell in enumerate(row):
            if isinstance(cell, (int, float)) and not isinstance(cell, bool) and parse_year_header(cell) is None:
                counts[col] = counts.get(col, 0) + 1
    if not counts:
        return 1
    return max(counts, key=lambda col: (counts[col], col))


def _columns_have_numbers(grid, header_index: int, columns: list[int]) -> bool:
    wanted = set(columns)
    for row in grid[header_index + 1:]:
        for col, cell in enumerate(row):
            if col in wanted and isinstance(cell, (int, float)) and not isinstance(cell, bool) and parse_year_header(cell) is None:
                return True
    return False


def _retarget_period_columns(rows, header_index, months):
    """Move a title-row period onto the columns that actually hold the figures."""
    if header_index is None or not months:
        return months
    period_cols = {_col_index(col) - 1 for col, _mend in months}
    has_numbers = False
    figure_counts: dict[int, int] = {}
    for row in rows[header_index + 1:]:
        for cell in row:
            col = _col(cell)
            if not col:
                continue
            index = _col_index(col) - 1
            value = cell.value
            if isinstance(value, (int, float)) and not isinstance(value, bool) and parse_year_header(value) is None:
                figure_counts[index] = figure_counts.get(index, 0) + 1
                if index in period_cols:
                    has_numbers = True
    if has_numbers or not figure_counts:
        return months
    mend = months[0][1]
    if len(months) == 1:
        target = max(figure_counts, key=lambda col: (figure_counts[col], col))
        return [(_letter(target), mend)]
    ordered = sorted(figure_counts)
    if len(ordered) == len(months):
        return [(_letter(col), item[1]) for col, item in zip(ordered, months)]
    return months


def _full_date(value):
    if isinstance(value, (dt.datetime, dt.date)):
        return True
    return isinstance(value, str) and _parse_date(value) is not None


def _as_datetime(value):
    if isinstance(value, dt.datetime):
        return value
    if isinstance(value, dt.date):
        return dt.datetime(value.year, value.month, value.day)
    if isinstance(value, str):
        parsed = _parse_date(value)
        if parsed:
            return parsed
        found = re.search(r"([A-Za-z]{3,9})\s+(\d{1,2}),?\s+(\d{4})", value)
        if found:
            return _parse_date(f"{found.group(1)} {found.group(2)} {found.group(3)}")
        found = re.search(r"(\d{1,2})\s+([A-Za-z]{3,9}),?\s+(\d{4})", value)
        if found:
            return _parse_date(f"{found.group(1)} {found.group(2)} {found.group(3)}")
    return None


def _grid_labels(grid) -> list[str]:
    labels = []
    for row in grid or []:
        label = next((str(cell).strip() for cell in row[:4] if isinstance(cell, str) and str(cell).strip()), None)
        if label:
            labels.append(label)
    return labels


def _grid_statement(grid, onto: Ontology) -> str | None:
    return onto.detect_statement(_grid_labels(grid))


def _parse_date(text: str):
    cleaned = str(text or "").replace(",", " ")
    parts = cleaned.split()
    if len(parts) == 3 and parts[0].isdigit() and parts[2].isdigit():
        month = MONTHS.get(parts[1][:3].lower())
        if month:
            return dt.datetime(int(parts[2]), month, int(parts[0]))
    if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
        month = MONTHS.get(parts[0][:3].lower())
        if month:
            return dt.datetime(int(parts[2]), month, int(parts[1]))
    if len(parts) == 2 and parts[1].isdigit():
        month = MONTHS.get(parts[0][:3].lower())
        if month:
            return MONTH_END(dt.datetime(int(parts[1]), month, 1))
    match = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", str(text or "").strip())
    if match:
        return dt.datetime(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    return None


def _letter(index: int) -> str:
    number = index + 1
    letters = ""
    while number:
        number, remainder = divmod(number - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


def _address(address: str) -> tuple[int, int]:
    column = 0
    index = 0
    while index < len(address) and address[index].isalpha():
        column = column * 26 + (ord(address[index].upper()) - 64)
        index += 1
    return column, int(address[index:])


class _Cell:
    def __init__(self, value, column_letter: str, row: int):
        self.value = value
        self.column_letter = column_letter
        self.row = row


class _Grid:
    def __init__(self, rows, title: str = "table"):
        self.title = title
        self._rows = rows

    def iter_rows(self, max_row=None):
        limit = len(self._rows) if max_row is None else min(max_row, len(self._rows))
        for index in range(limit):
            row = self._rows[index]
            yield [_Cell(value, _letter(column), index + 1) for column, value in enumerate(row)]

    def __getitem__(self, address: str):
        column, row = _address(address)
        value = None
        if 1 <= row <= len(self._rows) and 1 <= column <= len(self._rows[row - 1]):
            value = self._rows[row - 1][column - 1]
        return _Cell(value, _letter(max(column - 1, 0)), row)
