"""LangGraph 主流程：State、節點、路由函式、build_graph()。

展示版：LLM 全以腳本／模板取代；每個 Agent 只是一個節點函式；
MCP 工具是一般 Python 函式（經 call_mcp_tool 記錄）；Agent 4 與銀行端讀取 fixtures/a2a_case1.json。
"""
import copy
import json
import operator
import re
import uuid
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, TypedDict

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

import calc
from protocol_log import CH_INTERNAL, CH_MAIN, call_mcp_tool, log_a2a

FIXTURES = Path(__file__).parent / "fixtures"
CASES = json.loads((FIXTURES / "cases.json").read_text(encoding="utf-8"))

CALC_SERVER = "loan-calc-server"
KB_SERVER = "finance-knowledge-server"
COMPLIANCE_SERVER = "compliance-server"

DBR_LIMIT = 22
INTEGRATION_PURPOSES = {"債務整合", "轉貸"}
RED_PURPOSES = {"投資"}
# 訪談的固定選項（介面按鈕與輸入驗證共用；用途字串需與上面兩個集合一致）
PURPOSES = ("債務整合", "轉貸", "生活週轉", "投資")
DEBT_TYPES = {"卡債": "card", "信貸": "loan"}
NO_DEBT = "沒有債務"
YES_NO = ("有", "無")
MORE_CHOICES = ("有", "沒有")
# 系統參數：不向使用者提問，開始時直接寫入 State
SYSTEM_PROFILE_KEYS = ("loan_type", "term_options", "assumed_origination_fee")
WORDING_BLACKLIST = ["保證核貸", "最划算", "保證過件"]
ROUNDING_NOTE = "各金額分別四捨五入，月付乘以期數可能與總成本有數元差異。"
CONFIDENCE_LABEL = {"bank_quote": "銀行預估報價，實際以核貸結果為準",
                    "public_data": "公開資料，個人實際利率可能不同",
                    "stale": "需重新確認"}
NO_PRODUCT_PREFIX = "無符合方案"


class State(TypedDict, total=False):
    # 控制 Agent
    consent: dict
    intent: str
    risk_flag: str
    route_reason: str | None
    retry_counts: dict
    audit_log: Annotated[list, operator.add]       # 只能附加
    messages: Annotated[list, operator.add]        # 僅供展示介面，非設計文件的 State 欄位
    # Agent 1
    user_profile: dict
    debts: list
    completeness: float
    scope: str
    # Agent 2 / 3 / 4 / 5 / 合規
    assessment: dict
    scenario_result: dict
    a2a_task: dict
    product_candidates: list
    product_simulations: list
    report: dict
    validation: dict
    compliance: dict
    final_status: str


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _audit(node, event, result, reason, tools=()):
    """每個節點附加一筆；只放摘要與工具版本，不放原始財務數字。"""
    return [{"time": _now(), "node": node, "event": event, "result": result,
             "reason": reason, "tools": list(tools)}]


def _tool(server, name, res):
    return {"server": server, "tool": name, "calc_version": res.get("calc_version")}


# =============================================================== MCP 工具（一般函式）
def eval_rules(total_unsecured_debt, monthly_income) -> dict:
    """finance-knowledge-server：DBR（無擔保債務總額 ÷ 月收入，倍）與負擔評級。"""
    dbr = Decimal(str(total_unsecured_debt)) / Decimal(str(monthly_income))
    rating = "低" if dbr < 5 else "中" if dbr < 10 else "高"
    return {"rules_version": "rules-v1", "dbr": str(dbr), "dbr_display": f"{dbr:.2f}",
            "dbr_limit": DBR_LIMIT, "burden_rating": rating}


def check_wording(text) -> dict:
    """compliance-server：不當金融用語檢查（黑名單，子字串比對）。"""
    hits = [w for w in WORDING_BLACKLIST if w in text]
    return {"passed": not hits, "hits": hits}


def check_disclosure(text) -> dict:
    """compliance-server：揭露完整性（免責聲明與四捨五入註記必須存在）。"""
    missing = [p for p in ("免責聲明", ROUNDING_NOTE) if p not in text]
    return {"passed": not missing, "missing": missing}


# =============================================================== 小工具
def normalize_occupation(text: str) -> str:
    """把使用者自由輸入對應到固定類別；無法判斷 → 其他。只有類別會進入 A2A 訊息。"""
    t = str(text or "").strip()
    if any(n in t for n in ("不是", "非", "沒")):      # 含否定詞：無法確定類別，一律歸為其他
        return "其他"
    if any(k in t for k in ("自營", "老闆", "創業", "個體", "自己開")):
        return "自營業"
    if any(k in t for k in ("上班族", "職員", "員工", "受僱", "正職", "白領")):
        return "上班族"
    return "其他"


def _band(value, edges, labels):
    for edge, label in zip(edges, labels):
        if value < edge:
            return label
    return labels[-1]


def to_bands(profile: dict, assessment: dict) -> dict:
    """跨 A2A 只傳級距。"""
    return {
        "income_band": _band(profile["monthly_income"], [20000, 40000, 60000, 80000],
                             ["0-20k", "20k-40k", "40k-60k", "60k-80k", "80k+"]),
        "dbr_band": _band(Decimal(assessment["dbr"]), [5, 10, 15, DBR_LIMIT],
                          ["0-5x", "5-10x", "10-15x", "15-22x", "22x+"]),
        "employment_years_band": _band(profile["employment_years"], [1, 3, 5],
                                       ["0-1y", "1-3y", "3-5y", "5y+"]),
        "late_payment_12m": profile["late_payment_12m"],
    }


def _calc_debts(debts):
    out = []
    for d in debts:
        item = {"principal": d["principal"], "apr": d["apr"]}
        item.update({"term": d["term"]} if d["type"] == "loan" else {"monthly_payment": d["monthly_payment"]})
        out.append(item)
    return out


def _fill(obj, vals):
    """把 fixture 中整個字串等於 {{name}} 的值換成 vals[name]（保留型別）。"""
    if isinstance(obj, str):
        m = re.fullmatch(r"\{\{(\w+)\}\}", obj)
        return copy.deepcopy(vals[m.group(1)]) if m else obj
    if isinstance(obj, list):
        return [_fill(x, vals) for x in obj]
    if isinstance(obj, dict):
        return {k: _fill(v, vals) for k, v in obj.items()}
    return obj


def _a2a_fixture():
    return json.loads((FIXTURES / "a2a_case1.json").read_text(encoding="utf-8"))


def _play(entries, vals):
    """依序把 fixture 的 A2A 訊息寫入協定日誌；回傳最後一筆主系統收到的 task。"""
    task = None
    for e in entries:
        body = _fill(e["body"], vals)
        internal = e["channel"] == "internal"
        log_a2a(e["direction"], body, CH_INTERNAL if internal else CH_MAIN, e.get("note"))
        if not internal:
            task = (body.get("result") or body)["task"]      # JSON-RPC 回應是 result.task；狀態快照是 task
    return task


# =============================================================== 節點
# 完整字串比對的白名單（不可用「包含」判斷）：回覆 → (同意處理資料, 同意保存偏好)
CONSENT_REPLIES = {"同意": (True, False), "同意，不保存偏好": (True, False), "同意，保存偏好": (True, True)}
CONFIRM_REPLIES = {"確認", "確定"}


def consent(state):
    q = "本服務為 AI 決策支援，非銀行、不核貸、不代為送件。是否同意處理您的資料？請回覆「同意，不保存偏好」或「同意，保存偏好」；其他回覆一律視為不同意。"
    reply = str(interrupt({"node": "consent", "kind": "consent", "question": q}))
    ok, save = CONSENT_REPLIES.get(reply.strip(), (False, False))
    return {"consent": {"processing": ok, "save_preferences": save},
            "route_reason": None if ok else "使用者未明確同意資料處理，無法提供服務",
            "messages": [{"role": "assistant", "text": q}, {"role": "user", "text": reply}],
            "audit_log": _audit("consent", "route", f"consent={ok}", "使用者回覆揭露同意")}


def intent_router(state):
    # 展示版不串 LLM：intent 固定為 full_report
    return {"intent": "full_report",
            "messages": [{"role": "assistant", "text": "（意圖辨識，腳本）需求判定為完整報告。"}],
            "audit_log": _audit("intent_router", "route", "intent=full_report", "展示版固定為完整報告")}


_NUM = r"[0-9]{1,12}(?:\.[0-9]{1,6})?"      # 位數有上限，避免超長數字
_FORMAT = {   # 欄位 → 提問時說明的正確格式
    "monthly_income": "大於 0 的數字，單位：元",
    "purpose": "請選擇：" + "／".join(PURPOSES),
    "type": "請選擇：" + "／".join(DEBT_TYPES),
    "debts_more": "請回答「有」或「沒有」",
    "principal": "大於 0 的數字，單位：元",
    "monthly_payment": "大於 0 的數字，單位：元；需高於每月利息（餘額 × 年利率 ÷ 12）",
    "apr": "百分比，例如 15 或 15%，範圍 0–100",
    "term": "1–360 的整數",
    "employment_years": "0–50 年，可含小數",
    "late_payment_12m": "請回答「有」或「無」",
}
_LABEL = {"principal": "餘額", "apr": "年利率", "term": "剩餘期數", "monthly_payment": "每月繳款"}


def is_red_purpose(purpose) -> bool:
    """紅旗用途的唯一判斷（清單為 RED_PURPOSES）；precheck 與訪談共用。"""
    return purpose in RED_PURPOSES


def _debt_fields(debt):
    """一筆債務需要的欄位；類型未知時只能先問類型。信貸以剩餘期數試算，不問月付。"""
    return ["type", "principal", "apr", "term" if debt.get("type") == "loan" else "monthly_payment"]


def _missing(profile, debts):
    """依提問順序列出缺漏欄位：(key, 問題)；問題內含正確格式。紅旗用途 → 訪談結束，不再提問。"""
    if is_red_purpose(profile.get("purpose")):
        return []
    def ask(key, text, fmt):
        return (key, f"{text}（{_FORMAT[fmt]}）")
    out = []
    if "purpose" not in profile:
        out.append(ask("purpose", "請問這筆資金的用途？", "purpose"))
    if "monthly_income" not in profile:
        out.append(ask("monthly_income", "請問您的月收入是多少？", "monthly_income"))
    done = profile.get("debts_complete")
    if not debts and not done:
        out.append(("debts.0.type", f"請問您目前的無擔保債務是哪一種？（請選擇：{'／'.join([*DEBT_TYPES, NO_DEBT])}）"))
    for i, d in enumerate(debts):
        if "type" not in d:
            out.append(ask(f"debts.{i}.type", f"請問第 {i + 1} 筆債務是哪一種？", "type"))
            continue
        out += [ask(f"debts.{i}.{f}", f"請問{d['name']}的{_LABEL[f]}？", f) for f in _debt_fields(d) if f not in d]
    if debts and not done:
        out.append(ask("debts_more", "還有其他債務嗎？", "debts_more"))
    if "employment_years" not in profile:
        out.append(ask("employment_years", "請問您的現職年資？", "employment_years"))
    if "late_payment_12m" not in profile:
        out.append(ask("late_payment_12m", "請問近 12 個月是否有遲繳？", "late_payment_12m"))
    return out


def _completeness(profile, debts):
    """已填欄位數 ÷ 需要欄位數。5 個固定項（用途、月收入、債務已問完、年資、遲繳）加上每筆債務 4 欄。"""
    if is_red_purpose(profile.get("purpose")):     # 視為訪談結束，交由 precheck（判斷點 A）停止
        return 1.0
    base = ["purpose", "monthly_income", "employment_years", "late_payment_12m"]
    filled = sum(k in profile for k in base) + bool(profile.get("debts_complete"))
    filled += sum(f in d for d in debts for f in _debt_fields(d))
    return filled / (5 + 4 * len(debts))


def _options(key):
    """按鈕題的固定選項；輸入框的題目回傳 None。"""
    if key == "purpose":
        return list(PURPOSES)
    if key == "debts.0.type":
        return [*DEBT_TYPES, NO_DEBT]
    if key.endswith(".type"):
        return list(DEBT_TYPES)
    if key == "debts_more":
        return list(MORE_CHOICES)
    if key == "late_payment_12m":
        return list(YES_NO)
    return None


def _parse_answer(key, text):
    """解析使用者輸入。回傳 (True, 值) 或 (False, 正確格式說明)；任何輸入都不得丟例外。"""
    field = key.split(".")[-1]
    t = str(text).strip().replace(",", "")
    hint = _FORMAT[field]
    if field == "purpose":                              # 按鈕題一律以完整字串比對
        return (True, t) if t in PURPOSES else (False, hint)
    if field == "type":
        if key == "debts.0.type" and t == NO_DEBT:
            return True, None
        return (True, DEBT_TYPES[t]) if t in DEBT_TYPES else (False, hint)
    if field == "debts_more":
        return (True, t == "有") if t in MORE_CHOICES else (False, hint)
    if field == "late_payment_12m":
        if t in ("有", "是", "有遲繳"):
            return True, True
        if t in ("無", "沒有", "否", "無遲繳"):
            return True, False
        return False, hint
    if field == "term":
        m = re.fullmatch(r"([0-9]{1,3})\s*期?", t)
        return (True, int(m.group(1))) if m and 1 <= int(m.group(1)) <= 360 else (False, hint)
    if field == "apr":       # 使用者輸入一律視為百分比（15 或 15% 代表 15%）；內部存小數字串
        m = re.fullmatch(rf"({_NUM})\s*%?", t)
        v = Decimal(m.group(1)) if m else None
        return (True, str(v / 100)) if v is not None and 0 <= v <= 100 else (False, hint)
    m = re.fullmatch(rf"({_NUM})\s*(?:年|元)?", t)
    v = Decimal(m.group(1)) if m else None
    if v is None:
        return False, hint
    if field == "employment_years" and not 0 <= v <= 50:
        return False, hint
    if field != "employment_years" and v <= 0:                 # monthly_income、principal、monthly_payment
        return False, hint
    return True, int(v) if v == v.to_integral_value() else float(v)


def _payment_problem(debt):
    """卡債（固定月付）的月付必須高於每月利息，否則永遠還不完（calc 會丟 ValueError）。回傳說明或 None。"""
    if not all(k in debt for k in ("principal", "apr", "monthly_payment")):
        return None
    interest = Decimal(str(debt["principal"])) * Decimal(str(debt["apr"])) / 12
    if Decimal(str(debt["monthly_payment"])) <= interest:
        return f"每月繳款需高於每月利息（餘額 × 年利率 ÷ 12，約 {interest:,.2f} 元）"
    return None


def _apply_answer(profile, debts, key, value):
    if key == "debts_more":
        if value:
            debts.append({})                    # 下一題問類型
        else:
            profile["debts_complete"] = True
    elif key.endswith(".type"):
        i = int(key.split(".")[1])
        if value is None:                       # 沒有債務
            profile["debts_complete"] = True
            return
        if i == len(debts):
            debts.append({})
        label = next(k for k, v in DEBT_TYPES.items() if v == value)
        debts[i].update(name=f"{label} {chr(ord('A') + i)}", type=value)     # 依整體順序編號
    elif key.startswith("debts."):
        _, i, f = key.split(".")
        debts[int(i)][f] = value
    else:
        profile[key] = value


def agent1_interview(state):
    profile, debts = dict(state.get("user_profile", {})), [dict(d) for d in state.get("debts", [])]
    reason, msgs, rejected, asked = state.get("route_reason"), [], False, None
    if reason and reason.startswith(NO_PRODUCT_PREFIX):
        # 判斷點 C 因無方案返回：詢問是否調整金額或期數（每個節點最多一次 interrupt）
        q = f"{reason}。是否要調整申請金額或期數？"
        ans = interrupt({"node": "agent1_interview", "kind": "adjust", "question": q})
        profile["adjustment_note"] = ans
        msgs = [{"role": "assistant", "text": q}, {"role": "user", "text": ans}]
        reason = None
    else:
        miss = _missing(profile, debts)
        if miss:
            key, q = miss[0]
            asked = key
            options = _options(key)
            payload = {"node": "agent1_interview", "kind": "choice" if options else "field", "field": key,
                       "question": q, "debt_count": len(debts)}
            if options:
                payload["options"] = options
            ans = interrupt(payload)
            ok, value = _parse_answer(key, ans)
            msgs = [{"role": "assistant", "text": q}, {"role": "user", "text": str(ans)}]
            if ok and key.split(".")[-1] in ("principal", "apr", "monthly_payment"):          # 餘額、利率、月付互相牽制，不論填答順序都要檢查
                trial = [dict(d) for d in debts]
                _apply_answer(profile, trial, key, value)
                problem = _payment_problem(trial[int(key.split(".")[1])])
                ok, value = (False, problem) if problem else (True, value)
            if ok:
                _apply_answer(profile, debts, key, value)
            else:   # 無法解析：不寫入，欄位仍缺漏，由自我迴圈重問
                msgs.append({"role": "assistant", "text": f"輸入無法解析，未寫入。正確格式：{value}"})
                rejected = True
    completeness = _completeness(profile, debts)
    red = is_red_purpose(profile.get("purpose"))
    if completeness == 1 and not red:      # 申請金額＝擬清償的全部現有無擔保債務
        profile.setdefault("requested_amount", sum(d["principal"] for d in debts))
    in_scope = profile.get("loan_type") == "unsecured_personal_loan"
    if not in_scope:
        reason = "非無擔保個人信貸，本服務不適用"
    return {"user_profile": profile, "debts": debts, "completeness": completeness,
            "scope": "in_scope" if in_scope else "out_of_scope", "route_reason": reason,
            "messages": msgs,
            "audit_log": _audit("agent1_interview", "route",
                                f"completeness={completeness:.2f}, scope={'in_scope' if in_scope else 'out_of_scope'}",
                                f"輸入無法解析，未寫入並重問（欄位 {asked}）" if rejected else
                                "用途屬紅旗，其餘欄位無須蒐集" if red and in_scope else
                                f"已填入欄位 {asked}" if asked else
                                "詢問是否調整金額或期數" if msgs else "資料完整")}


def precheck(state):
    purpose = state["user_profile"]["purpose"]
    red = is_red_purpose(purpose)
    reason = f"資金用途為「{purpose}」，不屬於本服務可協助的用途（判斷點 A 紅旗）" if red else None
    return {"risk_flag": "red" if red else "green", "route_reason": reason,
            "messages": [{"role": "assistant", "text": f"前置檢查：{'紅旗，' + reason if red else '無詐騙訊號、用途符合，risk_flag=green'}"}],
            "audit_log": _audit("precheck", "route", f"risk_flag={'red' if red else 'green'}",
                                "資金用途屬於紅旗清單" if red else "無詐騙訊號、用途可受理")}


def agent2_analysis(state):
    p, debts = state["user_profile"], state["debts"]
    total = sum(d["principal"] for d in debts)
    res = call_mcp_tool(KB_SERVER, "eval_rules", eval_rules,
                        {"total_unsecured_debt": total, "monthly_income": p["monthly_income"]})
    is_integration = p["purpose"] in INTEGRATION_PURPOSES
    requested = p.get("requested_amount", total)
    # 例外：整合／轉貸用途，且申請金額不超過擬清償的舊債本金（展示版視為全部現有無擔保債務）
    exception_met = is_integration and requested <= total
    assessment = {**res, "total_unsecured_debt": total, "is_integration": is_integration,
                  "has_debts": bool(debts), "requested_amount": requested, "exception_met": exception_met}
    over = Decimal(res["dbr"]) >= DBR_LIMIT
    if over and not exception_met:
        reason = f"DBR {res['dbr_display']} 倍，超過上限 {DBR_LIMIT} 倍且不符例外條件，停止推薦"
    elif not is_integration:
        reason = "用途非整合／轉貸，不提供方案比較"
    else:
        reason = None
    return {"assessment": assessment, "route_reason": reason,
            "messages": [{"role": "assistant", "text": f"財務分析：DBR {res['dbr_display']} 倍（上限 {DBR_LIMIT} 倍），負擔評級：{res['burden_rating']}。" + (f"\n{reason}" if reason else "")}],
            "audit_log": _audit("agent2_analysis", "route",
                                f"over_limit={over}, exception_met={exception_met}",
                                "超過上限且不符例外" if over and not exception_met else "未超過上限或符合例外",
                                [{"server": KB_SERVER, "tool": "eval_rules", "calc_version": None}])}


def agent3_scenario(state):
    p = state["user_profile"]
    debts = _calc_debts(state["debts"])
    loan, fee, terms = p["requested_amount"], p["assumed_origination_fee"], p["term_options"]
    base = call_mcp_tool(CALC_SERVER, "current_status", calc.current_status, {"debts": debts})
    tools, be, max_apr = [_tool(CALC_SERVER, "current_status", base)], {}, {}
    for t in terms:
        r = call_mcp_tool(CALC_SERVER, "break_even_apr", calc.break_even_apr,
                          {"principal": loan, "term": t, "fee": fee, "debts": debts})
        tools.append(_tool(CALC_SERVER, "break_even_apr", r))
        be[str(t)] = r
        if r["break_even_apr"] is not None:
            max_apr[str(t)] = float(r["break_even_apr"])
    lines = "；".join(f"{t} 期 {be[str(t)]['break_even_apr_pct']}%" for t in terms if be[str(t)]["break_even_apr_pct"])
    return {"scenario_result": {"loan_amount": loan, "fee": fee, "term_options": terms,
                                "baseline": base, "break_even": be, "max_apr_by_term": max_apr},
            "messages": [{"role": "assistant", "text": f"情境試算（程式計算）：維持現況每月 {base['monthly_payment']:,} 元、剩餘總還款 {base['total_cost']:,} 元；break-even APR：{lines}。"}],
            "audit_log": _audit("agent3_scenario", "tool_call", "scenario_result 已寫入", "第一階段情境試算", tools)}


def agent4_a2a_submit(state):
    """A2A 任務只在這個節點送出。"""
    # 示範設計：skill 名稱放在 message metadata，A2A 規格沒有標準的 skill 選擇欄位
    sc, p = state["scenario_result"], state["user_profile"]
    band = to_bands(p, state["assessment"])
    task_input = {"loan_amount": sc["loan_amount"], "term_options": sc["term_options"],
                  "max_apr_by_term": sc["max_apr_by_term"], "profile_band": band}
    request = {"jsonrpc": "2.0", "id": RPC_ID_SUBMIT, "method": "SendMessage", "params": {
        "message": {"messageId": f"msg-{uuid.uuid4().hex[:8]}", "role": "ROLE_USER",
                    "parts": [{"data": task_input, "mediaType": "application/json"}],
                    "metadata": {"skill": "match_loan_products"}},   # 首次請求不帶 taskId／contextId
        "configuration": {"returnImmediately": True}}}
    log_a2a("主系統 → Agent 4", request)
    vals = {"profile_band": band, "loan_amount": sc["loan_amount"], "term_options": sc["term_options"],
            "rpc_id_submit": RPC_ID_SUBMIT, "rpc_id_resume": RPC_ID_RESUME}
    task = _play(_a2a_fixture()["after_submit"], vals)
    q = task["status"]["message"]["parts"][0]["text"]
    return {"a2a_task": {"taskId": task["id"], "contextId": task["contextId"],
                         "state": task["status"]["state"].removeprefix("TASK_STATE_"), "question": q},
            "messages": [{"role": "assistant", "text": "已委派 Agent 4 詢價（A2A）。"}],
            "audit_log": _audit("agent4_a2a_submit", "a2a_send", "a2a_task=INPUT_REQUIRED", "送出 match_loan_products 任務")}


RPC_ID_SUBMIT, RPC_ID_RESUME = 1, 2


def agent4_a2a_client(state):
    """INPUT_REQUIRED 時 interrupt 轉問使用者；interrupt 之前不送訊息、不寫日誌。"""
    task, sc, p = state["a2a_task"], state["scenario_result"], state["user_profile"]
    answer = interrupt({"node": "agent4_a2a_client", "kind": "input_required", "question": task["question"]})
    category = normalize_occupation(answer)          # 只有固定類別會進入 A2A 訊息
    reply = {"jsonrpc": "2.0", "id": RPC_ID_RESUME, "method": "SendMessage", "params": {
        "message": {"messageId": f"msg-{uuid.uuid4().hex[:8]}", "role": "ROLE_USER",
                    "taskId": task["taskId"], "contextId": task["contextId"],
                    "parts": [{"data": {"occupation_category": category}, "mediaType": "application/json"}]}}}
    log_a2a("主系統 → Agent 4（補件）", reply)
    vals = {"occupation": category, "rpc_id_resume": RPC_ID_RESUME, "profile_band": to_bands(p, state["assessment"]),
            "loan_amount": sc["loan_amount"], "term_options": sc["term_options"], "rpc_id_submit": RPC_ID_SUBMIT}
    done = _play(_a2a_fixture()["after_resume"], vals)
    data = done["artifacts"][0]["parts"][0]["data"]
    candidates = data["product_candidates"]
    counts, reason = dict(state.get("retry_counts", {})), None
    if not candidates:
        counts["no_product"] = counts.get("no_product", 0) + 1
        th = "、".join(f"{t} 期 APR 低於 {v * 100:.2f}%" for t, v in sc["max_apr_by_term"].items())
        reason = f"{NO_PRODUCT_PREFIX}：沒有符合 {th} 的產品"
    return {"a2a_task": {**task, "state": done["status"]["state"].removeprefix("TASK_STATE_"),
                         "excluded": data.get("excluded", [])},
            "product_candidates": candidates, "retry_counts": counts, "route_reason": reason,
            "user_profile": {**p, "occupation_category": category},
            "messages": [{"role": "assistant", "text": task["question"]}, {"role": "user", "text": answer},
                         {"role": "assistant", "text": f"Agent 4 回傳 {len(candidates)} 個候選產品（示範資料）。"}],
            "audit_log": _audit("agent4_a2a_client", "a2a_receive", f"a2a_task=COMPLETED, candidates={len(candidates)}",
                                "INPUT_REQUIRED 補件後以同一 taskId 回覆")}


def agent3_product_recalc(state):
    sc = state["scenario_result"]
    debts, loan = _calc_debts(state["debts"]), sc["loan_amount"]
    sims, tools = [], []
    for c in state["product_candidates"]:
        apr, fee = c["apr_range"]["high"], c["fees"]["origination_fee"]   # 取上限（保守）
        for t in c["terms"]:
            a = call_mcp_tool(CALC_SERVER, "amortize", calc.amortize,
                              {"principal": loan, "apr": apr, "term": t, "fee": fee})
            v = call_mcp_tool(CALC_SERVER, "compare_verdict", calc.compare_verdict,
                              {"principal": loan, "apr": apr, "term": t, "fee": fee, "debts": debts})
            tools += [_tool(CALC_SERVER, "amortize", a), _tool(CALC_SERVER, "compare_verdict", v)]
            sims.append({"bank": c["bank"], "product_name": c["product_name"], "confidence": c["confidence"],
                         "source_url": c["source_url"], "query_date": c["query_date"], "valid_until": c["valid_until"],
                         "params": {"principal": loan, "apr": apr, "term": t, "fee": fee},
                         "monthly_payment": a["monthly_payment"], "total_cost": a["total_cost"],
                         "verdict": v["verdict"], "monthly_diff": v["monthly_diff"], "total_diff": v["total_diff"],
                         "calc_version": a["calc_version"]})
    return {"product_simulations": sims,
            "messages": [{"role": "assistant", "text": f"第二階段重算完成（{len(sims)} 組方案，程式計算）。"}],
            "audit_log": _audit("agent3_product_recalc", "tool_call", f"product_simulations={len(sims)}",
                                "以實際產品條件逐一重算", tools)}


_VERDICT_RANK = {"有利": 0, "需取捨": 1, "不建議": 2}


def _tradeoff_note(s):
    m, t = s["monthly_diff"], s["total_diff"]
    if m < 0 < t:
        text = f"月付降低約 {-m:,} 元，但總成本增加約 {t:,} 元"
    elif t < 0 < m:
        text = f"月付增加約 {m:,} 元，但總成本降低約 {-t:,} 元"
    else:
        text = f"月付變動 {m:+,} 元、總成本變動 {t:+,} 元"
    return f"- {s['bank']} {s['params']['term']} 期（需取捨）：{text}"


def _build_report(state):
    sc, sims = state["scenario_result"], state["product_simulations"]
    base = sc["baseline"]
    ordered = sorted(sims, key=lambda s: (_VERDICT_RANK[s["verdict"]], s["total_cost"]))   # 依目標：不希望總成本增加
    rows = [["維持現況（基準）", "—", "—", f"{base['monthly_payment']:,}", f"{base['total_cost']:,}", "—"]]
    rows += [[f"{s['bank']}（{s['confidence']}）", f"{float(s['params']['apr']) * 100:g}%", str(s["params"]["term"]),
              f"{s['monthly_payment']:,}", f"{s['total_cost']:,}", s["verdict"]] for s in ordered]
    head = ["方案", "APR", "期數", "每月還款", "總還款成本", "判斷"]
    table = "\n".join(["| " + " | ".join(head) + " |", "|" + "---|" * len(head)] + ["| " + " | ".join(r) + " |" for r in rows])
    seen, sources = set(), []
    for s in sims:
        if s["bank"] not in seen:
            seen.add(s["bank"])
            sources.append(f"- {s['bank']}（{s['confidence']}）：{CONFIDENCE_LABEL[s['confidence']]}。來源 [{s['source_url']}]({s['source_url']})，"
                           f"查詢日 {s['query_date']}，報價有效至 {s['valid_until']}（示範資料）")
    excluded = (state.get("a2a_task") or {}).get("excluded") or []
    ex_lines = []
    for e in excluded:   # 初篩排除：資料來自 A2A 回應（a2a_task.excluded），不寫在模板
        lo, hi = float(e["apr_range"]["low"]) * 100, float(e["apr_range"]["high"]) * 100
        apr = f"{lo:g}%" if lo == hi else f"{lo:g}%–{hi:g}%"
        ex_lines.append(f"- {e['bank']}（{e['confidence']}）：APR {apr}；{e['reason']}（{e.get('data_label', '示範資料')}）")
    vals = {"baseline_monthly": f"{base['monthly_payment']:,}", "baseline_total": f"{base['total_cost']:,}",
            "excluded_section": _render("excluded", {"excluded_lines": "\n".join(ex_lines)}) if ex_lines else "",
            "fee": f"{sc['fee']:,}",
            "break_even_lines": "\n".join(f"- {t} 期：{r['break_even_apr_pct']}%" for t, r in sc["break_even"].items() if r["break_even_apr_pct"]),
            "comparison_table": table, "tradeoff_notes": "\n".join(_tradeoff_note(s) for s in ordered if s["verdict"] == "需取捨"),
            "sources": "\n".join(sources), "calc_version": calc.CALC_VERSION}
    return {"type": "comparison", "markdown": _render("comparison", vals), "rows": [head] + rows,
            "calc_version": calc.CALC_VERSION}


def _render(section, vals):
    """報告模板檔以 <!-- 名稱 --> 分段；只做 {{key}} 置換。"""
    parts = re.split(r"<!-- (\w+) -->\n", (FIXTURES / "report_template.md").read_text(encoding="utf-8"))
    md = dict(zip(parts[1::2], parts[2::2]))[section].strip() + "\n"
    for k, v in vals.items():
        md = md.replace("{{" + k + "}}", v)
    return md


def _build_analysis_report(state, base):
    """最小版財務分析報告：非整合／轉貸或無現有債務時使用，不提供方案比較。"""
    a = state["assessment"]
    why = "用途非整合／轉貸" if not a["is_integration"] else "無現有無擔保債務"
    vals = {"no_comparison_reason": why, "baseline_monthly": f"{base['monthly_payment']:,}",
            "baseline_total": f"{base['total_cost']:,}", "dbr": a["dbr_display"], "dbr_limit": str(a["dbr_limit"]),
            "burden_rating": a["burden_rating"], "calc_version": calc.CALC_VERSION}
    return {"type": "analysis", "markdown": _render("analysis", vals), "rows": [], "calc_version": calc.CALC_VERSION}


def agent5_report(state):
    if "scenario_result" not in state:
        # 判斷點 B 直接導來（非整合／轉貸或無現有債務）：沒有試算結果，只產出財務分析；仍經 validation 與合規審核
        base = call_mcp_tool(CALC_SERVER, "current_status", calc.current_status, {"debts": _calc_debts(state["debts"])})
        return {"report": _build_analysis_report(state, base),
                "validation": {"passed": True, "failures": [], "return_to": None}, "route_reason": None,
                "messages": [{"role": "assistant", "text": "財務分析報告已產生（不提供方案比較）。"}],
                "audit_log": _audit("agent5_report", "validation", "validation_passed=True",
                                    "無試算結果，僅產出財務分析", [_tool(CALC_SERVER, "current_status", base)])}
    report = _build_report(state)
    # Calculation Validator：經 call_mcp_tool 呼叫同一個 amortize、以相同參數重算比對；不一致只標記，不自行修正
    failures, tools = [], []
    for s in state["product_simulations"]:
        r = call_mcp_tool(CALC_SERVER, "amortize", calc.amortize, dict(s["params"]))
        tools.append(_tool(CALC_SERVER, "amortize", r))
        if (r["monthly_payment"], r["total_cost"]) != (s["monthly_payment"], s["total_cost"]):
            failures.append({"check": "Calculation Validator", "bank": s["bank"], "term": s["params"]["term"]})
    ok = not failures
    validation = {"passed": ok, "failures": failures, "return_to": None if ok else "agent3_product_recalc"}
    reason = None if ok else "驗證未通過：重算結果與 State 中的數字不一致，退回 agent3_product_recalc"
    return {"report": report, "validation": validation, "route_reason": reason,
            "messages": [{"role": "assistant", "text": "報告已產生；Calculation Validator " + ("通過。" if ok else "未通過。")}],
            "audit_log": _audit("agent5_report", "validation", f"validation_passed={ok}",
                                "重算比對一致" if ok else "重算比對不一致", tools)}


def retry_router(state):
    rt = state["validation"]["return_to"]
    counts = dict(state.get("retry_counts", {}))
    key = f"validation:{rt}"
    counts[key] = counts.get(key, 0) + 1
    return {"retry_counts": counts,
            "audit_log": _audit("retry_router", "retry", f"return_to={rt}, retry={counts[key]}", "validation 未通過，退回指定節點")}


def compliance_review(state):
    text = state["report"]["markdown"]
    w = call_mcp_tool(COMPLIANCE_SERVER, "check_wording", check_wording, {"text": text})
    d = call_mcp_tool(COMPLIANCE_SERVER, "check_disclosure", check_disclosure, {"text": text})
    ok = w["passed"] and d["passed"]          # LLM 語意審核以「pass」模擬
    counts, reason = dict(state.get("retry_counts", {})), None
    if not ok:
        counts["compliance"] = counts.get("compliance", 0) + 1
        reason = "合規審核未通過：" + ("、".join(w["hits"] + d["missing"]))
    return {"compliance": {"passed": ok, "wording": w, "disclosure": d, "semantic": "pass（LLM 語意審核，模擬）"},
            "retry_counts": counts, "route_reason": reason,
            "messages": [{"role": "assistant", "text": "合規審核" + ("通過。" if ok else f"未通過：{reason}")}],
            "audit_log": _audit("compliance_review", "compliance", f"compliance_passed={ok}",
                                "用語與揭露檢查通過" if ok else "用語或揭露檢查未通過",
                                [{"server": COMPLIANCE_SERVER, "tool": "check_wording", "calc_version": None},
                                 {"server": COMPLIANCE_SERVER, "tool": "check_disclosure", "calc_version": None}])}


def user_confirm(state):
    q = "請確認是否收下報告（請回覆「確認」）。系統不核貸，也不代為送件。"
    reply = str(interrupt({"node": "user_confirm", "kind": "confirm", "question": q}))
    ok = reply.strip() in CONFIRM_REPLIES
    status = "confirmed" if ok else "not_confirmed"
    return {"final_status": status,
            "messages": [{"role": "assistant", "text": q}, {"role": "user", "text": reply},
                         {"role": "assistant", "text": "已確認交付報告。" if ok else "未確認，報告不標示為已交付。"}],
            "audit_log": _audit("user_confirm", "confirm", f"final_status={status}",
                                "使用者確認交付" if ok else "使用者未明確確認")}


def refer_and_stop(state):
    reason = state.get("route_reason") or "流程因重試次數超過上限而停止"
    return {"final_status": "stopped",
            "messages": [{"role": "assistant", "text": f"停止推薦：{reason}。建議諮詢專業的債務協商或財務諮詢窗口（示範）。"}],
            "audit_log": _audit("refer_and_stop", "stop", "final_status=stopped", "流程停止並轉介")}


# =============================================================== 路由函式（只讀 State、只回傳節點名稱）
def route_after_consent(state):
    return "intent_router" if state["consent"]["processing"] else "refer_and_stop"


def route_after_interview(state):
    if state["scope"] == "out_of_scope":
        return "refer_and_stop"
    return "agent1_interview" if state["completeness"] < 1 else "precheck"


def route_after_precheck(state):  # 判斷點 A
    return "refer_and_stop" if state["risk_flag"] == "red" else "agent2_analysis"


def route_after_analysis(state):  # 判斷點 B
    a = state["assessment"]
    if Decimal(a["dbr"]) >= a["dbr_limit"] and not a["exception_met"]:
        return "refer_and_stop"
    if not a["is_integration"] or not a["has_debts"]:
        return "agent5_report"
    return "agent3_scenario"


def route_c(state):  # 判斷點 C
    if state["product_candidates"]:
        return "agent3_product_recalc"
    return "agent1_interview" if state["retry_counts"].get("no_product", 0) <= 2 else "refer_and_stop"


def route_after_a2a(state):  # A2A 狀態；COMPLETED → 判斷點 C
    return "agent4_a2a_client" if state["a2a_task"]["state"] == "INPUT_REQUIRED" else route_c(state)


def route_after_validation(state):
    v = state["validation"]
    if v["passed"]:
        return "compliance_review"
    return "retry_router" if state["retry_counts"].get(f"validation:{v['return_to']}", 0) < 2 else "refer_and_stop"


RETRY_TARGETS = ["agent2_analysis", "agent3_scenario", "agent3_product_recalc", "agent4_a2a_submit", "agent5_report"]


def route_retry(state):
    """只能退回本次已執行過的節點。"""
    rt = state["validation"]["return_to"]
    executed = {e["node"] for e in state.get("audit_log", [])}
    return rt if rt in RETRY_TARGETS and rt in executed else "refer_and_stop"


def route_after_compliance(state):
    if state["compliance"]["passed"]:
        return "user_confirm"
    return "agent5_report" if state["retry_counts"].get("compliance", 0) <= 2 else "refer_and_stop"


# =============================================================== 組圖
NODES = {f.__name__: f for f in (
    consent, intent_router, agent1_interview, precheck, agent2_analysis, agent3_scenario,
    agent4_a2a_submit, agent4_a2a_client, agent3_product_recalc, agent5_report, retry_router,
    compliance_review, user_confirm, refer_and_stop)}

# (來源節點, 路由函式, 可能的目的地) — 流程圖與 conditional edges 共用
CONDITIONAL = [
    ("consent", route_after_consent, ["intent_router", "refer_and_stop"]),
    ("agent1_interview", route_after_interview, ["refer_and_stop", "agent1_interview", "precheck"]),
    ("precheck", route_after_precheck, ["refer_and_stop", "agent2_analysis"]),
    ("agent2_analysis", route_after_analysis, ["refer_and_stop", "agent5_report", "agent3_scenario"]),
    ("agent4_a2a_client", route_after_a2a,
     ["agent4_a2a_client", "agent3_product_recalc", "agent1_interview", "refer_and_stop"]),
    ("agent5_report", route_after_validation, ["compliance_review", "retry_router", "refer_and_stop"]),
    ("retry_router", route_retry, RETRY_TARGETS + ["refer_and_stop"]),
    ("compliance_review", route_after_compliance, ["user_confirm", "agent5_report", "refer_and_stop"]),
]
FIXED = [(START, "consent"), ("intent_router", "agent1_interview"), ("agent3_scenario", "agent4_a2a_submit"),
         ("agent4_a2a_submit", "agent4_a2a_client"), ("agent3_product_recalc", "agent5_report"),
         ("user_confirm", END), ("refer_and_stop", END)]


def build_graph(step: bool = False):
    """step=True：每個節點執行後暫停（供 Streamlit「下一步」）；測試用 step=False 一次跑完。"""
    g = StateGraph(State)
    for name, fn in NODES.items():
        g.add_node(name, fn)
    for a, b in FIXED:
        g.add_edge(a, b)
    for src, router, dests in CONDITIONAL:
        g.add_conditional_edges(src, router, {d: d for d in dests})
    return g.compile(checkpointer=MemorySaver(), interrupt_after="*" if step else None)


# =============================================================== 腳本回覆與執行輔助
def initial_state(case_key):
    """空白起始 State：只有系統參數。案例資料不預先寫入，改由訪談逐欄取得。"""
    profile = CASES[case_key]["user_profile"]
    return {"user_profile": {k: copy.deepcopy(profile[k]) for k in SYSTEM_PROFILE_KEYS}, "debts": [],
            "retry_counts": {}, "audit_log": [], "messages": []}


def _script_answer(case_key, payload):
    """由案例資料換算成使用者會輸入的文字；案例沒有對應資料時回傳 None。"""
    c, key = CASES[case_key], payload["field"]
    profile, debts = c["user_profile"], c["debts"]
    labels = {v: k for k, v in DEBT_TYPES.items()}
    if key == "debts_more":
        return "有" if payload["debt_count"] < len(debts) else "沒有"
    if key.startswith("debts."):
        _, i, f = key.split(".")
        if f == "type" and not debts:
            return NO_DEBT
        if int(i) >= len(debts) or f not in debts[int(i)]:
            return None
        value = debts[int(i)][f]
        if f == "type":
            return labels[value]
        return f"{(Decimal(value) * 100).normalize():f}" if f == "apr" else str(value)
    if key == "late_payment_12m":
        return "有" if profile[key] else "無"
    return str(profile[key]) if key in profile else None


def script_reply(case_key, payload, overrides=None):
    """腳本回覆（取代使用者輸入）。overrides：{節點名稱: 回覆} 供測試覆寫。"""
    node, script = payload["node"], CASES[case_key]["script"]
    if overrides and node in overrides:
        return overrides[node]
    if node == "consent":
        return script["consent"]
    if node == "agent1_interview":
        return script["adjust"] if payload["kind"] == "adjust" else _script_answer(case_key, payload)
    if node == "agent4_a2a_client":
        return script["occupation"]
    return script["confirm"]


def run_scripted(graph, case_key, thread_id="t", overrides=None, state=None):
    """用腳本回覆從頭跑到結束（或停止），回傳最終 State。"""
    config = {"configurable": {"thread_id": thread_id}}
    graph.invoke(state or initial_state(case_key), config)
    while True:
        snap = graph.get_state(config)
        if not snap.next:
            return snap.values
        pending = [i for t in snap.tasks for i in t.interrupts]
        if pending:
            graph.invoke(Command(resume=script_reply(case_key, pending[0].value, overrides)), config)
        else:
            graph.invoke(None, config)
