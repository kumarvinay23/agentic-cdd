"""Render a schedule from databook facts when a page would otherwise be withheld.

A page stays withheld only when its schedule's required concepts are not in
the databook. Candidate slides come from ``composer_policy.pages``. The
fallback exhibit uses the template's own slots and prints concept labels,
never concept ids.
"""

from __future__ import annotations

from typing import Any

from agetic_cdd_api.services_comparisons import comparison_facts
from agetic_cdd_api.services_gap_search import concepts_in_databook, schedule_concepts_ready, schedule_index
from agetic_cdd_api.services_ontology import load_ontology


def databook_deal_id(deal_key: str) -> str:
    """Resolve a slug or a databook deal id to the id facts are stored under."""
    key = str(deal_key or "").strip()
    if not key:
        return key
    try:
        from agetic_cdd_api.services_published_pages import _deal_id

        return str(_deal_id(key) or key)
    except Exception:
        return key


def schedule_for_page(page_id: str, section: str | None = None, *, deck: str = "CDD") -> str | None:
    del section  # kept so callers can still pass the slide section
    from agetic_cdd_api.services_deck_pages import candidates_for

    found = candidates_for(str(deck or "CDD").upper(), str(page_id or ""))
    return found[0] if found else None


def fallback_page(
    deal_id: str,
    page_id: str,
    *,
    section: str | None = None,
    facts: list[dict[str, Any]] | None = None,
    deck: str = "CDD",
) -> dict[str, Any] | None:
    """A slide payload when the schedule can be rendered from the databook."""
    schedule_id = schedule_for_page(page_id, section, deck=deck)
    if not schedule_id:
        return None
    rows = facts if facts is not None else comparison_facts(databook_deal_id(deal_id))
    if not schedule_concepts_ready(schedule_id, rows):
        return None
    exhibit = _labelled_exhibit(schedule_id, rows, page_id=page_id)
    if exhibit is None:
        return None
    title = _page_topic(page_id) or str((schedule_index().get(schedule_id) or {}).get("name") or schedule_id)
    payload = {
        "title": {
            "text": f"{title} — stored facts support this page until a composed claim is bound",
            "refs": exhibit["refs"][0],
            "kind": "fact",
        },
        "subtitle": {
            "text": "The page is built from stored facts because the schedule's required concepts are present.",
            "refs": exhibit["refs"][0],
            "kind": "fact",
        },
        "elements": _slot_elements(page_id, exhibit, deck=deck),
        "fallback": {
            "schedule_id": schedule_id,
            "concepts": [
                concept
                for concept in (schedule_index().get(schedule_id) or {}).get("required_concepts") or []
                if concept in concepts_in_databook(rows)
            ],
        },
    }
    return payload


def apply_fdd_fallback(slides: list[Any], deal_key: str, *, facts: list[dict[str, Any]] | None = None) -> list[Any]:
    """Insert a table-plus-panel slide for every FDD schedule whose candidates were not built."""
    from agetic_cdd_api.fdd_schemas import SlideSpec, SlideTable
    from agetic_cdd_api.services_deck_pages import assign_schedules, schedule_candidates, unplaced_schedules

    rows = facts if facts is not None else comparison_facts(databook_deal_id(deal_key))
    built = [str(getattr(slide, "slide_id", "") or "") for slide in slides]
    placed = assign_schedules("FDD", built)
    missing = unplaced_schedules("FDD", placed)
    if not missing:
        return list(slides)
    present = set(built)
    extra: list[Any] = []
    for schedule_id in missing:
        if not schedule_concepts_ready(schedule_id, rows):
            continue
        page_id = next((item for item in schedule_candidates("FDD").get(schedule_id) or [] if item not in present), None)
        if not page_id:
            continue
        exhibit = _labelled_exhibit(schedule_id, rows)
        if exhibit is None:
            continue
        title = _page_topic(page_id) or str((schedule_index().get(schedule_id) or {}).get("name") or schedule_id)
        extra.append(
            SlideSpec(
                slide_id=page_id,
                layout="section_table_obs",
                chapter=_fdd_chapter(page_id),
                headline=f"{title} — stored facts support this page until a composed claim is bound",
                table=SlideTable(headers=["Line", "Value", "Period"], rows=exhibit["rows"]),
                observations=[],
                schedule_ids=[schedule_id],
                source="Databook",
            )
        )
        present.add(page_id)
    if not extra:
        return list(slides)
    return _insert_before_appendix(slides, extra)


def align_cdd_pages(slides: dict[str, Any]) -> dict[str, Any]:
    """Move payload elements onto the template slots so the renderer does not drop them."""
    from agetic_cdd_api.services_deck_pages import cdd_slots

    for page_id, payload in list(slides.items()):
        pages = payload if isinstance(payload, list) else [payload]
        for page in pages:
            if isinstance(page, dict):
                _align_page(str(page_id).partition("__")[0], page, cdd_slots(str(page_id).partition("__")[0]))
    return slides


def withheld_despite_databook(
    deal_id: str,
    withheld: list[dict[str, Any]],
    *,
    sections: dict[str, str] | None = None,
    facts: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Page ids that were withheld even though their schedule is in the databook."""
    rows = facts if facts is not None else comparison_facts(databook_deal_id(deal_id))
    bad = []
    sections = sections or {}
    for item in withheld:
        page_id = str(item.get("id") or item.get("page_id") or "")
        schedule_id = schedule_for_page(page_id, sections.get(page_id), deck="CDD")
        if schedule_id and schedule_concepts_ready(schedule_id, rows):
            bad.append(page_id)
    return bad


_CHILD_PREFIX = {
    "fin.pl.cost_of_sales": "fin.pl.cos.",
    "fin.pl.opex": "fin.pl.opex.",
}


def _page_subjects(page_id: str) -> set[str]:
    if not page_id:
        return set()
    from agetic_cdd_api.services_exhibit_bind import cdd_scope

    return set(cdd_scope({}, page_id).subjects)


def _concept_fits_page(concept_id: str, subjects: set[str]) -> bool:
    if not subjects:
        return True
    from agetic_cdd_api.services_exhibit_bind import concept_subjects

    found = set(concept_subjects(concept_id))
    return bool(found & subjects) if found else True


def _child_facts(facts: list[dict[str, Any]], concept_id: str, period_end: str) -> list[dict[str, Any]]:
    prefix = _CHILD_PREFIX.get(concept_id)
    if not prefix:
        return []
    pool = [
        row for row in facts
        if str(row.get("concept_id") or "").startswith(prefix)
        and row.get("value") is not None
        and not (row.get("dimensions") or {})
        and (not period_end or str(row.get("period_end") or "") == period_end)
    ]
    latest: dict[str, dict[str, Any]] = {}
    for row in pool:
        key = str(row.get("concept_id") or "")
        current = latest.get(key)
        if current is None or abs(float(row["value"])) > abs(float(current["value"])):
            latest[key] = row
    ranked = sorted(latest.values(), key=lambda row: abs(float(row["value"])), reverse=True)
    return ranked[:4]


def _labelled_exhibit(
    schedule_id: str,
    facts: list[dict[str, Any]],
    *,
    page_id: str = "",
) -> dict[str, Any] | None:
    schedule = schedule_index().get(schedule_id) or {}
    subjects = _page_subjects(page_id)
    table_rows = []
    refs = []
    values: list[float] = []
    required = [str(concept) for concept in schedule.get("required_concepts") or []]
    fitted = [concept for concept in required if _concept_fits_page(concept, subjects)]
    concepts = fitted or required
    for concept in concepts:
        fact = _latest(facts, concept)
        if fact is None:
            continue
        table_rows.append([_concept_label(concept), _fmt_fact(fact), str(fact.get("period_end") or "")])
        refs.append([str(fact.get("fact_id") or "")])
        try:
            values.append(float(fact.get("value")))
        except (TypeError, ValueError):
            values.append(0.0)
        for child in _child_facts(facts, concept, str(fact.get("period_end") or "")):
            table_rows.append([
                _concept_label(str(child.get("concept_id") or "")),
                _fmt_fact(child),
                str(child.get("period_end") or ""),
            ])
            refs.append([str(child.get("fact_id") or "")])
            try:
                values.append(float(child.get("value")))
            except (TypeError, ValueError):
                values.append(0.0)
    if not table_rows:
        return None
    return {"columns": ["Line", "Value", "Period"], "rows": table_rows, "refs": refs, "values": values}


def _slot_elements(page_id: str, exhibit: dict[str, Any], *, deck: str) -> dict[str, Any]:
    from agetic_cdd_api.services_deck_pages import cdd_slots

    slots = cdd_slots(page_id) if str(deck).upper() == "CDD" else {}
    table = {
        "type": "table",
        "columns": exhibit["columns"],
        "rows": exhibit["rows"],
        "row_refs": exhibit["refs"],
    }
    panel = {"type": "bullets", "items": []}
    if not slots:
        return {"table": table, "left": panel}
    elements: dict[str, Any] = {}
    exhibit_name = next((name for name, kind in slots.items() if kind == "table"), None)
    panel_name = next((name for name, kind in slots.items() if kind == "bullets"), None)
    if exhibit_name:
        elements[exhibit_name] = table
    elif "kpis" in slots:
        elements["kpis"] = {
            "type": "kpis",
            "items": [
                {"label": row[0], "value": row[1], "period": row[2], "refs": ref}
                for row, ref in zip(exhibit["rows"], exhibit["refs"])
            ][:5],
        }
    chart_name = next((name for name, kind in slots.items() if kind == "chart"), None)
    numeric = [float(item) for item in exhibit.get("values") or []]
    if chart_name and chart_name not in elements and numeric and len(numeric) == len(exhibit["rows"]):
        elements[chart_name] = {
            "type": "chart",
            "chart_type": "bar",
            "categories": [row[0] for row in exhibit["rows"]],
            "series": [{"name": "Stored value", "values": numeric}],
            "unit_label": "",
        }
    if panel_name:
        # When the template has no table or chart, the labelled facts sit in the panel until compose binds a claim.
        if not exhibit_name and "kpis" not in slots and chart_name not in elements:
            panel = {
                "type": "bullets",
                "items": [
                    {"text": f"{row[0]}: {row[1]} ({row[2]})".strip(), "refs": ref, "kind": "fact"}
                    for row, ref in zip(exhibit["rows"], exhibit["refs"])
                ],
            }
        elements[panel_name] = panel
    elif "takeaway" in slots:
        elements["takeaway"] = {"type": "text", "text": "", "refs": exhibit["refs"][0], "kind": "fact"}
    return elements


def _align_page(page_id: str, payload: dict[str, Any], slots: dict[str, str]) -> None:
    if not slots:
        return
    elements = dict(payload.get("elements") or {})
    table_slot = next((name for name, kind in slots.items() if kind == "table"), None)
    panel_slot = next((name for name, kind in slots.items() if kind == "bullets"), None)
    chart_slot = next((name for name, kind in slots.items() if kind == "chart"), None)

    def take(name: str) -> dict[str, Any] | None:
        item = elements.pop(name, None)
        return item if isinstance(item, dict) else None

    # A builder that still writes the old slot names is remapped onto the template.
    if table_slot and table_slot not in elements:
        for alias in ("table", "left", "rows", "flow"):
            item = elements.get(alias)
            if isinstance(item, dict) and item.get("type") == "table" and alias != table_slot:
                elements[table_slot] = take(alias)
                break
    if chart_slot and chart_slot not in elements:
        for alias in ("chart", "right", "left"):
            item = elements.get(alias)
            if isinstance(item, dict) and item.get("type") == "chart" and alias != chart_slot:
                elements[chart_slot] = take(alias)
                break
    moved: list[str] = []
    if panel_slot:
        panel = elements.get(panel_slot) if isinstance(elements.get(panel_slot), dict) else None
        items = list((panel or {}).get("items") or []) if panel and panel.get("type") == "bullets" else []
        for alias in ("takeaway", "ask", "left", "right"):
            item = elements.get(alias)
            if not isinstance(item, dict) or alias == panel_slot:
                continue
            if item.get("type") == "text" and item.get("text"):
                items.append({
                    "text": str(item["text"]),
                    "refs": list(item.get("refs") or []),
                    "kind": item.get("kind") or "fact",
                    "insight_ids": list(item.get("insight_ids") or []),
                    "label": "Ask" if alias == "ask" else item.get("label") or "",
                    "pin": alias == "ask",
                })
                take(alias)
            elif item.get("type") == "bullets" and alias != panel_slot:
                items.extend(item.get("items") or [])
                take(alias)
        if items or panel_slot not in elements:
            elements[panel_slot] = {"type": "bullets", "items": items}
    notes = [str(payload.get("notes") or "")]
    for name, item in list(elements.items()):
        if name in slots:
            continue
        if isinstance(item, dict):
            if item.get("text"):
                moved.append(str(item["text"]))
            for row in item.get("items") or []:
                text = str(row.get("text") if isinstance(row, dict) else row)
                if text:
                    moved.append(text)
        take(name)
    if moved:
        notes.extend(moved)
        payload["notes"] = "\n".join(part for part in notes if part).strip()
    payload["elements"] = {name: item for name, item in elements.items() if name in slots}


def _insert_before_appendix(slides: list[Any], extra: list[Any]) -> list[Any]:
    out: list[Any] = []
    inserted = False
    for slide in slides:
        chapter = str(getattr(slide, "chapter", "") or "")
        if not inserted and chapter == "appendix":
            out.extend(extra)
            inserted = True
        out.append(slide)
    if not inserted:
        out.extend(extra)
    return out


def _fdd_chapter(page_id: str) -> str:
    token = str(page_id or "")
    if token.startswith("ch_intro"):
        return "intro"
    if token.startswith("ch_es"):
        return "es"
    if token.startswith("ch_tx"):
        return "transaction"
    if token.startswith("ch_qoe"):
        return "qoe"
    if token.startswith("ch_trading"):
        return "trading"
    if token.startswith("ch_cash"):
        return "cash"
    if token.startswith("ch_bs"):
        return "bs"
    if token.startswith("ch_deal"):
        return "deal"
    return "appendix"


def _page_topic(page_id: str) -> str:
    """The slide's own topic, used as the fallback title before composer overlay."""
    token = str(page_id or "")
    if "_" in token:
        token = token.split("_", 1)[1]
    words = [part for part in token.replace("-", "_").split("_") if part and not part.isdigit()]
    return " ".join(words).strip().capitalize()


def _concept_label(concept_id: str) -> str:
    for item in load_ontology().b.get("concepts") or []:
        if str(item.get("id") or "") == concept_id:
            return str(item.get("label") or concept_id)
    return concept_id.replace(".", " ")


def _latest(facts: list[dict[str, Any]], concept_id: str) -> dict[str, Any] | None:
    rows = [row for row in facts if str(row.get("concept_id") or "") == concept_id and row.get("value") is not None]
    if not rows:
        return None
    undimensioned = [row for row in rows if not (row.get("dimensions") or {})]
    pool = undimensioned or rows
    year_end = [row for row in pool if str(row.get("period_end") or "").endswith("-12-31")]
    pool = year_end or pool
    actual = [row for row in pool if str(row.get("basis") or "ACTUAL").upper() in {"ACTUAL", ""}]
    pool = actual or pool
    latest = max(str(row.get("period_end") or "") for row in pool)
    tied = [row for row in pool if str(row.get("period_end") or "") == latest]

    def magnitude(row: dict[str, Any]) -> float:
        try:
            return abs(float(row.get("value")))
        except (TypeError, ValueError):
            return 0.0

    return max(tied, key=magnitude)


def _fmt_fact(fact: dict[str, Any]) -> str:
    from agetic_cdd_api.services_insights import format_value

    try:
        number = float(fact.get("value"))
    except (TypeError, ValueError):
        return str(fact.get("value") or "")
    unit = str(fact.get("unit_type") or "")
    if unit:
        extra = 2 if unit == "CURRENCY" else 0
        return format_value(number, unit, str(fact.get("currency") or "") or None, extra=extra)
    return _fmt(number)


def _fmt(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if abs(number) >= 100:
        return f"{number:,.1f}"
    return f"{number:,.4f}".rstrip("0").rstrip(".")
