"""O6 grade cap, O10 blocking deck checker, O11 withheld inventory."""

from __future__ import annotations

import re
from typing import Any, Iterable

_GRADE_ORDER = ["blocked", "asserted", "limited", "indicated", "established"]
_GRADE_LABEL = {
    "blocked": "Blocked",
    "asserted": "Asserted",
    "limited": "Limited",
    "indicated": "Indicated",
    "established": "Established",
}

_DICT_DUMP = re.compile(r"\{['\"]?\w+['\"]?\s*:")
_LIST_DUMP = re.compile(r"\[\s*\{")
_PROGRAM_TEXT = re.compile(
    r"(?i)\b(TODO|FIXME|lorem ipsum|placeholder|slot_id|page_variant|applies_to\s*=)\b"
)


def grade_rank(grade: str | None) -> int:
    key = str(grade or "asserted").strip().lower()
    try:
        return _GRADE_ORDER.index(key)
    except ValueError:
        return 0


def module_grade_from_facts(facts: Iterable[dict[str, Any]]) -> str:
    """O6 — module grade = min(fact grades); never above evidence."""
    ranks = [grade_rank(f.get("grade")) for f in facts if isinstance(f, dict)]
    if not ranks:
        return "asserted"
    return _GRADE_ORDER[min(ranks)]


def cap_grade_for_source(
    grade: str | None,
    *,
    source: str | None = None,
    section_title: str | None = None,
    single_read: bool = False,
) -> str:
    """Generic / single-read evidence is capped at Indicated (O6)."""
    g = str(grade or "asserted").lower()
    blob = f"{source or ''} {section_title or ''}".lower()
    generic = "generic extract" in blob or source in {"vdr_generic", "generic"}
    if generic or single_read:
        if grade_rank(g) > grade_rank("indicated"):
            return "indicated"
    return g


def historical_performance_grade(facts: Iterable[dict[str, Any]]) -> str:
    """Historical Performance cannot be Established on generic-only evidence."""
    facts = [f for f in facts if isinstance(f, dict)]
    if not facts:
        return "asserted"
    non_generic = [
        f for f in facts
        if "generic extract" not in f"{f.get('source') or ''} {f.get('section_title') or ''}".lower()
        and f.get("source") != "generic"
    ]
    if not non_generic:
        return cap_grade_for_source("established", source="generic extract")
    return module_grade_from_facts(non_generic)


# ---- O10 blocking deck checker ------------------------------------------------

def check_slot_content(slot_id: str, content: Any, *, expected: str | None = None) -> list[str]:
    """Return blocker messages for a rendered *text* slot.

    Structured dict/list slide trees are normal for the skill content format;
    O10 only fails on leaf strings that look like program dumps / wrong-slot copy.
    """
    errors: list[str] = []
    if content is None or isinstance(content, (dict, list, bool, int, float)):
        return errors
    text = str(content)
    if not text.strip():
        return errors
    # Bare Python repr dumps accidentally stringified into a text slot.
    if (_DICT_DUMP.search(text) or _LIST_DUMP.search(text)) and _PROGRAM_TEXT.search(text):
        errors.append(f"O10: slot {slot_id} looks like a dict/list dump")
    if _PROGRAM_TEXT.search(text):
        errors.append(f"O10: slot {slot_id} contains program/placeholder text")
    if expected == "market" and _looks_like_financial_slot(text) and _PROGRAM_TEXT.search(text):
        errors.append(f"O10: market slot {slot_id} filled with financial content")
    return errors


def _walk_text_leaves(node: Any, prefix: str) -> list[tuple[str, str]]:
    """Collect string leaves under a slide tree for O10 checks."""
    out: list[tuple[str, str]] = []
    if isinstance(node, dict):
        if _is_program_meta(node):
            out.append((prefix, "applies_to=" + str(node.get("applies_to") or "meta")))
            return out
        for key, value in node.items():
            if key in {"id", "slide_id", "template", "grade", "citations", "fact_ids", "refs", "row_refs"}:
                continue
            out.extend(_walk_text_leaves(value, f"{prefix}.{key}"))
        return out
    if isinstance(node, list):
        for i, item in enumerate(node):
            out.extend(_walk_text_leaves(item, f"{prefix}[{i}]"))
        return out
    if isinstance(node, str):
        out.append((prefix, node))
    return out


def sanitise_deck_slides(slides: dict[str, Any]) -> list[dict[str, Any]]:
    """Post-render sanitiser — collect blocking issues across slides."""
    issues: list[dict[str, Any]] = []
    for sid, slide in (slides or {}).items():
        if isinstance(slide, list):
            for i, page in enumerate(slide):
                if isinstance(page, dict):
                    issues.extend(sanitise_deck_slides({f"{sid}#{i}": page}))
            continue
        if not isinstance(slide, dict):
            issues.append({"slide_id": sid, "code": "O10", "message": "slide is not an object"})
            continue
        expected = _expected_for_slide(sid, slide)
        for slot, text in _walk_text_leaves(slide, sid):
            for msg in check_slot_content(slot, text, expected=expected):
                issues.append({"slide_id": sid, "slot": slot, "code": "O10", "message": msg})
        issues.extend(_rewrite_issues(sid, slide))
    return issues


def _rewrite_issues(sid: str, slide: dict[str, Any]) -> list[dict[str, Any]]:
    """A composed sentence that was rewritten after compose is a release issue."""
    from agetic_cdd_api.services_composer import _LAST_COMPOSITION, page_rewrite_faults
    from agetic_cdd_api.services_review import view_from_cdd_page

    page_id = str(sid).partition("#")[0]

    compositions = [item for (_deal, deck), item in _LAST_COMPOSITION.items() if deck == "CDD"]
    composition = compositions[-1] if compositions else None
    if composition is None or page_id not in composition.pages:
        return []
    view = view_from_cdd_page(page_id, slide, composition)
    return [
        {"slide_id": sid, "code": "RL-1", "message": detail}
        for detail in page_rewrite_faults(view, composition.pages[page_id])
    ]


def assert_deck_release_ok(slides: dict[str, Any]) -> None:
    issues = sanitise_deck_slides(slides)
    if issues:
        raise ValueError(f"O10: deck release blocked ({len(issues)} issues): {issues[0]['message']}")


# ---- O11 withheld inventory ---------------------------------------------------

def build_withheld_inventory(
    withheld_pages: Iterable[dict[str, Any]],
) -> list[dict[str, Any]]:
    """One data_gap + linked info_request per withheld page (O11)."""
    rows: list[dict[str, Any]] = []
    for page in withheld_pages:
        if not isinstance(page, dict):
            continue
        page_id = str(page.get("page_id") or page.get("slide_id") or page.get("id") or "").strip()
        if not page_id:
            continue
        reason = str(page.get("reason") or page.get("gap") or "missing evidence").strip()
        missing = page.get("missing_evidence") or page.get("missing") or []
        if isinstance(missing, str):
            missing = [missing]
        gap_id = f"gap-{page_id}"
        ir_id = f"ir-{page_id}"
        rows.append(
            {
                "page_id": page_id,
                "data_gap_id": gap_id,
                "info_request_id": ir_id,
                "reason": reason,
                "missing_evidence": list(missing),
                "title": str(page.get("title") or page_id),
            }
        )
    return rows


def exceptions_appendix_rows(inventory: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Row-per-page exceptions appendix."""
    return [
        {
            "page": row["page_id"],
            "title": row.get("title") or row["page_id"],
            "gap": row["data_gap_id"],
            "info_request": row["info_request_id"],
            "missing": "; ".join(row.get("missing_evidence") or []) or row.get("reason") or "",
        }
        for row in inventory
    ]


def _expected_for_slide(sid: str, slide: dict[str, Any]) -> str | None:
    blob = f"{sid} {slide.get('title') or ''} {slide.get('module') or ''}".lower()
    if any(t in blob for t in ("market", "competitor", "landscape", "sizing")):
        return "market"
    if any(t in blob for t in ("financ", "revenue", "ebitda", "margin", "history", "qoe")):
        return "financial"
    return None


def _looks_like_financial_slot(text: str) -> bool:
    return bool(re.search(r"(?i)\b(ebitda|gross margin|fy\d{4}|\$\d)", text))


def _looks_like_market_slot(text: str) -> bool:
    return bool(re.search(r"(?i)\b(tam|sam|som|cagr|competitor landscape)\b", text))


def _is_program_meta(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    keys = set(item)
    return bool(keys & {"applies_to", "page_variant", "slot_id", "template_id"}) and len(keys) <= 4
