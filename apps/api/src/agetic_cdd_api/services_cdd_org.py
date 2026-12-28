"""N4 — Org chart / management profiles.

ORG_CHART document type → box reader → management_profile.
SELECT only after a second-source confirm.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable


ORG_CHART_DOC_TYPE = "ORG_CHART"


@dataclass
class ManagementProfile:
    name: str
    title: str
    source_doc_id: str | None = None
    confirmed: bool = False
    confirm_doc_id: str | None = None
    fact_id: str | None = None


@dataclass
class OrgChartExtract:
    profiles: list[ManagementProfile] = field(default_factory=list)
    doc_type: str = ORG_CHART_DOC_TYPE


def parse_org_boxes(boxes: Iterable[dict[str, Any]]) -> OrgChartExtract:
    """Box reader: each box has name + title (or role)."""
    out = OrgChartExtract()
    for box in boxes:
        if not isinstance(box, dict):
            continue
        name = str(box.get("name") or box.get("person") or "").strip()
        title = str(box.get("title") or box.get("role") or box.get("position") or "").strip()
        if not name or not title:
            continue
        out.profiles.append(
            ManagementProfile(
                name=name,
                title=title,
                source_doc_id=box.get("doc_id") or box.get("source_doc_id"),
                confirmed=bool(box.get("confirmed")),
                confirm_doc_id=box.get("confirm_doc_id"),
                fact_id=box.get("fact_id"),
            )
        )
    return out


def confirm_profiles(
    profiles: list[ManagementProfile],
    second_source: Iterable[dict[str, Any]],
) -> list[ManagementProfile]:
    """Mark profiles confirmed when name+title appear in a second source."""
    index: dict[str, dict[str, Any]] = {}
    for row in second_source:
        if not isinstance(row, dict):
            continue
        key = _key(row.get("name"), row.get("title") or row.get("role"))
        if key:
            index[key] = row
    confirmed: list[ManagementProfile] = []
    for p in profiles:
        hit = index.get(_key(p.name, p.title))
        if hit:
            confirmed.append(
                ManagementProfile(
                    name=p.name,
                    title=p.title,
                    source_doc_id=p.source_doc_id,
                    confirmed=True,
                    confirm_doc_id=str(hit.get("doc_id") or hit.get("source") or "second_source"),
                    fact_id=p.fact_id or hit.get("fact_id"),
                )
            )
        else:
            confirmed.append(p)
    return confirmed


def selectable_management(profiles: Iterable[ManagementProfile]) -> list[ManagementProfile]:
    """SELECT only second-source confirmed profiles for the management page."""
    return [p for p in profiles if p.confirmed and p.name and p.title]


def management_page_rows(profiles: Iterable[ManagementProfile]) -> list[dict[str, str]]:
    return [
        {"name": p.name, "title": p.title, "fact_id": p.fact_id or ""}
        for p in selectable_management(profiles)
    ]


def titles_not_swapped(rows: list[dict[str, str]], expected: list[tuple[str, str]]) -> bool:
    """Must-fail helper: detect swapped org titles."""
    have = {(r.get("name", "").lower(), r.get("title", "").lower()) for r in rows}
    want = {(n.lower(), t.lower()) for n, t in expected}
    return have == want


def _key(name: Any, title: Any) -> str:
    n = str(name or "").strip().lower()
    t = str(title or "").strip().lower()
    if not n or not t:
        return ""
    return f"{n}|{t}"
