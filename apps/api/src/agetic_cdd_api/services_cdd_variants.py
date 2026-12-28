"""N7 — Page variants by revenue model + sector pack.

Recurring-collection and food-supply programme packs are selected from
ontology vocabulary only — no deal names in production paths.
"""

from __future__ import annotations

from typing import Any


# Sector packs (ontology vocabulary ids — not deal names).
PACK_RECURRING_COLLECTION = "recurring_collection"
PACK_FOOD_SUPPLY_PROGRAMMES = "food_supply_programmes"
PACK_SOFTWARE_SAAS = "software_saas"

# Core pages always present.
_CORE = (
    "executive_summary",
    "contents",
    "glossary",
    "company_overview",
    "historical_performance",
    "exceptions",
)

_BY_PACK: dict[str, tuple[str, ...]] = {
    PACK_RECURRING_COLLECTION: (
        *_CORE,
        "customer_retention",
        "route_density",
        "unit_economics",
        "market_volume",
        "competitor_landscape",
        "management",
    ),
    PACK_FOOD_SUPPLY_PROGRAMMES: (
        *_CORE,
        "programme_mix",
        "customer_concentration",
        "contract_coverage",
        "market_volume",
        "competitor_landscape",
        "management",
        "supply_chain",
    ),
    PACK_SOFTWARE_SAAS: (
        *_CORE,
        "arr_bridge",
        "nrr_grr",
        "logo_retention",
        "market_volume",
        "competitor_landscape",
        "management",
    ),
}


def resolve_sector_pack(
    *,
    revenue_model: str | None = None,
    sector_pack: str | None = None,
    business_model: str | None = None,
) -> str:
    if sector_pack and str(sector_pack).strip():
        return str(sector_pack).strip()
    blob = f"{revenue_model or ''} {business_model or ''}".lower()
    if any(t in blob for t in ("food", "programme", "program", "supply")):
        return PACK_FOOD_SUPPLY_PROGRAMMES
    if any(t in blob for t in ("saas", "software", "subscription", "arr")):
        return PACK_SOFTWARE_SAAS
    if any(t in blob for t in ("collection", "route", "recurring", "waste", "compost")):
        return PACK_RECURRING_COLLECTION
    return PACK_RECURRING_COLLECTION


def page_variant_set(pack: str) -> list[str]:
    return list(_BY_PACK.get(pack) or _BY_PACK[PACK_RECURRING_COLLECTION])


def select_pages_for_deal(
    *,
    revenue_model: str | None = None,
    sector_pack: str | None = None,
    business_model: str | None = None,
    extra_pages: list[str] | None = None,
) -> dict[str, Any]:
    pack = resolve_sector_pack(
        revenue_model=revenue_model,
        sector_pack=sector_pack,
        business_model=business_model,
    )
    pages = page_variant_set(pack)
    for p in extra_pages or []:
        if p not in pages:
            pages.append(p)
    return {"sector_pack": pack, "pages": pages}
