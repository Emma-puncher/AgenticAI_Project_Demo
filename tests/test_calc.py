"""案例 1 的所有數字必須與 CLAUDE.md 表格一致（到元）。"""
from decimal import Decimal, localcontext

import pytest

import calc

DEBTS = [
    {"principal": 120000, "apr": "0.15", "monthly_payment": 5000},   # 卡債 A（固定月付）
    {"principal": 80000, "apr": "0.12", "monthly_payment": 3500},    # 卡債 B（固定月付）
    {"principal": 250000, "apr": "0.08", "term": 36},                # 信貸 C（剩餘 36 期）
]
LOAN = 450000
FEE = 5000


def test_calc_version_on_every_result():
    assert calc.CALC_VERSION
    for r in (calc.amortize(LOAN, "0.055", term=36),
              calc.current_status(DEBTS),
              calc.break_even_apr(LOAN, 36, FEE, DEBTS),
              calc.compare_verdict(LOAN, "0.055", 36, FEE, DEBTS)):
        assert r["calc_version"] == calc.CALC_VERSION


def test_loan_c_monthly_payment():
    assert calc.amortize(250000, "0.08", term=36)["monthly_payment"] == 7834


def test_baseline_status_quo():
    s = calc.current_status(DEBTS)
    assert s["monthly_payment"] == 16334
    assert s["total_cost"] == 516877
    assert s["total_interest"] == 66877
    assert [d["monthly_payment"] for d in s["per_debt"]] == [5000, 3500, 7834]


def test_baseline_cards_payoff_months():
    a = calc.amortize(120000, "0.15", monthly_payment=5000)
    b = calc.amortize(80000, "0.12", monthly_payment=3500)
    assert (a["term"], b["term"]) == (29, 27)  # 設計文件：約 29、27 個月繳清


def test_break_even_apr():
    r36 = calc.break_even_apr(LOAN, 36, FEE, DEBTS)
    r60 = calc.break_even_apr(LOAN, 60, FEE, DEBTS)
    assert r36["break_even_apr_pct"] == "8.56"
    assert r60["break_even_apr_pct"] == "5.19"
    assert (r36["break_even_apr"], r60["break_even_apr"]) == ("0.0856", "0.0519")


@pytest.mark.parametrize("apr,term,monthly,total,verdict", [
    ("0.055", 36, 13588, 494174, "有利"),
    ("0.055", 60, 8596, 520731, "需取捨"),
    ("0.07", 36, 13895, 505209, "有利"),
    ("0.07", 60, 8911, 539632, "需取捨"),
])
def test_bank_quotes(apr, term, monthly, total, verdict):
    a = calc.amortize(LOAN, apr, term=term, fee=FEE)
    assert (a["monthly_payment"], a["total_cost"]) == (monthly, total)
    v = calc.compare_verdict(LOAN, apr, term, FEE, DEBTS)
    assert v["verdict"] == verdict
    assert (v["monthly_payment"], v["total_cost"]) == (monthly, total)
    assert (v["baseline_monthly_payment"], v["baseline_total_cost"]) == (16334, 516877)


def test_bank_c_screened_out_by_break_even():
    """銀行 C 9.5% 高於兩個期數的門檻（以未捨入值比較）；A、B 至少一個期數低於門檻。"""
    with localcontext() as ctx:
        ctx.prec = 50
        th = {t: calc._break_even_exact(LOAN, t, FEE, DEBTS) for t in (36, 60)}
    def passes(apr):
        return any(Decimal(apr) < th[t] for t in th)
    assert not passes("0.095")
    assert passes("0.055") and passes("0.07")


def test_verdict_uses_unrounded_values():
    """月付 13,588.xx 與總成本比較以未捨入值進行：總成本差距為 22,703 元（516,877 - 494,174）。"""
    v = calc.compare_verdict(LOAN, "0.055", 36, FEE, DEBTS)
    assert v["total_diff"] == 494174 - 516877


def test_no_break_even_when_even_zero_percent_costs_more():
    r = calc.break_even_apr(LOAN, 36, 999999, DEBTS)
    assert r["break_even_apr"] is None


def test_verdict_both_lower_is_favorable():
    assert calc.compare_verdict(LOAN, "0.055", 36, FEE, DEBTS)["verdict"] == "有利"


def test_verdict_monthly_lower_total_higher_is_tradeoff():
    v = calc.compare_verdict(LOAN, "0.055", 60, FEE, DEBTS)
    assert v["verdict"] == "需取捨" and v["monthly_diff"] < 0 < v["total_diff"]


def test_verdict_monthly_higher_total_lower_is_tradeoff():
    v = calc.compare_verdict(LOAN, "0.01", 12, 0, DEBTS)  # 12 期：月付遠高於現況、總成本更低
    assert v["verdict"] == "需取捨" and v["monthly_diff"] > 0 > v["total_diff"]


def test_verdict_both_higher_is_not_recommended():
    v = calc.compare_verdict(LOAN, "0.20", 36, FEE, DEBTS)
    assert v["verdict"] == "不建議" and v["monthly_diff"] > 0 and v["total_diff"] > 0


def test_verdict_tie_is_not_recommended():
    """兩者完全持平（未捨入值相等）→ 不建議。"""
    same = [{"principal": 100000, "apr": "0.05", "term": 24}]
    v = calc.compare_verdict(100000, "0.05", 24, 0, same)
    assert v["verdict"] == "不建議" and v["monthly_diff"] == 0 and v["total_diff"] == 0


def test_amortize_requires_exactly_one_mode():
    with pytest.raises(ValueError):
        calc.amortize(1000, "0.05")
    with pytest.raises(ValueError):
        calc.amortize(1000, "0.05", term=12, monthly_payment=100)


def test_payment_too_small_never_pays_off():
    with pytest.raises(ValueError):
        calc.amortize(100000, "0.15", monthly_payment=1000)


def test_zero_apr_does_not_break_any_tool():
    a = calc.amortize(120000, "0", term=24)
    assert (a["monthly_payment"], a["total_interest"], a["total_cost"]) == (5000, 0, 120000)
    p = calc.amortize(120000, "0", monthly_payment=5000)
    assert (p["term"], p["total_repayment"]) == (24, 120000)
    debts = [{"principal": 100000, "apr": "0", "term": 20}, {"principal": 50000, "apr": "0", "monthly_payment": 2500}]
    assert calc.current_status(debts)["total_cost"] == 150000
    assert calc.break_even_apr(150000, 36, 0, debts)["break_even_apr_pct"] == "0.00"   # 零利率舊債、無費用 → 門檻 0%
    assert calc.compare_verdict(150000, "0", 36, 0, debts)["verdict"] in ("有利", "需取捨", "不建議")
