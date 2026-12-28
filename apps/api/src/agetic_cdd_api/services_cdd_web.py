"""O9 — Governed web research for empty market/competitor schedules.

Stored as ``MKT_WEB_RESEARCH``. Never applied to financial pages.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any


WEB_DOC_TYPE = "MKT_WEB_RESEARCH"
_FINANCIAL_PAGE_TOKENS = (
    "revenue",
    "ebitda",
    "margin",
    "qoe",
    "historical",
    "financial",
    "bridge",
    "nwc",
    "cash",
)


@dataclass
class WebResearchHit:
    title: str
    url: str
    retrieved_on: date
    snippet: str = ""
    market_id: str | None = None


@dataclass
class WebResearchBundle:
    doc_type: str = WEB_DOC_TYPE
    hits: list[WebResearchHit] = field(default_factory=list)

    def as_citations(self) -> list[dict[str, str]]:
        return [
            {
                "title": h.title,
                "url": h.url,
                "retrieved_on": h.retrieved_on.isoformat(),
                "snippet": h.snippet,
                "doc_type": WEB_DOC_TYPE,
            }
            for h in self.hits
        ]


def is_financial_page(page_id: str | None, title: str | None = None) -> bool:
    blob = f"{page_id or ''} {title or ''}".lower()
    return any(tok in blob for tok in _FINANCIAL_PAGE_TOKENS)


def should_trigger_web_research(
    *,
    page_id: str,
    title: str | None = None,
    schedule_rows: list[Any] | None = None,
) -> bool:
    """Trigger only for empty market/competitor schedules — never financial pages."""
    if is_financial_page(page_id, title):
        return False
    blob = f"{page_id} {title or ''}".lower()
    if not any(tok in blob for tok in ("market", "competitor", "landscape", "sizing")):
        return False
    return not bool(schedule_rows)


def attach_web_research(
    page: dict[str, Any],
    hits: list[WebResearchHit] | list[dict[str, Any]],
) -> dict[str, Any]:
    """Stamp dated external citations onto a market/competitor page."""
    if is_financial_page(page.get("page_id") or page.get("id"), page.get("title")):
        raise ValueError("O9: web research must not attach to financial pages")
    bundle = WebResearchBundle()
    for raw in hits:
        if isinstance(raw, WebResearchHit):
            bundle.hits.append(raw)
            continue
        if not isinstance(raw, dict):
            continue
        retrieved = raw.get("retrieved_on") or date.today().isoformat()
        if isinstance(retrieved, str):
            retrieved_d = date.fromisoformat(retrieved[:10])
        else:
            retrieved_d = retrieved
        bundle.hits.append(
            WebResearchHit(
                title=str(raw.get("title") or ""),
                url=str(raw.get("url") or ""),
                retrieved_on=retrieved_d,
                snippet=str(raw.get("snippet") or ""),
                market_id=raw.get("market_id"),
            )
        )
    out = dict(page)
    out["doc_type"] = WEB_DOC_TYPE
    out["citations"] = list(out.get("citations") or []) + bundle.as_citations()
    out["web_research"] = bundle.as_citations()
    return out
