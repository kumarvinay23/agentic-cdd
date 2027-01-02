"""P3 pack-consistency checks for labelled bases across Market, IC, CDD, FDD, Ops."""

from __future__ import annotations

from agetic_cdd_api.report_ic_memo import _metric_present
from agetic_cdd_api.report_ops_dashboard import MetricFact, ops_cash_pack_check
from agetic_cdd_api.services_fdd_trading import TradingPack, concentration_rows
from agetic_cdd_api.services_pack_basis import (
    MISSING_CAGR_LABEL,
    align_printed_fy_ebitda,
    name_unbacked_market_cagr,
    ConcentrationPack,
    RevenueBases,
    apply_pack_print_text,
    concentration_from_pairs,
    format_share_with_basis,
    closed_year_revenue_headline,
    label_revenue_headline,
    market_volume_cells,
    ownership_from_outputs,
    pick_primary_share_row,
    rewrite_concentration_text,
)


def test_pk1_market_and_ic_revenue_lines_include_basis() -> None:
    bases = RevenueBases(year=2025, accounts=10.40, workbook=10.10, cim=10.20)
    market = label_revenue_headline(
        "Anchor account is 20.0% of 2025 total revenue of $10.10M",
        bases=bases,
    )
    ic = label_revenue_headline(
        "The company generated $10.10M in 2025 revenue.",
        bases=bases,
    )
    accounts = label_revenue_headline(
        "FY25 revenue reached $10.40M.",
        bases=bases,
    )
    cim = label_revenue_headline(
        "CIM revenue is $10.20M for 2025.",
        bases=bases,
        sources=["CIM.pdf"],
    )
    cim_tied = label_revenue_headline(
        "CIM revenue is $10.10M for 2025.",
        bases=RevenueBases(year=2025, accounts=10.40, workbook=10.10, cim=10.10),
        sources=["CIM.pdf"],
    )
    assert "workbook basis" in market
    assert "workbook basis" in ic
    assert "accounts basis" in accounts
    assert "CIM basis" in cim
    assert "CIM basis" in cim_tied
    tam = label_revenue_headline("TAM is $1,200.00M.", bases=bases)
    assert "workbook basis" not in tam
    assert "accounts basis" not in tam
    unrelated = label_revenue_headline(
        "Claim 5 cites the investor workbook source index.",
        bases=bases,
        sources=["Investor Workbook.xlsx"],
    )
    assert "workbook basis" not in unrelated
    rounded = label_revenue_headline(
        "Workbook FY25 revenue is $10.1M.",
        bases=bases,
    )
    assert "workbook basis" in rounded
    assert closed_year_revenue_headline(None) == ""


def test_pk2_concentration_share_and_basis_are_one_pair() -> None:
    pack = concentration_from_pairs(
        label="Account 01",
        year=2025,
        workbook_numerator=2.00,
        workbook_denominator=10.00,
        accounts_numerator=2.00,
        accounts_denominator=10.40,
    )
    assert pack.primary is not None
    assert pack.primary.basis == "workbook"
    assert pack.primary.share_pct == 20.0
    assert pack.alternate is not None
    assert pack.alternate.basis == "accounts"
    rewritten = rewrite_concentration_text(
        "Account 01 represents 19.2% of 2025 total revenue of $10.10M",
        pack,
    )
    assert "20.0%" in rewritten
    assert "workbook" in rewritten.lower()
    assert "accounts" in rewritten.lower()
    twice = rewrite_concentration_text(rewritten, pack)
    assert twice.count("The same numerator is") == 1
    assert "19.2% of accounts" in twice
    assert "20.0% of accounts" not in twice
    ownership = rewrite_concentration_text(
        "CEO holds 78.50% fully diluted equity ownership and manages municipal contracts.",
        pack,
    )
    assert "78.50%" in ownership
    assert "20.0%" not in ownership
    quality_flag = rewrite_concentration_text(
        "High customer concentration: Single contract (Account 01) represents 19.2%",
        pack,
    )
    assert "20.0%" in quality_flag
    assert "workbook" in quality_flag.lower()
    assert "represents 19.2%" not in quality_flag
    assert "19.2% of accounts" in quality_flag
    truncated = rewrite_concentration_text(
        "Account 01 represents 19.2% of 2025 total revenu",
        pack,
    )
    assert "20.0%" in truncated
    assert "workbook" in truncated.lower()
    mix = rewrite_concentration_text(
        "Municipal-DC mix is 19.2% of 2025 workbook revenue.",
        pack,
    )
    assert "19.2%" in mix
    trading = TradingPack(deal_slug="synth", scale="M", years=(2025,))
    trading.revenue_fy = {2025: 10.40}
    trading.fy = {"Revenue": {2025: 10.40}}
    trading.dc_billings = 2.00
    trading.top_contract_label = "Account 01"
    trading.workbook_revenue_fy = {2025: 10.00}
    trading.workbook_dc_billings = 2.00
    rows = concentration_rows(trading, year=2025)
    primary, basis, alt, alt_basis = pick_primary_share_row(rows)
    assert basis == "workbook"
    assert primary == 20.0
    assert alt_basis == "accounts"
    assert alt is not None and abs(alt - (100.0 * 2.00 / 10.40)) < 0.01
    printed = format_share_with_basis(primary, basis, alt_pct=alt, alt_basis=alt_basis)
    assert "workbook basis" in printed
    assert "accounts basis" in printed


def test_pk3_ops_scorecard_cash_equals_financial_analysis() -> None:
    facts = [
        MetricFact("cash", "Cash", 4.250, year=2024, unit="USD M", agent_key="databook"),
        MetricFact("cash", "Cash", 3.100, year=2025, unit="USD M", agent_key="databook"),
        MetricFact("cash", "Net Change In Cash", -1.150, year=2025, unit="USD M"),
        MetricFact("cash", "Cash", 1.900, year=2026, unit="USD M", agent_key="databook"),
    ]
    assert ops_cash_pack_check(facts, [], closed_fy=2025) is True


def test_pk4_ownership_conflict_is_explicit() -> None:
    outputs = {
        "company_background": {
            "findings": ["Founder Holdco 800 (80.00% of common); Other 200 (20.00% of common)."],
            "spec": {
                "ownership": {
                    "ownership_or_cap_table": "Founder Holdco 800 (80.00% of common); Other 200 (20.00% of common)."
                }
            },
        },
        "management_quality": {
            "findings": ["CEO holds 78.50% fully diluted equity ownership."],
            "spec": {},
        },
        "swot_analysis": {
            "findings": ["W: CEO holds 78.50% fully diluted equity ownership."],
            "spec": {},
        },
    }
    read = ownership_from_outputs(outputs)
    assert read.conflict is True
    statement = read.statement()
    assert "Ownership conflict" in statement
    assert "confirmed control" in statement
    assert "80.00%" in statement and "78.50%" in statement
    agreed = ownership_from_outputs(
        {
            "company_background": {
                "findings": ["Founder Holdco 800 (80.00% of common)."],
                "spec": {},
            },
            "management_quality": {
                "findings": ["CEO holds 80.00% fully diluted equity ownership."],
                "spec": {},
            },
        }
    )
    assert agreed.conflict is False
    assert agreed.statement().startswith("Control statement:")


def test_pk5_shared_tam_and_missing_cagr_label() -> None:
    spec = {
        "tam": {"value": 1200.0, "unit": "USD", "scale": "M"},
        "sam": {"value": 400.0, "unit": "USD", "scale": "M"},
        "som": {"value": 80.0, "unit": "USD", "scale": "M"},
        "cagr_pct": [],
    }

    def fmt(block):
        if isinstance(block, dict) and block.get("value") is not None:
            return f"{block['value']} USD M"
        return "—"

    rows = market_volume_cells(spec, fmt=fmt)
    labels = {label: (value, status) for label, value, status in rows}
    assert labels["TAM"][0].startswith("1200")
    assert labels["SAM"][0].startswith("400")
    assert labels["SOM"][0].startswith("80")
    assert labels["CAGR %"] == (MISSING_CAGR_LABEL, "missing")
    assert _metric_present([]) is False


def test_unbacked_cagr_percent_is_named_missing() -> None:
    assert name_unbacked_market_cagr("Share rose with 12.0% CAGR", {"cagr_pct": []}) == MISSING_CAGR_LABEL
    kept = name_unbacked_market_cagr("Share rose with 12.0% CAGR", {"cagr_pct": 12.0})
    assert "12.0% CAGR" in kept


def test_revenue_label_survives_an_arr_clause() -> None:
    bases = RevenueBases(year=2025, accounts=13.41, workbook=13.28, cim=13.28)
    text = label_revenue_headline(
        "The target generated $13.28M in FY2025 revenue and $13.46M ARR.",
        bases=bases,
    )
    assert "$13.28M (workbook basis)" in text
    assert "$13.46M ARR" in text


def test_fy_ebitda_print_uses_labelled_view(monkeypatch) -> None:
    monkeypatch.setattr(
        "agetic_cdd_api.services_pack_basis.labelled_fy_ebitda_views",
        lambda _slug: {2025: ("reported", 1_250_000.0, "USD")},
    )
    text = align_printed_fy_ebitda("FY2025 EBITDA of -0.40M in the agent note", "sample-deal")
    assert "-0.40" not in text
    assert "1.250" in text
    assert "reported view" in text


def test_apply_pack_print_text_labels_without_deal_files() -> None:
    bases = RevenueBases(year=2025, workbook=10.10, accounts=10.40)
    conc = concentration_from_pairs(
        label="Account 01",
        year=2025,
        workbook_numerator=2.00,
        workbook_denominator=10.00,
        accounts_numerator=2.00,
        accounts_denominator=10.40,
    )
    text = apply_pack_print_text(
        "Account 01 represents 19.2% of 2025 total revenue of $10.10M",
        bases=bases,
        concentration=conc,
    )
    assert "workbook" in text.lower()
    assert isinstance(conc, ConcentrationPack)
    flagged = apply_pack_print_text(
        "Quality flag: Account 01 represents 19.2% of 2025 total revenue ($2.0M)",
        bases=bases,
        concentration=conc,
    )
    assert "20.0%" in flagged
    assert "workbook" in flagged.lower()
    assert "represents 19.2%" not in flagged
    assert "19.2% of 2025 total revenue" not in flagged


def test_dollar_ebitda_print_uses_labelled_view(monkeypatch) -> None:
    monkeypatch.setattr(
        "agetic_cdd_api.services_pack_basis.labelled_fy_ebitda_views",
        lambda _slug: {
            2024: ("reported", 1_115_044.0, "USD"),
            2025: ("reported", 560_870.0, "USD"),
        },
    )
    monkeypatch.setattr(
        "agetic_cdd_api.services_pack_basis.fy_ebitda_view_catalog",
        lambda _slug: {
            2024: (("reported", 1.115),),
            2025: (("reported", 0.561), ("management", 0.572), ("CIM", 0.565)),
        },
    )
    latest = align_printed_fy_ebitda("$0.565M EBITDA at a 4.25% margin", "sample-deal")
    assert "CIM view" in latest
    assert "0.565" in latest
    assert "0.561" not in latest
    assert latest.count("CIM view") == 1
    narrative = align_printed_fy_ebitda("$0.565M / 4.3% margin", "sample-deal")
    assert "CIM view" in narrative
    assert "0.565" in narrative
    assert narrative.count("CIM view") == 1
    again = align_printed_fy_ebitda(narrative, "sample-deal")
    assert again.count("CIM view") == 1
    on_revenue = align_printed_fy_ebitda(
        "FY2025 EBITDA margin was 4.25% ($0.565M on $13.282M revenue)",
        "sample-deal",
    )
    assert "$0.565M (CIM view) on $13.282M" in on_revenue
    assert on_revenue.count("CIM view") == 1
    prior = align_printed_fy_ebitda("EBITDA of 1.115M in the prior year", "sample-deal")
    assert "reported view" in prior
    assert "1.115" in prior


def test_databook_ebitda_row_names_each_printed_view(monkeypatch) -> None:
    from agetic_cdd_api.services_pack_basis import fill_closed_year_revenue_row, label_pl_ebitda_rows

    monkeypatch.setattr(
        "agetic_cdd_api.services_pack_basis.fy_ebitda_view_catalog",
        lambda _slug: {
            2024: (("reported", 1.115),),
            2025: (("reported", 0.561), ("management", 0.572), ("CIM", 0.565)),
        },
    )
    labelled = label_pl_ebitda_rows(
        [["EBITDA", "FY2024=1.115; FY2025=0.572", "USD M", "mixed"]],
        "sample-deal",
    )
    assert "1.115 (reported view)" in labelled[0][1]
    assert "0.572 (management view)" in labelled[0][1]
    monkeypatch.setattr(
        "agetic_cdd_api.services_pack_basis.closed_year_revenue_headline",
        lambda _slug: "FY2025 revenue: 13.41 (accounts basis); 13.28 (workbook basis).",
    )
    filled = fill_closed_year_revenue_row(
        [["Revenue", "closed-year values not on this released row", "doubtful"]],
        "sample-deal",
    )
    assert "13.41" in filled[0][1]
    assert "accounts basis" in filled[0][1]
    from agetic_cdd_api.services_pack_basis import fill_closed_year_yoy_row

    yoy = fill_closed_year_yoy_row(
        [
            ["Revenue", "FY2024=10.000; FY2025=11.000", "%", "proven"],
            ["YoY Growth", "missing", "%", "missing"],
        ],
        None,
    )
    assert "closed-year revenue" in yoy[1][0]
    assert "FY2025=10" in yoy[1][1]
    assert "missing" not in yoy[1][1]


def test_missing_statement_note_yields_to_closed_year_revenue(monkeypatch) -> None:
    from agetic_cdd_api.services_pack_basis import align_historical_company_note, strip_raw_object_text

    monkeypatch.setattr(
        "agetic_cdd_api.services_pack_basis.closed_year_revenue_headline",
        lambda _slug: "FY2025 revenue: 13.41 (accounts basis).",
    )
    rewritten = align_historical_company_note(
        "N/A (data room did not provide full annual historical income statements across 2023-2025)",
        "sample-deal",
    )
    assert "did not provide" not in rewritten.lower()
    assert "13.41" in rewritten
    cleaned = strip_raw_object_text(
        "Competitive displacement ({'value': 'N/A (data room did not provide competitor win-loss logs)'})"
    )
    assert "{" not in cleaned
    assert "Competitive displacement" in cleaned


def test_ops_scorecard_margin_keeps_two_decimals() -> None:
    from agetic_cdd_api.report_ops_dashboard import MetricFact, derive_kpi_scorecard

    facts = [
        MetricFact("revenue", "Revenue", 13.282, year=2025, unit="USD M", agent_key="databook"),
        MetricFact("ebitda", "EBITDA", 0.561, year=2025, unit="USD M", agent_key="databook"),
    ]
    rows = derive_kpi_scorecard(facts, [], closed_fy=2025)
    margin = next(row.latest for row in rows if row.name == "EBITDA Margin")
    assert "4.22" in str(margin) or "4.23" in str(margin)
    assert str(margin) != "4.2%"


def test_missing_cost_share_prints_not_provided() -> None:
    from agetic_cdd_api.report_ops_dashboard import MISSING_KPI_LABEL, printed_cost_share

    assert printed_cost_share(None) == MISSING_KPI_LABEL
    assert printed_cost_share(0.0) == MISSING_KPI_LABEL
    assert printed_cost_share(18.5) == 18.5
