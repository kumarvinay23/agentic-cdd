"""A8 — one register for findings, protections and information requests.

Finding IDs (F01…) and request IDs (R01…) are minted here and kept. A finding's
ask becomes a linked request. Two requests for the same metric, period and issue
collapse to one. Slides cite these IDs; they do not mint their own.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping

from agetic_cdd_api.fdd_schemas import (
    Finding,
    FindingSeverity,
    FindingsDoc,
    RequestListDoc,
    RequestListItem,
)

_F_ID = re.compile(r"^F(\d+)$")
_R_ID = re.compile(r"^R(\d+)$")
_GENERIC_HELD_ASK = "supply the missing schedules or confirm the section is out of scope"

# Finding area → chapters whose slides may cite that finding's request.
_AREA_CHAPTERS: dict[str, tuple[str, ...]] = {
    "trading": ("trading", "transaction"),
    "d": ("qoe", "trading"),
    "balance sheet": ("bs",),
    "cash flow": ("cash",),
    "funding": ("deal", "appendix", "cash"),
    "transaction": ("transaction", "deal"),
    "qoe": ("qoe",),
    "leases": ("bs",),
}

_KEYWORD_CHAPTERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("lease", ("bs",)),
    ("rent", ("bs",)),
    ("loan", ("bs",)),
    ("asset register", ("bs",)),
    ("receivable", ("bs",)),
    ("payable", ("bs",)),
    ("working capital", ("bs", "appendix")),
    ("dividend", ("cash", "bs", "deal")),
    ("cash", ("cash",)),
    ("grant", ("cash", "deal", "appendix")),
    ("funding", ("deal", "appendix")),
    ("preferred", ("deal", "transaction")),
    ("charter", ("deal", "transaction")),
    ("ebitda", ("qoe",)),
    ("earnings", ("qoe",)),
    ("labour", ("qoe", "trading")),
    ("sg&a", ("qoe", "trading")),
    ("revenue", ("trading", "transaction")),
    ("growth", ("trading", "transaction")),
    ("customer", ("trading",)),
    ("concentration", ("trading",)),
    ("volume", ("trading", "transaction")),
)


def _num(display_id: str, pattern: re.Pattern[str]) -> int | None:
    match = pattern.fullmatch(str(display_id or "").strip())
    return int(match.group(1)) if match else None


def _next_id(prefix: str, pattern: re.Pattern[str], used: set[str]) -> str:
    highest = 0
    for item in used:
        n = _num(item, pattern)
        if n is not None:
            highest = max(highest, n)
    n = highest + 1
    candidate = f"{prefix}{n:02d}"
    while candidate in used:
        n += 1
        candidate = f"{prefix}{n:02d}"
    used.add(candidate)
    return candidate


def issue_stem(text: str) -> str:
    """Comparable issue text: case, punctuation and leading verbs removed."""
    cleaned = re.sub(r"[^a-z0-9&]+", " ", str(text or "").lower())
    cleaned = re.sub(
        r"\b(provide|confirm|support|reconcile|please|explain|supply|improve)\b",
        " ",
        cleaned,
    )
    return " ".join(cleaned.split())


def request_key(item: RequestListItem) -> tuple[Any, ...]:
    """One request per finding, claim, input, or metric × period × issue."""
    if item.finding_id:
        return ("finding", item.finding_id)
    if item.claim_id:
        return ("claim", item.claim_id)
    if item.metric_key and item.fiscal_year is not None:
        return (
            "metric",
            str(item.metric_key).strip().lower(),
            int(item.fiscal_year),
            issue_stem(item.title),
        )
    if item.input_key is not None:
        return ("input", str(getattr(item.input_key, "value", item.input_key)))
    return ("title", issue_stem(item.title))


def _asks_overlap(left: str, right: str) -> bool:
    a, b = issue_stem(left), issue_stem(right)
    if not a or not b:
        return False
    if a == b or a in b or b in a:
        return True
    aw, bw = set(a.split()), set(b.split())
    if len(aw) < 3 or len(bw) < 3:
        return False
    return len(aw & bw) >= 3 and len(aw & bw) / len(aw | bw) >= 0.5


def _finding_needs_request(finding: Finding) -> bool:
    ask = " ".join(str(finding.ask_management or "").split())
    if finding.severity == FindingSeverity.HIGH:
        return True
    if not ask:
        return False
    if finding.severity == FindingSeverity.INFO and ask.lower().startswith(_GENERIC_HELD_ASK):
        return False
    return finding.severity in {FindingSeverity.HIGH, FindingSeverity.MODERATE}


def _ask_title(finding: Finding) -> str:
    ask = " ".join(str(finding.ask_management or "").split())
    if ask:
        return ask
    return f"Provide support for: {finding.title}"


def assign_finding_ids(
    findings: list[Finding],
    *,
    prior: list[Finding] | None = None,
) -> list[Finding]:
    """Keep a finding's display ID; mint the next unused F## for a new finding."""
    prior_by_id = {
        f.finding_id: f.display_id
        for f in (prior or [])
        if f.finding_id and _num(f.display_id, _F_ID) is not None
    }
    used = set(prior_by_id.values())
    used.update(
        f.display_id for f in findings if _num(getattr(f, "display_id", ""), _F_ID) is not None
    )
    out: list[Finding] = []
    for finding in findings:
        kept = prior_by_id.get(finding.finding_id) or (
            finding.display_id if _num(finding.display_id, _F_ID) is not None else ""
        )
        if kept:
            used.add(kept)
            out.append(finding.model_copy(update={"display_id": kept}))
        else:
            out.append(finding.model_copy(update={"display_id": _next_id("F", _F_ID, used)}))
    return out


def _match_prior(
    item: RequestListItem,
    prior: list[RequestListItem],
    claimed: set[int],
) -> RequestListItem | None:
    key = request_key(item)
    for index, old in enumerate(prior):
        if index in claimed:
            continue
        if item.request_id and old.request_id == item.request_id:
            claimed.add(index)
            return old
        if request_key(old) == key:
            claimed.add(index)
            return old
    return None


def mint_request_ids(
    items: list[RequestListItem],
    *,
    prior: list[RequestListItem] | None = None,
) -> list[RequestListItem]:
    """Keep each request's display ID across rebuilds; mint R## once for a new request."""
    prior_items = list(prior or [])
    used = {
        old.display_id
        for old in prior_items
        if _num(old.display_id or "", _R_ID) is not None
    }
    used.update(
        item.display_id
        for item in items
        if _num(item.display_id or "", _R_ID) is not None
    )
    # A request_id that is already R## is the public ID. Keep it.
    for item in items:
        if _num(item.request_id, _R_ID) is not None:
            used.add(item.request_id)
    claimed: set[int] = set()
    minted: list[RequestListItem] = []
    for item in items:
        display = item.display_id if _num(item.display_id or "", _R_ID) is not None else ""
        request_id = item.request_id
        if not display and _num(item.request_id, _R_ID) is not None:
            display = item.request_id
        old = _match_prior(item, prior_items, claimed)
        if old is not None:
            if _num(old.display_id or "", _R_ID) is not None:
                display = old.display_id or display
            if old.request_id:
                request_id = old.request_id
            if old.finding_id and not item.finding_id:
                item = item.model_copy(update={"finding_id": old.finding_id})
        if not display:
            display = _next_id("R", _R_ID, used)
        else:
            used.add(display)
        minted.append(item.model_copy(update={"display_id": display, "request_id": request_id}))
    return minted


def dedupe_requests(items: list[RequestListItem]) -> list[RequestListItem]:
    """Keep the first request for each metric, period and issue."""
    kept: list[RequestListItem] = []
    seen: dict[tuple[Any, ...], int] = {}
    for item in items:
        key = request_key(item)
        if key in seen:
            continue
        seen[key] = len(kept)
        kept.append(item)
    return kept


def link_finding_requests(
    findings: list[Finding],
    items: list[RequestListItem],
) -> tuple[list[Finding], list[RequestListItem]]:
    """Each finding ask becomes one linked request. High findings always get one."""
    requests = [item.model_copy() for item in items]
    by_finding = {item.finding_id: i for i, item in enumerate(requests) if item.finding_id}
    linked: list[Finding] = []
    for finding in findings:
        if not _finding_needs_request(finding):
            linked.append(finding.model_copy(update={"request_ref": finding.request_ref}))
            continue
        index = by_finding.get(finding.finding_id)
        if index is None:
            ask = _ask_title(finding)
            for i, item in enumerate(requests):
                if item.finding_id:
                    continue
                if _asks_overlap(ask, item.title) or _asks_overlap(finding.title, item.title):
                    index = i
                    break
        if index is None:
            high = finding.severity == FindingSeverity.HIGH
            requests.append(
                RequestListItem(
                    request_id=f"req_{finding.finding_id}",
                    title=_ask_title(finding),
                    detail=finding.title,
                    owner="deal_lead",
                    figure_impact=finding.quantified_effect or finding.implication or None,
                    blocking_sections=["SEC-ES"] if high else [],
                    status="pending",
                    finding_id=finding.finding_id,
                )
            )
            index = len(requests) - 1
            by_finding[finding.finding_id] = index
        else:
            requests[index] = requests[index].model_copy(update={"finding_id": finding.finding_id})
            by_finding[finding.finding_id] = index
        display = requests[index].display_id or ""
        linked.append(finding.model_copy(update={"request_ref": display or None}))
    # Display IDs may still be blank on requests just appended. Mint after linking.
    requests = mint_request_ids(requests, prior=requests)
    display_by_finding = {
        item.finding_id: item.display_id for item in requests if item.finding_id and item.display_id
    }
    linked = [
        finding.model_copy(
            update={"request_ref": display_by_finding.get(finding.finding_id) or finding.request_ref}
        )
        if _finding_needs_request(finding)
        else finding
        for finding in linked
    ]
    return linked, requests


def request_chapters(item: RequestListItem, finding: Finding | None = None) -> set[str]:
    """Chapters whose slides may cite this request."""
    chapters: set[str] = set()
    area = str(getattr(finding, "area", "") or "").strip().lower()
    chapters.update(_AREA_CHAPTERS.get(area, ()))
    blob = " ".join(
        str(part or "")
        for part in (item.title, item.detail, item.metric_key, area)
    ).lower()
    for keyword, mapped in _KEYWORD_CHAPTERS:
        if keyword in blob:
            chapters.update(mapped)
    metric = str(item.metric_key or "").lower()
    if "revenue" in metric or "growth" in metric:
        chapters.update(("trading", "transaction"))
    if "ebitda" in metric:
        chapters.add("qoe")
    return chapters


def request_matches_chapter(
    item: RequestListItem,
    chapter: str | None,
    finding: Finding | None = None,
) -> bool:
    ch = str(chapter or "").strip().lower()
    if not ch or ch in {"cover", "contents"}:
        return False
    if ch in {"intro", "es", "deal"}:
        return _topic_score(item, {ch, "scope", "basis", "materiality", "deal"}, finding) > 0
    chapters = request_chapters(item, finding)
    if not chapters:
        return False
    return ch in chapters


_ASK_STOP = {
    "provide", "confirm", "please", "explain", "supply", "the", "and", "for", "with",
    "from", "that", "this", "page", "slide", "support", "evidence", "request",
    "current", "year", "date", "latest", "total", "item", "revenue", "value",
    "customer", "customers", "commercial", "cost", "costs", "growth", "usd",
    "fy2025", "fy2024", "fy25", "fy24",
}


def _tokens(*parts: Any) -> set[str]:
    blob = " ".join(str(part or "") for part in parts).lower()
    found = set()
    for word in re.findall(r"[a-z0-9&]+", blob):
        if len(word) <= 2 or word in _ASK_STOP or word.isdigit() or re.fullmatch(r"s\d+", word) or re.fullmatch(r"cdd|fdd", word):
            continue
        found.add(word)
    return found


def _topic_score(item: RequestListItem, topic: set[str], finding: Finding | None = None) -> int:
    words = _tokens(item.title, item.metric_key, getattr(finding, "title", ""), getattr(finding, "area", ""))
    return len(words & topic)


def page_topic_tokens(
    page_id: str,
    *,
    schedule_ids: Iterable[str] | None = None,
    title: str = "",
    chapter: str = "",
    extra: str = "",
) -> set[str]:
    from agetic_cdd_api.services_gap_search import schedule_index

    names = []
    index = schedule_index()
    for schedule_id in schedule_ids or []:
        schedule = index.get(str(schedule_id)) or {}
        names.extend([schedule_id, schedule.get("name")])
    return _tokens(page_id.replace("_", " "), title, chapter, extra, *names)


def best_request_for_topic(
    items: list[RequestListItem],
    topic: set[str],
    used: set[str],
    findings: Mapping[str, Finding] | None = None,
) -> RequestListItem | None:
    ranked: list[tuple[int, RequestListItem]] = []
    findings = findings or {}
    for item in items:
        key = item.display_id or item.request_id
        if not key or key in used:
            continue
        score = _topic_score(item, topic, findings.get(str(item.finding_id or "")))
        if score >= 2:
            ranked.append((score, item))
    if not ranked:
        return None
    ranked.sort(key=lambda pair: (-pair[0], pair[1].display_id or pair[1].request_id))
    return ranked[0][1]


def cite_request(item: RequestListItem) -> str:
    display = item.display_id or ""
    title = " ".join(str(item.title or "").split()) or "Information request"
    return f"{display}: {title}" if display else title


def apply_register(
    findings: FindingsDoc | None,
    request_list: RequestListDoc | None,
    *,
    prior_findings: list[Finding] | None = None,
    prior_requests: list[RequestListItem] | None = None,
) -> tuple[FindingsDoc | None, RequestListDoc | None]:
    """Mint IDs, drop duplicate requests, and link each finding ask to a request."""
    finding_rows = list(findings.findings) if findings is not None else []
    if finding_rows:
        # Preserve IDs already on the doc; fill any that are missing.
        missing = any(_num(f.display_id, _F_ID) is None for f in finding_rows)
        if missing or prior_findings:
            finding_rows = assign_finding_ids(finding_rows, prior=prior_findings or finding_rows)

    items = list(request_list.items) if request_list is not None else []
    prior_items = list(prior_requests) if prior_requests is not None else items
    items = mint_request_ids(items, prior=prior_items)
    items = dedupe_requests(items)
    if finding_rows:
        finding_rows, items = link_finding_requests(finding_rows, items)
        items = dedupe_requests(items)

    new_findings = findings
    if findings is not None:
        new_findings = findings.model_copy(update={"findings": finding_rows})
    new_requests = request_list
    if request_list is not None or items:
        run_id = (
            (request_list.run_id if request_list is not None else None)
            or (findings.run_id if findings is not None else "")
        )
        deal_slug = (
            (request_list.deal_slug if request_list is not None else None)
            or (findings.deal_slug if findings is not None else "")
        )
        updated_at = (
            (request_list.updated_at if request_list is not None else None)
            or (findings.updated_at if findings is not None else "")
        )
        new_requests = RequestListDoc(
            run_id=run_id or "",
            deal_slug=deal_slug or "",
            updated_at=updated_at or "",
            items=items,
        )
    return new_findings, new_requests


def sync_register(
    deal_slug: str,
    run_id: str,
    *,
    prior_requests: list[RequestListItem] | None = None,
) -> tuple[FindingsDoc | None, RequestListDoc | None]:
    """Persist the register for one run."""
    from agetic_cdd_api.services_fdd_store import (
        load_findings,
        load_request_list,
        save_findings,
        save_request_list,
    )

    findings = load_findings(deal_slug, run_id)
    requests = load_request_list(deal_slug, run_id)
    findings, requests = apply_register(
        findings,
        requests,
        prior_findings=list(findings.findings) if findings is not None else None,
        prior_requests=prior_requests if prior_requests is not None else (
            list(requests.items) if requests is not None else None
        ),
    )
    if findings is not None:
        findings = save_findings(findings)
    if requests is not None:
        requests = save_request_list(requests)
    link_deal_insights(deal_slug, findings, requests)
    return findings, requests


# ------------------------------------------------------------------ RL-6 links

REQ_TOKEN_RE = re.compile(r"\{\{req:([A-Za-z0-9_-]+)(?:\|([a-z]+))?\}\}")
SLIDE_TOKEN_RE = re.compile(r"\{\{slide:([A-Za-z0-9_.-]+)\}\}")


def _request_index(requests: RequestListDoc | None) -> dict[str, RequestListItem]:
    index: dict[str, RequestListItem] = {}
    for item in list(getattr(requests, "items", None) or []):
        if item.display_id:
            index[item.display_id] = item
        if item.request_id:
            index[item.request_id] = item
    return index


def open_ask(
    *,
    deal_id: str,
    schedule_id: str,
    title: str,
    requests: RequestListDoc,
    finding_id: str | None = None,
) -> tuple[RequestListItem, Any]:
    """Create or link the request an ask insight raises, and return both."""
    from agetic_cdd_api.services_insights import build_insight

    title = " ".join(str(title or "").split()) or "Information request"
    match = next(
        (
            item
            for item in requests.items
            if (finding_id and item.finding_id == finding_id) or issue_stem(item.title) == issue_stem(title)
        ),
        None,
    )
    if match is None:
        match = RequestListItem(
            request_id=f"req_ask_{issue_stem(title)[:24] or 'item'}".replace(" ", "_"),
            title=title,
            detail=title,
            owner="deal_lead",
            finding_id=finding_id,
            status="pending",
        )
        requests = requests.model_copy(update={"items": [*requests.items, match]})
        minted = mint_request_ids(list(requests.items), prior=list(requests.items))
        requests = requests.model_copy(update={"items": minted})
        match = next(item for item in requests.items if item.request_id == match.request_id or issue_stem(item.title) == issue_stem(title))
    elif finding_id and not match.finding_id:
        match = match.model_copy(update={"finding_id": finding_id})
        requests = requests.model_copy(
            update={"items": [match if item.request_id == match.request_id else item for item in requests.items]}
        )
    if not match.display_id:
        minted = mint_request_ids(list(requests.items), prior=list(requests.items))
        requests = requests.model_copy(update={"items": minted})
        match = next(item for item in requests.items if item.request_id == match.request_id)
    insight = build_insight(
        deal_id=deal_id,
        schedule_id=schedule_id,
        kind="ask",
        recipe_id="CMP-ASK",
        input_fact_ids=[],
        facts={},
        request_ids=[match.display_id or match.request_id],
        finding_ids=[finding_id] if finding_id else [],
    )
    return match, insight


def link_deal_insights(
    deal_key: str,
    findings: FindingsDoc | None,
    requests: RequestListDoc | None,
) -> list[Any]:
    """Point stored insights at register IDs. An ask with no request gets one."""
    from agetic_cdd_api.services_insights import load_insights, store_insights
    from agetic_cdd_api.services_published_pages import _deal_id

    deal_id = _deal_id(deal_key) or str(deal_key or "").strip()
    if not deal_id or requests is None:
        return []
    try:
        insights = load_insights(deal_id)
    except Exception:
        return []
    if not insights:
        return []
    index = _request_index(requests)
    finding_ids = {
        f.finding_id: f.display_id
        for f in list(getattr(findings, "findings", None) or [])
        if f.finding_id
    }
    updated = []
    changed = False
    items = list(requests.items)
    for insight in insights:
        request_ids = []
        for raw in insight.request_ids:
            item = index.get(raw)
            request_ids.append(item.display_id if item is not None and item.display_id else raw)
        if insight.kind == "ask" and not request_ids:
            item, insight = open_ask(
                deal_id=deal_id,
                schedule_id=insight.schedule_id if insight.schedule_id else "GOV-03",
                title=insight.insight_id,
                requests=requests.model_copy(update={"items": items}),
                finding_id=(insight.finding_ids[0] if insight.finding_ids else None),
            )
            items = list(requests.items)
            # open_ask may have appended; reload from the returned request's list via remint
            if item.display_id not in {row.display_id for row in items}:
                items.append(item)
            request_ids = [item.display_id or item.request_id]
            requests = requests.model_copy(update={"items": items})
            index = _request_index(requests)
            changed = True
        linked_findings = [finding_ids.get(fid, fid) for fid in insight.finding_ids]
        if request_ids != list(insight.request_ids) or linked_findings != list(insight.finding_ids):
            insight = insight.model_copy(update={"request_ids": request_ids, "finding_ids": linked_findings})
            changed = True
        updated.append(insight)
    if changed:
        try:
            store_insights(deal_id, updated, replace=False)
        except Exception:
            pass
    return updated


def ask_line(item: RequestListItem, *, slide_id: str) -> str:
    title = " ".join(str(item.title or "").split()) or "Information request"
    request_id = item.display_id or item.request_id
    return f"{title} ({{{{req:{request_id}}}}}; {{{{slide:{slide_id}}}}})."


def resolve_register_text(
    text: str,
    *,
    requests: dict[str, RequestListItem],
    slides: dict[str, str],
) -> tuple[str, list[str]]:
    """Replace request and slide tokens. An unknown ID is left in place and reported."""
    faults: list[str] = []

    def request(match: re.Match[str]) -> str:
        item = requests.get(match.group(1))
        if item is None:
            faults.append(f"unknown request {match.group(1)}")
            return match.group(0)
        if match.group(2) == "title":
            return " ".join(str(item.title or "").split())
        return item.display_id or item.request_id

    def slide(match: re.Match[str]) -> str:
        page = slides.get(match.group(1))
        if not page:
            faults.append(f"unknown slide {match.group(1)}")
            return match.group(0)
        return f"slide {page}"

    resolved = REQ_TOKEN_RE.sub(request, text or "")
    resolved = SLIDE_TOKEN_RE.sub(slide, resolved)
    return resolved, faults


def _slide_pages(slides: list[Any]) -> dict[str, str]:
    pages: dict[str, str] = {}
    for slide in slides:
        slide_id = str(getattr(slide, "slide_id", "") or "")
        page = getattr(slide, "page_no", None)
        if slide_id and page:
            pages[slide_id] = str(page)
    return pages


def attach_fdd_asks(
    slides: list[Any],
    *,
    deal_id: str,
    findings: FindingsDoc | None,
    requests: RequestListDoc | None,
) -> list[Any]:
    """Put one linked ask on each analysis slide whose topic has an open request."""
    if requests is None or not requests.items:
        return slides
    by_finding = {
        str(f.finding_id): f
        for f in list(getattr(findings, "findings", None) or [])
    }
    request_slide = next(
        (s.slide_id for s in slides if str(s.slide_id).startswith("ch_deal_requests")),
        "",
    )
    if not request_slide:
        return slides
    used: set[str] = set()
    asks = []
    out = []
    for slide in slides:
        chapter = str(getattr(slide, "chapter", "") or "")
        slide_id = str(getattr(slide, "slide_id", "") or "")
        headline = str(getattr(slide, "headline", "") or "")
        cover = f"{slide_id} {headline}".lower()
        if chapter not in {"intro", "es", "transaction", "qoe", "trading", "cash", "bs", "appendix"}:
            out.append(slide)
            continue
        if "glossary" in cover or "document register" in cover or "ch_app_register" in slide_id:
            out.append(slide)
            continue
        topic = page_topic_tokens(
            str(slide.slide_id),
            schedule_ids=list(getattr(slide, "schedule_ids", None) or []),
            title=str(slide.headline or ""),
            chapter=chapter,
            extra=" ".join(slide.observations or []),
        )
        chosen = best_request_for_topic(list(requests.items), topic, used, by_finding)
        if chosen is None and chapter not in {"intro", "es", "deal"}:
            for item in requests.items:
                if not item.display_id or item.display_id in used:
                    continue
                finding = by_finding.get(str(item.finding_id or ""))
                if request_matches_chapter(item, chapter, finding):
                    chosen = item
                    break
        minted_title = ""
        if chosen is None:
            minted_title = f"Provide support for {str(slide.headline or slide.slide_id).split(' — ')[0]}"
            chosen = RequestListItem(
                request_id=f"req_{slide.slide_id}",
                title=minted_title,
                detail=minted_title,
                owner="deal_lead",
                status="pending",
            )
            minted = mint_request_ids([*requests.items, chosen], prior=list(requests.items))
            requests.items = minted
            chosen = next(item for item in requests.items if item.request_id == chosen.request_id)
        used.add(chosen.display_id or chosen.request_id)
        schedule = (list(getattr(slide, "schedule_ids", None) or []) or ["GOV-03"])[0]
        try:
            _item, insight = open_ask(
                deal_id=deal_id or "deal",
                schedule_id=schedule if schedule else "GOV-03",
                title=chosen.title,
                requests=requests,
                finding_id=chosen.finding_id,
            )
            asks.append(insight)
        except Exception:
            insight = None
        line = ask_line(chosen, slide_id=request_slide)
        observations = list(slide.observations or [])
        if line not in observations:
            observations.append(line)
        meta = dict(slide.observation_meta or {})
        meta[line] = {"label": "Ask", "rank": 0, "pin": True}
        ids = list(slide.narrative_insight_ids or [])
        if insight is not None and insight.insight_id not in ids:
            ids.append(insight.insight_id)
        out.append(slide.model_copy(update={
            "observations": observations,
            "observation_meta": meta,
            "narrative_insight_ids": ids,
        }))
    if asks and deal_id:
        try:
            from agetic_cdd_api.services_insights import store_insights

            store_insights(deal_id, asks, replace=False)
        except Exception:
            pass
    return out


def resolve_fdd_links(slides: list[Any], requests: RequestListDoc | None) -> list[Any]:
    """Resolve request and slide tokens, then cite any request the deck has not named."""
    index = _request_index(requests)
    pages = _slide_pages(slides)
    out = []
    for slide in slides:
        updates: dict[str, Any] = {}
        if slide.headline:
            updates["headline"] = resolve_register_text(slide.headline, requests=index, slides=pages)[0]
        if slide.observations:
            updates["observations"] = [
                resolve_register_text(line, requests=index, slides=pages)[0] for line in slide.observations
            ]
        if slide.notes:
            updates["notes"] = [
                resolve_register_text(line, requests=index, slides=pages)[0] for line in slide.notes
            ]
        if slide.observation_meta:
            meta = {}
            for key, value in slide.observation_meta.items():
                meta[resolve_register_text(key, requests=index, slides=pages)[0]] = value
            updates["observation_meta"] = meta
        out.append(slide.model_copy(update=updates) if updates else slide)
    cited = set()
    for slide in out:
        blob = "\n".join([
            slide.headline or "",
            *(slide.observations or []),
            *(slide.notes or []),
            *(cell for row in ((slide.table.rows if slide.table else []) or []) for cell in row),
        ])
        cited.update(re.findall(r"\bR\d{2,}\b", blob))
    missing = [
        item for item in list(getattr(requests, "items", None) or [])
        if item.display_id and item.display_id not in cited
    ]
    if missing:
        target = next((i for i, s in enumerate(out) if str(s.slide_id).startswith("ch_deal_requests")), None)
        if target is None:
            target = len(out) - 1 if out else None
        if target is not None:
            slide = out[target]
            notes = list(slide.notes or [])
            notes.append("Also open: " + ", ".join(item.display_id for item in missing) + ".")
            out[target] = slide.model_copy(update={"notes": notes})
    return out


def register_faults(
    findings: FindingsDoc | None,
    requests: RequestListDoc | None,
    insights: list[Any] | None = None,
) -> list[str]:
    """Dangling or reused IDs, and High findings with no request."""
    faults: list[str] = []
    request_ids = [item.display_id for item in list(getattr(requests, "items", None) or []) if item.display_id]
    if len(request_ids) != len(set(request_ids)):
        faults.append("a request ID is reused")
    finding_ids = [f.display_id for f in list(getattr(findings, "findings", None) or []) if f.display_id]
    if len(finding_ids) != len(set(finding_ids)):
        faults.append("a finding ID is reused")
    known_requests = set(request_ids)
    known_findings = set(finding_ids) | {
        f.finding_id for f in list(getattr(findings, "findings", None) or [])
    }
    for finding in list(getattr(findings, "findings", None) or []):
        if str(getattr(finding.severity, "value", finding.severity) or "") != "high":
            continue
        if not finding.request_ref or finding.request_ref not in known_requests:
            faults.append(f"{finding.display_id or finding.finding_id} has no linked request")
    for insight in insights or []:
        for rid in insight.request_ids:
            if rid not in known_requests and rid not in {item.request_id for item in list(getattr(requests, "items", None) or [])}:
                faults.append(f"{insight.insight_id} cites unknown request {rid}")
        for fid in insight.finding_ids:
            if fid not in known_findings:
                faults.append(f"{insight.insight_id} cites unknown finding {fid}")
    return faults


def cdd_requests_for_inventory(
    deal_slug: str,
    inventory: list[dict[str, Any]],
) -> list[RequestListItem]:
    """Mint a stable request ID for each withheld CDD page, reusing the deal's FDD register when it has one."""
    from agetic_cdd_api.services_fdd_store import get_current_run_id, load_request_list

    run_id = get_current_run_id(deal_slug) if deal_slug else None
    existing = load_request_list(deal_slug, run_id) if run_id else None
    items = list(existing.items) if existing is not None else []
    known = {issue_stem(item.title) for item in items}
    for row in inventory:
        title = f"Provide the evidence for {row.get('title') or row.get('page_id')}"
        if issue_stem(title) in known:
            continue
        items.append(
            RequestListItem(
                request_id=str(row.get("info_request_id") or row.get("page_id")),
                title=title,
                detail=str(row.get("reason") or ""),
                owner="deal_lead",
                status="pending",
            )
        )
        known.add(issue_stem(title))
    return mint_request_ids(items, prior=items)


def attach_cdd_asks(
    slides: dict[str, Any],
    *,
    deal_slug: str,
    requests: RequestListDoc | list[RequestListItem] | None = None,
) -> list[RequestListItem]:
    """Put one linked ask on each CDD analysis page that has an open request."""
    from agetic_cdd_api.services_composer import composer_policy
    from agetic_cdd_api.services_fdd_store import get_current_run_id, load_request_list
    from agetic_cdd_api.services_published_pages import _deal_id

    if requests is None:
        run_id = get_current_run_id(deal_slug) if deal_slug else None
        loaded = load_request_list(deal_slug, run_id) if run_id else None
        items = list(loaded.items) if loaded is not None else []
    elif isinstance(requests, RequestListDoc):
        items = list(requests.items)
    else:
        items = list(requests)
    deck_pages = (composer_policy().get("pages") or {}).get("CDD") or {}
    used: set[str] = set()
    asks = []
    deal_id = _deal_id(deal_slug) or deal_slug
    for page_id, schedule_ids in deck_pages.items():
        payload = slides.get(page_id)
        target = payload[0] if isinstance(payload, list) and payload else payload
        if not isinstance(target, dict):
            continue
        title_block = target.get("title") or {}
        title = str(title_block.get("text") if isinstance(title_block, dict) else title_block or page_id)
        topic = page_topic_tokens(page_id, schedule_ids=list(schedule_ids) or [], title=title)
        chosen = best_request_for_topic(items, topic, used)
        if chosen is None:
            minted_title = f"Provide support for {title.split(' — ')[0] or page_id}"
            chosen = RequestListItem(
                request_id=f"req_{page_id}",
                title=minted_title,
                detail=minted_title,
                owner="deal_lead",
                status="pending",
            )
            items.append(chosen)
            items[:] = mint_request_ids(items, prior=items)
            chosen = next(item for item in items if item.request_id == chosen.request_id)
        used.add(chosen.display_id or chosen.request_id)
        schedule = (list(schedule_ids) or ["GOV-03"])[0]
        insight = None
        try:
            _item, insight = open_ask(
                deal_id=deal_id or "deal",
                schedule_id=schedule if schedule else "GOV-03",
                title=chosen.title,
                requests=RequestListDoc(run_id="", deal_slug=deal_slug, updated_at="", items=items),
                finding_id=chosen.finding_id,
            )
            asks.append(insight)
        except Exception:
            insight = None
        line = ask_line(chosen, slide_id=page_id)
        elements = target.setdefault("elements", {})
        bullets = next((name for name, element in elements.items() if isinstance(element, dict) and element.get("type") == "bullets"), None)
        if bullets:
            rows = list(elements[bullets].get("items") or [])
            texts = [str(item.get("text") if isinstance(item, dict) else item) for item in rows]
            if line not in texts:
                rows.append({
                    "text": line,
                    "refs": [],
                    "kind": "calc",
                    "label": "Ask",
                    "rank": 0,
                    "pin": True,
                    "insight_ids": [insight.insight_id] if insight is not None else [],
                })
                elements[bullets]["items"] = rows
        else:
            notes = str(target.get("notes") or "")
            if line not in notes:
                target["notes"] = (notes + "\n" + line).strip()
            takeaway = elements.get("takeaway")
            if isinstance(takeaway, dict) and line not in str(takeaway.get("text") or ""):
                # Keep the takeaway, and name the ask on the page beside it.
                elements["ask"] = {"type": "text", "text": line, "kind": "calc", "insight_ids": [insight.insight_id] if insight is not None else []}
    if asks and deal_id:
        try:
            from agetic_cdd_api.services_insights import store_insights

            store_insights(deal_id, asks, replace=False)
        except Exception:
            pass
    return items


def resolve_cdd_links(slides: dict[str, Any], requests: list[RequestListItem]) -> None:
    """Resolve request and slide tokens on CDD pages, and cite any request not yet named."""
    index = {}
    for item in requests:
        if item.display_id:
            index[item.display_id] = item
        index[item.request_id] = item
    pages = {}
    for slide_id in slides:
        digits = re.match(r"S(\d+)", str(slide_id))
        pages[str(slide_id)] = digits.group(1) if digits else str(slide_id)

    def walk(value: Any) -> Any:
        if isinstance(value, str):
            return resolve_register_text(value, requests=index, slides=pages)[0]
        if isinstance(value, list):
            return [walk(item) for item in value]
        if isinstance(value, dict):
            return {key: walk(item) for key, item in value.items()}
        return value

    for slide_id, payload in list(slides.items()):
        slides[slide_id] = walk(payload)
    blob = json_blob(slides)
    missing = [item.display_id for item in requests if item.display_id and item.display_id not in blob]
    target = slides.get("S101_exceptions")
    page = target[0] if isinstance(target, list) and target else target
    if missing and isinstance(page, dict):
        page["notes"] = (str(page.get("notes") or "") + "\nAlso open: " + ", ".join(missing) + ".").strip()


def json_blob(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(json_blob(item) for item in value)
    if isinstance(value, dict):
        return "\n".join(json_blob(item) for item in value.values())
    return ""
