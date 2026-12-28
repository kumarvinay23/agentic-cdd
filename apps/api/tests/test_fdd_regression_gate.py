"""A3 footing flags + B4 golden-facts regression."""

from __future__ import annotations

from agetic_cdd_api.fdd_schemas import ExhibitContract, SlideSpec, SlideTable
from agetic_cdd_api.services_fdd_deck_gate import evaluate_deck_release_gate
from agetic_cdd_api.services_fdd_exhibit_contract import check_pl_identities
from agetic_cdd_api.services_fdd_regression import (
    collect_footing_block_flags,
    compare_to_golden,
    default_compost_golden_path,
    load_golden_facts,
)


def test_golden_fixture_loads() -> None:
    golden = load_golden_facts(default_compost_golden_path())
    assert golden["facts"]["revenue_accounts_fy"]["2025"] == 13411.5
    assert golden["facts"]["ebitda_opinc_da"]["fy2025"] == 560.9


def test_compare_to_golden_passes_on_match() -> None:
    golden = load_golden_facts(default_compost_golden_path())
    report = compare_to_golden(golden["facts"], golden=golden)
    assert report.ok
    assert report.unexplained == []


def test_compare_to_golden_flags_unexplained_change() -> None:
    golden = load_golden_facts(default_compost_golden_path())
    actual = dict(golden["facts"])
    # Move far outside abs/rel tolerance (workbook figure vs accounts).
    actual = {
        **actual,
        "revenue_accounts_fy": {**actual["revenue_accounts_fy"], "2025": 10000.0},
    }
    report = compare_to_golden(actual, golden=golden)
    assert not report.ok
    assert any("revenue_accounts_fy.2025" in d.path for d in report.unexplained)


def test_compare_accepts_explained_change() -> None:
    golden = load_golden_facts(default_compost_golden_path())
    actual = {
        **golden["facts"],
        "revenue_accounts_fy": {
            **golden["facts"]["revenue_accounts_fy"],
            "2025": 13282.0,
        },
    }
    report = compare_to_golden(
        actual,
        golden=golden,
        explained_paths={"revenue_accounts_fy.2025": "A2 footing fix"},
    )
    assert report.ok


def test_collect_footing_block_flags() -> None:
    slide = SlideSpec(
        slide_id="s1",
        layout="section_table_obs",
        table=SlideTable(headers=["a"], rows=[["1"]]),
        exhibit_contract=ExhibitContract(
            contract_id="ex_trading_revenue_by_stream",
            total_concept="revenue",
            footing_status="failed",
            footing_detail="FY2025 revenue does not foot",
            hold_mode="hard",
        ),
    )
    flags = collect_footing_block_flags([slide])
    assert len(flags) == 1
    assert flags[0]["code"] == "EXHIBIT_FOOTING"


def test_extra_flags_block_deck(monkeypatch) -> None:
    monkeypatch.setattr(
        "agetic_cdd_api.services_published_pages._deal_id",
        lambda key: key,
    )
    monkeypatch.setattr(
        "agetic_cdd_api.services_fdd_deck_gate.load_open_flags_for_deal",
        lambda *_a, **_k: [],
    )
    gate = evaluate_deck_release_gate(
        "synth",
        extra_flags=[
            {
                "code": "EXHIBIT_FOOTING",
                "severity": "block",
                "status": "OPEN",
                "schedule_id": "FDD-02",
                "message": "does not foot",
            }
        ],
    )
    assert not gate.allowed


def test_pl_identities_detect_mismatch() -> None:
    # rev 13.412 − cos 9.329 = 4.083 ≈ GP 4.082 OK
    ok = check_pl_identities(
        revenue=13.412,
        cogs=9.329,
        gross_profit=4.082,
        sga_excl_da=3.521,
        ebitda=0.561,
    )
    assert all(r.ok for r in ok)
    bad = check_pl_identities(
        revenue=13.282,
        cogs=9.329,
        gross_profit=4.082,
        sga_excl_da=None,
        ebitda=None,
    )
    assert any(not r.ok for r in bad)
