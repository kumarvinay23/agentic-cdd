"""Light print-hygiene gate for Market, IC, and Ops.

These reports stay outside the Reasoning Layer composer. Generation is refused
when the shipped file still carries the known print failures. Nothing here
names a company, an account, or a deal figure.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from agetic_cdd_api.services_fdd_bridge import GateBlockedError

UNGATED_REPORTS = frozenset({"market_deck", "ic_memo", "ops_dashboard"})
_BLANK_VALUES = frozenset({"", "—", "-", "–", "n/a", "na", "none", "none%", "nonex"})
_NONE_TOKEN_RE = re.compile(r"(?i)\bNone%|\bNonex\b")
_FY_RE = re.compile(r"FY\s*(20\d{2})", re.I)
_TOC_LEADER_RE = re.compile(r"\.{6,}")


@dataclass
class HygieneFault:
    test_id: str
    detail: str

    def as_dict(self) -> dict[str, str]:
        return {"test_id": self.test_id, "detail": self.detail}


@dataclass
class HygieneReport:
    report_type: str
    faults: list[HygieneFault] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.faults


def _lines(text: str) -> list[str]:
    return [re.sub(r"\s+", " ", line).strip() for line in str(text or "").splitlines()]


def _truncated_analysis(line: str) -> bool:
    stripped = str(line or "").rstrip()
    if not stripped:
        return False
    if _TOC_LEADER_RE.search(stripped):
        return False
    return stripped.endswith(("…", "...", "….", "...."))


def text_faults(text: str) -> list[HygieneFault]:
    """Faults visible in extracted analysis text."""
    faults: list[HygieneFault] = []
    lines = _lines(text)
    for idx, line in enumerate(lines):
        if not line:
            continue
        if _NONE_TOKEN_RE.search(line):
            faults.append(HygieneFault("none_token", line[:240]))
        if _truncated_analysis(line):
            faults.append(HygieneFault("truncated", line[:240]))
        if line.upper() == "CONFIRMED" or re.search(r"(?i)(?:^|\s)CONFIRMED\s*$", line):
            if line.upper() == "CONFIRMED":
                value = next((prev for prev in reversed(lines[:idx]) if prev), "")
            else:
                value = re.sub(r"(?i)\s*CONFIRMED\s*$", "", line).strip()
            token = value.strip().lower()
            if token in _BLANK_VALUES or value.strip() in {"—", "-", "–"}:
                faults.append(HygieneFault("confirmed_blank", f"{value or 'blank'} CONFIRMED"))
    return faults


def ops_period_faults(latest_values: Iterable[Any], *, closed_fy: int | None) -> list[HygieneFault]:
    faults: list[HygieneFault] = []
    if closed_fy is None:
        return faults
    for raw in latest_values:
        match = _FY_RE.search(str(raw or ""))
        if not match:
            continue
        year = int(match.group(1))
        if year > int(closed_fy):
            faults.append(
                HygieneFault(
                    "ops_latest_period",
                    f"latest period FY{year} is after closed FY{closed_fy}",
                )
            )
    return faults


def _pptx_text(path: Path) -> str:
    from pptx import Presentation

    prs = Presentation(str(path))
    bits: list[str] = []
    for slide in prs.slides:
        for shape in slide.shapes:
            if getattr(shape, "has_text_frame", False):
                bits.append(shape.text_frame.text)
            if getattr(shape, "has_table", False):
                for row in shape.table.rows:
                    bits.append(" | ".join(cell.text for cell in row.cells))
    return "\n".join(bits)


def _pdf_text(path: Path) -> str:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    return "\n".join((page.extract_text() or "") for page in reader.pages)


def _xlsx_text_and_latest(path: Path) -> tuple[str, list[str]]:
    from openpyxl import load_workbook

    wb = load_workbook(str(path), data_only=True)
    bits: list[str] = []
    latest: list[str] = []
    for name in wb.sheetnames:
        ws = wb[name]
        rows = list(ws.iter_rows(values_only=True))
        header_idx = None
        latest_col = None
        for i, row in enumerate(rows):
            vals = ["" if cell is None else str(cell) for cell in row]
            bits.append(" | ".join(vals))
            bits.extend(val for val in vals if val.strip())
            lowered = [v.strip().lower() for v in vals]
            if header_idx is None and any("latest" in v for v in lowered):
                header_idx = i
                latest_col = next(j for j, v in enumerate(lowered) if "latest" in v)
                continue
            if header_idx is not None and latest_col is not None and i > header_idx:
                if latest_col < len(vals) and vals[0]:
                    latest.append(vals[latest_col])
                if vals and vals[0].lower().startswith("workbook contents"):
                    header_idx = None
    return "\n".join(bits), latest


def _closed_fy(deal_slug: str | None) -> int | None:
    if not deal_slug:
        return None
    try:
        from agetic_cdd_api.services_cdd_databook import deal_history_cutoff

        _latest, closed = deal_history_cutoff(deal_slug)
        return int(closed) if closed else None
    except Exception:
        return None


def evaluate_ungated_hygiene(
    report_type: str,
    artifact_path: str | Path,
    *,
    deal_slug: str | None = None,
    closed_fy: int | None = None,
) -> HygieneReport:
    report = HygieneReport(report_type=str(report_type))
    path = Path(artifact_path)
    if not path.is_file():
        report.faults.append(HygieneFault("missing_artifact", str(path)))
        return report
    suffix = path.suffix.lower()
    latest: list[str] = []
    if suffix == ".pptx":
        text = _pptx_text(path)
    elif suffix == ".pdf":
        text = _pdf_text(path)
    elif suffix in {".xlsx", ".xlsm"}:
        text, latest = _xlsx_text_and_latest(path)
    else:
        text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
    report.faults.extend(text_faults(text))
    if str(report_type) == "ops_dashboard":
        report.faults.extend(
            ops_period_faults(latest, closed_fy=closed_fy if closed_fy is not None else _closed_fy(deal_slug))
        )
    return report


def assert_ungated_hygiene(
    report_type: str,
    artifact_path: str | Path,
    *,
    deal_slug: str | None = None,
    closed_fy: int | None = None,
) -> HygieneReport:
    if str(report_type) not in UNGATED_REPORTS:
        return HygieneReport(report_type=str(report_type))
    report = evaluate_ungated_hygiene(
        report_type,
        artifact_path,
        deal_slug=deal_slug,
        closed_fy=closed_fy,
    )
    if report.passed:
        return report
    first = report.faults[0]
    raise GateBlockedError(
        f"Report blocked — ungated hygiene gate failed ({len(report.faults)}): "
        f"{first.test_id}: {first.detail}"
    )
