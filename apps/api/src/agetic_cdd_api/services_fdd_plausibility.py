"""B2 — plausibility gate before a value becomes a claim, finding, or RFI.

Bad extracts (zero amid non-zero peers, ≥50% gaps, unit/scale outliers) get
``extraction_failed`` and are logged — they never mint claims or requests.
Deal figures appear only as test data; this module is platform-generic.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable

logger = logging.getLogger(__name__)

# Money metrics expected in store millions (SME band ~0.05–1000).
_MONEY_METRICS = frozenset(
    {
        "revenue",
        "ebitda",
        "ebit",
        "gross_profit",
        "cogs",
        "opex",
        "sga",
        "net_income",
        "cash",
        "capex",
        "nwc",
        "operating_income",
        "depreciation",
    }
)

# Absolute magnitude that is never a credible store-millions P&L figure.
_ABSURD_ABS_FLOOR = 500.0  # >$500m for typical LMM targets in store $M
# Raw-currency style magnitudes that leaked into $M claims (e.g. 808910 → 808.91).
_RAW_LIKE_FLOOR = 100.0
_GAP_REL_THRESHOLD = 0.50


@dataclass(frozen=True)
class ExtractionFailure:
    """One rejected extract — never becomes a claim or RFI."""

    reason: str
    metric_key: str | None
    fiscal_year: int | None
    value: float | None
    peer_value: float | None = None
    source_cell: str | None = None
    source_agent: str | None = None
    detail: str = ""
    recorded_at: str = field(
        default_factory=lambda: datetime.now(UTC).isoformat()
    )

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def is_money_metric(metric_key: str | None) -> bool:
    key = (metric_key or "").strip().lower()
    if not key:
        return False
    if key in _MONEY_METRICS:
        return True
    return any(key.startswith(m) or key.endswith(m) for m in _MONEY_METRICS)


def is_scale_outlier(
    metric_key: str | None,
    value: float | None,
    *,
    peer_values: Iterable[float] | None = None,
) -> bool:
    """True when a money figure is outside the SME millions band or dwarfs peers."""
    if value is None or not is_money_metric(metric_key):
        return False
    try:
        v = abs(float(value))
    except (TypeError, ValueError):
        return False
    if v >= _ABSURD_ABS_FLOOR:
        return True
    if v >= _RAW_LIKE_FLOOR:
        peers = [abs(float(p)) for p in (peer_values or []) if p is not None]
        peers = [p for p in peers if 0.05 <= p < _RAW_LIKE_FLOOR]
        if peers and v / max(max(peers), 1e-12) >= 20.0:
            return True
        # Lone huge magnitude with no credible peer still fails.
        if not peers and v >= _RAW_LIKE_FLOOR:
            return True
    return False


def is_zero_amid_nonzero(
    value: float | None,
    peer_values: Iterable[float | None],
    *,
    floor: float = 0.05,
) -> bool:
    """True when this period is ~0 while adjacent periods are material."""
    try:
        v = abs(float(value)) if value is not None else 0.0
    except (TypeError, ValueError):
        v = 0.0
    if v >= floor:
        return False
    peers: list[float] = []
    for p in peer_values:
        if p is None:
            continue
        try:
            pv = abs(float(p))
        except (TypeError, ValueError):
            continue
        if pv >= floor:
            peers.append(pv)
    return bool(peers)


def is_material_gap(
    claimed: float | None,
    reference: float | None,
    *,
    rel_threshold: float = _GAP_REL_THRESHOLD,
) -> bool:
    """True when |claimed − reference| ≥ rel_threshold × |reference| (and material)."""
    if claimed is None or reference is None:
        return False
    try:
        c, r = float(claimed), float(reference)
    except (TypeError, ValueError):
        return False
    if abs(r) < 0.05 and abs(c) < 0.05:
        return False
    denom = max(abs(r), abs(c), 1e-12)
    return abs(c - r) / denom >= rel_threshold and denom >= 0.05


def assess_claim_candidate(
    *,
    metric_key: str | None,
    fiscal_year: int | None,
    value: float | None,
    peer_by_year: dict[int, float] | None = None,
    reference_value: float | None = None,
    source_cell: str | None = None,
    source_agent: str | None = None,
) -> ExtractionFailure | None:
    """Return an ``ExtractionFailure`` when the candidate must not become a claim."""
    if value is None:
        return None
    peers = peer_by_year or {}
    peer_vals = [v for y, v in peers.items() if fiscal_year is None or y != fiscal_year]

    if is_zero_amid_nonzero(value, peer_vals):
        peer = next((float(v) for v in peer_vals if v is not None), None)
        return ExtractionFailure(
            reason="zero_amid_nonzero",
            metric_key=metric_key,
            fiscal_year=fiscal_year,
            value=float(value),
            peer_value=peer,
            source_cell=source_cell,
            source_agent=source_agent,
            detail="Zero or blank amid non-zero adjacent periods",
        )

    if is_scale_outlier(metric_key, value, peer_values=peer_vals):
        return ExtractionFailure(
            reason="scale_outlier",
            metric_key=metric_key,
            fiscal_year=fiscal_year,
            value=float(value),
            peer_value=next((float(v) for v in peer_vals if v is not None), None),
            source_cell=source_cell,
            source_agent=source_agent,
            detail="Unit or scale outlier vs SME millions band / peers",
        )

    if reference_value is not None and is_material_gap(value, reference_value):
        return ExtractionFailure(
            reason="material_gap",
            metric_key=metric_key,
            fiscal_year=fiscal_year,
            value=float(value),
            peer_value=float(reference_value),
            source_cell=source_cell,
            source_agent=source_agent,
            detail="Gap ≥ 50% of reference value",
        )
    return None


def append_extraction_failure(
    deal_slug: str,
    run_id: str,
    failure: ExtractionFailure,
) -> Path | None:
    """Append one failure to the run's extraction-error log (JSONL)."""
    try:
        from agetic_cdd_api.services_deals import ensure_deal_folder

        root = ensure_deal_folder(deal_slug) / "fdd" / "runs" / run_id
        root.mkdir(parents=True, exist_ok=True)
        path = root / "extraction_failures.jsonl"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(failure.as_dict(), ensure_ascii=False) + "\n")
        logger.info(
            "extraction_failed deal=%s run=%s reason=%s metric=%s year=%s value=%s cell=%s",
            deal_slug,
            run_id,
            failure.reason,
            failure.metric_key,
            failure.fiscal_year,
            failure.value,
            failure.source_cell,
        )
        return path
    except Exception as exc:  # noqa: BLE001 — never block the ledger on log I/O
        logger.warning("extraction_failed log write error: %s", exc)
        return None


def filter_plausible_financial_claims(
    claims: list[Any],
    *,
    deal_slug: str | None = None,
    run_id: str | None = None,
    peer_index: dict[tuple[str, int], float] | None = None,
) -> tuple[list[Any], list[ExtractionFailure]]:
    """Drop implausible financial claims; optionally log failures for the run."""
    # Build peer index from the batch when not supplied.
    peers: dict[tuple[str, int], float] = dict(peer_index or {})
    if not peers:
        for c in claims:
            if getattr(c, "kind", None) != "financial":
                continue
            mk = getattr(c, "metric_key", None)
            fy = getattr(c, "fiscal_year", None)
            val = getattr(c, "claimed_value", None)
            if mk and fy is not None and val is not None:
                try:
                    peers[(str(mk).lower(), int(fy))] = float(val)
                except (TypeError, ValueError):
                    continue

    kept: list[Any] = []
    failures: list[ExtractionFailure] = []
    for c in claims:
        if getattr(c, "kind", None) != "financial":
            kept.append(c)
            continue
        mk = getattr(c, "metric_key", None)
        fy = getattr(c, "fiscal_year", None)
        val = getattr(c, "claimed_value", None)
        peer_by_year = {
            y: v
            for (m, y), v in peers.items()
            if m == str(mk or "").lower()
        }
        source_cell = None
        cites = getattr(c, "cited_pages", None) or []
        if cites:
            source_cell = str(cites[0])
        failure = assess_claim_candidate(
            metric_key=str(mk) if mk else None,
            fiscal_year=int(fy) if fy is not None else None,
            value=float(val) if val is not None else None,
            peer_by_year=peer_by_year,
            source_cell=source_cell,
            source_agent=getattr(c, "source_agent", None),
        )
        if failure is None:
            kept.append(c)
            continue
        failures.append(failure)
        if deal_slug and run_id:
            append_extraction_failure(deal_slug, run_id, failure)
    return kept, failures
