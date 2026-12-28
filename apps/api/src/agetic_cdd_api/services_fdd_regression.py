"""B4 — version regression check against golden facts / prior release snapshot.

Compares a new fact snapshot to a golden fixture (and optionally the previous
release). Unexplained changes block the ship gate. Deal figures live only in
fixtures — never in product constants.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class FactDelta:
    path: str
    expected: float | None
    actual: float | None
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "expected": self.expected,
            "actual": self.actual,
            "reason": self.reason,
        }


@dataclass
class RegressionReport:
    ok: bool
    fixture_id: str
    unexplained: list[FactDelta] = field(default_factory=list)
    explained: list[FactDelta] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "fixture_id": self.fixture_id,
            "unexplained": [d.as_dict() for d in self.unexplained],
            "explained": [d.as_dict() for d in self.explained],
            "missing": list(self.missing),
        }


def _flatten(obj: Any, prefix: str = "") -> dict[str, float]:
    out: dict[str, float] = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(v, dict):
                out.update(_flatten(v, key))
            else:
                try:
                    out[key] = float(v)
                except (TypeError, ValueError):
                    continue
    return out


def load_golden_facts(path: Path | str) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def default_compost_golden_path() -> Path:
    return (
        Path(__file__).resolve().parents[2]
        / "tests"
        / "fixtures"
        / "fdd"
        / "goldens"
        / "compost_crew_release_facts.json"
    )


def compare_to_golden(
    actual_facts: dict[str, Any],
    *,
    golden: dict[str, Any] | None = None,
    golden_path: Path | str | None = None,
    explained_paths: dict[str, str] | None = None,
) -> RegressionReport:
    """Diff ``actual_facts`` against golden ``facts`` map.

    ``actual_facts`` should mirror the golden ``facts`` shape (or a flat subset).
    ``explained_paths`` maps dotted paths → fix IDs / evidence reasons.
    """
    if golden is None:
        path = Path(golden_path) if golden_path else default_compost_golden_path()
        golden = load_golden_facts(path)
    fixture_id = str(golden.get("deal_fixture_id") or "golden")
    want = _flatten(golden.get("facts") or {})
    got = _flatten(actual_facts)
    tol = golden.get("tolerances") or {}
    abs_tol = float(tol.get("abs_k") or 1.0)
    rel_tol = float(tol.get("rel") or 0.01)
    explained = dict(explained_paths or {})

    unexplained: list[FactDelta] = []
    explained_hits: list[FactDelta] = []
    missing: list[str] = []

    for path, expected in want.items():
        if path not in got:
            missing.append(path)
            if path in explained:
                explained_hits.append(
                    FactDelta(path, expected, None, reason=explained[path])
                )
            else:
                unexplained.append(
                    FactDelta(path, expected, None, reason="missing_without_reason")
                )
            continue
        actual = got[path]
        denom = max(abs(expected), abs(actual), 1e-9)
        close = abs(actual - expected) <= max(abs_tol, rel_tol * denom)
        if close:
            continue
        delta = FactDelta(path, expected, actual, reason=explained.get(path, ""))
        if path in explained:
            explained_hits.append(delta)
        else:
            unexplained.append(delta)

    ok = not unexplained and not [
        m for m in missing if m not in explained
    ]
    return RegressionReport(
        ok=ok,
        fixture_id=fixture_id,
        unexplained=unexplained,
        explained=explained_hits,
        missing=missing,
    )


def collect_footing_block_flags(slides: list[Any]) -> list[dict[str, Any]]:
    """A3 — turn hard footing failures into deck-release block flags."""
    flags: list[dict[str, Any]] = []
    for slide in slides:
        contract = getattr(slide, "exhibit_contract", None)
        if contract is None:
            continue
        if getattr(contract, "footing_status", None) != "failed":
            continue
        if str(getattr(contract, "hold_mode", "hard") or "hard").lower() == "soft":
            continue
        detail = str(getattr(contract, "footing_detail", "") or "Exhibit does not foot")
        cid = str(getattr(contract, "contract_id", "") or slide.slide_id)
        flags.append(
            {
                "code": "EXHIBIT_FOOTING",
                "severity": "block",
                "status": "OPEN",
                "schedule_id": "FDD-02",
                "message": detail[:240],
                "flag_id": f"footing:{cid}",
            }
        )
    return flags
