"""Sprint 2 — evidence readers and first-class plan / funding / debt / NWC objects.

Platform helpers only. Deal figures belong in tests/fixtures.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Literal


# ---------------------------------------------------------------------------
# A7 — spreadsheet #REF! / error flags
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SpreadsheetErrorSummary:
    path: str
    ref_error_count: int
    tabs_with_errors: tuple[str, ...]
    report_date: str | None = None
    filename_date: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "ref_error_count": self.ref_error_count,
            "tabs_with_errors": list(self.tabs_with_errors),
            "report_date": self.report_date,
            "filename_date": self.filename_date,
        }


_CLOSING_HEADER_RE = re.compile(r"(?i)(?:end|closing)\s*bal")
_BOOKED_HEADER_RE = re.compile(
    r"(?i)(?:qbo|booked).*(?:bal|balance|recon)|(?:bal|balance|recon).*(?:qbo|booked)"
)
_TOTAL_ROW_RE = re.compile(r"(?i)^(total|sum)\b")


@dataclass(frozen=True)
class ClosingBalanceErrors:
    path: str
    ref_error_count: int
    booked_total: float | None = None
    column_label: str = ""
    row_count: int = 0


def count_closing_balance_ref_errors(path: Path | str) -> ClosingBalanceErrors:
    """Count ``#REF!`` cells in a loan closing-balance column and sum booked balances."""
    p = Path(path)
    try:
        import openpyxl

        wb = openpyxl.load_workbook(p, data_only=True, read_only=True)
    except Exception:
        return ClosingBalanceErrors(path=str(p.name), ref_error_count=0)
    best = ClosingBalanceErrors(path=str(p.name), ref_error_count=0)
    try:
        for name in wb.sheetnames:
            ws = wb[name]
            header_row = None
            headers: list[str] = []
            rows = list(ws.iter_rows(values_only=True))
            for index, row in enumerate(rows[:12], start=1):
                labels = [str(cell or "") for cell in row]
                if any(_CLOSING_HEADER_RE.search(label) for label in labels):
                    header_row = index
                    headers = labels
                    break
            if header_row is None:
                continue
            close_cols = [i for i, label in enumerate(headers) if _CLOSING_HEADER_RE.search(label) and "qbo" not in label.lower()]
            booked_cols = [i for i, label in enumerate(headers) if _BOOKED_HEADER_RE.search(label)]
            if not close_cols:
                continue
            close_col = close_cols[0]
            booked_col = booked_cols[0] if booked_cols else None
            refs = 0
            booked = 0.0
            booked_n = 0
            loan_rows = 0
            started = False
            for row in rows[header_row:]:
                label = str(row[0] or "").strip() if row else ""
                if _TOTAL_ROW_RE.search(label):
                    break
                if not label:
                    if started:
                        break
                    continue
                started = True
                loan_rows += 1
                cell = row[close_col] if close_col < len(row) else None
                broken = cell is not None and "#REF!" in str(cell)
                if broken:
                    refs += 1
                if (
                    broken
                    and booked_col is not None
                    and booked_col < len(row)
                    and isinstance(row[booked_col], (int, float))
                ):
                    booked += float(row[booked_col])
                    booked_n += 1
            if refs > best.ref_error_count:
                best = ClosingBalanceErrors(
                    path=str(p.name),
                    ref_error_count=refs,
                    booked_total=booked if booked_n else None,
                    column_label=headers[close_col],
                    row_count=loan_rows,
                )
    finally:
        wb.close()
    return best


def count_ref_errors_in_workbook(path: Path | str) -> SpreadsheetErrorSummary:
    """Count cached ``#REF!`` (and common Excel error tokens) across sheets."""
    p = Path(path)
    tabs: list[str] = []
    total = 0
    report_date: str | None = None
    try:
        import openpyxl

        wb = openpyxl.load_workbook(p, data_only=False, read_only=True)
        err_re = re.compile(r"#REF!|#N/A|#VALUE!|#DIV/0!", re.I)
        for name in wb.sheetnames:
            ws = wb[name]
            hit = 0
            for row in ws.iter_rows(values_only=True):
                for cell in row:
                    if cell is None:
                        continue
                    text = str(cell)
                    if err_re.search(text):
                        hit += 1
            if hit:
                tabs.append(name)
                total += hit
        wb.close()
    except Exception:
        pass
    # Filename date hint e.g. …_08_31_2026.xlsx
    m = re.search(r"(20\d{2})[-_/](\d{1,2})[-_/](\d{1,2})", p.name)
    if not m:
        m = re.search(r"(\d{1,2})[-_/](\d{1,2})[-_/](20\d{2})", p.name)
        filename_date = (
            f"{m.group(3)}-{int(m.group(1)):02d}-{int(m.group(2)):02d}" if m else None
        )
    else:
        filename_date = f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return SpreadsheetErrorSummary(
        path=str(p.name),
        ref_error_count=total,
        tabs_with_errors=tuple(tabs),
        report_date=report_date,
        filename_date=filename_date,
    )


# ---------------------------------------------------------------------------
# A7 — cap table summary
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CapTableSummary:
    issued: float | None = None
    fully_diluted: float | None = None
    pool: float | None = None
    cim_issued: float | None = None
    gap_to_cim: float | None = None
    source: str | None = None
    status: Literal["ok", "partial", "missing"] = "missing"

    def as_rows(self) -> list[list[str]]:
        def _f(v: float | None) -> str:
            if v is None:
                return "—"
            return f"{v:,.0f}"

        rows = [
            ["Issued shares", _f(self.issued)],
            ["Fully diluted (incl. pool)", _f(self.fully_diluted)],
            ["Option / reserve pool", _f(self.pool)],
        ]
        if self.cim_issued is not None and self.issued is not None:
            gap = self.gap_to_cim
            if gap is None:
                gap = float(self.issued) - float(self.cim_issued)
            rows.append(["Gap vs CIM issued", _f(gap)])
        return rows


def summarize_cap_table(
    *,
    issued: float | None = None,
    fully_diluted: float | None = None,
    pool: float | None = None,
    cim_issued: float | None = None,
    source: str | None = None,
) -> CapTableSummary:
    gap = None
    if issued is not None and cim_issued is not None:
        gap = float(issued) - float(cim_issued)
    status: Literal["ok", "partial", "missing"] = "missing"
    if issued is not None or fully_diluted is not None:
        status = "ok" if issued is not None and fully_diluted is not None else "partial"
    return CapTableSummary(
        issued=issued,
        fully_diluted=fully_diluted,
        pool=pool,
        cim_issued=cim_issued,
        gap_to_cim=gap,
        source=source,
        status=status,
    )


# ---------------------------------------------------------------------------
# A10 — share metrics with rank_set + denominator
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ShareMetric:
    label: str
    value_pct: float
    numerator: float
    denominator: float
    rank_set: str
    denominator_concept: str
    source: str
    note: str = ""

    def as_row(self) -> tuple[str, float, str]:
        return (self.label, self.value_pct, "pct")


def share_metric(
    *,
    label: str,
    numerator: float,
    denominator: float,
    rank_set: str,
    denominator_concept: str,
    source: str,
) -> ShareMetric | None:
    if denominator is None or abs(float(denominator)) < 1e-12:
        return None
    pct = float(numerator) / float(denominator) * 100.0
    return ShareMetric(
        label=label,
        value_pct=pct,
        numerator=float(numerator),
        denominator=float(denominator),
        rank_set=rank_set,
        denominator_concept=denominator_concept,
        source=source,
        note=f"{rank_set} ÷ {denominator_concept} ({source})",
    )


# ---------------------------------------------------------------------------
# A11 — NWC policy
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NwcDefinition:
    name: str
    accounts: tuple[str, ...]
    formula: str

    def label_for_exhibit(self) -> str:
        return f"{self.name}: {self.formula}"


TRADE_NWC = NwcDefinition(
    name="Trade NWC",
    accounts=("accounts_receivable", "inventory", "accounts_payable"),
    formula="AR + inventory − AP",
)

BROADER_NWC = NwcDefinition(
    name="Broader NWC",
    accounts=(
        "accounts_receivable",
        "inventory",
        "prepaid",
        "accounts_payable",
        "accrued",
    ),
    formula="AR + inventory + prepaid − AP − accrued",
)


def trade_nwc(ar: float, inventory: float, ap: float) -> float:
    return float(ar) + float(inventory) - float(ap)


# ---------------------------------------------------------------------------
# A12 — plan vs delivery (EBITDA definition) + funding remainder
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PlanDelivery:
    full_year_plan: float
    ytd_actual: float
    required_to_go: float
    months_remaining: int
    monthly_run_rate_required: float
    ebitda_concept: str = "opinc_da"

    def as_rows(self) -> list[list[str]]:
        return [
            ["Full-year plan EBITDA", f"{self.full_year_plan:,.1f}"],
            ["YTD actual (same definition)", f"{self.ytd_actual:,.1f}"],
            ["Required to go", f"{self.required_to_go:,.1f}"],
            [
                f"Implied monthly ({self.months_remaining}m)",
                f"{self.monthly_run_rate_required:,.1f}",
            ],
        ]


def plan_delivery(
    *,
    full_year_plan: float,
    ytd_actual: float,
    months_remaining: int = 5,
    ebitda_concept: str = "opinc_da",
) -> PlanDelivery:
    """Required-to-go = plan − YTD actual on one EBITDA definition (never net loss)."""
    required = float(full_year_plan) - float(ytd_actual)
    months = max(int(months_remaining), 1)
    return PlanDelivery(
        full_year_plan=float(full_year_plan),
        ytd_actual=float(ytd_actual),
        required_to_go=required,
        months_remaining=months,
        monthly_run_rate_required=required / months,
        ebitda_concept=ebitda_concept,
    )


@dataclass(frozen=True)
class FundingObject:
    commitment: float | None
    spend_to_date: float | None
    remainder: float | None
    remainder_status: Literal["known", "unknown"]
    request: str | None = None

    def as_rows(self) -> list[list[str]]:
        rem = (
            f"{self.remainder:,.0f}"
            if self.remainder is not None and self.remainder_status == "known"
            else "Unknown — open request"
        )
        return [
            [
                "Total commitment",
                f"{self.commitment:,.0f}" if self.commitment is not None else "—",
            ],
            [
                "Spend to date",
                f"{self.spend_to_date:,.0f}" if self.spend_to_date is not None else "—",
            ],
            ["Remainder", rem],
        ]


def funding_object(
    *,
    commitment: float | None,
    spend_to_date: float | None = None,
) -> FundingObject:
    if spend_to_date is None:
        return FundingObject(
            commitment=commitment,
            spend_to_date=None,
            remainder=None,
            remainder_status="unknown",
            request="Provide a spend roll-forward for matching / grant funds",
        )
    rem = None if commitment is None else float(commitment) - float(spend_to_date)
    return FundingObject(
        commitment=commitment,
        spend_to_date=spend_to_date,
        remainder=rem,
        remainder_status="known",
    )


# ---------------------------------------------------------------------------
# B7 — facility-level debt
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DebtFacility:
    name: str
    booked_balance: float | None = None
    reconciled_balance: float | None = None
    rate: str | None = None
    maturity: str | None = None
    exception: str | None = None

    def as_row(self) -> list[str]:
        def _m(v: float | None) -> str:
            return "—" if v is None else f"{v:,.0f}"

        return [
            self.name,
            _m(self.booked_balance),
            _m(self.reconciled_balance),
            self.rate or "—",
            self.maturity or "—",
            self.exception or "—",
        ]


def facility_schedule(facilities: Iterable[DebtFacility]) -> list[list[str]]:
    header = ["Facility", "Booked", "Reconciled", "Rate", "Maturity", "Exception"]
    return [header, *[f.as_row() for f in facilities]]
