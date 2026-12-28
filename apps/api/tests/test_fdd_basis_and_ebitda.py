"""B1 basis lock + A5 three EBITDA concepts."""

from __future__ import annotations

from agetic_cdd_api.services_fdd_basis import (
    detect_mixed_basis_row,
    missing_on_basis_token,
    normalize_exhibit_basis,
)
from agetic_cdd_api.services_fdd_ebitda import (
    assert_single_concept,
    pick_concept_value,
    sanitize_ebitda_value,
)


def test_normalize_accounts_and_workbook() -> None:
    assert normalize_exhibit_basis("management accounts") == "accounts"
    assert normalize_exhibit_basis("CC_Investor_Workbook_EXTERNAL.xlsx") == "workbook"
    assert normalize_exhibit_basis("accounts") == "accounts"


def test_mixed_basis_block_when_iw_meets_ma() -> None:
    block = detect_mixed_basis_row(
        ["accounts", "workbook"],
        declared="accounts",
    )
    assert block is not None
    assert block.code == "MIXED_BASIS_ROW"


def test_same_basis_ok() -> None:
    assert (
        detect_mixed_basis_row(["accounts", "accounts"], declared="accounts") is None
    )


def test_missing_token() -> None:
    assert missing_on_basis_token("not_on_basis").startswith("n/a")


def test_sanitize_rejects_808_scale() -> None:
    assert sanitize_ebitda_value(-808.91) is None
    assert sanitize_ebitda_value(808910) is None
    assert sanitize_ebitda_value(0.561) == 0.561
    assert sanitize_ebitda_value(1.115) == 1.115


def test_pick_concept_keeps_definitions_separate() -> None:
    assert (
        pick_concept_value(
            opinc_da=0.561,
            accounts_row=0.572,
            workbook_cim=0.565,
            concept="opinc_da",
        )
        == 0.561
    )
    assert (
        pick_concept_value(
            opinc_da=0.561,
            accounts_row=0.572,
            workbook_cim=0.565,
            concept="accounts_row",
        )
        == 0.572
    )


def test_assert_single_concept() -> None:
    assert assert_single_concept([("a", "opinc_da"), ("b", "opinc_da")]) is None
    err = assert_single_concept([("a", "opinc_da"), ("b", "workbook_cim")])
    assert err is not None
    assert "mixes" in err.lower()


def test_filter_cells_prefers_exact_basis() -> None:
    from types import SimpleNamespace

    from agetic_cdd_api.services_fdd_basis import filter_cells_to_basis

    cells = [
        SimpleNamespace(basis="investor workbook", value=13.282),
        SimpleNamespace(basis="management accounts", value=13.412),
        SimpleNamespace(basis=None, value=11.0),
    ]
    kept = filter_cells_to_basis(cells, declared="accounts")
    assert len(kept) == 1
    assert kept[0].value == 13.412
