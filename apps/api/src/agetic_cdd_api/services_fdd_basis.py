"""B1 — lock one source basis per exhibit.

Each P&L / trading exhibit declares a single basis. Mixing investor-workbook
revenue with management-accounts costs is a block flag. Missing values on the
declared basis render as ``n/a`` with a reason code — never a silent blank or
cross-basis peer fill.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Literal

SourceBasis = Literal["accounts", "workbook", "cim", "diligence", "unknown"]

_ACCOUNTS_HINTS = (
    "management account",
    "monthly financial",
    "monthly pack",
    "qbo",
    "accounts",
    "ledger",
)
_WORKBOOK_HINTS = (
    "investor workbook",
    "workbook",
    "model inputs",
    "cim",
    "teaser",
)


@dataclass(frozen=True)
class BasisBlock:
    code: str
    message: str
    schedule_id: str = "FDD-02"

    def as_flag(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": "block",
            "status": "OPEN",
            "schedule_id": self.schedule_id,
            "message": self.message,
            "flag_id": f"basis:{self.code}",
        }


def classify_source_basis(text: str | None) -> SourceBasis:
    blob = str(text or "").strip().lower()
    if not blob:
        return "unknown"
    if any(h in blob for h in _ACCOUNTS_HINTS):
        return "accounts"
    if any(h in blob for h in _WORKBOOK_HINTS):
        return "workbook"
    if "diligence" in blob or "qoe" in blob:
        return "diligence"
    return "unknown"


def normalize_exhibit_basis(basis: str | None) -> SourceBasis:
    raw = str(basis or "").strip().lower()
    if raw in {"accounts", "management_accounts", "ma", "monthly", "pack"}:
        return "accounts"
    if raw in {"workbook", "investor_workbook", "iw", "cim"}:
        return "workbook"
    if raw in {"diligence", "qoe"}:
        return "diligence"
    return classify_source_basis(basis)


def detect_mixed_basis_row(
    cell_bases: Iterable[SourceBasis | str | None],
    *,
    declared: SourceBasis,
) -> BasisBlock | None:
    """Return a block when a row mixes a foreign basis into a declared exhibit."""
    seen: set[SourceBasis] = set()
    for b in cell_bases:
        nb = normalize_exhibit_basis(str(b) if b is not None else None)
        if nb == "unknown":
            continue
        seen.add(nb)
    foreign = {b for b in seen if b != declared and b not in {"diligence"}}
    if declared == "accounts" and "workbook" in foreign:
        return BasisBlock(
            code="MIXED_BASIS_ROW",
            message=(
                "Exhibit mixes investor-workbook figures with management-accounts "
                "on one row — refuse draw until one basis is locked."
            ),
        )
    if declared == "workbook" and "accounts" in foreign:
        return BasisBlock(
            code="MIXED_BASIS_ROW",
            message=(
                "Exhibit mixes management-accounts figures with investor-workbook "
                "on one row — refuse draw until one basis is locked."
            ),
        )
    if len(foreign) >= 1 and declared == "unknown" and len(seen) >= 2:
        return BasisBlock(
            code="MIXED_BASIS_ROW",
            message="Exhibit row mixes multiple source bases without a declared basis.",
        )
    return None


def missing_on_basis_token(reason: str = "not_on_basis") -> str:
    """Client-facing token for a value that cannot be produced on the exhibit basis."""
    code = re.sub(r"[^a-z0-9_]+", "_", str(reason or "not_on_basis").lower()).strip("_")
    return f"n/a ({code or 'not_on_basis'})"


def filter_cells_to_basis(
    cells: Iterable[Any],
    *,
    declared: SourceBasis,
    allow_unknown_fallback: bool = True,
) -> list[Any]:
    """Keep cells whose basis matches ``declared``.

    When ``allow_unknown_fallback`` is true, unknown-basis cells are kept only
    for years/keys that have no exact match (callers should still prefer a
    known accounts pack over unknown published peers).
    """
    items = list(cells)
    matched: list[Any] = []
    unknown: list[Any] = []
    for cell in items:
        basis = getattr(cell, "basis", None) or getattr(cell, "source", None)
        nb = normalize_exhibit_basis(str(basis) if basis is not None else None)
        if nb == declared:
            matched.append(cell)
        elif allow_unknown_fallback and nb == "unknown":
            unknown.append(cell)
    if matched:
        return matched
    return unknown if allow_unknown_fallback else []
