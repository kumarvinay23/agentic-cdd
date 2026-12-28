"""Keep titles, observations and member labels tied to the exhibit on the page.

A composed title whose figures or subject are absent from the exhibit is
rewritten. QoE CIM and sensitivity slides bind to the figures on that slide.
Raw facility keys stay in notes. Nothing here names a company or a deal figure.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, Optional

_LITERAL_RE = re.compile(r"(?<![A-Za-z0-9_\-./])(\d[\d,]*(?:\.\d+)?)\s*(bn|[kKmM](?![a-z]))?(\s*%)?")
_SCALES = {"": 1.0, "k": 1e3, "m": 1e6, "bn": 1e9}
_YEAR_RE = re.compile(r"^(19|20)\d{2}$")
_PIPE_MEMBER = re.compile(r"\s*\|.*$")
_RAW_BALANCE = re.compile(r"\s+\d[\d,]*(?:\.\d+)?\s*$")
_SUBJECTS = {
    "retention": ("retention", "nrr", "grr", "churn"),
    "revenue": ("revenue", "cagr"),
    "cost": ("cost of sales", "labour", "opex", "cost"),
    "ebitda": ("ebitda", "earnings"),
    "debt": ("net debt", "debt-like", "leverage", "facility balance", "borrowings"),
    "market": ("tam", "sam", "som", "market"),
}


def display_member(member: str) -> str:
    """A printable member name: the stored key without pipes or a trailing balance."""
    text = " ".join(str(member or "").split())
    if "|" in text:
        text = text.split("|", 1)[0].strip()
    text = re.sub(r"\.(pdf|xlsx|xls|csv|docx)$", "", text, flags=re.I)
    text = _RAW_BALANCE.sub("", text).strip(" -")
    return text or str(member or "")


def clean_printed_members(text: str) -> str:
    """Replace raw `name | date | balance` keys inside a printed sentence."""
    def replace(match: re.Match[str]) -> str:
        raw = match.group(0)
        cleaned = display_member(raw)
        return cleaned + (" " if raw[-1:].isspace() else "")

    return re.sub(r"\b[\w./-]+(?:\s*\|\s*[^|—,]*)+", replace, str(text or ""))


def _figures(text: str) -> list[float]:
    found: list[float] = []
    for match in _LITERAL_RE.finditer(str(text or "")):
        digits = match.group(1).replace(",", "")
        if _YEAR_RE.match(digits):
            continue
        scale = _SCALES[(match.group(2) or "").lower()]
        value = float(digits) * scale
        if match.group(3):
            value = value / 100.0
        found.append(value)
    return found


def _numbers(node: Any) -> list[float]:
    if isinstance(node, bool) or node is None:
        return []
    if isinstance(node, (int, float)):
        return [abs(float(node))]
    if isinstance(node, str):
        return [abs(value) for value in _figures(node)]
    if isinstance(node, Mapping):
        return [n for key, value in node.items() if key not in {"refs", "row_refs", "figure_ids", "id"} for n in _numbers(value)]
    if isinstance(node, (list, tuple)):
        return [n for value in node for n in _numbers(value)]
    return []


def _has_figure(value: float, shown: Iterable[float]) -> bool:
    for number in shown:
        if abs(value - number) <= max(0.05, abs(value) * 0.02):
            return True
        # A printed percent can be a ratio while the exhibit stores points.
        if abs(value) < 1 <= abs(number) and abs(value - number / 100.0) <= 0.005:
            return True
        if abs(number) < 1 <= abs(value) and abs(value / 100.0 - number) <= 0.005:
            return True
        # Money can print in units, thousands or millions.
        if abs(value) >= 1:
            for factor in (1e3, 1e6):
                if abs(value - number * factor) <= max(0.05, abs(value) * 0.02):
                    return True
                if abs(value - number / factor) <= max(0.05, abs(value) * 0.02):
                    return True
    return False


def _blob(node: Any) -> str:
    if isinstance(node, str):
        return node
    if isinstance(node, Mapping):
        return " ".join(_blob(value) for key, value in node.items() if key not in {"refs", "row_refs"})
    if isinstance(node, (list, tuple)):
        return " ".join(_blob(item) for item in node)
    return "" if node is None else str(node)


def _subjects(text: str) -> set[str]:
    plain = str(text or "").lower()
    found: set[str] = set()
    for name, words in _SUBJECTS.items():
        for word in words:
            if re.search(rf"\b{re.escape(word)}\b", plain):
                found.add(name)
                break
    if re.search(r"\bretention\b", plain):
        found.discard("revenue")
        found.add("retention")
    return found


def _claim_figures(text: str) -> list[float]:
    """Title figures that can contradict an exhibit. Small counts such as '2 segments' are ignored."""
    found: list[float] = []
    for match in _LITERAL_RE.finditer(str(text or "")):
        digits = match.group(1).replace(",", "")
        if _YEAR_RE.match(digits):
            continue
        scale = _SCALES[(match.group(2) or "").lower()]
        value = float(digits) * scale
        if match.group(3):
            value = value / 100.0
        scaled = bool(match.group(2) or match.group(3))
        if scaled or abs(value) >= 13 or abs(value) < 1:
            found.append(value)
    return found


def title_fits_exhibit(title: str, exhibit_text: str, exhibit_numbers: Iterable[float]) -> bool:
    """False when the title's figures or subject are absent from the exhibit."""
    shown = list(exhibit_numbers)
    figures = _claim_figures(title)
    if figures and shown and not any(_has_figure(value, shown) for value in figures):
        return False
    title_subjects = _subjects(title)
    exhibit_subjects = _subjects(exhibit_text)
    if title_subjects and exhibit_subjects and title_subjects.isdisjoint(exhibit_subjects):
        return False
    figures_unmatched = bool(figures) and (not shown or not any(_has_figure(value, shown) for value in figures))
    if title_subjects and not exhibit_subjects and figures_unmatched:
        return False
    return True


def mechanical_exhibit_title(title: str) -> bool:
    """True when the title restates a loaded figure instead of making a claim."""
    raw = " ".join(str(title or "").split())
    if not raw:
        return False
    lowered = raw.lower()
    if "the figure on the exhibit" in lowered or "on this page is" in lowered:
        return True
    claim = raw.split(" — ", 1)[0].strip()
    return bool(re.fullmatch(r"(?i).{1,56} is \$?\d[\d,.]*(?:[kKmMbB]|m)?", claim))


def bind_cdd_title(
    payload: dict[str, Any],
    alternates: Optional[Iterable[str]] = None,
    page_id: str = "",
) -> None:
    """Drop or rewrite a CDD title that the exhibit does not support."""
    title_block = payload.get("title")
    title = str(title_block.get("text") if isinstance(title_block, dict) else title_block or "")
    if not title:
        return
    elements = payload.get("elements") or {}
    exhibit_nodes = [
        element for name, element in elements.items()
        if not (isinstance(element, dict) and element.get("type") in {"bullets", "text"} and name in {"takeaway", "ask"})
        and not (isinstance(element, dict) and element.get("type") == "bullets")
    ]
    exhibit_text = _blob(exhibit_nodes)
    exhibit_numbers = _numbers(exhibit_nodes)
    if title_fits_exhibit(title, exhibit_text, exhibit_numbers) and not mechanical_exhibit_title(title):
        cleaned = clean_printed_members(title)
        if cleaned != title and isinstance(title_block, dict):
            title_block["text"] = cleaned
        return
    for option in alternates or []:
        if (
            option
            and title_fits_exhibit(option, exhibit_text, exhibit_numbers)
            and not mechanical_exhibit_title(option)
        ):
            if isinstance(title_block, dict):
                title_block["text"] = clean_printed_members(option)
            else:
                payload["title"] = {"text": clean_printed_members(option)}
            return
    fallback = _exhibit_title(exhibit_text, exhibit_numbers, title, page_id, exhibit_nodes)
    if isinstance(title_block, dict):
        title_block["text"] = fallback
    else:
        payload["title"] = {"text": fallback}


def _format_exhibit_figure(printed: float) -> str:
    if printed >= 1_000_000:
        return f"{printed / 1_000_000:.1f}m"
    if printed >= 1_000:
        return f"{printed / 1_000:.1f}k"
    return f"{printed:,.1f}" if printed >= 10 else f"{printed:g}"


def _exhibit_names(nodes: Iterable[Any]) -> list[str]:
    names: list[str] = []
    skip = {"risk", "severity", "note", "metric", "cost", "amount", "share", "name"}
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        rows = node.get("rows") or []
        for row in rows:
            cell = row[0] if isinstance(row, (list, tuple)) and row else row
            text = " ".join(str(cell or "").split())
            if text and text.lower() not in skip and text not in names:
                names.append(text)
    return names


def _chart_points(nodes: Iterable[Any]) -> tuple[str, list[float]]:
    """Series name and numeric points from the first loaded chart."""
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        series = node.get("series")
        if isinstance(series, list) and series:
            picked_name = ""
            picked_values: list[float] = []
            for item in series:
                first = item if isinstance(item, Mapping) else {}
                name = str(first.get("name") or node.get("title") or node.get("unit_label") or "").strip()
                values = [float(v) for v in (first.get("values") or []) if isinstance(v, (int, float))]
                if not values:
                    continue
                if name.lower() in {"base", "spacer", "invisible"}:
                    continue
                picked_name, picked_values = name, values
                break
            if picked_values:
                return picked_name, picked_values
        values = node.get("values")
        if isinstance(values, list) and values:
            name = str(node.get("title") or node.get("unit_label") or "").strip()
            nums = [float(v) for v in values if isinstance(v, (int, float))]
            if nums:
                return name, nums
        categories = node.get("categories")
        if isinstance(categories, list) and isinstance(values, list):
            nums = [float(v) for v in values if isinstance(v, (int, float))]
            if nums:
                return str(node.get("title") or "").strip(), nums
    return "", []


def _claim_title(claim: str, tail: str) -> str:
    """A release title is a claim and a qualifier, split on the required separator."""
    left = " ".join(str(claim or "").split()).rstrip(".")
    right = " ".join(str(tail or "").split()).rstrip(".")
    if not left:
        left = "The loaded exhibit"
    if not right:
        right = "the latest loaded figure"
    return f"{left} — {right}"


def _exhibit_title(
    exhibit_text: str,
    exhibit_numbers: list[float],
    prior: str,
    page_id: str = "",
    exhibit_nodes: Optional[Iterable[Any]] = None,
) -> str:
    nodes = list(exhibit_nodes or [])
    subjects = _subjects(exhibit_text)
    topic = ""
    if page_id and "_" in page_id:
        topic = " ".join(part for part in page_id.split("_", 1)[1].replace("-", "_").split("_") if part and not part.isdigit())
    # The exhibit subject wins when a page slot is reused for a different chart.
    # An unfit prior title does not donate its subject to the rewrite.
    series_name, series_values = _chart_points(nodes)
    label = series_name or next(iter(subjects), "") or topic or "the exhibit"
    names = _exhibit_names(nodes)
    figures = _figures(exhibit_text) or list(exhibit_numbers)
    if names and not series_values:
        listed = ", ".join(names[:4])
        return _claim_title(listed, "named on this page")
    if len(series_values) >= 2:
        first = _format_exhibit_figure(series_values[0])
        last = _format_exhibit_figure(series_values[-1])
        subject = (series_name or label or "The loaded series").strip()
        if first != last:
            return _claim_title(
                f"{subject[:1].upper() + subject[1:]} moved from {first} to {last}",
                "the first and last points on this chart",
            )
        return _claim_title(
            f"{subject[:1].upper() + subject[1:]} holds at {last}",
            "the points on this chart",
        )
    if figures:
        printed = series_values[-1] if series_values else max(figures, key=abs)
        shown = _format_exhibit_figure(printed)
        subject = (series_name or label or "").strip()
        if subject and subject != "the exhibit":
            return _claim_title(
                f"{subject[:1].upper() + subject[1:]} prints {shown}",
                "the latest point on this chart",
            )
        return _claim_title(f"The loaded exhibit prints {shown}", "the largest figure on the chart")
    if names:
        listed = ", ".join(names[:4])
        return _claim_title(listed, "named on this page")
    return _claim_title(f"{label.capitalize()} is the subject of this page", "no figure is printed")


def bind_fdd_slide(slide: Any) -> Any:
    """Bind CIM, sensitivity and member labels on one FDD slide to its exhibit."""
    slide_id = str(getattr(slide, "slide_id", "") or "")
    updates: dict[str, Any] = {}
    headline = clean_printed_members(str(getattr(slide, "headline", "") or ""))
    observations = [clean_printed_members(str(line)) for line in (slide.observations or [])]
    notes = list(slide.notes or [])
    raw_headline = str(getattr(slide, "headline", "") or "")
    if raw_headline != headline and raw_headline not in notes:
        notes.append(f"Stored member key: {raw_headline}")
    table = getattr(slide, "table", None)
    rows = list(getattr(table, "rows", None) or [])
    meta = dict(getattr(slide, "observation_meta", None) or {})
    if slide_id == "ch_qoe_cim" and rows:
        headline, observations = _bind_cim(headline, observations, rows)
        meta = {line: meta.get(line) or {"pin": True} for line in observations}
        for line in observations:
            lowered = line.lower()
            if lowered.startswith("ask") or "{{req:" in line or re.search(r"\bR\d{2,}\b", line):
                meta[line] = {**meta.get(line, {}), "label": "Ask", "pin": True}
            elif "driven by" in lowered:
                meta[line] = {**meta.get(line, {}), "label": "Why", "pin": True}
            elif "which means" in lowered:
                meta[line] = {**meta.get(line, {}), "label": "So what", "pin": True}
            elif "against" in lowered:
                meta[line] = {**meta.get(line, {}), "label": "Against what", "pin": True}
    if slide_id == "ch_qoe_sens" and rows:
        headline, observations = _bind_sensitivity(headline, observations, rows)
        meta = {line: meta.get(line) or {"pin": True} for line in observations}
        for line in observations:
            lowered = line.lower()
            if lowered.startswith("ask") or "{{req:" in line or re.search(r"\bR\d{2,}\b", line):
                meta[line] = {**meta.get(line, {}), "label": "Ask", "pin": True}
            elif "which means" in lowered:
                meta[line] = {**meta.get(line, {}), "label": "So what", "pin": True}
            elif "driven by" in lowered:
                meta[line] = {**meta.get(line, {}), "label": "Why", "pin": True}
            elif "compared with" in lowered or "against" in lowered:
                meta[line] = {**meta.get(line, {}), "label": "Against what", "pin": True}
            elif "moved ebitda" in lowered:
                meta[line] = {**meta.get(line, {}), "label": "What changed", "pin": True}
    updates["headline"] = headline
    updates["observations"] = observations
    updates["observation_meta"] = meta
    if notes != list(slide.notes or []):
        updates["notes"] = notes
    return slide.model_copy(update=updates) if updates else slide


def bind_fdd_slides(slides: Iterable[Any]) -> list[Any]:
    return [bind_fdd_slide(slide) for slide in slides]


def _row_amount(rows: list[list[str]], *needles: str) -> Optional[str]:
    for row in rows:
        label = str(row[0] if row else "").lower()
        if any(needle in label for needle in needles) and len(row) > 1:
            return str(row[1])
    return None


def _bind_cim(headline: str, observations: list[str], rows: list[list[str]]) -> tuple[str, list[str]]:
    management = _row_amount(rows, "management")
    diligence = _row_amount(rows, "diligence")
    cim = _row_amount(rows, "cim")
    delta = _row_amount(rows, "cim −", "cim -", "cim − diligence", "cim - diligence")
    bits = []
    if cim and diligence:
        bits.append(f"CIM EBITDA {cim} against diligence {diligence}")
    if management:
        bits.append(f"management {management}")
    title = "; ".join(bits) if bits else headline
    if delta:
        title = f"{title} — difference {delta}"
    elif " — " not in title:
        title = f"{title} — FY exhibit"
    asks = [line for line in observations if line.lower().startswith("ask") or "{{req:" in line or re.search(r"\bR\d{2,}\b", line)]
    lines = []
    if management and diligence:
        lines.append(f"Management EBITDA {management} against diligence EBITDA {diligence} on the FY exhibit.")
        lines.append(f"The FY gap is driven by the difference between management {management} and diligence {diligence}.")
    if cim and diligence:
        lines.append(f"CIM EBITDA {cim} against diligence EBITDA {diligence} on the FY exhibit.")
    if delta:
        lines.append(f"The CIM to diligence difference on this exhibit is {delta} against the FY views.")
    if diligence:
        lines.append(f"CIM EBITDA does not replace diligence EBITDA {diligence}, which means the earnings case stays on the diligence figure.")
    return title, lines + asks


def _bind_sensitivity(headline: str, observations: list[str], rows: list[list[str]]) -> tuple[str, list[str]]:
    cases = []
    for row in rows:
        if len(row) < 2:
            continue
        cases.append((str(row[0]), str(row[1]), str(row[2]) if len(row) > 2 else ""))
    if not cases:
        return headline, observations
    base = next((item for item in cases if "diligence" in item[0].lower() or item[2].lower() == "base"), cases[0])
    others = [item for item in cases if item is not base]
    low = min(cases, key=lambda item: _first_number(item[1]) or 0.0)
    high = max(cases, key=lambda item: _first_number(item[1]) or 0.0)
    title = (
        f"Named cases move EBITDA between {low[1]} and {high[1]} — diligence {base[1]}"
    )
    asks = [line for line in observations if line.lower().startswith("ask") or "{{req:" in line or re.search(r"\bR\d{2,}\b", line)]
    lines = [
        f"Diligence EBITDA {base[1]} compared with {low[0]} at {low[1]} and {high[0]} at {high[1]}.",
        f"The range is driven by the named cases on this exhibit, from {low[1]} to {high[1]}.",
        f"The named cases on this exhibit, not a separate shock, set the EBITDA range from {low[1]} to {high[1]}, which means the earnings case uses that range.",
    ]
    if others:
        lines.insert(0, f"{others[0][0]} moved EBITDA to {others[0][1]} against diligence {base[1]}.")
    return title, lines + asks


def _first_number(text: str) -> Optional[float]:
    found = _figures(text)
    return found[0] if found else None


_FY_RE = re.compile(r"\bFY\s*(\d{2}|\d{4})\b", re.I)
_ON_FY_RE = re.compile(r"\bon\s+FY\s*(\d{2}|\d{4})\b", re.I)
_IN_FY_RE = re.compile(r"\bin\s+FY\s*(\d{2}|\d{4})\b", re.I)
_GAP_TEXT = "No matching insight for this subject and period."
_REASON_LABELS = {"Why", "Against what"}
_PAGE_SUBJECTS = {
    "retention": ("retention", "nrr", "grr", "churn"),
    "customers": ("new customer", "new customers", "new logo", "new logos", "logo"),
    "competitor": ("competitor", "peer", "archetype"),
    "pricing": ("pricing", "price"),
}


def _fy_year(raw: str) -> int:
    value = int(raw)
    return 2000 + value if value < 100 else value


def _fy_years(text: str) -> set[int]:
    return {_fy_year(match.group(1)) for match in _FY_RE.finditer(str(text or ""))}


def _page_subjects(title: str, exhibit_text: str, page_id: str) -> set[str]:
    found = _subjects(title) | _subjects(exhibit_text)
    topic = " ".join(part for part in str(page_id or "").replace("-", "_").split("_") if part and not part.isdigit())
    found |= _subjects(topic)
    blob = f"{title} {exhibit_text} {topic}".lower()
    for name, words in _PAGE_SUBJECTS.items():
        if any(word in blob for word in words):
            found.add(name)
    if "retention" in found:
        found.discard("revenue")
    if found & {"customers", "competitor", "pricing", "retention"}:
        found.discard("revenue")
    return found


def _line_subjects(text: str) -> set[str]:
    found = _subjects(text)
    blob = str(text or "").lower()
    for name, words in _PAGE_SUBJECTS.items():
        if any(word in blob for word in words):
            found.add(name)
    return found


def _title_result_years(title: str) -> set[int]:
    years = _fy_years(title)
    on_year = _ON_FY_RE.search(title or "")
    if on_year:
        years.add(_fy_year(on_year.group(1)) + 1)
    in_year = _IN_FY_RE.search(title or "")
    if in_year and not on_year:
        return {_fy_year(in_year.group(1))}
    return years


def _line_fits_page(text: str, title: str, page_subjects: set[str], result_years: set[int]) -> bool:
    if _GAP_TEXT in str(text or ""):
        return False
    line_subjects = _line_subjects(text)
    if page_subjects and line_subjects and page_subjects.isdisjoint(line_subjects):
        return False
    if page_subjects and not line_subjects:
        return False
    line_years = _fy_years(text)
    if result_years and line_years and max(line_years) not in result_years and not (line_years & result_years and max(line_years) <= max(result_years)):
        return False
    if result_years and not line_years and re.search(r"\b(?:YTD|LTM)\b", str(text or ""), re.I):
        return False
    if result_years and line_years and max(line_years) > max(result_years):
        return False
    return True


def _norm_line(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").replace("†", "")).strip().lower()


def dedupe_cdd_lines(payload: dict[str, Any]) -> None:
    """Drop repeated observation lines after bind, including takeaway copies."""
    elements = payload.setdefault("elements", {})
    seen: set[str] = set()
    bullets = next((name for name, element in elements.items() if isinstance(element, dict) and element.get("type") == "bullets"), None)
    if bullets:
        kept = []
        for item in elements[bullets].get("items") or []:
            text = str(item.get("text") if isinstance(item, dict) else item)
            label = str(item.get("label") or "") if isinstance(item, dict) else ""
            key = f"{label.lower()}|{_norm_line(text)}"
            if not _norm_line(text) or key in seen:
                continue
            seen.add(key)
            kept.append(item)
        elements[bullets]["items"] = kept
    for name in ("takeaway", "ask"):
        block = elements.get(name)
        if not isinstance(block, dict):
            continue
        key = _norm_line(str(block.get("text") or ""))
        if key and any(item.endswith(f"|{key}") or item == key for item in seen):
            block["text"] = ""
        elif key:
            seen.add(key)


def align_cdd_reasoning(payload: dict[str, Any], page_id: str = "") -> None:
    """Keep Why and Against what on the title subject and period."""
    title_block = payload.get("title")
    title = str(title_block.get("text") if isinstance(title_block, dict) else title_block or "")
    elements = payload.setdefault("elements", {})
    exhibit_nodes = [
        element for name, element in elements.items()
        if not (isinstance(element, dict) and element.get("type") in {"bullets", "text"} and name in {"takeaway", "ask"})
        and not (isinstance(element, dict) and element.get("type") == "bullets")
    ]
    page_subjects = _page_subjects(title, _blob(exhibit_nodes), page_id)
    result_years = _title_result_years(title)
    bullets = next((name for name, element in elements.items() if isinstance(element, dict) and element.get("type") == "bullets"), None)
    if not bullets:
        dedupe_cdd_lines(payload)
        return
    kept = []
    dropped_labels: set[str] = set()
    present_labels: set[str] = set()
    for item in elements[bullets].get("items") or []:
        row = dict(item) if isinstance(item, dict) else {"text": str(item)}
        label = str(row.get("label") or "")
        text = str(row.get("text") or "")
        if label in _REASON_LABELS:
            present_labels.add(label)
            if not _line_fits_page(text, title, page_subjects, result_years):
                dropped_labels.add(label)
                continue
        kept.append(row)
    remaining = {str(item.get("label") or "") for item in kept}
    for label in ("Why", "Against what"):
        if label in dropped_labels and label not in remaining:
            kept.append({
                "text": _GAP_TEXT,
                "refs": [],
                "kind": "gap",
                "label": label,
                "pin": True,
            })
            remaining.add(label)
        elif label in present_labels and label not in remaining:
            kept.append({
                "text": _GAP_TEXT,
                "refs": [],
                "kind": "gap",
                "label": label,
                "pin": True,
            })
    elements[bullets]["items"] = kept
    dedupe_cdd_lines(payload)
