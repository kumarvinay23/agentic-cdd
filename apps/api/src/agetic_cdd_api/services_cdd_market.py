"""N8 / N9 — Multi-market sections and top-down market sizing."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Literal

MarketScope = Literal["CORE", "ADJACENT", "TOTAL"]


@dataclass
class MarketSection:
    market_id: str
    label: str
    scope: MarketScope = "CORE"
    sizing: dict[str, Any] = field(default_factory=dict)
    sources: list[dict[str, str]] = field(default_factory=list)


def one_section_per_market(
    markets: Iterable[dict[str, Any]],
) -> list[MarketSection]:
    """N8 — emit exactly one market section per market_id (incl. ADJACENT)."""
    seen: set[str] = set()
    sections: list[MarketSection] = []
    for raw in markets:
        if not isinstance(raw, dict):
            continue
        mid = str(raw.get("market_id") or raw.get("id") or "").strip()
        if not mid or mid in seen:
            continue
        seen.add(mid)
        scope = str(raw.get("scope") or "CORE").upper()
        if scope not in {"CORE", "ADJACENT", "TOTAL"}:
            scope = "CORE"
        sections.append(
            MarketSection(
                market_id=mid,
                label=str(raw.get("label") or raw.get("name") or mid),
                scope=scope,  # type: ignore[arg-type]
                sizing=dict(raw.get("sizing") or {}),
                sources=list(raw.get("sources") or []),
            )
        )
    return sections


def top_down_sizing(
    *,
    total_market: float,
    addressable_share: float,
    obtainable_share: float,
    sources: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """N9 — top-down TAM → SAM → SOM with public-data source cites."""
    if total_market < 0 or not (0 <= addressable_share <= 1) or not (0 <= obtainable_share <= 1):
        raise ValueError("N9: invalid top-down sizing inputs")
    sam = total_market * addressable_share
    som = sam * obtainable_share
    cites = list(sources or [])
    if not cites:
        raise ValueError("N9: top-down sizing requires public-data sources")
    return {
        "method": "top_down",
        "tam": total_market,
        "sam": sam,
        "som": som,
        "addressable_share": addressable_share,
        "obtainable_share": obtainable_share,
        "sources": cites,
    }


def attach_sizing(section: MarketSection, sizing: dict[str, Any]) -> MarketSection:
    return MarketSection(
        market_id=section.market_id,
        label=section.label,
        scope=section.scope,
        sizing=sizing,
        sources=list(sizing.get("sources") or section.sources),
    )
