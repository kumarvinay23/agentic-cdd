"""P6 — one persisted GOV-03 register that both decks read and write."""

from __future__ import annotations

from agetic_cdd_api.fdd_schemas import (
    Finding,
    FindingSeverity,
    FindingSource,
    FindingsDoc,
    RequestListDoc,
    RequestListItem,
    SlideSpec,
)
from agetic_cdd_api.services_fdd_chapters import plan_chapter_slides, plan_request_slides, rebuild_request_slides
from agetic_cdd_api.services_fdd_register import (
    apply_register,
    attach_cdd_asks,
    attach_fdd_asks,
    cdd_requests_for_inventory,
    load_deal_register,
    page_ask_title,
    persist_deal_register,
    persist_gov03,
    register_faults,
)


def _finding(fid: str, title: str, ask: str, *, severity=FindingSeverity.HIGH) -> Finding:
    return Finding(
        finding_id=fid,
        severity=severity,
        title=title,
        ask_management=ask,
        source=FindingSource.MODEL,
        area="Leases",
    )


def test_register_round_trips_through_gov03_records() -> None:
    findings = FindingsDoc(
        run_id="r",
        deal_slug="p6deal",
        updated_at="",
        findings=[_finding("fnd_lease", "Lease commitments are unevidenced", "Provide the lease schedule")],
    )
    requests = RequestListDoc(
        run_id="r",
        deal_slug="p6deal",
        updated_at="",
        items=[RequestListItem(request_id="req_lease", title="Provide the lease schedule", finding_id="fnd_lease")],
    )
    findings, requests = apply_register(findings, requests)
    persist_gov03("p6deal", findings, requests)
    loaded_findings, loaded_requests = load_deal_register("p6deal")
    assert loaded_findings is not None and loaded_requests is not None
    assert loaded_findings.findings[0].display_id == findings.findings[0].display_id
    assert loaded_requests.items[0].display_id == requests.items[0].display_id
    assert register_faults(loaded_findings, loaded_requests) == []


def test_one_id_sequence_is_kept_across_rebuilds() -> None:
    first = RequestListDoc(
        run_id="r",
        deal_slug="p6seq",
        updated_at="",
        items=[RequestListItem(request_id="req_a", title="Provide the lease schedule")],
    )
    _f, minted = apply_register(None, first)
    persist_deal_register("p6seq", requests=minted)
    rebuilt = RequestListDoc(
        run_id="r",
        deal_slug="p6seq",
        updated_at="",
        items=[
            RequestListItem(request_id="req_a2", title="Provide the lease schedule"),
            RequestListItem(request_id="req_b", title="Provide the customer list"),
        ],
    )
    _loaded_f, loaded = load_deal_register("p6seq")
    _f, again = apply_register(
        None,
        rebuilt,
        prior_requests=list(loaded.items) if loaded is not None else None,
    )
    assert again is not None and minted is not None
    by_title = {item.title: item.display_id for item in again.items}
    assert by_title["Provide the lease schedule"] == minted.items[0].display_id
    assert by_title["Provide the customer list"] != minted.items[0].display_id
    displays = [item.display_id for item in again.items]
    assert len(displays) == len(set(displays))


def test_ask_uses_the_missing_concept_or_contradiction() -> None:
    class _Page:
        not_compared = ["Customer lifetime value: no usable fact for a concept the comparison needs."]
        partial_reason = ""
        sentences = []
        overflow = []

    class _Composition:
        pages = {"S013": _Page()}
        insights = []

    assert page_ask_title(page_id="S013", headline="Unit economics", composition=_Composition()).startswith(
        "Provide Customer lifetime value"
    )

    class _Contradiction:
        kind = "contradiction"
        schedule_id = "CDD-05"

    class _Comp2:
        pages = {}
        insights = [_Contradiction()]

    assert "unresolved contradiction" in page_ask_title(
        page_id="S023",
        headline="Growth drivers",
        schedule_ids=["CDD-05"],
        composition=_Comp2(),
    )


def test_attach_reuses_a_matching_request_and_cites_it() -> None:
    requests = RequestListDoc(
        run_id="r",
        deal_slug="p6ask",
        updated_at="",
        items=[RequestListItem(request_id="req_lease", display_id="R04", title="Provide the lease schedule")],
    )
    slides = [
        SlideSpec(
            slide_id="ch_bs_leases",
            layout="section_table_obs",
            chapter="bs",
            headline="Lease commitments",
            observations=[],
        ),
        SlideSpec(slide_id="ch_deal_requests_1", layout="request_table", chapter="deal", headline="Requests"),
    ]
    out = attach_fdd_asks(slides, deal_id="p6ask", findings=None, requests=requests, analysis_ids={"ch_bs_leases"})
    blob = "\n".join(out[0].observations)
    assert "R04" in blob or "{{req:R04}}" in blob
    assert len(requests.items) == 1


def test_request_slides_are_rebuilt_after_asks() -> None:
    requests = RequestListDoc(
        run_id="r",
        deal_slug="p6slides",
        updated_at="",
        items=[RequestListItem(request_id="req_a", display_id="R01", title="Provide the lease schedule")],
    )
    slides = [
        SlideSpec(slide_id="ch_deal_protections", layout="findings_rank", chapter="deal", headline="Protections"),
        *plan_request_slides(requests),
        SlideSpec(slide_id="ch_app_register", layout="section_table_obs", chapter="appendix", headline="Register"),
    ]
    requests.items.append(RequestListItem(request_id="req_b", display_id="R02", title="Provide the customer list"))
    rebuilt = rebuild_request_slides(slides, requests)
    rows = [cell for slide in rebuilt if slide.slide_id.startswith("ch_deal_requests") and slide.table for row in slide.table.rows for cell in row]
    assert "R01" in rows and "R02" in rows
    ids = [slide.slide_id for slide in rebuilt]
    assert ids.index("ch_deal_protections") < ids.index("ch_deal_requests_1") < ids.index("ch_app_register")


def test_withheld_pages_take_the_next_register_ids() -> None:
    prior = [
        RequestListItem(request_id="req_S009", display_id="R13", title="Provide support for Company snapshot"),
    ]
    persist_deal_register(
        "p6inv",
        requests=RequestListDoc(run_id="r", deal_slug="p6inv", updated_at="", items=prior),
    )
    minted = cdd_requests_for_inventory(
        "p6inv",
        [{"page_id": "S099_missing", "info_request_id": "ir-S099_missing", "title": "Missing exhibit", "reason": "no exhibit"}],
        prior=prior,
    )
    displays = [item.display_id for item in minted]
    assert "R13" in displays
    withheld = next(item for item in minted if item.request_id == "ir-S099_missing")
    assert withheld.display_id != "R13"
    assert len(displays) == len(set(displays))
    again = cdd_requests_for_inventory(
        "p6inv",
        [
            {"page_id": "S099_missing", "info_request_id": "ir-S099_missing", "title": "Missing exhibit", "reason": "no exhibit"},
            {"page_id": "S098_other", "info_request_id": "ir-S098_other", "title": "Other missing exhibit", "reason": "no exhibit"},
        ],
        prior=minted,
    )
    withheld_ids = [item.display_id for item in again if str(item.request_id).startswith("ir-")]
    assert len(withheld_ids) == len(set(withheld_ids))


def test_cdd_asks_reuse_the_deal_register() -> None:
    persist_deal_register(
        "p6cdd",
        requests=RequestListDoc(
            run_id="r",
            deal_slug="p6cdd",
            updated_at="",
            items=[RequestListItem(request_id="req_growth", display_id="R02", title="Support residential and commercial volume drivers")],
        ),
    )
    slides = {
        "S023_h1_growth_drivers": {
            "title": {"text": "Residential and commercial volume drivers"},
            "elements": {"right": {"type": "bullets", "items": []}},
        }
    }
    items = attach_cdd_asks(slides, deal_slug="p6cdd", requests=[], pages={"S023_h1_growth_drivers": []})
    blob = str(slides["S023_h1_growth_drivers"])
    assert "R02" in blob or "{{req:R02}}" in blob
    assert any(item.display_id == "R02" for item in items)


def test_high_finding_still_gets_a_request() -> None:
    findings = FindingsDoc(
        run_id="r",
        deal_slug="p6high",
        updated_at="",
        findings=[_finding("fnd_a", "Lease gap", "Provide the lease schedule")],
    )
    findings, requests = apply_register(findings, RequestListDoc(run_id="r", deal_slug="p6high", updated_at="", items=[]))
    assert register_faults(findings, requests) == []
    persist_deal_register("p6high", findings=findings, requests=requests)
    loaded_f, loaded_r = load_deal_register("p6high")
    assert register_faults(loaded_f, loaded_r) == []


def test_later_writer_keeps_prior_request_ids() -> None:
    persist_deal_register(
        "p6union",
        requests=RequestListDoc(
            run_id="r",
            deal_slug="p6union",
            updated_at="",
            items=[
                RequestListItem(request_id="ir-S018", display_id="R24", title="Provide the evidence for Market size"),
                RequestListItem(request_id="req_lease", display_id="R01", title="Provide the lease schedule"),
            ],
        ),
    )
    persist_deal_register(
        "p6union",
        requests=RequestListDoc(
            run_id="r",
            deal_slug="p6union",
            updated_at="",
            items=[RequestListItem(request_id="req_lease", title="Provide the lease schedule")],
        ),
    )
    _findings, loaded = load_deal_register("p6union")
    displays = {item.display_id for item in list(getattr(loaded, "items", None) or [])}
    assert "R01" in displays
    assert "R24" in displays


def test_fdd_asks_keep_cdd_request_ids() -> None:
    persist_deal_register(
        "p6asks",
        requests=RequestListDoc(
            run_id="r",
            deal_slug="p6asks",
            updated_at="",
            items=[
                RequestListItem(request_id="ir-S018", display_id="R24", title="Provide the evidence for Market size"),
            ],
        ),
    )
    from agetic_cdd_api.services_fdd_register import attach_fdd_asks

    attach_fdd_asks(
        [],
        deal_id="p6asks",
        findings=None,
        requests=RequestListDoc(
            run_id="r",
            deal_slug="p6asks",
            updated_at="",
            items=[RequestListItem(request_id="req_lease", display_id="R01", title="Provide the lease schedule")],
        ),
    )
    _findings, loaded = load_deal_register("p6asks")
    displays = {item.display_id for item in list(getattr(loaded, "items", None) or [])}
    assert "R01" in displays
    assert "R24" in displays


def test_sync_register_keeps_cdd_ids_when_run_file_is_fdd_only() -> None:
    from agetic_cdd_api.services_fdd_register import sync_register
    from agetic_cdd_api.services_fdd_store import create_run, save_request_list

    slug = "p6sync"
    manifest = create_run(slug)
    persist_deal_register(
        slug,
        requests=RequestListDoc(
            run_id=manifest.run_id,
            deal_slug=slug,
            updated_at="",
            items=[
                RequestListItem(request_id="ir-S018", display_id="R24", title="Provide the evidence for Market size"),
                RequestListItem(request_id="req_lease", display_id="R01", title="Provide the lease schedule"),
            ],
        ),
    )
    save_request_list(
        RequestListDoc(
            run_id=manifest.run_id,
            deal_slug=slug,
            updated_at="",
            items=[RequestListItem(request_id="req_lease", display_id="R01", title="Provide the lease schedule")],
        )
    )
    _findings, loaded = sync_register(slug, manifest.run_id)
    displays = {item.display_id for item in list(getattr(loaded, "items", None) or [])}
    assert "R01" in displays
    assert "R24" in displays


def test_fdd_remaining_cites_skip_cdd_requests() -> None:
    from agetic_cdd_api.services_fdd_register import cite_remaining_fdd

    slides = [
        SlideSpec(
            slide_id="ch_intro_1",
            layout="section_table_obs",
            chapter="intro",
            headline="Materiality",
            observations=["Against what: threshold.", "Why: source.", "So what: case."],
        )
    ]
    requests = RequestListDoc(
        run_id="r",
        deal_slug="p6cite",
        updated_at="",
        items=[
            RequestListItem(
                request_id="ir-S009",
                display_id="R23",
                title="Provide the evidence for company snapshot",
                slide_ref="S009_company_snapshot",
            ),
            RequestListItem(
                request_id="req_fnd_sources",
                display_id="R07",
                title="Provide sources and uses",
            ),
        ],
    )
    out = cite_remaining_fdd(slides, requests, analysis_ids={"ch_intro_1"})
    blob = "\n".join(out[0].observations)
    assert "R23" not in blob
    assert "R07" in blob


def test_fdd_remaining_cites_ignore_appendix_only_mentions() -> None:
    from agetic_cdd_api.services_fdd_register import cite_remaining_fdd

    slides = [
        SlideSpec(
            slide_id="ch_intro_1",
            layout="section_table_obs",
            chapter="intro",
            headline="Materiality",
            observations=["Against what: threshold.", "Why: source.", "So what: case."],
        ),
        SlideSpec(
            slide_id="ch_app_funding",
            layout="section_table_obs",
            chapter="appendix",
            headline="Funding plan",
            observations=["R07: Provide sources and uses."],
        ),
    ]
    requests = RequestListDoc(
        run_id="r",
        deal_slug="p6citeapp",
        updated_at="",
        items=[
            RequestListItem(
                request_id="req_fnd_sources",
                display_id="R07",
                title="Provide sources and uses",
            ),
        ],
    )
    out = cite_remaining_fdd(slides, requests, analysis_ids={"ch_intro_1"})
    assert "R07" in "\n".join(out[0].observations)
    assert out[1].observations == ["R07: Provide sources and uses."]


def test_plan_chapter_slides_cites_register_ids() -> None:
    from agetic_cdd_api.fdd_schemas import ExhibitStoreDoc

    findings = FindingsDoc(
        run_id="r",
        deal_slug="p6plan",
        updated_at="",
        findings=[_finding("fnd_lease", "Lease commitments are largely unevidenced", "Provide the full lease schedule")],
    )
    requests = RequestListDoc(
        run_id="r",
        deal_slug="p6plan",
        updated_at="",
        items=[RequestListItem(request_id="req_growth", title="Support YoY Growth for FY2025 with a closed-year schedule", metric_key="yoy_growth", fiscal_year=2025)],
    )
    slides = plan_chapter_slides(
        company="Target",
        store=ExhibitStoreDoc(run_id="r", deal_slug="p6plan", updated_at="", exhibits=[]),
        findings=findings,
        request_list=requests,
    )
    cited = set()
    request_ids = set()
    for slide in slides:
        blob = "\n".join([slide.headline or "", *(slide.observations or []), *(cell for row in ((slide.table.rows if slide.table else []) or []) for cell in row)])
        cited.update(token for token in blob.replace(":", " ").split() if token.startswith("R") and token[1:].isdigit())
        if slide.slide_id.startswith("ch_deal_requests") and slide.table:
            request_ids.update(row[0] for row in slide.table.rows)
    loaded_f, loaded_r = load_deal_register("p6plan")
    known = {item.display_id for item in list(getattr(loaded_r, "items", None) or []) if item.display_id}
    assert known
    assert known <= cited or known <= request_ids | cited
    high = [f for f in list(getattr(loaded_f, "findings", None) or []) if str(getattr(f.severity, "value", f.severity)) == "high"]
    assert high and all(f.request_ref for f in high)
