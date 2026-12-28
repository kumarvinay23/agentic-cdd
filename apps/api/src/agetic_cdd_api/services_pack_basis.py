"""Pack-wide labelled bases for revenue, concentration, ownership, and market growth.

Reports may print different figures when the basis differs. Every headline
must name that basis. Production code stays deal-agnostic.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Iterable

MISSING_CAGR_LABEL = "CAGR not in the data room"
REVENUE_BASES = ("accounts", "workbook", "CIM")

_MONEY_RE = re.compile(
    r"(?P<prefix>\$)?\s*(?P<num>\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)\s*"
    r"(?P<scale>M|m|mn|million|USD M)?",
    re.I,
)
_REVENUE_NEAR_RE = re.compile(
    r"(?i)(?:revenue|fy\s*20\d{2}|in 20\d{2}|total revenue)"
)
_BASIS_ALREADY_RE = re.compile(
    r"(?i)\b(?:accounts|workbook|cim)\s+basis\b|\bon the (?:accounts|workbook|cim) basis\b"
)
_ARR_RE = re.compile(r"(?i)\bARR\b|run[- ]rate")
_TAM_RE = re.compile(r"(?i)\b(?:TAM|SAM|SOM)\b")
_ACCOUNT_SHARE_RE = re.compile(
    r"(?i)(?:account\s*0*\d+|largest contract|top(?:\s+|-)account|"
    r"anchor account|largest customer|top customer|"
    r"municipal contract|single contract|customer concentration|"
    r"account concentration|revenue concentration)"
    r".{0,120}?\d+(?:\.\d+)?\s*%"
)
_SHARE_OF_REVENUE_RE = re.compile(
    r"(?i)\d+(?:\.\d+)?\s*%\s+of\s+(?:20\d{2}\s+)?(?:total\s+)?"
    r"(?:company\s+)?(?:workbook\s+|accounts\s+)?reven\w*"
    r"(?:\s+of\s+\$?\d+(?:\.\d+)?\s*(?:M|m|mn|million)?"
    r"(?:\s*\((?:accounts|workbook|cim) basis\))?)?"
)
_REPRESENTS_SHARE_RE = re.compile(
    r"(?i)(represents\s+)\d+(?:\.\d+)?\s*%"
    r"(?:\s+of\s+(?:20\d{2}\s+)?(?:total\s+)?(?:company\s+)?"
    r"(?:workbook\s+|accounts\s+)?reven\w*)?"
)
_OWNERSHIP_PCT_RE = re.compile(
    r"(?i)\d+(?:\.\d+)?\s*%\s*(?:fully diluted|of common|diluted equity|equity ownership)"
)
_FULLY_DILUTED_RE = re.compile(
    r"(?i)(\d+(?:\.\d+)?)\s*%\s*(?:fully diluted|diluted equity|equity ownership)"
)
_COMMON_PCT_RE = re.compile(r"(?i)(\d+(?:\.\d+)?)\s*%\s*of common")
_OWNER_ROLE_RE = re.compile(r"(?i)\b(?:owner|ceo|founder|control)\b")

_ACCOUNTS_HINTS = (
    "management account",
    "monthly financial",
    "monthly pack",
    "monthly p&l",
    "qbo",
    "accounts",
)
_WORKBOOK_HINTS = (
    "investor workbook",
    "workbook",
    "model inputs",
)
_CIM_HINTS = (
    "cim",
    "confidential information memorandum",
    "teaser",
    "information memorandum",
)


@dataclass
class RevenueBases:
    year: int | None = None
    accounts: float | None = None
    workbook: float | None = None
    cim: float | None = None

    def as_map(self) -> dict[str, float]:
        out: dict[str, float] = {}
        if self.accounts is not None:
            out["accounts"] = float(self.accounts)
        if self.workbook is not None:
            out["workbook"] = float(self.workbook)
        if self.cim is not None:
            out["CIM"] = float(self.cim)
        return out


@dataclass
class ConcentrationShare:
    label: str
    numerator: float
    denominator: float
    share_pct: float
    basis: str
    year: int | None = None

    def headline(self) -> str:
        year_bit = f" {self.year}" if self.year else ""
        return (
            f"{self.label} is {self.share_pct:.1f}% of{year_bit} "
            f"{self.basis} revenue"
        )


@dataclass
class ConcentrationPack:
    primary: ConcentrationShare | None = None
    alternate: ConcentrationShare | None = None
    views: list[ConcentrationShare] = field(default_factory=list)

    def sentences(self) -> list[str]:
        if self.primary is None:
            return []
        lines = [self.primary.headline() + "."]
        if self.alternate is not None and abs(
            self.alternate.share_pct - self.primary.share_pct
        ) >= 0.05:
            lines.append(
                f"On the {self.alternate.basis} basis the same numerator is "
                f"{self.alternate.share_pct:.1f}% of {self.alternate.basis} revenue."
            )
        return lines


@dataclass
class OwnershipRead:
    management_pct: float | None = None
    cap_table_pct: float | None = None
    management_text: str = ""
    cap_table_text: str = ""

    @property
    def conflict(self) -> bool:
        if self.management_pct is None or self.cap_table_pct is None:
            return False
        return abs(float(self.management_pct) - float(self.cap_table_pct)) > 0.15

    def statement(self) -> str:
        if self.conflict:
            return (
                "Ownership conflict: management-quality / SWOT reports "
                f"{self.management_pct:.2f}% fully diluted, while the cap table "
                f"reports {self.cap_table_pct:.2f}% of common. Neither figure is "
                "treated as confirmed control until the extracts are reconciled."
            )
        if self.cap_table_pct is not None:
            return (
                f"Control statement: cap table shows {self.cap_table_pct:.2f}% of common."
            )
        if self.management_pct is not None:
            return (
                f"Control statement: management-quality reports "
                f"{self.management_pct:.2f}% fully diluted ownership."
            )
        return "Control statement: ownership percentage is not evidenced in the extracts."


def basis_phrase(basis: str) -> str:
    token = str(basis or "").strip()
    if token.lower() == "cim":
        return "CIM basis"
    if token.lower() in {"accounts", "workbook"}:
        return f"{token.lower()} basis"
    return "basis not stated"


def classify_source_basis(text: str | None) -> str | None:
    blob = str(text or "").strip().lower()
    if not blob:
        return None
    if any(h in blob for h in _CIM_HINTS) and "workbook" not in blob:
        return "CIM"
    if any(h in blob for h in _ACCOUNTS_HINTS):
        return "accounts"
    if any(h in blob for h in _WORKBOOK_HINTS):
        return "workbook"
    if any(h in blob for h in _CIM_HINTS):
        return "CIM"
    return None


def _as_millions(num: float, scale: str | None) -> float:
    token = str(scale or "").strip().lower()
    if token in {"m", "mn", "million"}:
        return float(num)
    if abs(num) >= 1000:
        return float(num) / 1_000_000.0
    return float(num)


def _close(a: float, b: float, *, abs_tol: float = 0.015, rel_tol: float = 0.002) -> bool:
    return abs(float(a) - float(b)) <= max(abs_tol, rel_tol * max(abs(a), abs(b), 1.0))


def match_revenue_basis(
    amount: float,
    bases: RevenueBases | dict[str, float] | None,
    *,
    preferred: str | None = None,
) -> str | None:
    mapping = bases.as_map() if isinstance(bases, RevenueBases) else dict(bases or {})
    hits = [name for name, value in mapping.items() if _close(amount, float(value))]
    if not hits:
        return None
    if preferred:
        for name in hits:
            if name.lower() == str(preferred).lower():
                return name
    if len(hits) == 1:
        return hits[0]
    return min(hits, key=lambda name: abs(float(mapping[name]) - float(amount)))


def _deal_outputs_dir(deal_slug: str):
    from agetic_cdd_api.services_deals import deals_root

    return deals_root() / deal_slug / "outputs"


def _load_agent_json(deal_slug: str, key: str) -> dict[str, Any]:
    path = _deal_outputs_dir(deal_slug) / f"{key}.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text())
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _closed_year(deal_slug: str | None, fallback: int = 2025) -> int:
    if not deal_slug:
        return fallback
    try:
        from agetic_cdd_api.services_cdd_databook import deal_history_cutoff

        _latest, closed = deal_history_cutoff(deal_slug)
        if closed:
            return int(closed)
    except Exception:
        pass
    return fallback


def load_revenue_bases(deal_slug: str | None, *, year: int | None = None) -> RevenueBases:
    """FY revenue on accounts, workbook, and CIM bases when the extract has them."""
    if not deal_slug:
        return RevenueBases(year=year)
    return _load_revenue_bases_cached(str(deal_slug), int(year or _closed_year(deal_slug)))


@lru_cache(maxsize=32)
def _load_revenue_bases_cached(deal_slug: str, year: int) -> RevenueBases:
    bases = RevenueBases(year=year)
    try:
        from agetic_cdd_api.services_fdd_qoe import _extract_caption_amount
        from agetic_cdd_api.services_fdd_trading import _load_extract_rows

        rows = _load_extract_rows(deal_slug)
        caps = ("Total Revenues", "Total Revenue", "Revenue")
        bases.accounts = _caption_amount_for_sources(
            rows, caps, year, ("monthly", "management", "financial")
        )
        bases.workbook = _caption_amount_for_sources(
            rows, caps, year, ("investor", "workbook")
        )
        cim_hits = []
        for row in rows:
            cap = str(getattr(row, "caption", "") or "").strip()
            if cap.lower() not in {c.lower() for c in caps}:
                continue
            if getattr(row, "fiscal_year", None) != year:
                continue
            src = str(getattr(row, "source_name", "") or "").lower()
            if not any(tok in src for tok in ("cim", "teaser", "memorandum")):
                continue
            if getattr(row, "value", None) is None:
                continue
            from agetic_cdd_api.services_fdd_qoe import _value_in_scale

            scaled = _value_in_scale(
                float(row.value), from_scale=getattr(row, "scale", None), to_scale="M"
            )
            cim_hits.append(float(scaled))
        bases.cim = cim_hits[0] if cim_hits else None
    except Exception:
        pass
    hist = _load_agent_json(deal_slug, "historical_performance")
    spec = hist.get("spec") if isinstance(hist.get("spec"), dict) else {}
    for row in spec.get("accounts_vs_cim") or []:
        if not isinstance(row, dict):
            continue
        metric = str(row.get("metric") or "").lower()
        if "revenue" not in metric:
            continue
        period = str(row.get("period") or "")
        if str(year) not in period and period:
            continue
        if bases.accounts is None and row.get("accounts_value") is not None:
            try:
                bases.accounts = _as_millions(float(row["accounts_value"]), row.get("scale"))
            except (TypeError, ValueError):
                pass
        if bases.cim is None and row.get("cim_value") is not None:
            try:
                bases.cim = _as_millions(float(row["cim_value"]), row.get("scale"))
            except (TypeError, ValueError):
                pass
    return bases


def _caption_amount_for_sources(
    rows: list[Any],
    captions: tuple[str, ...],
    year: int,
    source_tokens: tuple[str, ...],
) -> float | None:
    from agetic_cdd_api.services_fdd_qoe import _value_in_scale

    hits: list[float] = []
    wanted = {c.lower() for c in captions}
    for row in rows:
        cap = str(getattr(row, "caption", "") or "").strip()
        if cap.lower() not in wanted:
            continue
        if getattr(row, "fiscal_year", None) != year:
            continue
        src = str(getattr(row, "source_name", "") or getattr(row, "source", "") or "").lower()
        if not any(tok in src for tok in source_tokens):
            continue
        if getattr(row, "value", None) is None:
            continue
        plen = str(getattr(row, "period_length", None) or getattr(row, "period", "") or "")
        if re.search(r"\b(YTD|LTM|TTM|plan|budget|forecast)\b", plen, flags=re.I):
            continue
        scaled = _value_in_scale(
            float(row.value), from_scale=getattr(row, "scale", None), to_scale="M"
        )
        hits.append(float(scaled))
    if not hits:
        return None
    # Prefer the caption closest to a total-revenue label already filtered above.
    return hits[0]


def _top_contract_billings(deal_slug: str, year: int, *, prefer: tuple[str, ...]) -> tuple[float | None, str]:
    try:
        from agetic_cdd_api.services_fdd_qoe import _extract_caption_amount, _value_in_scale
        from agetic_cdd_api.services_fdd_trading import _load_extract_rows
    except Exception:
        return None, "Largest evidenced contract"
    rows = _load_extract_rows(deal_slug)
    hits: list[tuple[str, float, str]] = []
    for row in rows:
        cap = str(getattr(row, "caption", "") or "").strip()
        if not re.search(r"(?i)^(municipal|commercial)\s+account\s+\d+", cap):
            continue
        if getattr(row, "fiscal_year", None) != year:
            continue
        if getattr(row, "value", None) is None:
            continue
        src = str(getattr(row, "source_name", "") or getattr(row, "source", "") or "")
        val = _value_in_scale(float(row.value), from_scale=getattr(row, "scale", None), to_scale="M")
        hits.append((cap, float(val), src))
    if not hits:
        amt, _ = _extract_caption_amount(
            rows,
            captions=("Municipal Account 01",),
            year=year,
            target_scale="M",
            prefer_source=prefer,
        )
        return (float(amt) if amt is not None else None), "Largest evidenced contract"
    preferred = [
        h for h in hits if any(tok in h[2].lower() for tok in prefer)
    ] or hits
    preferred.sort(
        key=lambda h: (
            0 if re.search(r"(?i)account\s*0*1\b", h[0]) else 1,
            -abs(h[1]),
        )
    )
    label, amount, _src = preferred[0]
    return amount, label


def concentration_pack(deal_slug: str | None, *, year: int | None = None) -> ConcentrationPack:
    if not deal_slug:
        return ConcentrationPack()
    return _concentration_pack_cached(str(deal_slug), int(year or _closed_year(deal_slug)))


@lru_cache(maxsize=32)
def _concentration_pack_cached(deal_slug: str, year: int) -> ConcentrationPack:
    pack = ConcentrationPack()
    bases = load_revenue_bases(deal_slug, year=year)
    wb_num, wb_label = _top_contract_billings(
        deal_slug, year, prefer=("investor", "workbook", "cim", "contract")
    )
    ac_num, ac_label = _top_contract_billings(
        deal_slug, year, prefer=("monthly", "management", "financial", "accounts")
    )
    views: list[ConcentrationShare] = []
    if wb_num is not None and bases.workbook is not None and abs(bases.workbook) > 1e-12:
        views.append(
            ConcentrationShare(
                label=wb_label,
                numerator=float(wb_num),
                denominator=float(bases.workbook),
                share_pct=100.0 * float(wb_num) / float(bases.workbook),
                basis="workbook",
                year=year,
            )
        )
    accounts_num = ac_num if ac_num is not None else wb_num
    accounts_label = ac_label if ac_num is not None else wb_label
    if (
        accounts_num is not None
        and bases.accounts is not None
        and abs(bases.accounts) > 1e-12
    ):
        views.append(
            ConcentrationShare(
                label=accounts_label,
                numerator=float(accounts_num),
                denominator=float(bases.accounts),
                share_pct=100.0 * float(accounts_num) / float(bases.accounts),
                basis="accounts",
                year=year,
            )
        )
    pack.views = views
    if views:
        pack.primary = next((v for v in views if v.basis == "workbook"), views[0])
        pack.alternate = next((v for v in views if v is not pack.primary), None)
    return pack


def concentration_from_pairs(
    *,
    label: str,
    year: int,
    workbook_numerator: float | None = None,
    workbook_denominator: float | None = None,
    accounts_numerator: float | None = None,
    accounts_denominator: float | None = None,
) -> ConcentrationPack:
    pack = ConcentrationPack()
    views: list[ConcentrationShare] = []
    if (
        workbook_numerator is not None
        and workbook_denominator is not None
        and abs(float(workbook_denominator)) > 1e-12
    ):
        views.append(
            ConcentrationShare(
                label=label,
                numerator=float(workbook_numerator),
                denominator=float(workbook_denominator),
                share_pct=100.0 * float(workbook_numerator) / float(workbook_denominator),
                basis="workbook",
                year=year,
            )
        )
    if (
        accounts_numerator is not None
        and accounts_denominator is not None
        and abs(float(accounts_denominator)) > 1e-12
    ):
        views.append(
            ConcentrationShare(
                label=label,
                numerator=float(accounts_numerator),
                denominator=float(accounts_denominator),
                share_pct=100.0 * float(accounts_numerator) / float(accounts_denominator),
                basis="accounts",
                year=year,
            )
        )
    pack.views = views
    if views:
        pack.primary = next((v for v in views if v.basis == "workbook"), views[0])
        pack.alternate = next((v for v in views if v is not pack.primary), None)
    return pack


def _first_pct(pattern: re.Pattern[str], text: str) -> float | None:
    match = pattern.search(text or "")
    if not match:
        return None
    try:
        return float(match.group(1))
    except (TypeError, ValueError):
        return None


def _blob_from_agent(agent: Any) -> str:
    if not isinstance(agent, dict):
        return str(agent or "")
    bits: list[str] = []
    for item in agent.get("findings") or []:
        bits.append(str(item))
    spec = agent.get("spec") if isinstance(agent.get("spec"), dict) else {}
    bits.append(json.dumps(spec, default=str))
    return "\n".join(bits)


def ownership_from_outputs(outputs: dict[str, Any] | None) -> OwnershipRead:
    outputs = outputs or {}
    read = OwnershipRead()
    cap_blob = _blob_from_agent(outputs.get("company_background"))
    read.cap_table_pct = _first_pct(_COMMON_PCT_RE, cap_blob)
    if read.cap_table_pct is not None:
        read.cap_table_text = cap_blob[:240]
    mgmt_blob = "\n".join(
        _blob_from_agent(outputs.get(key))
        for key in ("management_quality", "internal_risk", "swot_analysis", "execution_risk")
    )
    read.management_pct = _first_pct(_FULLY_DILUTED_RE, mgmt_blob)
    if read.management_pct is None:
        # Owner / CEO percentage that is not a cap-table common share.
        for match in re.finditer(r"(\d+(?:\.\d+)?)\s*%", mgmt_blob):
            window = mgmt_blob[max(0, match.start() - 80) : match.end() + 80]
            if _OWNER_ROLE_RE.search(window) and "of common" not in window.lower():
                try:
                    read.management_pct = float(match.group(1))
                    break
                except ValueError:
                    continue
    if read.management_pct is not None:
        read.management_text = mgmt_blob[:240]
    return read


def ownership_from_deal(deal_slug: str | None, outputs: dict[str, Any] | None = None) -> OwnershipRead:
    merged = dict(outputs or {})
    if deal_slug:
        for key in (
            "company_background",
            "management_quality",
            "internal_risk",
            "swot_analysis",
            "execution_risk",
        ):
            if key not in merged or not merged.get(key):
                loaded = _load_agent_json(deal_slug, key)
                if loaded:
                    merged[key] = loaded
    return ownership_from_outputs(merged)


def label_revenue_headline(
    text: str,
    *,
    bases: RevenueBases | dict[str, float] | None = None,
    sources: Iterable[Any] | None = None,
    default_basis: str | None = None,
) -> str:
    raw = str(text or "")
    if not raw or _TAM_RE.search(raw) or _ARR_RE.search(raw):
        return raw
    if not _REVENUE_NEAR_RE.search(raw) and not re.search(r"(?i)\$\s*\d", raw):
        return raw
    if _BASIS_ALREADY_RE.search(raw):
        return raw
    source_blob = " ".join(str(s) for s in (sources or []) if s)
    source_basis = classify_source_basis(raw) or (
        classify_source_basis(source_blob)
        if not (bases.as_map() if isinstance(bases, RevenueBases) else bases)
        else None
    )
    labelled = raw
    found = False
    mapping = bases.as_map() if isinstance(bases, RevenueBases) else dict(bases or {})
    for match in _MONEY_RE.finditer(raw):
        scale = match.group("scale")
        prefix = match.group("prefix")
        if not prefix and not scale:
            continue
        try:
            amount = float(match.group("num").replace(",", ""))
        except ValueError:
            continue
        amount_m = _as_millions(amount, scale or ("M" if prefix else None))
        window = raw[max(0, match.start() - 48) : match.end() + 48]
        if "revenue" not in raw.lower() and not _REVENUE_NEAR_RE.search(window):
            continue
        if _ARR_RE.search(window):
            continue
        matched = match_revenue_basis(
            amount_m,
            bases,
            preferred=classify_source_basis(raw) or source_basis,
        )
        basis = matched
        if basis is None and not mapping:
            basis = source_basis or default_basis
        if not basis:
            continue
        found = True
        token = match.group(0)
        if basis_phrase(basis).lower() in labelled.lower():
            continue
        labelled = labelled.replace(token, f"{token} ({basis_phrase(basis)})", 1)
    return labelled if found else raw


def rewrite_concentration_text(text: str, pack: ConcentrationPack | None) -> str:
    raw = str(text or "")
    if not raw or pack is None or pack.primary is None:
        return raw
    has_share_phrase = bool(_SHARE_OF_REVENUE_RE.search(raw) or _REPRESENTS_SHARE_RE.search(raw))
    if _OWNERSHIP_PCT_RE.search(raw) and not has_share_phrase:
        return raw
    if not _ACCOUNT_SHARE_RE.search(raw):
        return raw
    primary = pack.primary
    year_bit = f"{primary.year} " if primary.year else ""
    replacement = f"{primary.share_pct:.1f}% of {year_bit}{primary.basis} revenue"

    def _keep_alternate(match: re.Match[str]) -> bool:
        token = match.group(0).lower()
        if pack.alternate is None:
            return False
        alt_pct = f"{pack.alternate.share_pct:.1f}%"
        return alt_pct in match.group(0) and pack.alternate.basis in token

    def _share_sub(match: re.Match[str]) -> str:
        if _keep_alternate(match):
            return match.group(0)
        token = match.group(0)
        amount = re.search(
            r"of\s+(\$?\d+(?:,\d{3})*(?:\.\d+)?\s*(?:M|m|mn|million)"
            r"(?:\s*\((?:accounts|workbook|cim) basis\))?)",
            token,
            flags=re.I,
        )
        out = replacement
        if amount:
            denom = amount.group(1)
            if "basis" not in denom.lower():
                denom = f"{denom} ({basis_phrase(primary.basis)})"
            out = f"{replacement} of {denom}"
        return out

    def _represents_sub(match: re.Match[str]) -> str:
        if _keep_alternate(match):
            return match.group(0)
        return f"{match.group(1)}{replacement}"

    rewritten = _SHARE_OF_REVENUE_RE.sub(_share_sub, raw)
    rewritten = _REPRESENTS_SHARE_RE.sub(_represents_sub, rewritten)
    if rewritten == raw and has_share_phrase:
        rewritten = re.sub(
            r"\d+(?:\.\d+)?\s*%(?=\s+of\s+)",
            f"{primary.share_pct:.1f}%",
            raw,
            count=1,
        )
        if f"{primary.basis} revenue" not in rewritten.lower():
            rewritten = rewritten.rstrip(".") + f" ({primary.basis} basis)."
    if rewritten == raw:
        return raw
    if primary.year:
        rewritten = re.sub(
            rf"\(\s*\$?\d+(?:\.\d+)?\s*(?:M|m|mn|million)(?:\s+in\s+{primary.year})?\s*\)",
            f"(${primary.numerator:.2f}M in {primary.year})",
            rewritten,
            flags=re.I,
        )
    if pack.alternate is not None and abs(pack.alternate.share_pct - primary.share_pct) >= 0.05:
        extra = (
            f" The same numerator is {pack.alternate.share_pct:.1f}% of "
            f"{pack.alternate.basis} revenue."
        )
        already = (
            f"{pack.alternate.share_pct:.1f}%" in rewritten
            and pack.alternate.basis in rewritten.lower()
        )
        if not already:
            rewritten = rewritten.rstrip(".") + "." + extra
    return rewritten


def closed_year_revenue_headline(deal_slug: str | None) -> str:
    """One labelled closed-year revenue sentence covering every available basis."""
    bases = load_revenue_bases(deal_slug) if deal_slug else RevenueBases()
    bits: list[str] = []
    if bases.accounts is not None:
        bits.append(f"{bases.accounts:.2f} ({basis_phrase('accounts')})")
    if bases.workbook is not None:
        bits.append(f"{bases.workbook:.2f} ({basis_phrase('workbook')})")
    if bases.cim is not None:
        bits.append(f"{bases.cim:.2f} ({basis_phrase('CIM')})")
    if not bits:
        return ""
    year = f"FY{bases.year} " if bases.year else ""
    return f"{year}revenue: " + "; ".join(bits) + "."


def label_pl_revenue_rows(
    rows: list[list[str]],
    deal_slug: str | None,
) -> list[list[str]]:
    """Attach accounts/workbook/CIM basis to released Revenue line labels."""
    if not rows:
        return rows
    bases = load_revenue_bases(deal_slug) if deal_slug else RevenueBases()
    out: list[list[str]] = []
    for row in rows:
        cells = list(row)
        label = str(cells[0] if cells else "")
        if re.search(r"(?i)^revenue\b", label) and "basis" not in label.lower():
            blob = " ".join(str(c) for c in cells[1:3])
            amount = None
            year = bases.year
            if year is not None:
                match = re.search(rf"(?i)FY{year}\s*=\s*([0-9]+(?:\.[0-9]+)?)", blob)
                if match:
                    amount = float(match.group(1))
            basis = match_revenue_basis(amount, bases) if amount is not None else None
            if basis:
                dagger = " †" if "†" in label else ""
                cells[0] = f"Revenue ({basis_phrase(basis)}){dagger}"
        out.append(cells)
    return out


def apply_pack_print_text(
    text: str,
    *,
    deal_slug: str | None = None,
    sources: Iterable[Any] | None = None,
    bases: RevenueBases | None = None,
    concentration: ConcentrationPack | None = None,
) -> str:
    pack = concentration
    if pack is None and deal_slug:
        pack = concentration_pack(deal_slug)
    rewritten = rewrite_concentration_text(text, pack)
    return label_revenue_headline(
        rewritten,
        bases=bases or (load_revenue_bases(deal_slug) if deal_slug else None),
        sources=sources,
    )


def market_volume_cells(spec: dict[str, Any] | None, *, fmt) -> list[tuple[str, str, str]]:
    """TAM/SAM/SOM plus a shared missing-CAGR label when no CAGR fact exists."""
    spec = spec or {}
    rows: list[tuple[str, str, str]] = []
    for key, label in (("tam", "TAM"), ("sam", "SAM"), ("som", "SOM")):
        block = spec.get(key)
        present = False
        if isinstance(block, dict) and block.get("value") not in (None, "", "—"):
            present = True
        elif isinstance(block, (int, float)) and not isinstance(block, bool):
            present = True
        rows.append((label, fmt(block) if present else "—", "present" if present else "missing"))
    cagr = spec.get("cagr_pct")
    cagr_present = False
    if isinstance(cagr, dict):
        cagr_present = cagr.get("value") not in (None, "", "—", [])
    elif isinstance(cagr, (int, float)) and not isinstance(cagr, bool):
        cagr_present = True
    elif isinstance(cagr, str) and re.search(r"\d", cagr):
        cagr_present = True
    rows.append(
        (
            "CAGR %",
            fmt(cagr) if cagr_present else MISSING_CAGR_LABEL,
            "present" if cagr_present else "missing",
        )
    )
    return rows


def cash_series_latest(grid_by_family: dict[str, dict[int, float]] | None, *, closed_fy: int | None) -> float | None:
    series = (grid_by_family or {}).get("cash") or {}
    years = [int(y) for y in series if closed_fy is None or int(y) <= int(closed_fy)]
    if not years:
        return None
    year = max(years)
    try:
        return float(series[year])
    except (TypeError, ValueError, KeyError):
        return None


def scorecard_cash_value(latest: Any) -> float | None:
    text = str(latest or "")
    match = re.search(r"-?\d+(?:\.\d+)?", text.replace(",", ""))
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def ops_cash_matches_series(
    scorecard_latest: Any,
    grid_by_family: dict[str, dict[int, float]] | None,
    *,
    closed_fy: int | None,
    abs_tol: float = 0.002,
) -> bool:
    score = scorecard_cash_value(scorecard_latest)
    series = cash_series_latest(grid_by_family, closed_fy=closed_fy)
    if score is None or series is None:
        return False
    return abs(float(score) - float(series)) <= abs_tol


def pick_primary_share_row(
    rows: Iterable[tuple[Any, Any, Any]],
) -> tuple[float | None, str | None, float | None, str | None]:
    """Prefer workbook share of total revenue, else accounts. Return primary and alternate."""
    accounts = workbook = None
    for lab, val, kind in rows:
        if kind != "pct" or val is None:
            continue
        lab_l = str(lab).lower()
        if "share of total revenue" not in lab_l or "municipal share" in lab_l:
            continue
        if "workbook" in lab_l:
            workbook = float(val)
        else:
            accounts = float(val)
    if workbook is not None:
        return workbook, "workbook", accounts, "accounts" if accounts is not None else None
    if accounts is not None:
        return accounts, "accounts", None, None
    return None, None, None, None


def format_share_with_basis(
    pct: float | None,
    basis: str | None,
    *,
    alt_pct: float | None = None,
    alt_basis: str | None = None,
    digits: int = 1,
) -> str:
    if pct is None:
        return "—"
    text = f"{float(pct):.{digits}f}% ({basis_phrase(basis or '')})"
    if (
        alt_pct is not None
        and alt_basis
        and abs(float(alt_pct) - float(pct)) >= 0.05
    ):
        text += f"; {float(alt_pct):.{digits}f}% ({basis_phrase(alt_basis)})"
    return text


def concentration_print_rows(pack: ConcentrationPack) -> list[list[str]]:
    rows: list[list[str]] = []
    for view in pack.views:
        rows.append(
            [
                view.label,
                f"{view.share_pct:.1f}%",
                f"{view.basis} basis",
                f"{view.numerator:.3f} / {view.denominator:.3f}",
            ]
        )
    return rows


_MARKET_SIZE_LABEL_RE = re.compile(r"(?i)\b(?:TAM|SAM|SOM|addressable market)\b")
_MARKET_SIZE_FIG_RE = re.compile(
    r"(?P<dol>\$)?\s*(?P<num>\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)\s*"
    r"(?P<scale>billion|bn|B|million|mn|USD\s*M|USD|M)?",
    re.I,
)
_SOURCE_FILENAME_RE = re.compile(r"\.(?:xlsx|xls|pptx|pdf|docx|txt|csv)\b", re.I)
_ALIGNED_MARKET_NOTE_RE = re.compile(
    r"(?i)not the structured TOTAL TAM|Structured TOTAL TAM is"
)


def _market_block_value(block: Any) -> float | None:
    if isinstance(block, dict):
        raw = block.get("value")
    else:
        raw = block
    if isinstance(raw, bool) or raw in (None, "", "—"):
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def structured_market_totals(spec: dict[str, Any] | None) -> dict[str, float]:
    spec = spec or {}
    out: dict[str, float] = {}
    for key in ("tam", "sam", "som"):
        value = _market_block_value(spec.get(key))
        if value is not None:
            out[key] = value
    return out


def _scaled_market_figure(match: re.Match[str]) -> float | None:
    try:
        num = float(match.group("num").replace(",", ""))
    except (TypeError, ValueError):
        return None
    scale = str(match.group("scale") or "").strip().lower()
    if scale in {"billion", "bn", "b"}:
        return num * 1000.0
    if scale in {"million", "mn", "usd m", "usd", "m"} or match.group("dol"):
        return num
    return None


def _market_size_figures(text: str) -> list[float]:
    raw = str(text or "")
    figures: list[float] = []
    for label in _MARKET_SIZE_LABEL_RE.finditer(raw):
        window = raw[max(0, label.start() - 48) : min(len(raw), label.end() + 48)]
        nearest: tuple[int, float] | None = None
        for match in _MARKET_SIZE_FIG_RE.finditer(window):
            value = _scaled_market_figure(match)
            if value is None:
                continue
            distance = abs((max(0, label.start() - 48) + match.start()) - label.start())
            if nearest is None or distance < nearest[0]:
                nearest = (distance, value)
        if nearest is not None:
            figures.append(nearest[1])
    return figures


def _figure_matches_structured(figure: float, totals: dict[str, float]) -> bool:
    for value in totals.values():
        if value and abs(figure - value) / abs(value) <= 0.08:
            return True
        if value and abs(figure - value) <= 1.0:
            return True
    return False


def _looks_like_source_list(text: str) -> bool:
    raw = str(text or "")
    if not _SOURCE_FILENAME_RE.search(raw):
        return False
    return not re.search(r"\$|\bUSD\s*M\b|\bmillion\b|\bbillion\b", raw, re.I)


def _already_aligned_market_note(text: str) -> bool:
    return bool(_ALIGNED_MARKET_NOTE_RE.search(str(text or "")))


def market_size_note_conflicts(text: str, spec: dict[str, Any] | None) -> bool:
    raw = str(text or "")
    if _already_aligned_market_note(raw) or _looks_like_source_list(raw):
        return False
    totals = structured_market_totals(spec)
    if "tam" not in totals or not _MARKET_SIZE_LABEL_RE.search(raw):
        return False
    figures = _market_size_figures(raw)
    return any(not _figure_matches_structured(fig, totals) for fig in figures)


def structured_tam_verdict(spec: dict[str, Any] | None) -> str:
    totals = structured_market_totals(spec)
    if "tam" not in totals:
        return ""
    bits = [f"Structured TOTAL TAM is {totals['tam']:g} USD M"]
    if "sam" in totals:
        bits.append(f"SAM {totals['sam']:g} USD M")
    if "som" in totals:
        bits.append(f"SOM {totals['som']:g} USD M")
    return "; ".join(bits) + "."


def align_market_size_note(text: str, spec: dict[str, Any] | None) -> str:
    raw = re.sub(r"\s+", " ", str(text or "")).strip()
    if not raw or _already_aligned_market_note(raw) or not market_size_note_conflicts(raw, spec):
        return raw
    verdict = structured_tam_verdict(spec)
    if not verdict:
        return raw
    return (
        f"{verdict} A narrower stored perimeter is also on file: {raw.rstrip('.')}. "
        "That narrower perimeter is not the structured TOTAL TAM."
    )


def align_market_size_notes(notes: list[str], spec: dict[str, Any] | None) -> list[str]:
    out: list[str] = []
    seen_conflict = False
    for note in notes:
        if market_size_note_conflicts(note, spec):
            if not seen_conflict:
                aligned = align_market_size_note(note, spec)
                if aligned:
                    out.append(aligned)
                seen_conflict = True
            continue
        if note:
            out.append(note)
    return out


def align_printed_market_size(text: str, ctx: Any | None) -> str:
    raw = str(text or "")
    if not raw or ctx is None:
        return raw
    outputs = getattr(ctx, "agent_outputs", None) or {}
    agent = outputs.get("market_volume_and_growth") if isinstance(outputs, dict) else None
    spec = agent.get("spec") if isinstance(agent, dict) and isinstance(agent.get("spec"), dict) else {}
    return align_market_size_note(raw, spec)
