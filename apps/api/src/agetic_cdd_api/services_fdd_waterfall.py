"""B8 — draw bridges as waterfall chart specs from the same fact_ids.

Returns structured series for native PPTX charts. Values must already be on
one basis / one EBITDA definition — this module does not re-derive figures.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Literal


@dataclass(frozen=True)
class WaterfallStep:
    label: str
    value: float
    kind: Literal["total", "increase", "decrease", "spacer"] = "increase"
    fact_id: str | None = None


@dataclass
class WaterfallChart:
    chart_id: str
    title: str
    steps: list[WaterfallStep] = field(default_factory=list)
    currency: str = "USD"
    scale: str = "k"
    fact_ids: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "chart_id": self.chart_id,
            "title": self.title,
            "currency": self.currency,
            "scale": self.scale,
            "fact_ids": list(self.fact_ids),
            "steps": [
                {
                    "label": s.label,
                    "value": s.value,
                    "kind": s.kind,
                    "fact_id": s.fact_id,
                }
                for s in self.steps
            ],
        }


def waterfall_from_bridge_rows(
    *,
    chart_id: str,
    title: str,
    rows: Iterable[tuple[str, float | None]],
    opening_is_total: bool = True,
    closing_is_total: bool = True,
    scale: str = "k",
) -> WaterfallChart | None:
    """Build a waterfall from ordered (label, amount) bridge rows.

    First and last rows are totals when the flags are set; middle rows are
    signed deltas (negative → decrease).
    """
    cleaned: list[tuple[str, float]] = []
    for lab, val in rows:
        if val is None:
            continue
        try:
            cleaned.append((str(lab), float(val)))
        except (TypeError, ValueError):
            continue
    if len(cleaned) < 2:
        return None
    steps: list[WaterfallStep] = []
    for i, (lab, val) in enumerate(cleaned):
        if i == 0 and opening_is_total:
            kind: Literal["total", "increase", "decrease", "spacer"] = "total"
        elif i == len(cleaned) - 1 and closing_is_total:
            kind = "total"
        elif val < 0:
            kind = "decrease"
        else:
            kind = "increase"
        steps.append(WaterfallStep(label=lab, value=val, kind=kind))
    return WaterfallChart(
        chart_id=chart_id,
        title=title,
        steps=steps,
        scale=scale,
    )


def qoe_waterfall(
    *,
    management: float,
    adjustments: Iterable[tuple[str, float]],
    diligence: float,
) -> WaterfallChart | None:
    rows: list[tuple[str, float | None]] = [
        ("Management EBITDA", management),
        *[(lab, val) for lab, val in adjustments],
        ("Diligence EBITDA", diligence),
    ]
    return waterfall_from_bridge_rows(
        chart_id="wf_qoe_bridge",
        title="Management to diligence EBITDA",
        rows=rows,
    )


def ebitda_yoy_waterfall(
    *,
    opening: float,
    steps: Iterable[tuple[str, float]],
    closing: float,
) -> WaterfallChart | None:
    rows: list[tuple[str, float | None]] = [
        ("Reported EBITDA, prior year", opening),
        *[(lab, val) for lab, val in steps],
        ("Reported EBITDA, closed year", closing),
    ]
    return waterfall_from_bridge_rows(
        chart_id="wf_ebitda_yoy",
        title="Reported EBITDA bridge",
        rows=rows,
    )
