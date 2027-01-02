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
    findings, requests = persist_deal_register(deal_slug, findings=findings, requests=requests)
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
        match = next(
            (item for item in requests.items if _asks_overlap(item.title, title)),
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


def page_ask_title(
    *,
    page_id: str,
    headline: str,
    schedule_ids: Iterable[str] | None = None,
    composition: Any = None,
) -> str:
    """The ask a page raises: a missing concept, an unresolved contradiction, or the page topic."""
    topic = str(headline or page_id).split(" — ")[0].strip() or page_id
    page = None
    if composition is not None:
        page = (getattr(composition, "pages", None) or {}).get(page_id)
        wanted = {str(item) for item in (schedule_ids or []) if item}
        for insight in list(getattr(composition, "insights", None) or []):
            if str(getattr(insight, "kind", "")) != "contradiction":
                continue
            if wanted and str(getattr(insight, "schedule_id", "") or "") not in wanted:
                continue
            return f"Reconcile the unresolved contradiction on {topic}"
        if page is not None:
            for sentence in [*(getattr(page, "sentences", None) or []), *(getattr(page, "overflow", None) or [])]:
                if str(getattr(sentence, "kind", "")) == "contradiction":
                    return f"Reconcile the unresolved contradiction on {topic}"
            missing = [str(line) for line in (getattr(page, "not_compared", None) or []) if str(line).strip()]
            if missing:
                concept = missing[0].split(":")[0].strip()
                if concept:
                    return f"Provide {concept} so this page can be compared"
            reason = " ".join(str(getattr(page, "partial_reason", "") or "").split())
            if reason:
                return f"Provide the missing {reason}"
    return f"Provide support for {topic}"


def _composition_for(deal_key: str, deck: str) -> Any:
    try:
        from agetic_cdd_api.services_composer import last_composition

        return last_composition(deal_key, deck)
    except Exception:
        return None


def _choose_or_open_request(
    items: list[RequestListItem],
    *,
    title: str,
    request_id: str,
    slide_id: str,
    used: set[str],
    findings: Mapping[str, Finding] | None = None,
    topic: set[str] | None = None,
    chapter: str = "",
) -> tuple[RequestListItem, list[RequestListItem]]:
    """Reuse a matching unused request, otherwise mint one from this page's ask."""
    findings = findings or {}
    chosen = best_request_for_topic(items, topic or set(), used, findings) if topic else None
    if chosen is None and chapter and chapter not in {"intro", "es", "deal"}:
        for item in items:
            if not item.display_id or item.display_id in used:
                continue
            finding = findings.get(str(item.finding_id or ""))
            if request_matches_chapter(item, chapter, finding):
                chosen = item
                break
    if chosen is None:
        chosen = next(
            (
                item
                for item in items
                if issue_stem(item.title) == issue_stem(title) or _asks_overlap(item.title, title)
            ),
            None,
        )
    if chosen is None:
        chosen = RequestListItem(
            request_id=request_id,
            title=title,
            detail=title,
            owner="deal_lead",
            status="pending",
            slide_ref=slide_id,
        )
        items = mint_request_ids([*items, chosen], prior=items)
        chosen = next(item for item in items if item.request_id == chosen.request_id)
    elif not chosen.slide_ref:
        chosen = chosen.model_copy(update={"slide_ref": slide_id})
        items = [chosen if (item.request_id == chosen.request_id) else item for item in items]
    return chosen, items


def attach_fdd_asks(
    slides: list[Any],
    *,
    deal_id: str,
    findings: FindingsDoc | None,
    requests: RequestListDoc | None,
    analysis_ids: set[str] | None = None,
) -> list[Any]:
    """Put one linked ask on each analysis slide whose topic has an open request."""
    if requests is None:
        requests = RequestListDoc(run_id="", deal_slug=deal_id, updated_at="", items=[])
    by_finding = {
        str(f.finding_id): f
        for f in list(getattr(findings, "findings", None) or [])
    }
    request_slide = next(
        (s.slide_id for s in slides if str(s.slide_id).startswith("ch_deal_requests")),
        "ch_deal_requests_1",
    )
    composition = _composition_for(deal_id, "FDD")
    used: set[str] = set()
    asks = []
    out = []
    items = list(requests.items)
    for slide in slides:
        chapter = str(getattr(slide, "chapter", "") or "")
        slide_id = str(getattr(slide, "slide_id", "") or "")
        headline = str(getattr(slide, "headline", "") or "")
        cover = f"{slide_id} {headline}".lower()
        if analysis_ids is not None:
            if slide_id not in analysis_ids:
                out.append(slide)
                continue
        elif chapter not in {"intro", "es", "transaction", "qoe", "trading", "cash", "bs", "appendix"}:
            out.append(slide)
            continue
        elif "glossary" in cover or "document register" in cover or "ch_app_register" in slide_id:
            out.append(slide)
            continue
        topic = page_topic_tokens(
            str(slide.slide_id),
            schedule_ids=list(getattr(slide, "schedule_ids", None) or []),
            title=str(slide.headline or ""),
            chapter=chapter,
            extra=" ".join(slide.observations or []),
        )
        title = page_ask_title(
            page_id=slide_id,
            headline=headline,
            schedule_ids=list(getattr(slide, "schedule_ids", None) or []),
            composition=composition,
        )
        chosen, items = _choose_or_open_request(
            items,
            title=title,
            request_id=f"req_{slide.slide_id}",
            slide_id=slide_id,
            used=used,
            findings=by_finding,
            topic=topic,
            chapter=chapter,
        )
        used.add(chosen.display_id or chosen.request_id)
        schedule = (list(getattr(slide, "schedule_ids", None) or []) or ["GOV-03"])[0]
        insight = None
        try:
            _item, insight = open_ask(
                deal_id=deal_id or "deal",
                schedule_id=schedule if schedule else "GOV-03",
                title=chosen.title,
                requests=requests.model_copy(update={"items": items}),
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
        meta[line] = {"label": "Ask", "rank": 0, "pin": True,
                      **({"insight_ids": [insight.insight_id]} if insight is not None else {})}
        ids = list(slide.narrative_insight_ids or [])
        if insight is not None and insight.insight_id not in ids:
            ids.append(insight.insight_id)
        out.append(slide.model_copy(update={
            "observations": observations,
            "observation_meta": meta,
            "narrative_insight_ids": ids,
        }))
    requests.items = items
    out = cite_remaining_fdd(out, requests, analysis_ids=analysis_ids, request_slide=request_slide)
    if asks and deal_id:
        try:
            from agetic_cdd_api.services_insights import store_insights

            store_insights(deal_id, asks, replace=False)
        except Exception:
            pass
    persist_deal_register(deal_id, findings=findings, requests=requests)
    return out


def cite_remaining_fdd(
    slides: list[Any],
    requests: RequestListDoc | None,
    *,
    analysis_ids: set[str] | None = None,
    request_slide: str = "",
) -> list[Any]:
    """Cite each request that no analysis slide has named yet, on the slide that raised it."""
    cited: set[str] = set()
    analysis: list[int] = []
    for index, slide in enumerate(slides):
        slide_id = str(getattr(slide, "slide_id", "") or "")
        if analysis_ids is not None:
            is_analysis = slide_id in analysis_ids
        else:
            is_analysis = str(getattr(slide, "chapter", "") or "") not in {"cover", "contents", "deal", "appendix"}
        if not is_analysis:
            continue
        analysis.append(index)
        blob = "\n".join([
            str(getattr(slide, "headline", "") or ""),
            *(getattr(slide, "observations", None) or []),
        ])
        cited.update(re.findall(r"\bR\d{2,}\b", blob))
        cited.update(match.group(1) for match in REQ_TOKEN_RE.finditer(blob))
    if not analysis:
        return slides
    by_id = {str(getattr(slides[i], "slide_id", "")): i for i in analysis}
    out = list(slides)
    for item in list(getattr(requests, "items", None) or []):
        display = item.display_id or ""
        if not display or display in cited:
            continue
        slide_ref = str(item.slide_ref or "")
        request_id = str(item.request_id or "")
        # CDD-raised requests stay on the CDD deck. FDD cites the asks this deck raised.
        if slide_ref.startswith("S") or request_id.startswith(("ir-", "req_S")):
            continue
        target = by_id.get(slide_ref)
        if target is None:
            topic = page_topic_tokens(display, title=item.title)
            ranked = []
            for index in analysis:
                slide = out[index]
                score = _topic_score(item, page_topic_tokens(
                    str(slide.slide_id),
                    schedule_ids=list(getattr(slide, "schedule_ids", None) or []),
                    title=str(slide.headline or ""),
                    chapter=str(slide.chapter or ""),
                ))
                ranked.append((score, index))
            ranked.sort(key=lambda pair: (-pair[0], pair[1]))
            target = ranked[0][1] if ranked else analysis[0]
        slide = out[target]
        line = ask_line(item, slide_id=request_slide or str(slide.slide_id))
        observations = list(slide.observations or [])
        meta = dict(slide.observation_meta or {})
        ask_at = next((i for i, text in enumerate(observations) if (meta.get(text) or {}).get("label") == "Ask"), None)
        if line in observations:
            cited.add(display)
            continue
        if ask_at is not None:
            old = observations[ask_at]
            updated = old.rstrip(".") + f"; also {cite_request(item)}."
            observations[ask_at] = updated
            meta[updated] = meta.pop(old, {"label": "Ask", "rank": 0, "pin": True})
        elif len(observations) < 6:
            observations.append(line)
            meta[line] = {"label": "Ask", "rank": 0, "pin": True}
        else:
            observations.append(line)
            meta[line] = {"label": "Ask", "rank": 0, "pin": True}
        out[target] = slide.model_copy(update={"observations": observations, "observation_meta": meta})
        cited.add(display)
    return out


def resolve_fdd_links(slides: list[Any], requests: RequestListDoc | None) -> list[Any]:
    """Resolve request and slide tokens against the numbered slide order."""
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
    *,
    prior: list[RequestListItem] | None = None,
) -> list[RequestListItem]:
    """Mint a stable request ID for each withheld CDD page from the deal register."""
    _findings, loaded = load_deal_register(deal_slug)
    items = list(prior) if prior is not None else list(getattr(loaded, "items", None) or [])
    by_stem = {issue_stem(item.title): item for item in items}
    by_id = {item.request_id: item for item in items}
    for row in inventory:
        ir_id = str(row.get("info_request_id") or row.get("page_id") or "")
        title = f"Provide the evidence for {row.get('title') or row.get('page_id')}"
        match = by_id.get(ir_id) or by_stem.get(issue_stem(title))
        if match is not None:
            if ir_id and match.request_id != ir_id and ir_id not in by_id:
                # Keep the withheld-page key so the appendix can find this request.
                match = match.model_copy(update={"slide_ref": match.slide_ref or "S101_exceptions"})
            continue
        items.append(
            RequestListItem(
                request_id=ir_id or str(row.get("page_id")),
                title=title,
                detail=str(row.get("reason") or ""),
                owner="deal_lead",
                status="pending",
                slide_ref="S101_exceptions",
            )
        )
        by_stem[issue_stem(title)] = items[-1]
        by_id[items[-1].request_id] = items[-1]
    minted = mint_request_ids(items, prior=items)
    persist_deal_register(deal_slug, requests=RequestListDoc(
        run_id=str(getattr(loaded, "run_id", "") or ""),
        deal_slug=deal_slug,
        updated_at="",
        items=minted,
    ))
    return minted


def attach_cdd_asks(
    slides: dict[str, Any],
    *,
    deal_slug: str,
    requests: RequestListDoc | list[RequestListItem] | None = None,
    pages: dict[str, list[str]] | None = None,
) -> list[RequestListItem]:
    """Put one linked ask on each CDD analysis page that has an open request."""
    from agetic_cdd_api.services_deck_pages import assign_schedules, primary_pages
    from agetic_cdd_api.services_fdd_store import get_current_run_id, load_request_list
    from agetic_cdd_api.services_published_pages import _deal_id

    if requests is None:
        _findings, loaded = load_deal_register(deal_slug)
        items = list(getattr(loaded, "items", None) or [])
    elif isinstance(requests, RequestListDoc):
        items = list(requests.items)
    else:
        items = list(requests)
    if not items:
        _findings, loaded = load_deal_register(deal_slug)
        items = list(getattr(loaded, "items", None) or [])
    deck_pages = pages if pages is not None else (assign_schedules("CDD", slides) or primary_pages("CDD"))
    used: set[str] = set()
    asks = []
    deal_id = _deal_id(deal_slug) or deal_slug
    composition = _composition_for(deal_slug, "CDD")
    for page_id, schedule_ids in deck_pages.items():
        payload = slides.get(page_id)
        target = payload[0] if isinstance(payload, list) and payload else payload
        if not isinstance(target, dict):
            continue
        title_block = target.get("title") or {}
        title = str(title_block.get("text") if isinstance(title_block, dict) else title_block or page_id)
        topic = page_topic_tokens(page_id, schedule_ids=list(schedule_ids) or [], title=title)
        ask_title = page_ask_title(
            page_id=page_id,
            headline=title,
            schedule_ids=list(schedule_ids) or [],
            composition=composition,
        )
        chosen, items = _choose_or_open_request(
            items,
            title=ask_title,
            request_id=f"req_{page_id}",
            slide_id=page_id,
            used=used,
            topic=topic,
        )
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
        line = ask_line(chosen, slide_id="S101_exceptions")
        elements = target.setdefault("elements", {})
        bullets = next((name for name, element in elements.items() if isinstance(element, dict) and element.get("type") == "bullets"), None)
        if bullets:
            rows = list(elements[bullets].get("items") or [])
            texts = [str(item.get("text") if isinstance(item, dict) else item) for item in rows]
            if line not in texts:
                cited = next(
                    (list(item.get("refs") or []) for item in rows if isinstance(item, dict) and item.get("refs")),
                    [],
                )
                rows.append({
                    "text": line,
                    "refs": cited or ["RUN-1"],
                    "kind": "calc",
                    "label": "Ask",
                    "rank": 0,
                    "pin": True,
                    "insight_ids": [insight.insight_id] if insight is not None else [],
                })
                elements[bullets]["items"] = rows
        else:
            from agetic_cdd_api.services_deck_pages import cdd_slots

            slots = cdd_slots(page_id)
            panel = next((name for name, kind in slots.items() if kind == "bullets"), None)
            notes = str(target.get("notes") or "")
            if line not in notes:
                target["notes"] = (notes + "\n" + line).strip()
            if panel:
                elements[panel] = {
                    "type": "bullets",
                    "items": [{
                        "text": line, "refs": ["RUN-1"], "kind": "calc", "label": "Ask",
                        "rank": 0, "pin": True,
                        "insight_ids": [insight.insight_id] if insight is not None else [],
                    }],
                }
    if asks and deal_id:
        try:
            from agetic_cdd_api.services_insights import store_insights

            store_insights(deal_id, asks, replace=False)
        except Exception:
            pass
    persist_deal_register(deal_slug, requests=RequestListDoc(
        run_id="", deal_slug=deal_slug, updated_at="", items=items,
    ))
    return items


def cite_remaining_cdd(slides: dict[str, Any], requests: list[RequestListItem]) -> None:
    """Cite each request that no analysis page has named yet."""
    from agetic_cdd_api.services_deck_pages import ANALYSIS, cdd_slide_class

    blob = json_blob(slides)
    cited = set(re.findall(r"\bR\d{2,}\b", blob))
    cited.update(match.group(1) for match in REQ_TOKEN_RE.finditer(blob))
    analysis = [page_id for page_id in slides if cdd_slide_class(page_id) == ANALYSIS]
    for item in requests:
        display = item.display_id or ""
        if not display or display in cited:
            continue
        page_id = str(item.slide_ref or "")
        # FDD-raised requests stay on the FDD deck. CDD cites the asks this deck raised.
        if page_id.startswith("ch_"):
            continue
        if page_id not in slides:
            page_id = "S101_exceptions" if "S101_exceptions" in slides else next((sid for sid in analysis if sid), "")
        if not page_id or page_id not in slides:
            continue
        payload = slides[page_id]
        target = payload[0] if isinstance(payload, list) and payload else payload
        if not isinstance(target, dict):
            continue
        line = ask_line(item, slide_id="S101_exceptions")
        elements = target.setdefault("elements", {})
        bullets = next((name for name, element in elements.items() if isinstance(element, dict) and element.get("type") == "bullets"), None)
        if bullets:
            rows = list(elements[bullets].get("items") or [])
            texts = [str(row.get("text") if isinstance(row, dict) else row) for row in rows]
            if line not in texts:
                rows.append({"text": line, "refs": ["RUN-1"], "kind": "calc", "label": "Ask", "rank": 0, "pin": True})
                elements[bullets]["items"] = rows
        else:
            notes = str(target.get("notes") or "")
            if display not in notes:
                target["notes"] = (notes + "\n" + line).strip()
        cited.add(display)


def resolve_cdd_links(
    slides: dict[str, Any],
    requests: list[RequestListItem],
    *,
    resolve_slides: bool = True,
) -> None:
    """Resolve request tokens on CDD pages. Slide tokens can wait for the rendered order."""
    index = {}
    for item in requests:
        if item.display_id:
            index[item.display_id] = item
        index[item.request_id] = item
    pages = {}
    order = [slide_id for slide_id in slides]
    for position, slide_id in enumerate(order, start=1):
        payload = slides[slide_id]
        target = payload[0] if isinstance(payload, list) and payload else payload
        numbered = target.get("page_no") if isinstance(target, dict) else None
        pages[str(slide_id)] = str(numbered or position)

    def walk(value: Any) -> Any:
        if isinstance(value, str):
            if not resolve_slides and "{{slide:" in value:
                return REQ_TOKEN_RE.sub(
                    lambda match: resolve_register_text(match.group(0), requests=index, slides=pages)[0],
                    value,
                )
            return resolve_register_text(value, requests=index, slides=pages)[0]
        if isinstance(value, list):
            return [walk(item) for item in value]
        if isinstance(value, dict):
            return {key: walk(item) for key, item in value.items()}
        return value

    cite_remaining_cdd(slides, requests)
    for slide_id, payload in list(slides.items()):
        slides[slide_id] = walk(payload)


def json_blob(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(json_blob(item) for item in value)
    if isinstance(value, dict):
        return "\n".join(json_blob(item) for item in value.values())
    return ""


# ------------------------------------------------------------------ GOV-03 databook register

_GOV03_CLASSES = ("finding", "protection", "info_request")


def register_deal_id(deal_key: str) -> str:
    from agetic_cdd_api.services_published_pages import _deal_id

    return _deal_id(deal_key) or str(deal_key or "").strip()


def _gov03_record_id(deal_id: str, record_class: str, key: str) -> str:
    return f"{deal_id}:GOV-03:{record_class}:{key}"


def persist_gov03(
    deal_key: str,
    findings: FindingsDoc | None,
    requests: RequestListDoc | None,
) -> None:
    """Write findings, protections and requests as GOV-03 records for this deal."""
    from agetic_cdd_api.services_document_readers import _RECORD_MEMORY, _json, _sql, _store_records
    from agetic_cdd_api.settings import settings

    deal_id = register_deal_id(deal_key)
    if not deal_id:
        return
    records: list[dict[str, Any]] = []
    for finding in list(getattr(findings, "findings", None) or []):
        key = str(finding.display_id or finding.finding_id)
        payload = finding.model_dump(mode="json")
        records.append({
            "record_id": _gov03_record_id(deal_id, "finding", key),
            "record_class": "finding",
            "fields": {
                "finding_id": finding.display_id or finding.finding_id,
                "area": finding.area,
                "finding": finding.title,
                "rating": str(getattr(finding.severity, "value", finding.severity) or ""),
                "quantified_effect": finding.quantified_effect,
                "tier_or_grade": finding.tier_or_grade,
                "protection": finding.protection,
                "slide_ref": finding.slide_ref or "",
                "payload": payload,
            },
            "source_location_ids": list(finding.evidence_refs or []),
            "evidence_tier": "B",
        })
        if finding.protection or finding.mechanism:
            records.append({
                "record_id": _gov03_record_id(deal_id, "protection", key),
                "record_class": "protection",
                "fields": {
                    "finding_id": finding.display_id or finding.finding_id,
                    "protection": finding.protection or finding.ask_management or "",
                    "mechanism": finding.mechanism or "information",
                    "priority": str(getattr(finding.severity, "value", finding.severity) or ""),
                    "payload": payload,
                },
                "source_location_ids": list(finding.evidence_refs or []),
                "evidence_tier": "B",
            })
    for item in list(getattr(requests, "items", None) or []):
        key = str(item.display_id or item.request_id)
        payload = item.model_dump(mode="json")
        records.append({
            "record_id": _gov03_record_id(deal_id, "info_request", key),
            "record_class": "info_request",
            "fields": {
                "ref": item.display_id or item.request_id,
                "document_requested": item.title,
                "why_it_matters": item.detail or item.figure_impact or "",
                "affects": ", ".join(item.blocking_sections) if item.blocking_sections else (item.metric_key or ""),
                "priority": "High" if item.finding_id or item.blocking_sections else "Medium",
                "status": item.status,
                "payload": payload,
            },
            "source_location_ids": [],
            "evidence_tier": "B",
        })
    memory = _RECORD_MEMORY.setdefault(deal_id, {})
    for record_id in [key for key, row in memory.items() if str(row.get("record_class") or "") in _GOV03_CLASSES]:
        memory.pop(record_id, None)
    url = settings.databook_database_url.strip()
    if url:
        from agetic_cdd_api.services_databook_migrate import psql

        classes = ", ".join(_sql(item) for item in _GOV03_CLASSES)
        psql(url, f"DELETE FROM record WHERE deal_id = {_sql(deal_id)} AND record_class IN ({classes});")
    if records:
        try:
            _store_records(deal_id, records)
        except Exception:
            for record in records:
                memory[str(record["record_id"])] = record
    _ = _json  # kept for the same quoting helpers the record writer uses


def load_gov03(deal_key: str) -> tuple[FindingsDoc | None, RequestListDoc | None]:
    """Read the deal's GOV-03 register from databook records."""
    from agetic_cdd_api.fdd_schemas import Finding as FindingModel
    from agetic_cdd_api.services_document_readers import load_records

    deal_id = register_deal_id(deal_key)
    if not deal_id:
        return None, None
    findings_rows = []
    request_rows = []
    for record in load_records(deal_id):
        kind = str(record.get("record_class") or "")
        fields = record.get("fields") or {}
        payload = fields.get("payload") if isinstance(fields, dict) else None
        if kind == "finding" and isinstance(payload, dict):
            try:
                findings_rows.append(FindingModel.model_validate(payload))
            except Exception:
                continue
        elif kind == "info_request" and isinstance(payload, dict):
            try:
                request_rows.append(RequestListItem.model_validate(payload))
            except Exception:
                continue
    findings = None
    requests = None
    if findings_rows:
        findings = FindingsDoc(run_id="", deal_slug=deal_key, updated_at="", findings=findings_rows)
    if request_rows:
        requests = RequestListDoc(run_id="", deal_slug=deal_key, updated_at="", items=request_rows)
    return findings, requests


def load_deal_register(
    deal_key: str,
    run_id: str = "",
) -> tuple[FindingsDoc | None, RequestListDoc | None]:
    """One register per deal: databook records first, then the current FDD run files."""
    from agetic_cdd_api.services_fdd_store import get_current_run_id, load_findings, load_request_list

    findings, requests = load_gov03(deal_key)
    run = run_id or (get_current_run_id(deal_key) if deal_key else None) or ""
    file_findings = load_findings(deal_key, run) if run else None
    file_requests = load_request_list(deal_key, run) if run else None
    if findings is None:
        findings = file_findings
    elif file_findings is not None:
        findings = findings.model_copy(update={
            "run_id": file_findings.run_id,
            "deal_slug": file_findings.deal_slug,
            "updated_at": file_findings.updated_at,
            "population": file_findings.population,
            "counts": file_findings.counts,
        })
    if requests is None:
        requests = file_requests
    elif file_requests is not None:
        known = {item.display_id or item.request_id for item in requests.items}
        extra = [item for item in file_requests.items if (item.display_id or item.request_id) not in known]
        requests = requests.model_copy(update={
            "run_id": file_requests.run_id,
            "deal_slug": file_requests.deal_slug,
            "updated_at": file_requests.updated_at,
            "items": [*requests.items, *extra],
        })
    return findings, requests


def persist_deal_register(
    deal_key: str,
    *,
    findings: FindingsDoc | None = None,
    requests: RequestListDoc | None = None,
) -> tuple[FindingsDoc | None, RequestListDoc | None]:
    """Write the register to the databook and, when a run exists, to the FDD files."""
    from agetic_cdd_api.services_fdd_store import get_current_run_id, save_findings, save_request_list

    current_findings, current_requests = load_deal_register(deal_key)
    if findings is None:
        findings = current_findings
    if requests is None:
        requests = current_requests
    elif current_requests is not None:
        # Keep IDs already minted for this deal, and keep prior requests the other deck still cites.
        minted = mint_request_ids(list(requests.items), prior=list(current_requests.items))
        incoming_keys = {request_key(item) for item in minted}
        incoming_ids = {
            str(item.display_id or item.request_id)
            for item in minted
            if item.display_id or item.request_id
        }
        kept_prior = [
            item
            for item in current_requests.items
            if str(item.display_id or item.request_id) not in incoming_ids
        ]
        requests = requests.model_copy(update={"items": [*minted, *kept_prior]})
    persist_gov03(deal_key, findings, requests)
    run_id = get_current_run_id(deal_key) if deal_key else None
    if run_id:
        if findings is not None:
            findings = save_findings(findings.model_copy(update={"run_id": run_id, "deal_slug": deal_key}))
        if requests is not None:
            requests = save_request_list(requests.model_copy(update={"run_id": run_id, "deal_slug": deal_key}))
    return findings, requests


def inventory_display_id(item: RequestListItem, inventory_row: Mapping[str, Any]) -> bool:
    ir_id = str(inventory_row.get("info_request_id") or "")
    title = f"Provide the evidence for {inventory_row.get('title') or inventory_row.get('page_id')}"
    return item.request_id == ir_id or issue_stem(item.title) == issue_stem(title)
