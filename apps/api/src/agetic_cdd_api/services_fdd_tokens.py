"""FDD number tokens — ``{{ex:exhibit_id.cell_id}}`` resolve to exhibit cells."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Mapping

from agetic_cdd_api.fdd_schemas import (
    CellStatus,
    ExhibitCell,
    ExhibitStoreDoc,
    ResolvedToken,
    TokenResolveResult,
)
from agetic_cdd_api.services_fdd_exhibit import cell_ref, index_cells

# {{ex:exhibit_id.cell_id}} — exhibit_id is slug-safe; cell_id may include
# spaces/parens (legacy metric labels) until fully slugified at bridge.
TOKEN_RE = re.compile(
    r"\{\{ex:([A-Za-z0-9_-]+)\.([^}]+?)\}\}"
)

_CLIENT_TAG_RE = re.compile(r"^\[([FAMQ])\]\s*(.*)$")
_CLIENT_SECTION_LINE_RE = re.compile(r"^Section:\s*SEC-[A-Z]+\s*$", re.I)
_CLIENT_REQ_RE = re.compile(r"\breq_[a-z0-9]+\b", re.I)


def slugify_cell_id(raw: str) -> str:
    """Normalize metric labels to slug-safe cell ids (spaces/parens → underscores)."""
    s = re.sub(r"[^\w]+", "_", (raw or "").strip(), flags=re.ASCII)
    return re.sub(r"_+", "_", s).strip("_").lower() or "metric"


def metric_cell_id(metric_key: str, fiscal_year: int | None = None) -> str:
    base = slugify_cell_id(metric_key)
    if fiscal_year is None:
        return base
    return f"{base}_fy{int(fiscal_year)}"


def make_token(exhibit_id: str, cell_id: str) -> str:
    return f"{{{{ex:{exhibit_id}.{cell_id}}}}}"


def find_tokens(text: str) -> list[tuple[str, str, str]]:
    """Return list of (raw, exhibit_id, cell_id)."""
    return [
        (m.group(0), m.group(1), m.group(2).strip())
        for m in TOKEN_RE.finditer(text or "")
    ]


def format_fdd_number(
    value: float | None, *, brackets_for_negative: bool = True
) -> str:
    """Shared display rounding — Decimal HALF_UP so 0.565 → 0.57 everywhere.

    AS-6: negatives render in accounting brackets ``(1.23)`` unless disabled.
    """
    if value is None:
        return "—"
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return str(value)
    negative = d < 0
    if negative:
        d = abs(d)
    if d == d.to_integral_value():
        body = f"{int(d):,}"
    else:
        quantized = d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        body = f"{quantized:,.2f}"
    if brackets_for_negative and negative:
        return f"({body})"
    if negative:
        return f"-{body}"
    return body


def _normalize_scale_token(raw: str | None, *, default: str = "m") -> str:
    tok = (raw or default or "m").strip().lower()
    if tok in {"$k", "000", "thousands", "k"}:
        return "k"
    if tok in {"$m", "mm", "millions", "m"}:
        return "m"
    if tok in {"1", "u", "unit", "units", "usd", "absolute", "abs", "ones", ""}:
        return "1"
    return tok


def coerce_fdd_money_store(
    value: float | None,
    *,
    scale: str | None,
    unit: str | None = None,
    metric_key: str | None = None,
) -> tuple[float | None, str | None, bool]:
    """Normalise money into store millions; drop ambiguous mid-range grains.

    Returns ``(value, scale, keep)``. ``keep=False`` means the figure looks like
    a wrong period grain (e.g. $9,436 tagged as FY revenue) and must not beat a
    coherent millions peer in trading / debt models.

    - ``scale=M`` with |v|≥1000 → mislabeled raw dollars; divide by 1e6.
    - Unscaled |v|≥100_000 → raw dollars; divide by 1e6, set ``M``.
    - Unscaled 1000≤|v|<100_000 on core money metrics → reject (keep=False).
    """
    if value is None:
        return None, scale, True
    mk = (metric_key or "").strip().lower()
    if mk.endswith("_margin") or mk.endswith("_pct") or mk.endswith("_rate"):
        return float(value), scale, True
    try:
        num = float(value)
    except (TypeError, ValueError):
        return value, scale, True
    mag = abs(num)
    scl = _normalize_scale_token(scale, default="") if (scale or "").strip() else ""
    unt = (unit or "").strip().upper()

    core = mk in {
        "revenue",
        "ebitda",
        "gross_profit",
        "cash",
        "net_debt",
        "gross_debt",
        "net_income",
        "operating_cash_flow",
        "free_cash_flow",
        "capex",
        "nwc",
    } or any(
        tok in mk
        for tok in ("revenue", "ebitda", "cash", "debt", "income", "profit")
    )

    if scl == "m":
        # Explicit millions are trusted for large-cap packs (e.g. 3140 = $3.14bn).
        # Sticky raw vs coherent peers is resolved in _bucket_sum / bridge alts
        # (prefer |v|<1000) and ES `_revenue_value_is_usable` (|v|≥1000 rejected).
        return num, "M", True
    if scl in {"cr", "crore", "crores", "b", "bn", "billion"}:
        # Non-USD store scales (INR Cr, $bn) — leave value and scale alone.
        return num, scale or scl.upper(), True
    if scl == "k":
        # |v|≥500 as $k on core (≥$0.5m stored as thousands) is usually a mis-tagged
        # raw grain (9436 → 9.436M). Reject so coherent millions peers win.
        if mag >= 500.0 and core:
            return num, "k", False
        return num / 1000.0, "M", True
    if scl == "1":
        # Mid-range unit currency (1e3–1e5) → do not convert to 0.039M ("$39k").
        if 1000.0 <= mag < 100_000.0 and core:
            return num, "1", False
        if mag >= 100_000.0:
            return num / 1_000_000.0, "M", True
        return num, "M", True

    # No trustworthy scale — infer from magnitude.
    if mag >= 100_000.0 or (unt in {"USD", "GBP", "EUR"} and mag >= 100_000.0):
        return num / 1_000_000.0, "M", True
    if mag >= 1000.0:
        if core:
            return num, scale, False
        return num / 1_000_000.0, "M", True
    return num, "M", True


def _infer_money_store_scale(
    value: float | None,
    *,
    cell_scale: str | None,
    fallback: str = "M",
) -> str:
    """Resolve store scale for PPTX money formatting.

    Missing cell.scale used to default to millions, which blows raw-dollar
    net income (e.g. -127614) into ($127,614,390) under a ($k) header.
    Large unlabelled magnitudes are treated as unit currency instead.

    Unrecognised scale tokens (e.g. ``B`` for basis) are ignored — they are
    not store units and previously printed raw dollars as ``1,873,592.10``.

    Explicit ``M`` with |value|≥1000 is treated as mislabeled unit currency
    (Compost FY25 revenue 9436 stamped M → $9,436m).
    """
    explicit = (cell_scale or "").strip()
    try:
        mag = abs(float(value)) if value is not None else 0.0
    except (TypeError, ValueError):
        mag = 0.0
    if explicit:
        low = explicit.lower()
        if low in {"%", "pp", "pct", "percent"}:
            return explicit
        norm = _normalize_scale_token(explicit, default="")
        if norm == "m" and mag >= 1000.0:
            return "1"
        if norm in {"1", "k", "m"}:
            return norm
        # Fall through for unknown tokens like "B".
    if mag >= 1000.0:
        return "1"
    return fallback or "M"


def _to_scale(value: float, *, from_scale: str, to_scale: str) -> float:
    src = _normalize_scale_token(from_scale, default="m")
    dst = _normalize_scale_token(to_scale, default="k")
    if src == dst:
        return value
    # Convert via unit currency, then to destination.
    as_units = {
        "1": value,
        "k": value * 1000.0,
        "m": value * 1_000_000.0,
    }.get(src, value)
    if dst == "1":
        return as_units
    if dst == "k":
        return as_units / 1000.0
    if dst == "m":
        return as_units / 1_000_000.0
    return value


def format_pptx_money(
    value: float | None,
    *,
    store_scale: str = "M",
    display_scale: str = "k",
    prose: bool = False,
) -> str:
    """FDD Report PPTX money display.

    - Table cells (``prose=False``): thousands as ``13,282`` / ``(650)`` under a ``($k)`` header.
    - KPI / headlines (``prose=True``): ``$13.28m`` when |k|≥1000 else ``$572k`` (negatives ``($572k)``).
    """
    if value is None:
        return "—"
    try:
        raw = float(value)
    except (TypeError, ValueError):
        return str(value)
    disp = (display_scale or "k").strip().lower()
    if disp in {"$k", "000", "thousands"}:
        disp = "k"
    if disp in {"$m", "mm", "millions"}:
        disp = "m"
    # Always compute k-units for prose branching; table uses display_scale directly.
    as_display = _to_scale(raw, from_scale=store_scale, to_scale=disp)
    if not prose:
        # A9 — $k tables always show whole thousands (0.65 / 0.04 must not ship).
        if disp == "k":
            as_display = float(
                Decimal(str(as_display)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            )
        return format_fdd_number(as_display)

    as_k = _to_scale(raw, from_scale=store_scale, to_scale="k")
    neg = as_k < 0
    mag = abs(as_k)
    if mag >= 1000:
        as_m = mag / 1000.0
        body = format_fdd_number(as_m, brackets_for_negative=False)
        if body.endswith(".00"):
            body = body[:-3]
        text = f"${body}m"
    else:
        rounded = float(Decimal(str(mag)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)) if mag >= 1 else mag
        body = format_fdd_number(rounded, brackets_for_negative=False)
        text = f"${body}k"
    return f"({text})" if neg else text


def _cell_is_percent(cell: ExhibitCell) -> bool:
    scale = (cell.scale or "").strip().lower()
    unit = (cell.unit or "").strip().lower()
    return scale in {"%", "pp", "pct", "percent"} or unit in {"%", "pp", "pct", "percent"}


def _cell_is_money(cell: ExhibitCell) -> bool:
    if _cell_is_percent(cell):
        return False
    scale = (cell.scale or "").strip().lower()
    currency = (cell.currency or "").strip()
    unit = (cell.unit or "").strip().lower()
    if currency:
        return True
    if scale in {"m", "k", "$m", "$k", "mm", "000", "thousands", "millions", "1", "u", "unit", "units", "usd"}:
        return True
    if unit in {"m", "k", "usd", "gbp", "eur"}:
        return True
    # Unknown scale token (e.g. "B" = basis) with a currency-sized magnitude.
    if scale and scale not in {"%", "pp", "pct", "percent", "x", "multiple", "ratio", "count", "fte", "#"}:
        try:
            if cell.value is not None and abs(float(cell.value)) >= 1000.0:
                return True
        except (TypeError, ValueError):
            pass
    return False


def format_cell_display(cell: ExhibitCell) -> str:
    if cell.display:
        return cell.display
    unit = display_unit_for_cell(cell)
    # Fix 3 — percent/pp go through the central renderer (no raw fraction artefacts).
    if unit in {"%", "pp"} or _cell_is_percent(cell):
        from agetic_cdd_api.services_fdd_format import format_percent, format_pp

        if unit == "pp":
            return format_pp(cell.value)
        # Prefer 2-dp accounting style when value is already in points (|v|>1.5),
        # matching legacy "(1.91)%" exhibit display; fractions use 1-dp percent.
        try:
            mag = abs(float(cell.value)) if cell.value is not None else 0.0
        except (TypeError, ValueError):
            mag = 0.0
        if mag <= 1.5:
            return format_percent(cell.value)
        num = format_fdd_number(cell.value)
        return f"{num}%" if num not in {"—", ""} else num
    num = format_fdd_number(cell.value)
    # Keep % / pp glued to the figure so brackets read as "(1.91)%", not a bare label.
    if unit in {"%", "pp"} and num not in {"—", ""}:
        return f"{num}{unit}"
    return num


def format_cell_display_pptx(
    cell: ExhibitCell,
    *,
    store_scale: str = "M",
    display_scale: str = "k",
    prose: bool = True,
) -> str:
    """PPTX-facing cell display — converts store M → $k / $m for money cells."""
    from agetic_cdd_api.services_fdd_format import format_cell

    return format_cell(
        cell,
        store_scale=store_scale,
        display_scale=display_scale,
        prose=prose,
    )


def display_unit_for_cell(cell: ExhibitCell | None) -> str:
    """Single display unit — never ``USD M M`` / ``% %`` / ``pp pp``."""
    if cell is None:
        return ""
    scale = (cell.scale or "").strip()
    currency = (cell.currency or "").strip()
    unit = (cell.unit or "").strip()
    if scale in {"%", "pp", "pct", "percent"} or unit in {"%", "pp", "pct", "percent"}:
        raw = unit or scale
        return "%" if raw == "pct" else raw
    # Prefer an already-composed unit when it embeds currency/scale.
    if unit and (not currency or currency.upper() in unit.upper()) and (
        not scale or scale.upper() in unit.upper() or unit.upper().endswith(scale.upper())
    ):
        return unit
    parts: list[str] = []
    for p in (currency, scale, unit):
        if not p:
            continue
        joined = " ".join(parts)
        if any(p.upper() == x.upper() for x in parts):
            continue
        if parts and p.upper() in joined.upper():
            continue
        if parts and joined.upper() in p.upper():
            parts = [p]
            continue
        parts.append(p)
    # Collapse adjacent duplicates ("M M", "% %")
    out: list[str] = []
    for t in parts:
        if out and out[-1].upper() == t.upper():
            continue
        out.append(t)
    return " ".join(out)


def _lookup_cell(
    exhibit_id: str,
    cell_id: str,
    cells: Mapping[str, ExhibitCell],
) -> ExhibitCell | None:
    """Exact match, then slug-normalized match within the exhibit."""
    key = cell_ref(exhibit_id, cell_id)
    cell = cells.get(key)
    if cell is not None:
        return cell
    slug = slugify_cell_id(cell_id)
    cell = cells.get(cell_ref(exhibit_id, slug))
    if cell is not None:
        return cell
    for c in cells.values():
        if c.exhibit_id == exhibit_id and slugify_cell_id(c.cell_id) == slug:
            return c
    return None


def resolve_token(
    exhibit_id: str,
    cell_id: str,
    cells: Mapping[str, ExhibitCell],
) -> ResolvedToken | None:
    cell = _lookup_cell(exhibit_id, cell_id.strip(), cells)
    if cell is None:
        return None
    return ResolvedToken(
        raw=make_token(exhibit_id, cell_id.strip()),
        exhibit_id=exhibit_id,
        cell_id=cell.cell_id,
        value=cell.value,
        display=format_cell_display(cell),
        fact_id=cell.fact_id,
        status=cell.status,
    )


_CLIENT_SEC_TITLES = {
    "SEC-A": "Scope & perimeter",
    "SEC-B": "Historical trading",
    "SEC-C": "Revenue & margin",
    "SEC-D": "Costs & people",
    "SEC-E": "Quality of earnings",
    "SEC-F": "Balance sheet / NAV",
    "SEC-G": "Net working capital",
    "SEC-H": "Net debt",
    "SEC-I": "Cash flow / capex",
    "SEC-J": "Forecast",
    "SEC-K": "Key findings",
    "SEC-ES": "Executive summary",
}
_CLIENT_SEC_RE = re.compile(r"\bSEC-[A-Z]+\b")


def client_facing_text(text: str) -> str:
    """Strip internal tags / request ids from client PDF/deck prose.

    Bare ``Section: SEC-X`` exhibit lines are dropped; inline ``SEC-*`` codes
    are rewritten to human section titles (e.g. SEC-K → Key findings).
    """
    out: list[str] = []
    for raw in (text or "").split("\n"):
        line = raw
        m = _CLIENT_TAG_RE.match(line.strip())
        if m:
            line = m.group(2)
        if _CLIENT_SECTION_LINE_RE.match(line.strip()):
            continue
        line = _CLIENT_REQ_RE.sub("open diligence request", line)
        line = _CLIENT_SEC_RE.sub(
            lambda mm: _CLIENT_SEC_TITLES.get(mm.group(0), "diligence section"),
            line,
        )
        line = re.sub(r"[ \t]{2,}", " ", line).rstrip()
        out.append(line)
    # Drop trailing empties but keep structural blanks mid-block
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out)


def infer_currency_scale_from_store(
    store: ExhibitStoreDoc | None,
) -> tuple[str | None, str | None]:
    """Majority currency/scale from exhibit cells (None if empty)."""
    if store is None or not store.exhibits:
        return None, None
    from collections import Counter

    curs = Counter(
        (c.currency or "").strip()
        for ex in store.exhibits
        for c in (ex.cells or [])
        if (c.currency or "").strip()
    )
    scales = Counter(
        (c.scale or "").strip()
        for ex in store.exhibits
        for c in (ex.cells or [])
        if (c.scale or "").strip()
    )
    cur = curs.most_common(1)[0][0] if curs else None
    scale = scales.most_common(1)[0][0] if scales else None
    return cur, scale


def effective_currency_scale(
    *,
    scope: object | None = None,
    store: ExhibitStoreDoc | None = None,
    qoe: object | None = None,
) -> tuple[str, str]:
    """Resolve display currency/scale.

    Exhibit-cell majority wins (databook figures are SoT for unit). Scope/QoE
    are fallbacks — stale INR/Cr scope must not override USD exhibits.
    """
    inferred_c, inferred_s = infer_currency_scale_from_store(store)
    scope_c = getattr(scope, "currency", None) if scope is not None else None
    scope_s = getattr(scope, "scale", None) if scope is not None else None
    qoe_c = getattr(qoe, "currency", None) if qoe is not None else None
    qoe_s = getattr(qoe, "scale", None) if qoe is not None else None

    if inferred_c:
        cur = inferred_c.strip()
    else:
        cur = ((scope_c or qoe_c or "USD") or "USD").strip() or "USD"

    if inferred_s:
        scale = str(inferred_s).strip() or "M"
    else:
        scale = str(scope_s or qoe_s or "M").strip() or "M"

    return cur, scale


_INR_BASIS_RE = re.compile(r"\bon a INR basis\b", re.I)


def apply_currency_to_prose(text: str, currency: str | None) -> str:
    """Rewrite stale 'on a INR basis' when the effective currency is not INR."""
    if not text or not currency or currency.upper() == "INR":
        return text or ""
    return _INR_BASIS_RE.sub(f"on a {currency} basis", text)


def resolve_text(
    text: str,
    store: ExhibitStoreDoc | Mapping[str, ExhibitCell],
) -> TokenResolveResult:
    """Replace all ``{{ex:…}}`` tokens; collect bindings and unresolved refs."""
    cells: Mapping[str, ExhibitCell]
    if isinstance(store, ExhibitStoreDoc):
        cells = index_cells(store)
    else:
        cells = store

    bindings: list[ResolvedToken] = []
    unresolved: list[str] = []

    def _sub(match: re.Match[str]) -> str:
        exhibit_id, cell_id = match.group(1), match.group(2)
        resolved = resolve_token(exhibit_id, cell_id, cells)
        if resolved is None:
            unresolved.append(match.group(0))
            return match.group(0)
        bindings.append(resolved)
        return resolved.display

    out = TOKEN_RE.sub(_sub, text or "")
    return TokenResolveResult(text=out, bindings=bindings, unresolved=unresolved)


_USD_M_RE = re.compile(r"\(?\s*USD\s*[MKmk]\s*\)?")
_UNRESOLVED_TOKEN_RE = re.compile(r"\{\{ex:[^}]+\}\}")


def scrub_store_unit_labels(text: str, *, display_scale: str = "k") -> str:
    """Drop leftover ``(USD M)`` labels once PPTX figures carry $k/$m themselves."""
    if not text:
        return text
    out = _USD_M_RE.sub("", text)
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"\s+([,.;:])", r"\1", out)
    return out.strip()


def resolve_text_pptx(
    text: str,
    store: ExhibitStoreDoc | Mapping[str, ExhibitCell],
    *,
    store_scale: str = "M",
    display_scale: str = "k",
    replace_unresolved_with: str = "—",
) -> TokenResolveResult:
    """Resolve tokens for FDD Report PPTX — money in $k/$m, scrub USD M labels."""
    cells: Mapping[str, ExhibitCell]
    if isinstance(store, ExhibitStoreDoc):
        cells = index_cells(store)
    else:
        cells = store

    bindings: list[ResolvedToken] = []
    unresolved: list[str] = []

    def _sub(match: re.Match[str]) -> str:
        exhibit_id, cell_id = match.group(1), match.group(2)
        cell = _lookup_cell(exhibit_id, cell_id.strip(), cells)
        if cell is None:
            unresolved.append(match.group(0))
            return replace_unresolved_with
        display = format_cell_display_pptx(
            cell,
            store_scale=store_scale,
            display_scale=display_scale,
            prose=True,
        )
        bindings.append(
            ResolvedToken(
                raw=match.group(0),
                exhibit_id=exhibit_id,
                cell_id=cell.cell_id,
                value=cell.value,
                display=display,
                fact_id=cell.fact_id,
                status=cell.status,
            )
        )
        return display

    out = TOKEN_RE.sub(_sub, text or "")
    # Belt-and-braces for any odd token shapes left behind.
    out = _UNRESOLVED_TOKEN_RE.sub(replace_unresolved_with, out)
    out = scrub_store_unit_labels(out, display_scale=display_scale)
    out = client_facing_text(out)
    return TokenResolveResult(text=out, bindings=bindings, unresolved=unresolved)


def figures_from_store(
    store: ExhibitStoreDoc, refs: list[str] | None = None
) -> dict[str, float | None]:
    idx = index_cells(store)
    keys = refs if refs is not None else sorted(idx.keys())
    return {k: (idx[k].value if k in idx else None) for k in keys}


# Period / id labels allowed outside tokens (PDF P6: "except period labels").
# Do NOT match bare digit runs — that would swallow typed figures like 101.3.
_PERIOD_LABEL_RE = re.compile(
    r"\bFY\d{2,4}[ABab]?\b"
    r"|\bCY\d{2,4}[ABab]?\b"
    r"|\bH[12]\b"
    r"|\bQ[1-4]\b"
    r"|\bLTM\b"
    r"|\bYTD\b"
    r"|\bR-?\d{1,3}\b"  # request ids (R-12 / R01)
    r"|\bF\d{1,3}\b"  # finding ids (F01)
    r"|\bC\d{1,3}\b"  # claim ids (C01)
    r"|\breq_[a-z0-9]+\b"  # internal request ids
    r"|\bqoe:[A-Za-z0-9_.:-]+\b"
    r"|\bSEC-[A-Z]+\b"
    r"|\bG[0-7]\b"
    r"|\bP(?:10|[0-9])\b"  # stages P0–P10
    r"|\bPhase\s+\d+\b"  # "Phase 5" in status notes
    r"|\bM[1-9](?:\s*[–-]\s*M[1-9])?\b"  # M4 or M1–M9
    r"|\bv\d+\b"  # version stamps
    r"|\bslide\s+\d+\b"  # resolved slide citations, e.g. slide 048
)


def strip_allowed_labels(text: str) -> str:
    """Remove tokens and allowed period/request labels before digit scan."""
    stripped = TOKEN_RE.sub("", text or "")
    return _PERIOD_LABEL_RE.sub("", stripped)


def assert_no_raw_numeric_literals(text: str) -> list[str]:
    """Flag digit runs outside tokens (AS-2 / P6). Empty list = pass.

    Period labels (FY25A), request ids (R-12), and section/gate ids are allowed.
    """
    stripped = strip_allowed_labels(text)
    return re.findall(r"\d[\d,]*(?:\.\d+)?%?", stripped)
