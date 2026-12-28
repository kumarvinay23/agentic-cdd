"""A8 — one register: IDs minted once, finding asks linked, slides cite by topic."""

from __future__ import annotations

from agetic_cdd_api.fdd_schemas import (
    ExhibitStoreDoc,
    Finding,
    FindingSeverity,
    FindingSource,
    FindingsDoc,
    RequestListDoc,
    RequestListItem,
)
from agetic_cdd_api.services_fdd_chapters import plan_chapter_slides
from agetic_cdd_api.services_fdd_findings import assign_findings_register
from agetic_cdd_api.services_fdd_register import apply_register


def _finding(fid: str, title: str, ask: str, *, severity=FindingSeverity.HIGH, area: str = "") -> Finding:
    return Finding(
        finding_id=fid,
        severity=severity,
        title=title,
        ask_management=ask,
        source=FindingSource.MODEL,
        area=area,
    )


def test_finding_ids_survive_a_rebuild() -> None:
    first, _pop = assign_findings_register(
        [
            _finding("fnd_a", "Cost growth", "Confirm headcount"),
            _finding("fnd_b", "Dividend leakage", "Confirm waiver", severity=FindingSeverity.MODERATE),
        ]
    )
    assert {f.finding_id: f.display_id for f in first} == {"fnd_a": "F01", "fnd_b": "F02"}
    rebuilt, _pop = assign_findings_register(
        [
            _finding("fnd_b", "Dividend leakage", "Confirm waiver", severity=FindingSeverity.HIGH),
            _finding("fnd_c", "Lease gap", "Provide the lease schedule"),
            _finding("fnd_a", "Cost growth", "Confirm headcount"),
        ],
        prior=first,
    )
    by_id = {f.finding_id: f.display_id for f in rebuilt}
    assert by_id["fnd_a"] == "F01"
    assert by_id["fnd_b"] == "F02"
    assert by_id["fnd_c"] == "F03"


def test_high_finding_ask_becomes_a_linked_request() -> None:
    findings = FindingsDoc(
        run_id="r",
        deal_slug="d",
        updated_at="",
        findings=[
            _finding("fnd_loan", "Loan schedule needs a tie-out", "Provide a clean loan schedule", area="Balance sheet"),
        ],
    )
    requests = RequestListDoc(
        run_id="r",
        deal_slug="d",
        updated_at="",
        items=[
            RequestListItem(
                request_id="req_growth",
                title="Support YoY Growth for FY2025 with a closed-year schedule",
                metric_key="yoy_growth",
                fiscal_year=2025,
            )
        ],
    )
    findings, requests = apply_register(findings, requests)
    assert findings is not None and requests is not None
    loan = findings.findings[0]
    assert loan.request_ref
    linked = [item for item in requests.items if item.display_id == loan.request_ref]
    assert len(linked) == 1
    assert linked[0].finding_id == "fnd_loan"
    assert "loan schedule" in linked[0].title.lower()
    displays = [item.display_id for item in requests.items]
    assert len(displays) == len(set(displays))
    assert all(d and d.startswith("R") for d in displays)


def test_request_id_is_kept_when_the_list_is_rebuilt() -> None:
    first = RequestListDoc(
        run_id="r",
        deal_slug="d",
        updated_at="",
        items=[
            RequestListItem(
                request_id="req_aaa",
                title="Support YoY Growth for FY2025 with a closed-year schedule",
                metric_key="yoy_growth",
                fiscal_year=2025,
                claim_id="c1",
            )
        ],
    )
    _f, minted = apply_register(None, first)
    assert minted is not None
    kept = minted.items[0].display_id
    rebuilt = RequestListDoc(
        run_id="r",
        deal_slug="d",
        updated_at="",
        items=[
            RequestListItem(
                request_id="req_new",
                title="Support YoY Growth for FY2025 with a closed-year schedule",
                metric_key="yoy_growth",
                fiscal_year=2025,
                claim_id="c1",
            )
        ],
    )
    _f, again = apply_register(None, rebuilt, prior_requests=list(minted.items))
    assert again is not None
    assert again.items[0].display_id == kept
    assert again.items[0].request_id == "req_aaa"


def test_same_metric_period_and_issue_is_one_request() -> None:
    requests = RequestListDoc(
        run_id="r",
        deal_slug="d",
        updated_at="",
        items=[
            RequestListItem(
                request_id="req_1",
                title="Support revenue for FY2025",
                metric_key="revenue",
                fiscal_year=2025,
            ),
            RequestListItem(
                request_id="req_2",
                title="Support revenue for FY2025",
                metric_key="revenue",
                fiscal_year=2025,
            ),
            RequestListItem(
                request_id="req_3",
                title="Support revenue for FY2024",
                metric_key="revenue",
                fiscal_year=2024,
            ),
        ],
    )
    _f, minted = apply_register(None, requests)
    assert minted is not None
    assert len(minted.items) == 2
    assert {item.fiscal_year for item in minted.items} == {2024, 2025}


def test_slides_cite_register_ids_on_the_matching_topic() -> None:
    findings = FindingsDoc(
        run_id="r",
        deal_slug="d",
        updated_at="",
        population=["F01"],
        findings=[
            _finding(
                "fnd_lease",
                "Lease commitments are largely unevidenced",
                "Provide the full lease schedule",
                area="Leases",
            ).model_copy(update={"display_id": "F01"}),
        ],
    )
    requests = RequestListDoc(
        run_id="r",
        deal_slug="d",
        updated_at="",
        items=[
            RequestListItem(
                request_id="req_growth",
                title="Support YoY Growth for FY2025 with a closed-year schedule",
                metric_key="yoy_growth",
                fiscal_year=2025,
            )
        ],
    )
    store = ExhibitStoreDoc(run_id="r", deal_slug="d", updated_at="", exhibits=[])
    slides = plan_chapter_slides(
        company="Target",
        store=store,
        findings=findings,
        request_list=requests,
    )
    cited: dict[str, set[str]] = {}
    request_rows: list[list[str]] = []
    showing = ""
    for slide in slides:
        blob = "\n".join(
            [
                slide.headline or "",
                *(slide.observations or []),
                *(cell for row in ((slide.table.rows if slide.table else []) or []) for cell in row),
            ]
        )
        for token in blob.replace(":", " ").split():
            if token.startswith("R") and token[1:].isdigit():
                cited.setdefault(token, set()).add(slide.slide_id)
        if slide.slide_id.startswith("ch_deal_requests") and slide.table:
            request_rows.extend(slide.table.rows)
            showing = slide.headline or ""
    assert "Showing" in showing and " of " in showing
    lease_ids = {row[0] for row in request_rows if "lease" in row[1].lower()}
    growth_ids = {row[0] for row in request_rows if "growth" in row[1].lower()}
    assert lease_ids and growth_ids
    lease_id = next(iter(lease_ids))
    growth_id = next(iter(growth_ids))
    assert lease_id != growth_id
    lease_slides = cited.get(lease_id, set())
    growth_slides = cited.get(growth_id, set())
    assert any(s.startswith("ch_bs_lease") for s in lease_slides)
    assert not any(s.startswith("ch_bs_lease") for s in growth_slides)
    assert not any("FY2025" in (s.headline or "") and "lease" in s.slide_id for s in slides)
    # One ID, one meaning: the lease slide does not reuse the growth request's ID.
    lease = next(s for s in slides if s.slide_id == "ch_bs_leases")
    lease_blob = "\n".join(lease.observations or [])
    assert growth_id not in lease_blob
    assert "R05:" not in lease_blob or lease_id == "R05"
