"""A5 — three EBITDA concepts; never mix definitions in one table.

Concepts:
  1. ``opinc_da`` — operating income + depreciation (definition 1)
  2. ``accounts_row`` — accounts' own EBITDA row (may add back bad debt)
  3. ``workbook_cim`` — investor workbook / CIM EBITDA

Diligence-adjusted is a QoE treatment of (1) or (2), shown on the bridge only.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

EbitdaConcept = Literal["opinc_da", "accounts_row", "workbook_cim", "diligence"]

CONCEPT_LABELS: dict[EbitdaConcept, str] = {
    "opinc_da": "Reported EBITDA (op. income + D&A)",
    "accounts_row": "Management EBITDA (accounts row)",
    "workbook_cim": "CIM / investor workbook EBITDA",
    "diligence": "Diligence EBITDA",
}


@dataclass(frozen=True)
class EbitdaView:
    concept: EbitdaConcept
    value: float
    fiscal_year: int | None = None
    label: str = ""
    fact_id: str | None = None
    source: str | None = None

    def display_label(self) -> str:
        return self.label or CONCEPT_LABELS.get(self.concept, self.concept)


def plausible_ebitda(value: float | None) -> bool:
    """Reject scale outliers before they land on an ES/trading row."""
    if value is None:
        return False
    try:
        x = abs(float(value))
    except (TypeError, ValueError):
        return False
    return 0.01 <= x < 100.0 or x < 0.01  # allow near-zero; block 808-scale


def sanitize_ebitda_value(value: Any) -> float | None:
    """Return a float only when it passes the SME EBITDA magnitude gate."""
    if value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if abs(num) >= 100.0:
        return None
    return num


def pick_concept_value(
    *,
    opinc_da: float | None = None,
    accounts_row: float | None = None,
    workbook_cim: float | None = None,
    diligence: float | None = None,
    concept: EbitdaConcept,
) -> float | None:
    mapping = {
        "opinc_da": opinc_da,
        "accounts_row": accounts_row,
        "workbook_cim": workbook_cim,
        "diligence": diligence,
    }
    return sanitize_ebitda_value(mapping.get(concept))


def assert_single_concept(rows: list[tuple[str, EbitdaConcept]]) -> str | None:
    """Return an error message when a table mixes EBITDA concepts."""
    concepts = {c for _lab, c in rows}
    if len(concepts) <= 1:
        return None
    return (
        "Table mixes EBITDA concepts "
        + ", ".join(sorted(concepts))
        + " — use one definition per exhibit; others belong on reconciliation."
    )
