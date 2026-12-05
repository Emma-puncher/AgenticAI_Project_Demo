"""貸款試算（真實計算，對應設計文件的 loan-calc-server 工具）。

規則（CLAUDE.md 必須遵守的規則 1）：
- 全程 Decimal、保留完整精度；只在輸出時以 ROUND_HALF_UP 取到元。
- 總成本、break-even APR、划算判斷一律以未捨入值計算。
  因此 break_even_apr / compare_verdict 直接吃「貸款參數」自行重算，
  而不是吃已捨入的月付或總成本。
- 每筆結果附 calc_version。
"""
from decimal import Decimal, ROUND_HALF_UP, localcontext

CALC_VERSION = "v1.0.0"

_PREC = 50


def _d(x) -> Decimal:
    return x if isinstance(x, Decimal) else Decimal(str(x))


def _yuan(x: Decimal) -> int:
    """輸出時才捨入：四捨五入到元。"""
    return int(x.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _pct(x: Decimal, places: int) -> str:
    return str((x * 100).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP))


# ---------------------------------------------------------------- 未捨入的內部計算
def _level_payment(principal: Decimal, apr: Decimal, term: int) -> Decimal:
    """本息平均攤還的每期月付（未捨入）。"""
    r = apr / 12
    if r == 0:
        return principal / term
    return principal * r / (1 - (1 + r) ** -term)


def _payoff_schedule(principal: Decimal, apr: Decimal, payment: Decimal):
    """固定月付直到還清；回傳（期數, 總還款, 最後一期金額），皆未捨入。"""
    r = apr / 12
    if payment <= principal * r:
        raise ValueError("monthly_payment 不足以還清本金")
    balance, total, months, last = principal, Decimal(0), 0, payment
    while balance > 0:
        due = balance + balance * r
        last = min(payment, due)
        total += last
        balance = due - last
        months += 1
    return months, total, last


def _loan_exact(principal, apr, term=None, monthly_payment=None, fee=0) -> dict:
    """單筆貸款的未捨入結果。term 與 monthly_payment 擇一。"""
    principal, apr, fee = _d(principal), _d(apr), _d(fee)
    if (term is None) == (monthly_payment is None):
        raise ValueError("term 與 monthly_payment 必須擇一提供")
    if term is not None:
        n = int(term)
        pay = _level_payment(principal, apr, n)
        total = pay * n
        last = pay
    else:
        pay = _d(monthly_payment)
        n, total, last = _payoff_schedule(principal, apr, pay)
    return {"principal": principal, "apr": apr, "term": n, "monthly_payment": pay,
            "total_repayment": total, "final_payment": last, "fee": fee,
            "total_cost": total + fee}


def _baseline_exact(debts) -> dict:
    """維持現況：每筆舊債依現行條件（固定月付或剩餘期數）還清。"""
    rows = [_loan_exact(d["principal"], d["apr"], d.get("term"), d.get("monthly_payment"))
            for d in debts]
    return {"rows": rows,
            "monthly_payment": sum((x["monthly_payment"] for x in rows), Decimal(0)),
            "total_cost": sum((x["total_cost"] for x in rows), Decimal(0)),
            "principal": sum((x["principal"] for x in rows), Decimal(0))}


def _break_even_exact(principal, term, fee, debts):
    """二分搜尋：整合後總成本恰等於維持現況總成本的 APR（未捨入）。無解回傳 None。"""
    principal, fee = _d(principal), _d(fee)
    target = _baseline_exact(debts)["total_cost"]

    def cost(apr):
        return _level_payment(principal, apr, int(term)) * int(term) + fee

    lo, hi = Decimal(0), Decimal(1)
    if cost(lo) > target:  # 連 0% 都比維持現況貴
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if cost(mid) <= target else (lo, mid)
    return (lo + hi) / 2


# ---------------------------------------------------------------- 對外工具（經 call_mcp_tool 呼叫）
def amortize(principal, apr, term=None, monthly_payment=None, fee=0) -> dict:
    """單筆貸款試算。term＝本息平均攤還；monthly_payment＝固定月付直到還清。"""
    with localcontext() as ctx:
        ctx.prec = _PREC
        x = _loan_exact(principal, apr, term, monthly_payment, fee)
        return {"calc_version": CALC_VERSION,
                "mode": "term" if term is not None else "monthly_payment",
                "principal": _yuan(x["principal"]), "apr": str(x["apr"]),
                "term": x["term"], "monthly_payment": _yuan(x["monthly_payment"]),
                "final_payment": _yuan(x["final_payment"]),
                "total_repayment": _yuan(x["total_repayment"]),
                "total_interest": _yuan(x["total_repayment"] - x["principal"]),
                "fee": _yuan(x["fee"]), "total_cost": _yuan(x["total_cost"])}


def current_status(debts) -> dict:
    """維持現況：合計月付與剩餘總還款（加總未捨入值後才取到元）。"""
    with localcontext() as ctx:
        ctx.prec = _PREC
        b = _baseline_exact(debts)
        return {"calc_version": CALC_VERSION,
                "monthly_payment": _yuan(b["monthly_payment"]),
                "total_cost": _yuan(b["total_cost"]),
                "total_interest": _yuan(b["total_cost"] - b["principal"]),
                "per_debt": [{"monthly_payment": _yuan(x["monthly_payment"]),
                              "term": x["term"], "total_cost": _yuan(x["total_cost"])}
                             for x in b["rows"]]}


def break_even_apr(principal, term, fee, debts) -> dict:
    """損益兩平 APR：給定新貸款本金、期數與開辦費，使總成本等於維持現況。"""
    with localcontext() as ctx:
        ctx.prec = _PREC
        apr = _break_even_exact(principal, term, fee, debts)
        out = {"calc_version": CALC_VERSION, "term": int(term), "fee": _yuan(_d(fee))}
        if apr is None:
            return {**out, "break_even_apr": None, "break_even_apr_pct": None}
        # 4 位小數供 A2A 的 max_apr_by_term 顯示；判斷一律用未捨入值
        return {**out, "break_even_apr": str((apr).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)),
                "break_even_apr_pct": _pct(apr, 2)}


def compare_verdict(principal, apr, term, fee, debts) -> dict:
    """划算判斷（設計文件 3.6 節）：以未捨入的月付與總成本相比，不用捨入後的數字。

    月付與總成本皆降低 → 有利；兩者皆未降低（含持平）→ 不建議；其他組合 → 需取捨。
    """
    with localcontext() as ctx:
        ctx.prec = _PREC
        new = _loan_exact(principal, apr, term=term, fee=fee)
        base = _baseline_exact(debts)
        m_diff = new["monthly_payment"] - base["monthly_payment"]
        t_diff = new["total_cost"] - base["total_cost"]
        if m_diff < 0 and t_diff < 0:
            verdict = "有利"
        elif m_diff >= 0 and t_diff >= 0:
            verdict = "不建議"
        else:
            verdict = "需取捨"
        return {"calc_version": CALC_VERSION, "verdict": verdict,
                "monthly_payment": _yuan(new["monthly_payment"]),
                "total_cost": _yuan(new["total_cost"]),
                "baseline_monthly_payment": _yuan(base["monthly_payment"]),
                "baseline_total_cost": _yuan(base["total_cost"]),
                "monthly_diff": _yuan(m_diff), "total_diff": _yuan(t_diff)}
