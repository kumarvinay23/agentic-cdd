"""N13 — Survey pages + R-SVY-01 (n ≥ 30)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable


MIN_SURVEY_N = 30


@dataclass
class SurveyResult:
    survey_id: str
    n: int
    question: str
    responses: dict[str, float] = field(default_factory=dict)
    fact_id: str | None = None

    @property
    def passes_r_svy_01(self) -> bool:
        return self.n >= MIN_SURVEY_N


def check_r_svy_01(surveys: Iterable[SurveyResult | dict[str, Any]]) -> list[dict[str, Any]]:
    """Block survey pages when sample size n < 30."""
    flags: list[dict[str, Any]] = []
    for raw in surveys:
        if isinstance(raw, SurveyResult):
            sid, n, ok = raw.survey_id, raw.n, raw.passes_r_svy_01
            fid = raw.fact_id
        elif isinstance(raw, dict):
            sid = str(raw.get("survey_id") or raw.get("id") or "")
            try:
                n = int(raw.get("n") or raw.get("sample_size") or 0)
            except (TypeError, ValueError):
                n = 0
            ok = n >= MIN_SURVEY_N
            fid = raw.get("fact_id")
        else:
            continue
        if not ok:
            flags.append(
                {
                    "code": "R-SVY-01",
                    "severity": "block",
                    "survey_id": sid,
                    "n": n,
                    "fact_id": fid,
                    "message": f"Survey {sid} has n={n} < {MIN_SURVEY_N}.",
                    "passed": False,
                }
            )
    return flags


def survey_page_allowed(survey: SurveyResult | dict[str, Any]) -> bool:
    return not check_r_svy_01([survey])


def parse_surveys(rows: Iterable[dict[str, Any]]) -> list[SurveyResult]:
    out: list[SurveyResult] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            n = int(row.get("n") or row.get("sample_size") or 0)
        except (TypeError, ValueError):
            n = 0
        responses = row.get("responses") if isinstance(row.get("responses"), dict) else {}
        out.append(
            SurveyResult(
                survey_id=str(row.get("survey_id") or row.get("id") or ""),
                n=n,
                question=str(row.get("question") or ""),
                responses={str(k): float(v) for k, v in responses.items()},
                fact_id=row.get("fact_id"),
            )
        )
    return out
