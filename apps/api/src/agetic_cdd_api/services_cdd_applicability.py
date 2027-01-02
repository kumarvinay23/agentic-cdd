"""N6 — Not-applicable pages via applies_to + business_model.

NOT_APPLICABLE pages are excluded from the gap score.
"""

from __future__ import annotations

from typing import Any, Iterable


# Pages that only apply to software / SaaS revenue models.
SOFTWARE_ONLY_PAGES = frozenset(
    {
        "saas_metrics",
        "nrr_grr",
        "logo_retention",
        "seat_expansion",
        "arr_bridge",
        "net_retention",
        "software_attach",
    }
)


def page_applies(
    page_id: str,
    *,
    business_model: str | None,
    applies_to: Iterable[str] | None = None,
) -> bool:
    """False → page is NOT_APPLICABLE for this business model."""
    models = {str(m).strip().lower() for m in (applies_to or []) if m}
    bm = str(business_model or "").strip().lower()
    pid = str(page_id or "").strip().lower()
    if not models:
        models = _slide_applies_to(page_id)
    if models:
        if not bm:
            return True
        return bm in models or any(m in bm or bm in m for m in models)
    # Default sector rules when applies_to is unset.
    if pid in SOFTWARE_ONLY_PAGES or any(tok in pid for tok in SOFTWARE_ONLY_PAGES):
        return _is_software_model(bm)
    return True


def deal_business_model(deal_key: str) -> str:
    """Confirmed or detected business model for a deal folder."""
    from agetic_cdd_api.services_deals import deals_root
    import json

    path = deals_root() / str(deal_key or "") / "profile.json"
    if not path.is_file():
        return ""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    field = (payload.get("fields") or {}).get("business_model") or {}
    if isinstance(field, dict):
        return str(field.get("value") or "")
    return str(field or "")


def classify_deal_pages(deal_key: str, page_ids: Iterable[str]) -> dict[str, str]:
    return classify_pages(page_ids, business_model=deal_business_model(deal_key), applies_map=_applies_map(page_ids))


def _slide_applies_to(page_id: str) -> set[str]:
    from agetic_cdd_api.services_deck_pages import cdd_slide_map

    spec = cdd_slide_map().get(str(page_id)) or {}
    return {str(item).strip().lower() for item in spec.get("applies_to") or [] if item}


def _applies_map(page_ids: Iterable[str]) -> dict[str, list[str]]:
    return {str(pid): sorted(_slide_applies_to(str(pid))) for pid in page_ids if _slide_applies_to(str(pid))}


def _is_software_model(bm: str) -> bool:
    if not bm:
        return True  # unknown — keep page rather than wrongly N/A
    return any(
        tok in bm
        for tok in ("software", "saas", "subscription_software", "cloud", "arr")
    )


def classify_pages(
    page_ids: Iterable[str],
    *,
    business_model: str | None,
    applies_map: dict[str, list[str]] | None = None,
) -> dict[str, str]:
    """Return {page_id: 'APPLICABLE' | 'NOT_APPLICABLE'}."""
    applies_map = applies_map or {}
    out: dict[str, str] = {}
    for pid in page_ids:
        ok = page_applies(
            pid,
            business_model=business_model,
            applies_to=applies_map.get(pid),
        )
        out[pid] = "APPLICABLE" if ok else "NOT_APPLICABLE"
    return out


def gap_score_pages(
    statuses: dict[str, str],
    *,
    withheld: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Gap score ignores NOT_APPLICABLE pages (N6 done-when)."""
    withheld_set = {str(x) for x in (withheld or [])}
    applicable = [p for p, s in statuses.items() if s == "APPLICABLE"]
    na = [p for p, s in statuses.items() if s == "NOT_APPLICABLE"]
    missing = [p for p in applicable if p in withheld_set]
    denom = len(applicable) or 1
    return {
        "applicable": applicable,
        "not_applicable": na,
        "withheld": missing,
        "coverage": 1.0 - (len(missing) / denom),
        "gap_score": len(missing) / denom,
    }
