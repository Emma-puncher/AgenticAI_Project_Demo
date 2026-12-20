"""路由函式的每一條分支、三個案例的完整流程、A2A 與稽核規則。"""
import copy
import json

import pytest
from langgraph.types import Command

import graph as g
import protocol_log as plog


@pytest.fixture(autouse=True)
def _reset_log():
    plog.reset()


def order(state):
    return [e["node"] for e in state["audit_log"]]


def a2a(entries=None):
    return [e for e in plog.LOG if e["kind"] == "A2A"]


def task_of(body):
    """JSON-RPC 回應是 result.task；狀態快照是 task。"""
    return (body.get("result") or body).get("task")


# ------------------------------------------------------------------ 路由函式：每條分支
def prefilled_state(case_key):
    """訪談已完成的起始 State（案例資料直接寫入），供只測後段節點的測試使用。"""
    c = g.CASES[case_key]
    return {"user_profile": {**copy.deepcopy(c["user_profile"]), "debts_complete": True},
            "debts": copy.deepcopy(c["debts"]), "retry_counts": {}, "audit_log": [], "messages": []}


def test_route_consent():
    assert g.route_after_consent({"consent": {"processing": True}}) == "intent_router"
    assert g.route_after_consent({"consent": {"processing": False}}) == "refer_and_stop"


def test_route_interview():
    assert g.route_after_interview({"scope": "out_of_scope", "completeness": 1.0}) == "refer_and_stop"
    assert g.route_after_interview({"scope": "in_scope", "completeness": 0.5}) == "agent1_interview"
    assert g.route_after_interview({"scope": "in_scope", "completeness": 1.0}) == "precheck"


def test_route_a():
    assert g.route_after_precheck({"risk_flag": "red"}) == "refer_and_stop"
    assert g.route_after_precheck({"risk_flag": "green"}) == "agent2_analysis"
    assert g.route_after_precheck({"risk_flag": "yellow"}) == "agent2_analysis"


def _assess(dbr, exception=False, integration=True, has_debts=True):
    return {"assessment": {"dbr": str(dbr), "dbr_limit": 22, "exception_met": exception,
                           "is_integration": integration, "has_debts": has_debts}}


def test_route_b():
    assert g.route_after_analysis(_assess("22.5")) == "refer_and_stop"                    # 超過上限且不符例外
    assert g.route_after_analysis(_assess("22")) == "refer_and_stop"                      # 邊界：≥ 22
    assert g.route_after_analysis(_assess("22.5", integration=False)) == "refer_and_stop"  # 先檢查 DBR，再看用途
    assert g.route_after_analysis(_assess("22.5", exception=True)) == "agent3_scenario"    # 符合例外
    assert g.route_after_analysis(_assess("8.65", integration=False)) == "agent5_report"   # 非整合／轉貸
    assert g.route_after_analysis(_assess("8.65", has_debts=False)) == "agent5_report"     # 無現有債務
    assert g.route_after_analysis(_assess("8.65")) == "agent3_scenario"


def test_route_a2a_state():
    cand = [{"x": 1}]
    base = {"product_candidates": cand, "retry_counts": {}}
    assert g.route_after_a2a({**base, "a2a_task": {"state": "INPUT_REQUIRED"}}) == "agent4_a2a_client"
    assert g.route_after_a2a({**base, "a2a_task": {"state": "COMPLETED"}}) == "agent3_product_recalc"
    assert g.route_after_a2a({"product_candidates": [], "retry_counts": {"no_product": 1},
                              "a2a_task": {"state": "COMPLETED"}}) == "agent1_interview"


def test_route_c_branches_and_limit():
    assert g.route_c({"product_candidates": cand_ok(), "retry_counts": {}}) == "agent3_product_recalc"
    for n in (1, 2):
        assert g.route_c({"product_candidates": [], "retry_counts": {"no_product": n}}) == "agent1_interview"
    assert g.route_c({"product_candidates": [], "retry_counts": {"no_product": 3}}) == "refer_and_stop"


def cand_ok():
    return [{"bank": "銀行 A"}]


def test_route_validation_and_limit():
    ok = {"validation": {"passed": True}, "retry_counts": {}}
    assert g.route_after_validation(ok) == "compliance_review"
    bad = {"validation": {"passed": False, "return_to": "agent3_product_recalc"}}
    for n, want in ((0, "retry_router"), (1, "retry_router"), (2, "refer_and_stop")):
        assert g.route_after_validation({**bad, "retry_counts": {"validation:agent3_product_recalc": n}}) == want


def test_retry_router_counts_per_agent_and_route_back():
    s = {"validation": {"passed": False, "return_to": "agent3_product_recalc"}, "retry_counts": {"compliance": 1},
         "audit_log": [{"node": "agent3_product_recalc"}, {"node": "agent5_report"}]}
    out = g.retry_router(s)
    assert out["retry_counts"] == {"compliance": 1, "validation:agent3_product_recalc": 1}   # 各自累加
    assert g.route_retry(s) == "agent3_product_recalc"
    # 只能退回本次已執行過的節點
    assert g.route_retry({**s, "audit_log": [{"node": "agent5_report"}]}) == "refer_and_stop"


def test_route_compliance_and_limit():
    assert g.route_after_compliance({"compliance": {"passed": True}, "retry_counts": {}}) == "user_confirm"
    for n, want in ((1, "agent5_report"), (2, "agent5_report"), (3, "refer_and_stop")):
        assert g.route_after_compliance({"compliance": {"passed": False}, "retry_counts": {"compliance": n}}) == want


# ------------------------------------------------------------------ 三個案例的完整流程
QUESTIONS = 19      # 用途、月收入(2)、卡債各 4 題、信貸 4 題（不問月付）、「還有其他債務嗎」3 次、年資、遲繳(2)


def test_case1_full_flow_order():
    s = g.run_scripted(g.build_graph(), "case1")
    assert order(s) == ["consent", "intent_router", *["agent1_interview"] * QUESTIONS, "precheck",
                        "agent2_analysis", "agent3_scenario", "agent4_a2a_submit", "agent4_a2a_client",
                        "agent3_product_recalc", "agent5_report", "compliance_review", "user_confirm"]
    assert s["risk_flag"] == "green" and s["final_status"] == "confirmed"
    assert s["validation"]["passed"] and s["compliance"]["passed"]
    assert [x["max_apr_by_term"] for x in [s["scenario_result"]]] == [{"36": 0.0856, "60": 0.0519}]
    assert [(x["bank"], x["params"]["term"], x["monthly_payment"], x["total_cost"], x["verdict"])
            for x in s["product_simulations"]] == [
        ("銀行 A", 36, 13588, 494174, "有利"), ("銀行 A", 60, 8596, 520731, "需取捨"),
        ("銀行 B", 36, 13895, 505209, "有利"), ("銀行 B", 60, 8911, 539632, "需取捨")]
    assert s["assessment"]["dbr_display"] == "8.65"


def test_case2_red_flag_stops_at_first_gate():
    s = g.run_scripted(g.build_graph(), "case2")
    assert order(s) == ["consent", "intent_router", "agent1_interview", "precheck", "refer_and_stop"]     # 只問用途
    assert s["risk_flag"] == "red" and "投資" in s["route_reason"]


def test_case3_dbr_over_limit():
    s = g.run_scripted(g.build_graph(), "case3")
    assert order(s) == ["consent", "intent_router", *["agent1_interview"] * QUESTIONS, "precheck", "agent2_analysis",
                        "refer_and_stop"]
    assert s["risk_flag"] == "green" and s["assessment"]["dbr_display"] == "22.50"
    assert s["assessment"]["exception_met"] is False
    assert "22.50" in s["route_reason"]            # 原因由 agent2_analysis 寫入


KEY_FIELDS = ["consent", "intent", "risk_flag", "route_reason", "retry_counts", "user_profile", "debts", "completeness",
              "scope", "assessment", "scenario_result", "a2a_task", "product_candidates", "product_simulations",
              "report", "validation", "compliance", "final_status", "messages"]


def _audit_view(s):
    return [(e["node"], e["event"], e["result"], e["reason"], e["tools"]) for e in s["audit_log"]]


def test_step_mode_matches_normal_mode_exactly():
    normal = g.run_scripted(g.build_graph(), "case1", thread_id="n")
    plog.reset()
    graph, cfg, pauses = g.build_graph(step=True), {"configurable": {"thread_id": "s"}}, 0
    graph.invoke(g.initial_state("case1"), cfg)
    while True:                                   # 與 run_scripted 相同的腳本，但計算「節點之間的暫停」次數
        snap = graph.get_state(cfg)
        if not snap.next:
            step = snap.values
            break
        pend = [i for t in snap.tasks for i in t.interrupts]
        if pend:
            graph.invoke(Command(resume=g.script_reply("case1", pend[0].value)), cfg)
        else:
            pauses += 1
            graph.invoke(None, cfg)
    assert order(step) == order(normal) and len(order(step)) == 11 + QUESTIONS          # 完整節點順序一致
    assert _audit_view(step) == _audit_view(normal)                         # 每節點稽核摘要一致
    for k in KEY_FIELDS:
        assert step[k] == normal[k], k
    assert pauses >= 8                              # step 模式確實在節點之間停下來（不是一口氣跑完）


def test_decline_consent_goes_to_refer():
    s = g.run_scripted(g.build_graph(), "case1", overrides={"consent": "不同意"})
    assert order(s) == ["consent", "refer_and_stop"]


def test_not_unsecured_personal_loan_goes_to_refer():
    st = prefilled_state("case1")
    st["user_profile"]["loan_type"] = "secured_mortgage"
    s = g.run_scripted(g.build_graph(), "case1", state=st)
    assert order(s)[-1] == "refer_and_stop" and s["scope"] == "out_of_scope"
    assert "precheck" not in order(s)


# ------------------------------------------------------------------ A2A 規則
def _run_to_client_interrupt(graph, config):
    graph.invoke(g.initial_state("case1"), config)
    while True:
        snap = graph.get_state(config)
        pend = [i for t in snap.tasks for i in t.interrupts]
        if pend and pend[0].value["node"] == "agent4_a2a_client":
            return pend[0].value
        graph.invoke(Command(resume=g.script_reply("case1", pend[0].value)) if pend else None, config)


def test_task_sent_exactly_once_and_first_request_has_no_task_id():
    s = g.run_scripted(g.build_graph(), "case1")
    firsts = [e for e in a2a() if e["body"].get("method") == "SendMessage"
              and e["channel"] == plog.CH_MAIN and "taskId" not in e["body"]["params"]["message"]]
    assert len(firsts) == 1
    assert firsts[0]["body"]["params"]["message"]["metadata"]["skill"] == "match_loan_products"
    assert firsts[0]["body"]["params"]["configuration"]["returnImmediately"] is True
    assert s["a2a_task"]["state"] == "COMPLETED"


def test_client_writes_nothing_before_interrupt_and_replies_with_same_task():
    graph, cfg = g.build_graph(), {"configurable": {"thread_id": "x"}}
    payload = _run_to_client_interrupt(graph, cfg)
    assert "職業類別" in payload["question"]
    n = len(plog.LOG)
    assert a2a()[-1]["direction"] == "Agent 4 → 主系統"        # 暫停時最後一筆仍是 submit 寫入的 INPUT_REQUIRED
    assert task_of(a2a()[-1]["body"])["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
    graph.invoke(Command(resume="上班族"), cfg)
    assert len(plog.LOG) > n
    task = graph.get_state(cfg).values["a2a_task"]
    reply = [e for e in a2a() if e["direction"] == "主系統 → Agent 4（補件）"]
    assert len(reply) == 1
    m = reply[0]["body"]["params"]["message"]
    assert (m["taskId"], m["contextId"]) == (task["taskId"], task["contextId"])
    assert m["messageId"] != next(e for e in a2a() if "taskId" not in e["body"].get("params", {}).get("message", {"taskId": 1}))["body"]["params"]["message"]["messageId"]


def test_log_order_after_resume():
    g.run_scripted(g.build_graph(), "case1")
    tail = [e["direction"] for e in a2a()][-4:]
    assert tail == ["主系統 → Agent 4（補件）", "Agent 4 → 銀行 B（轉送補件）", "銀行 B → Agent 4", "Agent 4 → 主系統"]
    last = task_of(a2a()[-1]["body"])
    assert last["status"]["state"] == "TASK_STATE_COMPLETED" and last["artifacts"]
    assert [e["channel"] for e in a2a()[-3:-1]] == [plog.CH_INTERNAL, plog.CH_INTERNAL]


def test_log_task_states_use_full_prefix():
    g.run_scripted(g.build_graph(), "case1")
    states = [task_of(e["body"])["status"]["state"] for e in a2a() if task_of(e["body"])]
    assert states and all(s.startswith("TASK_STATE_") for s in states)
    assert "TASK_STATE_INPUT_REQUIRED" in states and "TASK_STATE_COMPLETED" in states


@pytest.mark.parametrize("text,want", [
    ("上班族", "上班族"), ("我是公司職員", "上班族"), ("自營業", "自營業"), ("我自己開店當老闆", "自營業"),
    ("學生", "其他"), ("asdfgh", "其他"), ("", "其他"), ("   ", "其他"),
    ("我不是上班族", "其他"), ("非自營業", "其他"), ("不是自營，是上班族", "其他"), ("沒有工作", "其他"), ("我沒在上班", "其他")])
def test_normalize_occupation(text, want):
    assert g.normalize_occupation(text) == want


def test_raw_occupation_text_never_enters_a2a_messages():
    secret = "我在ZZQX公司做牛馬"
    s = g.run_scripted(g.build_graph(), "case1", overrides={"agent4_a2a_client": secret})
    assert s["user_profile"]["occupation_category"] == "其他"
    dump = json.dumps(a2a(), ensure_ascii=False) + json.dumps(s["audit_log"], ensure_ascii=False)
    assert "ZZQX" not in dump
    reply = next(e for e in a2a() if e["direction"] == "主系統 → Agent 4（補件）")
    assert reply["body"]["params"]["message"]["parts"][0]["data"] == {"occupation_category": "其他"}
    fwd = next(e for e in a2a() if e["direction"].startswith("Agent 4 → 銀行 B（轉送"))
    assert fwd["body"]["params"]["message"]["parts"][0]["data"] == {"occupation_category": "其他"}


# ------------------------------------------------------------------ 因無方案返回訪談
def test_no_product_return_asks_to_adjust():
    graph, cfg = g.build_graph(), {"configurable": {"thread_id": "adj"}}
    st = prefilled_state("case1")
    st["route_reason"] = "無符合方案：沒有 36 期 APR 低於 8.56% 的產品"
    st["retry_counts"] = {"no_product": 1}
    graph.update_state(cfg, st, as_node="intent_router")
    graph.invoke(None, cfg)
    pend = [i for t in graph.get_state(cfg).tasks for i in t.interrupts][0].value
    assert pend["kind"] == "adjust" and "調整" in pend["question"] and "8.56" in pend["question"]
    graph.invoke(Command(resume="不調整"), cfg)
    assert graph.get_state(cfg).values["route_reason"] is None


# ------------------------------------------------------------------ 驗證與合規（無展示案例，以手動構造 State 測）
def _case1_state():
    return g.run_scripted(g.build_graph(), "case1")


def test_validation_detects_tampered_number_and_sets_return_to():
    s = _case1_state()
    bad = copy.deepcopy(s)
    bad["product_simulations"][0]["total_cost"] += 1
    out = g.agent5_report(bad)
    assert out["validation"]["passed"] is False
    assert out["validation"]["return_to"] == "agent3_product_recalc"
    assert out["validation"]["failures"][0]["bank"] == "銀行 A"
    # 驗證確實經過 call_mcp_tool 呼叫 amortize
    assert any(e["kind"] == "MCP" and e["tool"] == "amortize" for e in plog.LOG)


def test_compliance_fail_increments_and_loops_then_stops():
    s = _case1_state()
    s["report"] = {**s["report"], "markdown": s["report"]["markdown"] + "\n保證核貸，最划算！"}
    out = g.compliance_review(s)
    assert out["compliance"]["passed"] is False
    assert set(out["compliance"]["wording"]["hits"]) == {"保證核貸", "最划算"}
    assert out["retry_counts"]["compliance"] == 1
    s2 = {**s, **out}
    assert g.route_after_compliance(s2) == "agent5_report"
    s3 = {**s, "retry_counts": {"compliance": 3}, "compliance": {"passed": False}}
    assert g.route_after_compliance(s3) == "refer_and_stop"


def test_compliance_fails_when_disclosure_missing():
    s = _case1_state()
    s["report"] = {**s["report"], "markdown": s["report"]["markdown"].replace("免責聲明", "")}
    assert g.compliance_review(s)["compliance"]["passed"] is False


def test_disclaimer_and_report_pass_wording_check():
    s = _case1_state()
    md = s["report"]["markdown"]
    assert g.check_wording(md)["passed"] and g.check_disclosure(md)["passed"]
    assert g.ROUNDING_NOTE in md and "示範資料" in md
    assert "保證核貸" not in md and "最划算" not in md


def test_tradeoff_text_follows_actual_direction():
    down_up = {"bank": "X", "params": {"term": 60}, "monthly_diff": -7738, "total_diff": 3854}
    up_down = {"bank": "X", "params": {"term": 12}, "monthly_diff": 5000, "total_diff": -9000}
    assert "月付降低約 7,738 元，但總成本增加約 3,854 元" in g._tradeoff_note(down_up)
    assert "月付增加約 5,000 元，但總成本降低約 9,000 元" in g._tradeoff_note(up_down)


# ------------------------------------------------------------------ 稽核與 MCP
def test_audit_log_one_entry_per_node_no_raw_numbers():
    s = _case1_state()
    text = json.dumps(s["audit_log"], ensure_ascii=False)
    for raw in ("52000", "120000", "450000", "516877", "13588", "494174"):
        assert raw not in text
    assert len(s["audit_log"]) == 11 + QUESTIONS
    versions = {t["calc_version"] for e in s["audit_log"] for t in e["tools"] if t["calc_version"]}
    assert versions == {g.calc.CALC_VERSION}


def test_report_numbers_come_from_calc_not_template():
    tpl = (g.FIXTURES / "report_template.md").read_text(encoding="utf-8")
    assert not any(x in tpl for x in ("516,877", "494,174", "8.56"))
    s = _case1_state()
    assert "516,877" in s["report"]["markdown"] and "494,174" in s["report"]["markdown"]


def test_mcp_log_is_tools_call_jsonrpc_with_calc_version():
    _case1_state()
    mcp = [e for e in plog.LOG if e["kind"] == "MCP" and e["server"] == "loan-calc-server"]
    assert mcp
    for e in mcp:
        assert e["request"]["method"] == "tools/call" and e["request"]["jsonrpc"] == "2.0"
        assert e["response"]["result"]["structuredContent"]["calc_version"] == g.calc.CALC_VERSION


# ------------------------------------------------------------------ 報告註記與最小版財務分析報告
def test_report_notes_rounding_and_difference():
    md = _case1_state()["report"]["markdown"]
    assert g.ROUNDING_NOTE in md
    assert "差額以未捨入值計算後四捨五入，與表列金額相減可能差 1 元。" in md


def _complete_state(**profile):
    st = prefilled_state("case1")
    st["user_profile"].update(**profile)
    return st


def test_non_integration_purpose_reaches_user_confirm_with_analysis_report():
    st = _complete_state(purpose="生活週轉")          # DBR 8.65 < 22，用途非整合／轉貸 → 判斷點 B 導向 agent5_report
    s = g.run_scripted(g.build_graph(), "case1", state=st)
    assert order(s) == ["consent", "intent_router", "agent1_interview", "precheck", "agent2_analysis",
                        "agent5_report", "compliance_review", "user_confirm"]
    assert s["final_status"] == "confirmed" and s["validation"]["passed"] and s["compliance"]["passed"]
    md = s["report"]["markdown"]
    assert s["report"]["type"] == "analysis" and "不提供方案比較" in md and "用途非整合／轉貸" in md
    for must in ("16,334", "516,877", "8.65", "中", "免責聲明"):
        assert must in md
    assert "銀行 A" not in md and "agent3_scenario" not in order(s) and "agent4_a2a_submit" not in order(s)


def test_no_existing_debts_reaches_user_confirm_with_analysis_report():
    st = _complete_state()
    st["debts"] = []                                   # 無現有債務
    s = g.run_scripted(g.build_graph(), "case1", state=st)
    assert order(s)[-3:] == ["agent5_report", "compliance_review", "user_confirm"]
    assert "agent3_scenario" not in order(s)
    assert "無現有無擔保債務" in s["report"]["markdown"] and "不提供方案比較" in s["report"]["markdown"]


# ------------------------------------------------------------------ 迴圈上限：以 monkeypatch 製造失敗，整張圖跑
def _count(s, node):
    return order(s).count(node)


def test_validation_loop_returns_at_most_twice_then_refer(monkeypatch):
    original = g.NODES["agent3_product_recalc"]

    def tampered(state):                      # 每次重算都給出與 amortize 不一致的總成本
        out = original(state)
        sims = copy.deepcopy(out["product_simulations"])
        sims[0]["total_cost"] += 1
        return {**out, "product_simulations": sims}

    monkeypatch.setitem(g.NODES, "agent3_product_recalc", tampered)
    s = g.run_scripted(g.build_graph(), "case1")
    assert _count(s, "agent3_product_recalc") == 3 and _count(s, "agent5_report") == 3
    assert _count(s, "retry_router") == 2                                  # 退回最多 2 次
    assert s["retry_counts"]["validation:agent3_product_recalc"] == 2
    assert order(s)[-1] == "refer_and_stop" and "compliance_review" not in order(s)
    assert s["final_status"] == "stopped" and "驗證未通過" in s["route_reason"]


def test_compliance_loop_returns_at_most_twice_then_refer(monkeypatch):
    monkeypatch.setattr(g, "WORDING_BLACKLIST", ["維持現況"])               # 報告必含此詞 → 每次審核都不通過
    s = g.run_scripted(g.build_graph(), "case1")
    assert _count(s, "compliance_review") == 3 and _count(s, "agent5_report") == 3   # 退回 2 次，第 3 次失敗即停
    assert s["retry_counts"]["compliance"] == 3
    assert order(s)[-1] == "refer_and_stop" and "user_confirm" not in order(s)
    assert "合規審核未通過" in s["route_reason"]


def test_no_product_loop_returns_at_most_twice_then_refer(monkeypatch):
    fx = g._a2a_fixture()
    fx["after_resume"][-1]["body"]["result"]["task"]["artifacts"][0]["parts"][0]["data"]["product_candidates"] = []
    monkeypatch.setattr(g, "_a2a_fixture", lambda: copy.deepcopy(fx))
    s = g.run_scripted(g.build_graph(), "case1")
    assert _count(s, "agent4_a2a_client") == 3                              # 無方案 3 次
    assert _count(s, "agent1_interview") == QUESTIONS + 2                   # 起始訪談 + 返回 2 次
    assert s["retry_counts"]["no_product"] == 3
    assert order(s)[-1] == "refer_and_stop" and "agent3_product_recalc" not in order(s)
    assert s["route_reason"].startswith(g.NO_PRODUCT_PREFIX)


# ------------------------------------------------------------------ 輸入驗證：不合格不寫入並重問；任何輸入都不得讓程式中斷
OK = True


@pytest.mark.parametrize("key,text,expect", [
    ("debts.2.term", "36", (OK, 36)), ("debts.2.term", " 36期 ", (OK, 36)), ("debts.2.term", "1", (OK, 1)),
    ("debts.2.term", "360", (OK, 360)),
    ("debts.2.term", "0", (False, None)), ("debts.2.term", "361", (False, None)), ("debts.2.term", "-12", (False, None)),
    ("debts.2.term", "36.5", (False, None)), ("debts.2.term", "三十六", (False, None)), ("debts.2.term", "", (False, None)),
    ("employment_years", "4", (OK, 4)), ("employment_years", "4.5年", (OK, 4.5)), ("employment_years", "0", (OK, 0)),
    ("employment_years", "50", (OK, 50)),
    ("employment_years", "51", (False, None)), ("employment_years", "-3", (False, None)),
    ("employment_years", "三年", (False, None)), ("employment_years", "asdf", (False, None)),
    ("employment_years", "   ", (False, None)),
    ("monthly_income", "52000", (OK, 52000)), ("monthly_income", "52,000 元", (OK, 52000)),
    ("monthly_income", "0", (False, None)), ("monthly_income", "-5", (False, None)), ("monthly_income", "abc", (False, None)),
    ("debts.0.apr", "15", (OK, "0.15")), ("debts.0.apr", "15%", (OK, "0.15")), ("debts.0.apr", "0", (OK, "0")),
    ("debts.0.apr", "100", (OK, "1")), ("debts.0.apr", "1", (OK, "0.01")),       # 一律視為百分比：1 = 1%
    ("debts.0.apr", "100.1", (False, None)), ("debts.0.apr", "-1", (False, None)), ("debts.0.apr", "十五", (False, None)),
    ("debts.0.type", "卡債", (OK, "card")), ("debts.0.type", "沒有債務", (OK, None)), ("debts.1.type", "信貸", (OK, "loan")),
    ("debts.1.type", "沒有債務", (False, None)), ("debts.0.type", "房貸", (False, None)),
    ("debts_more", "有", (OK, True)), ("debts_more", "沒有", (OK, False)), ("debts_more", "沒有了啦", (False, None)),
    ("purpose", "買車", (False, None)), ("purpose", "債務整合", (OK, "債務整合")), ("purpose", "", (False, None)), ("purpose", "   ", (False, None)),
    ("late_payment_12m", "無", (OK, False)), ("late_payment_12m", "沒有", (OK, False)),
    ("late_payment_12m", "有", (OK, True)), ("late_payment_12m", "是", (OK, True)),
    ("late_payment_12m", "也許", (False, None)), ("late_payment_12m", "", (False, None)),
    ("late_payment_12m", "asdf", (False, None)), ("late_payment_12m", "不知道有沒有", (False, None)),
])
def test_parse_answer(key, text, expect):
    ok, value = g._parse_answer(key, text)
    assert ok == expect[0]
    if ok:
        assert value == expect[1]
    else:
        assert value == g._FORMAT[key.split(".")[-1]]      # 回傳正確格式說明


@pytest.mark.parametrize("text", [None, "", " ", "\n", "\x00", "😀", "１２", "1e5", "nan", "inf", "-inf", "0x10", "9" * 5000,
                                  "1." + "0" * 5000, "NaN%", "１５％", "--", "%", ".", "1/0", "';DROP", 12, 3.5, [], {}])
@pytest.mark.parametrize("key", ["debts.2.term", "debts.0.apr", "debts.0.principal", "monthly_income", "employment_years",
                                 "purpose", "late_payment_12m"])
def test_parse_answer_never_raises(key, text):
    ok, _ = g._parse_answer(key, text)
    assert ok in (True, False)


def run_with(case, state, replies):
    """replies：{欄位或節點: [依序的回覆]}；用完或沒指定就用腳本回覆。回傳 (最終 State, 追問過的 (欄位, 回覆) 序列)。"""
    graph, cfg, seen = g.build_graph(), {"configurable": {"thread_id": "rw"}}, []
    replies = {k: list(v) for k, v in replies.items()}
    graph.invoke(state, cfg)
    while True:
        snap = graph.get_state(cfg)
        if not snap.next:
            return snap.values, seen
        pend = [i for t in snap.tasks for i in t.interrupts]
        if not pend:
            graph.invoke(None, cfg)
            continue
        v = pend[0].value
        k = v.get("field") or v["node"]
        reply = replies[k].pop(0) if replies.get(k) else g.script_reply(case, v)
        seen.append((k, reply))
        graph.invoke(Command(resume=reply), cfg)


def test_bad_answers_are_not_written_and_same_field_is_asked_again():
    bad = ["", "三年", "asdf", "-3", "51", "😀", "9" * 100]
    s, seen = run_with("case1", g.initial_state("case1"), {"employment_years": bad + ["4"]})
    years = [r for k, r in seen if k == "employment_years"]
    assert years == bad + ["4"]                                   # 每次都重問同一欄位，直到合法
    assert s["user_profile"]["employment_years"] == 4
    assert s["final_status"] == "confirmed"
    rejects = [m for m in s["messages"] if m["text"].startswith("輸入無法解析，未寫入。正確格式：0–50")]
    assert len(rejects) == len(bad)
    assert sum("未寫入並重問" in e["reason"] for e in s["audit_log"]) == len(bad)


def test_questions_state_the_expected_format():
    qs = {k: q for k, q in g._missing({}, [{"name": "信貸 C", "type": "loan"}, {"name": "卡債 A", "type": "card"}])}
    assert "1–360 的整數" in qs["debts.0.term"] and "百分比" in qs["debts.0.apr"]
    assert "0–50" in qs["employment_years"] and "「有」或「無」" in qs["late_payment_12m"]
    assert "大於 0" in qs["monthly_income"] and "債務整合／轉貸／生活週轉／投資" in qs["purpose"]


def test_term_bad_answers_then_valid_and_zero_apr_flow_completes():
    st = prefilled_state("case1")
    del st["debts"][2]["apr"]                                     # 信貸 C 利率缺漏，使用者回答 0%
    s, seen = run_with("case1", st, {"debts.2.term": ["0", "361", "三十六期", "36.5", "36"],
                                     "debts.2.apr": ["abc", "101", "0%"]})
    assert s["debts"][2]["term"] == 36 and s["debts"][2]["apr"] == "0"
    assert s["final_status"] == "confirmed" and s["validation"]["passed"]     # 利率 0 時整條流程不出錯


def test_income_zero_never_reaches_dbr_division():
    st = prefilled_state("case1")
    del st["user_profile"]["monthly_income"]
    s, seen = run_with("case1", st, {"monthly_income": ["0", "-1", "abc", "52000"]})
    assert s["user_profile"]["monthly_income"] == 52000 and s["assessment"]["dbr_display"] == "8.65"


def test_late_payment_only_accepts_clear_yes_no():
    st = prefilled_state("case1")
    del st["user_profile"]["late_payment_12m"]
    s, seen = run_with("case1", st, {"late_payment_12m": ["也許", "", "有", ]})
    assert [r for k, r in seen if k == "late_payment_12m"] == ["也許", "", "有"]
    assert s["user_profile"]["late_payment_12m"] is True


def test_empty_purpose_not_accepted():
    st = prefilled_state("case1")
    del st["user_profile"]["purpose"]
    s, seen = run_with("case1", st, {"purpose": ["", "  ", "債務整合"]})
    assert s["user_profile"]["purpose"] == "債務整合"


# ------------------------------------------------------------------ 同意與確認：完整字串白名單，不用「包含」
@pytest.mark.parametrize("reply,ok,save", [
    ("同意，不保存偏好", True, False), ("同意，保存偏好", True, True), ("同意", True, False), ("  同意  ", True, False),
    ("不同意", False, False), ("不同意，不保存偏好", False, False), ("我同意", False, False),
    ("同意處理資料", False, False), ("不要", False, False), ("", False, False), ("   ", False, False),
    ("asdf", False, False), ("😀", False, False), ("同意同意", False, False)])
def test_consent_whitelist(reply, ok, save):
    s = g.run_scripted(g.build_graph(), "case2", overrides={"consent": reply})
    assert s["consent"] == {"processing": ok, "save_preferences": save}
    assert order(s)[1] == ("intent_router" if ok else "refer_and_stop")


@pytest.mark.parametrize("reply,status", [
    ("確認", "confirmed"), ("確定", "confirmed"), (" 確認 ", "confirmed"),
    ("不確認", "not_confirmed"), ("不要", "not_confirmed"), ("不確定", "not_confirmed"), ("確認嗎", "not_confirmed"),
    ("", "not_confirmed"), ("   ", "not_confirmed"), ("asdf", "not_confirmed"), ("😀", "not_confirmed")])
def test_user_confirm_whitelist(reply, status):
    s = g.run_scripted(g.build_graph(), "case1", overrides={"user_confirm": reply})
    assert s["final_status"] == status and order(s)[-1] == "user_confirm"        # 未確認也在此結束
    assert s["audit_log"][-1]["result"] == f"final_status={status}"
    if status == "not_confirmed":
        assert "不標示為已交付" in s["messages"][-1]["text"]


# ------------------------------------------------------------------ 卡債月付必須高於每月利息（餘額、利率、月付的填答順序都要擋）
def test_payment_problem_boundary():
    d = {"principal": 120000, "apr": "0.15"}                        # 每月利息 1,500
    assert g._payment_problem({**d, "monthly_payment": 1500}) is not None      # 等於利息：還不完
    assert g._payment_problem({**d, "monthly_payment": 1499.99}) is not None
    assert g._payment_problem({**d, "monthly_payment": 1500.01}) is None
    assert g._payment_problem({"principal": 1, "monthly_payment": 1}) is None  # 資料還不齊時不檢查
    assert "1,500.00" in g._payment_problem({**d, "monthly_payment": 1000})


def test_unpayable_card_payment_is_rejected_and_asked_again():
    st = prefilled_state("case1")
    del st["debts"][0]["monthly_payment"]
    s, seen = run_with("case1", st, {"debts.0.monthly_payment": ["1500", "1000", "5000"]})
    assert [r for k, r in seen if k == "debts.0.monthly_payment"] == ["1500", "1000", "5000"]
    assert s["debts"][0]["monthly_payment"] == 5000 and s["final_status"] == "confirmed"
    assert sum("每月繳款需高於每月利息" in m["text"] for m in s["messages"]) == 2


def test_payment_check_when_payment_is_known_and_principal_apr_answered_later():
    st = prefilled_state("case1")
    del st["debts"][0]["principal"], st["debts"][0]["apr"]
    st["debts"][0]["monthly_payment"] = 1500
    s, seen = run_with("case1", st, {"debts.0.principal": ["120000"], "debts.0.apr": ["15", "15%", "10"]})
    assert [r for k, r in seen if k == "debts.0.apr"] == ["15", "15%", "10"]    # 15% 使每月利息 = 月付 → 擋下
    assert s["debts"][0]["apr"] == "0.1" and s["final_status"] == "confirmed"
    st = prefilled_state("case1")
    del st["debts"][0]["principal"]
    st["debts"][0]["monthly_payment"] = 1500
    s, seen = run_with("case1", st, {"debts.0.principal": ["120000", "100000"]})
    assert s["debts"][0]["principal"] == 100000


def test_payment_question_states_the_rule():
    q = dict(g._missing({}, [{"name": "卡債 A", "type": "card"}]))
    assert "高於每月利息" in q["debts.0.monthly_payment"]


# ------------------------------------------------------------------ A2A 日誌格式：每個 channel 內一個請求 id 最多一筆回應；快照不是 JSON-RPC
SNAPSHOT_NOTE = "任務狀態快照（模擬，省略實際取得更新的方式，非 JSON-RPC 回應）"


def test_one_response_per_request_id_within_each_channel():
    g.run_scripted(g.build_graph(), "case1")
    for ch in (plog.CH_MAIN, plog.CH_INTERNAL):
        bodies = [e["body"] for e in a2a() if e["channel"] == ch]
        req = [b["id"] for b in bodies if "method" in b]
        resp = [b["id"] for b in bodies if "result" in b]
        assert len(req) == len(set(req)) and len(resp) == len(set(resp))     # 一個 id 最多一筆回應
        assert set(resp) <= set(req)                                         # 每筆回應都對得到請求


def test_status_snapshots_are_not_json_rpc_responses():
    g.run_scripted(g.build_graph(), "case1")
    snaps = [e for e in a2a() if e["note"] == SNAPSHOT_NOTE]
    assert [task_of(e["body"])["status"]["state"] for e in snaps] == ["TASK_STATE_WORKING", "TASK_STATE_INPUT_REQUIRED"]
    for e in snaps:
        assert list(e["body"]) == ["task"]                                   # 不含 jsonrpc／id
    first = next(e for e in a2a() if e["direction"] == "Agent 4 → 主系統")
    assert task_of(first["body"])["status"]["state"] == "TASK_STATE_SUBMITTED" and first["body"]["id"] == 1
    iq = task_of(snaps[-1]["body"])["status"]["message"]
    assert iq["role"] == "ROLE_AGENT" and "職業類別" in iq["parts"][0]["text"]


def test_main_channel_ids_pair_submit_and_resume():
    g.run_scripted(g.build_graph(), "case1")
    main = [e["body"] for e in a2a() if e["channel"] == plog.CH_MAIN]
    assert [(b["id"], "method" in b) for b in main if "id" in b] == [(1, True), (1, False), (2, True), (2, False)]


# ------------------------------------------------------------------ 階段 3：log 格式、級距、報告數字來源
def test_mcp_log_format_is_final():
    g.run_scripted(g.build_graph(), "case1")
    mcp = [e for e in plog.LOG if e["kind"] == "MCP"]
    assert [e["request"]["id"] for e in mcp] == list(range(1, len(mcp) + 1))
    for e in mcp:
        assert e["request"]["jsonrpc"] == e["response"]["jsonrpc"] == "2.0"
        assert e["request"]["id"] == e["response"]["id"] and e["request"]["method"] == "tools/call"
        assert e["request"]["params"]["name"] == e["tool"]
        res = e["response"]["result"]
        assert res["isError"] is False and json.loads(res["content"][0]["text"]) == res["structuredContent"]
        if e["server"] == "loan-calc-server":
            assert res["structuredContent"]["calc_version"] == g.calc.CALC_VERSION


def _walk_keys(o):
    if isinstance(o, dict):
        for k, v in o.items():
            yield k
            yield from _walk_keys(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk_keys(v)


def _find(o, key):
    if isinstance(o, dict):
        for k, v in o.items():
            if k == key:
                yield v
            yield from _find(v, key)
    elif isinstance(o, list):
        for v in o:
            yield from _find(v, key)


def test_a2a_messages_carry_only_bands():
    s = g.run_scripted(g.build_graph(), "case1")
    bodies = [e["body"] for e in a2a()]
    forbidden = {"monthly_income", "income", "employment_years", "debts", "principal", "customer_name", "user_name", "id_number", "purpose",
                 "user_profile", "assessment", "dbr", "姓名", "身分證"}
    assert not forbidden & set(_walk_keys(bodies))
    bands = [b for b in _find(bodies, "profile_band")]
    assert len(bands) == 3                                          # 主系統→Agent 4，Agent 4→銀行 A、B
    for b in bands:
        assert set(b) == {"income_band", "dbr_band", "employment_years_band", "late_payment_12m"}
        assert b == {"income_band": "40k-60k", "dbr_band": "5-10x", "employment_years_band": "3-5y", "late_payment_12m": False}
    dump = json.dumps(bodies, ensure_ascii=False)
    for raw in ("52000", "8.65", "120000", "80000", "250000", "16334", "516877"):
        assert raw not in dump
    first_resume = next(i for i, e in enumerate(a2a()) if e["direction"] == "主系統 → Agent 4（補件）")
    assert "occupation_category" not in json.dumps(bodies[:first_resume])      # 補件前不含職業類別


def test_report_numbers_follow_calc_when_inputs_change():
    st = prefilled_state("case1")
    st["debts"][0]["monthly_payment"] = 6000                      # 改變輸入 → 維持現況與所有比較數字都該跟著變
    s = g.run_scripted(g.build_graph(), "case1", state=st)
    md = s["report"]["markdown"]
    debts = g._calc_debts(s["debts"])                              # 追問補齊後的完整債務
    base = g.calc.current_status(debts)
    assert f"{base['monthly_payment']:,}" in md and f"{base['total_cost']:,}" in md
    assert "16,334" not in md and "516,877" not in md
    for sim in s["product_simulations"]:
        v = g.calc.compare_verdict(**sim["params"], debts=debts)
        assert (sim["verdict"], sim["total_diff"]) == (v["verdict"], v["total_diff"])
        assert f"{sim['total_cost']:,}" in md


def test_all_report_types_pass_compliance_checks():
    for st in (None, _complete_state(purpose="生活週轉")):
        s = g.run_scripted(g.build_graph(), "case1", state=st)
        md = s["report"]["markdown"]
        assert g.check_wording(md)["passed"] and g.check_disclosure(md)["passed"]
        assert s["compliance"]["passed"]


def test_report_source_urls_are_standalone_links_and_headings_are_small():
    md = _case1_state()["report"]["markdown"]
    for bank in ("a", "b"):
        url = f"https://bank-{bank}.example.com/personal-loan"
        assert f"[{url}]({url})，查詢日" in md                       # 網址是獨立連結，後面的全形逗號不會被吃進去
    assert md.startswith("### ") and "\n# " not in md and "\n## " not in md      # 標題降階
    assert "#### 免責聲明" in md and g.check_disclosure(md)["passed"]
    tpl = (g.FIXTURES / "report_template.md").read_text(encoding="utf-8")
    assert "\n# " not in tpl and "\n## " not in tpl and not tpl.startswith("# ")


# ---------------------------------------------------------------- 初篩排除段落、介面微調
def test_report_lists_screened_out_banks_from_a2a_task():
    s = _case1_state()
    md = s["report"]["markdown"]
    ex = s["a2a_task"]["excluded"][0]
    assert "#### 初篩排除" in md and "示範資料" in md.split("#### 初篩排除")[1].split("####")[0]
    seg = md.split("#### 初篩排除")[1].split("####")[0]
    assert ex["bank"] in seg and "9.5%" in seg and ex["confidence"] in seg and ex["reason"] in seg
    tpl = (g.FIXTURES / "report_template.md").read_text(encoding="utf-8")
    assert ex["bank"] not in tpl and ex["reason"] not in tpl           # 內容來自 a2a_task，不寫死在模板
    assert s["validation"]["passed"] and s["compliance"]["passed"]     # 新段落不影響驗證與合規


def test_report_has_no_screened_out_section_when_nothing_excluded():
    s = _case1_state()
    s["a2a_task"] = {**s["a2a_task"], "excluded": []}
    md = g._build_report(s)["markdown"]
    assert "初篩排除" not in md and g.check_disclosure(md)["passed"] and g.check_wording(md)["passed"]


def _drive_app(case):
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file(str(g.FIXTURES.parent / "app.py"), default_timeout=120).run()
    if case != "case1":
        at.selectbox[0].select(case).run()
    btn = lambda label: next(b for b in at.button if b.label.startswith(label))
    for _ in range(200):
        w = [x for x in at.warning if "等待使用者輸入" in x.value]
        if w:
            node = w[0].value.split("`")[1]
            label = {"consent": "同意，不保存偏好", "agent4_a2a_client": "上班族", "user_confirm": "確認"}.get(node, "使用腳本回覆")
            btn(label).click().run()
        elif btn("下一步").disabled:
            break
        else:
            btn("下一步").click().run()
    return at


def test_app_demo_data_warning_only_when_a_report_exists():
    stopped = _drive_app("case3")                 # 判斷點 B 停止，沒有報告
    assert not any("示範資料" in w.value and "並非真實銀行利率" in w.value for w in stopped.warning)
    assert any("流程已停止" in e.value for e in stopped.error)
    full = _drive_app("case1")
    assert any("並非真實銀行利率" in w.value for w in full.warning)


def test_app_titles_and_small_start_end_nodes():
    at = _drive_app("case3")
    assert "State" in [h.value for h in at.subheader] and "State／audit_log" not in [h.value for h in at.subheader]
    dot = at.get("graphviz_chart")[0].proto.spec
    for label in ("START", "END"):
        line = next(l for l in dot.splitlines() if f'label="{label}"' in l)
        assert "fixedsize=true" in line and "width=0.4" in line


# ---------------------------------------------------------------- 兩個頁面（app.py 與 pages/user_interface.py）
APP_FILE = str(g.FIXTURES.parent / "app.py")
UI_PAGE = "pages/user_interface.py"


def _app():
    from streamlit.testing.v1 import AppTest
    return AppTest.from_file(APP_FILE, default_timeout=120).run()


def _btn(at, label):
    return next(b for b in at.button if b.label.startswith(label))


def _ui_state(at):
    s = at.session_state
    snap = s["graph"].get_state({"configurable": {"thread_id": s["thread_id"]}})
    pending = [i.value for t in snap.tasks for i in t.interrupts]
    return snap, (pending[0] if pending else None)


def _walk_ui_page(at):
    """只用使用者介面頁上的元件走完流程；回傳曾經等待回覆的節點。"""
    asked = []
    for _ in range(200):
        assert not at.exception, [e.value for e in at.exception]
        assert not at.title                                    # 沒有把主頁畫面帶進來
        snap, pending = _ui_state(at)
        if pending:
            asked.append(pending["node"])
            assert _btn(at, "下一步").disabled
            before = len(snap.values.get("audit_log", []))
            label = {"consent": "同意，不保存偏好", "agent4_a2a_client": "上班族", "user_confirm": "確認"}.get(pending["node"], "使用腳本回覆")
            _btn(at, label).click().run()
            assert len(_ui_state(at)[0].values.get("audit_log", [])) <= before + 1     # 逐步模式：最多前進一個節點
            continue
        step = next(b for b in at.button if b.label in ("開始", "下一步"))
        if step.disabled:
            return asked
        step.click().run()
    raise AssertionError("未走完")


def test_ui_page_loads_directly_and_from_main_page():
    from streamlit.testing.v1 import AppTest
    direct = AppTest.from_file(str(g.FIXTURES.parent / UI_PAGE), default_timeout=120).run()
    switched = _app().switch_page(UI_PAGE).run()
    for at in (direct, switched):
        assert not at.exception and not at.title
        assert [s.value for s in at.subheader] == ["對話區"]
        assert _btn(at, "開始") and _btn(at, "重新開始")
    main = _app()
    assert not main.exception and len(main.title) == 1


def test_switching_while_waiting_for_reply_does_not_crash():
    at = _app()
    _btn(at, "下一步").click().run()                            # 停在 consent interrupt
    at.switch_page(UI_PAGE).run()
    assert not at.exception and len([b for b in at.button if b.label == "不同意"]) == 1


def test_presenter_tools_are_collapsed_on_ui_page():
    at = _app().switch_page(UI_PAGE).run()
    _btn(at, "開始").click().run()
    box = next(e for e in at.expander if e.label == "簡報者工具")
    assert not box.proto.expanded
    assert [b.label[:6] for b in box.button] == ["使用腳本回覆"]


def test_ui_page_walks_case1_and_state_is_shared_with_main_page():
    at = _app().switch_page(UI_PAGE).run()
    asked = _walk_ui_page(at)
    assert "agent4_a2a_client" in asked and asked[-1] == "user_confirm"
    snap, _ = _ui_state(at)
    assert snap.values["final_status"] == "confirmed"
    thread, texts = at.session_state["thread_id"], [m["text"] for m in snap.values["messages"]]
    at.switch_page("app.py").run()
    assert not at.exception and at.session_state["thread_id"] == thread
    assert [m["text"] for m in _ui_state(at)[0].values["messages"]] == texts
    assert any("流程已結束" in s.value for s in at.success)
    assert set(texts) <= {m.value for c in at.chat_message for m in c.markdown}


def test_ui_page_walks_case3_and_case_selection_survives_page_switches():
    at = _app()
    at.selectbox[0].select("case3").run()
    assert at.selectbox[0].key != "case_key"                    # 元件 key 在換頁時會被清掉，case_key 不可兼用
    at.switch_page(UI_PAGE).run()
    at.run()                                                    # 多 rerun 一次：下拉選單不在本頁，選擇仍須保留
    _walk_ui_page(at)
    snap, _ = _ui_state(at)
    assert snap.values["final_status"] == "stopped" and "DBR" in snap.values["route_reason"]
    at.switch_page("app.py").run()
    assert at.selectbox[0].value == "case3" and at.session_state["case_key"] == "case3"
    assert any("流程已停止" in e.value for e in at.error)
    at.switch_page(UI_PAGE).run()
    _btn(at, "重新開始").click().run()
    at.switch_page("app.py").run()
    assert at.selectbox[0].value == "case3" and any("尚未開始" in i.value for i in at.info)


# ---------------------------------------------------------------- 逐欄位訪談
def test_initial_state_has_only_system_parameters():
    s = g.initial_state("case1")
    assert set(s["user_profile"]) == set(g.SYSTEM_PROFILE_KEYS) and s["debts"] == []
    assert set(g.PURPOSES) >= g.INTEGRATION_PURPOSES | g.RED_PURPOSES      # 按鈕選項與前置檢查比對字串一致


@pytest.mark.parametrize("case", ["case1", "case3"])       # 案例 2 回答用途後即結束訪談，另有專屬測試
def test_interview_path_gives_same_results_as_prefilled_data(case):
    full = g.run_scripted(g.build_graph(), case, state=prefilled_state(case), thread_id="p")
    pre_log = [(e.get("tool"), e.get("response", {}).get("result"), e.get("direction")) for e in plog.LOG]
    plog.reset()
    asked = g.run_scripted(g.build_graph(), case, thread_id="i")
    assert [(e.get("tool"), e.get("response", {}).get("result"), e.get("direction")) for e in plog.LOG] == pre_log
    for k in KEY_FIELDS:
        if k in ("messages", "user_profile", "a2a_task"):
            continue
        assert asked.get(k) == full.get(k), k
    assert asked["debts"] == g.CASES[case]["debts"]                        # 名稱、類型、數值皆相同
    assert {k: v for k, v in asked["user_profile"].items() if k != "debts_complete"} == \
        {k: v for k, v in full["user_profile"].items() if k not in ("debts_complete", "goal")}
    assert (asked.get("a2a_task") or {}).get("excluded") == (full.get("a2a_task") or {}).get("excluded")


def test_interview_asks_one_field_at_a_time_in_order():
    s, seen = run_with("case1", g.initial_state("case1"), {})
    fields = [k for k, _ in seen if k not in ("consent", "agent4_a2a_client", "user_confirm")]
    card = lambda i: [f"debts.{i}.type", f"debts.{i}.principal", f"debts.{i}.apr", f"debts.{i}.monthly_payment"]
    assert fields == ["purpose", "monthly_income", *card(0), "debts_more", *card(1), "debts_more",
                      "debts.2.type", "debts.2.principal", "debts.2.apr", "debts.2.term", "debts_more",
                      "employment_years", "late_payment_12m"]
    assert len(fields) == QUESTIONS and "debts.2.monthly_payment" not in fields
    values = [float(e["result"].split("completeness=")[1].split(",")[0]) for e in s["audit_log"]
              if e["node"] == "agent1_interview"]
    assert values[-1] == 1 and all(v < 1 for v in values[:-1])


def test_each_interview_answer_is_in_chat_and_audit_without_raw_values():
    s, seen = run_with("case1", g.initial_state("case1"), {})
    replies = [m["text"] for m in s["messages"] if m["role"] == "user"]
    for _, reply in seen:
        assert str(reply) in replies
    audit = [e for e in s["audit_log"] if e["node"] == "agent1_interview"]
    for (field, _), e in zip(seen[1:], audit):
        assert field in e["reason"]
    text = json.dumps(s["audit_log"], ensure_ascii=False)
    assert not any(raw in text for raw in ("52000", "120000", "250000", "5000"))


def test_no_debt_answer_goes_to_analysis_report():
    s, _ = run_with("case1", g.initial_state("case1"), {"debts.0.type": ["沒有債務"]})
    assert s["debts"] == [] and s["user_profile"]["requested_amount"] == 0
    assert s["report"]["type"] == "analysis" and "無現有無擔保債務" in s["report"]["markdown"]
    assert s["final_status"] == "confirmed" and "agent4_a2a_submit" not in order(s)


def test_more_debts_than_the_case_has_no_script_answer_and_still_works():
    replies = {"debts_more": ["有", "有", "有", "沒有"], "debts.3.type": ["卡債"], "debts.3.principal": ["10000"],
               "debts.3.apr": ["10"], "debts.3.monthly_payment": ["1000"]}
    s, seen = run_with("case1", g.initial_state("case1"), replies)
    assert [d["name"] for d in s["debts"]] == ["卡債 A", "卡債 B", "信貸 C", "卡債 D"]
    assert s["user_profile"]["requested_amount"] == 460000 and s["final_status"] == "confirmed"
    for field in ("debts.3.principal", "debts.3.term"):
        assert g.script_reply("case1", {"node": "agent1_interview", "kind": "field", "field": field}) is None


@pytest.mark.parametrize("field,bad", [("purpose", "買房"), ("debts.0.type", "房貸"), ("debts_more", "也許"),
                                       ("late_payment_12m", "不知道")])
def test_button_fields_reject_values_outside_the_options(field, bad):
    good = g.script_reply("case1", {"node": "agent1_interview", "kind": "choice", "field": field, "debt_count": 1})
    s, seen = run_with("case1", g.initial_state("case1"), {field: [bad, good]})
    assert [r for k, r in seen if k == field][:2] == [bad, good]
    assert s["final_status"] == "confirmed" and any("未寫入" in m["text"] for m in s["messages"])


def test_app_reply_advances_to_next_question_only_inside_the_interview():
    at = _app()
    _btn(at, "下一步").click().run()
    _btn(at, "同意，不保存偏好").click().run()
    assert _ui_state(at)[0].next == ("intent_router",)            # consent 之後不自動前進
    _btn(at, "下一步").click().run()
    _btn(at, "下一步").click().run()
    assert _ui_state(at)[1]["field"] == "purpose"
    _btn(at, "債務整合").click().run()
    assert _ui_state(at)[1]["field"] == "monthly_income"          # 不必再按「下一步」


@pytest.mark.parametrize("page", ["app.py", UI_PAGE])
def test_complete_interview_button_stops_after_the_interview(page):
    at = _app()
    if page == UI_PAGE:
        at.switch_page(UI_PAGE).run()
    step = lambda: next(b for b in at.button if b.label in ("開始", "下一步"))
    step().click().run()
    _btn(at, "同意，不保存偏好").click().run()
    step().click().run()
    step().click().run()
    _btn(at, "債務整合").click().run()                            # 先手動答一題，再代填其餘
    _btn(at, "用腳本完成訪談").click().run()
    snap, pending = _ui_state(at)
    assert not at.exception and pending is None and snap.next == ("precheck",)
    nodes = [e["node"] for e in snap.values["audit_log"]]
    assert nodes == ["consent", "intent_router", *["agent1_interview"] * QUESTIONS]      # 沒有連後續節點一起跑
    assert len([m for m in snap.values["messages"] if m["role"] == "user"]) == 1 + QUESTIONS
    assert not any(b.label == "用腳本完成訪談" for b in at.button)


# ---------------------------------------------------------------- 紅旗用途：訪談提早結束
def test_red_purpose_ends_interview_after_the_first_answer():
    s, seen = run_with("case2", g.initial_state("case2"), {})
    assert [k for k, _ in seen] == ["consent", "purpose"]
    assert order(s) == ["consent", "intent_router", "agent1_interview", "precheck", "refer_and_stop"]
    assert s["risk_flag"] == "red" and s["final_status"] == "stopped" and "投資" in s["route_reason"]
    assert s["completeness"] == 1 and s["debts"] == []
    assert set(s["user_profile"]) == {*g.SYSTEM_PROFILE_KEYS, "purpose"}
    asked = [m["text"] for m in s["messages"]]
    assert not any(w in t for t in asked for w in ("月收入", "債務是哪一種", "年資", "遲繳"))
    entry = next(e for e in s["audit_log"] if e["node"] == "agent1_interview")
    assert entry["reason"] == "用途屬紅旗，其餘欄位無須蒐集"
    assert not any(ch.isdigit() for ch in entry["reason"])
    assert not plog.LOG                                             # 沒有任何工具或 A2A 呼叫


def test_red_purpose_list_is_the_single_source(monkeypatch):
    monkeypatch.setattr(g, "RED_PURPOSES", {"生活週轉"})             # 改清單 → 訪談與 precheck 一起跟著變
    s, seen = run_with("case3", g.initial_state("case3"), {})
    assert [k for k, _ in seen] == ["consent", "purpose"]
    assert s["risk_flag"] == "red" and order(s)[-2:] == ["precheck", "refer_and_stop"]
    assert not g.is_red_purpose("投資")


@pytest.mark.parametrize("page", ["app.py", UI_PAGE])
def test_complete_interview_ends_immediately_for_red_purpose(page):
    at = _app()
    at.selectbox[0].select("case2").run()
    if page == UI_PAGE:
        at.switch_page(UI_PAGE).run()
    step = lambda: next(b for b in at.button if b.label in ("開始", "下一步"))
    step().click().run()
    _btn(at, "同意，不保存偏好").click().run()
    step().click().run()
    step().click().run()
    _btn(at, "用腳本完成訪談").click().run()
    snap, pending = _ui_state(at)
    assert not at.exception and pending is None and snap.next == ("precheck",)
    assert [e["node"] for e in snap.values["audit_log"]] == ["consent", "intent_router", "agent1_interview"]
    step().click().run()
    step().click().run()
    assert _ui_state(at)[0].values["final_status"] == "stopped"


# ---------------------------------------------------------------- 對話字樣與兩頁的報告
def _chat_texts(state):
    return [m["text"] for m in state["messages"] if m["role"] == "assistant"]


@pytest.mark.parametrize("case,overrides", [("case1", None), ("case2", None), ("case3", None),
                                            ("case1", {"consent": "不同意"}), ("case1", {"user_confirm": "不確認"})])
def test_chat_messages_have_no_demo_or_script_wording(case, overrides):
    s = g.run_scripted(g.build_graph(), case, overrides=overrides)
    assert not [t for t in _chat_texts(s) if "示範" in t or "腳本" in t]
    if not overrides:
        assert s["audit_log"][1]["node"] == "intent_router" and "腳本" in s["audit_log"][1]["reason"]
    if s.get("report"):
        md = s["report"]["markdown"]
        assert "示範資料" in md and "免責聲明" in md and s["validation"]["passed"] and s["compliance"]["passed"]


def _shows_report(at):
    return "報告" in [h.value for h in at.header] and any("免責聲明" in m.value for m in at.markdown)


def _step_through(at, on_each=lambda at: None):
    for _ in range(200):
        assert not at.exception, [e.value for e in at.exception]
        on_each(at)
        _, pending = _ui_state(at)
        if pending:
            label = {"consent": "同意，不保存偏好", "agent4_a2a_client": "上班族", "user_confirm": "確認"}.get(pending["node"], "使用腳本回覆")
            if pending["node"] == "agent1_interview":
                label = "用腳本完成訪談"
            _btn(at, label).click().run()
            continue
        step = next(b for b in at.button if b.label in ("開始", "下一步"))
        if step.disabled:
            return at
        step.click().run()
    raise AssertionError("未走完")


def test_ui_page_shows_report_only_after_compliance_passes():
    seen = []

    def check(at):
        passed = bool(_ui_state(at)[0].values.get("compliance", {}).get("passed"))
        assert _shows_report(at) == passed
        seen.append(("compliance" in _ui_state(at)[0].values, passed, "report" in _ui_state(at)[0].values))

    at = _step_through(_app().switch_page(UI_PAGE).run(), check)
    assert (False, False, True) in seen                       # 報告已產生、尚未合規 → 不顯示
    assert _shows_report(at) and any(p for _, p, _ in seen)
    assert any("示範資料" in w.value for w in at.warning)
    at.switch_page("app.py").run()
    assert _shows_report(at)                                  # 主頁照常顯示


def test_ui_page_never_shows_a_report_that_failed_compliance(monkeypatch):
    monkeypatch.setattr(g, "WORDING_BLACKLIST", ["維持現況"])

    def check(at):
        assert not _shows_report(at)

    at = _step_through(_app().switch_page(UI_PAGE).run(), check)
    assert _ui_state(at)[0].values["final_status"] == "stopped"
    at.switch_page("app.py").run()
    assert _shows_report(at)                                  # 主頁仍顯示未交付的草稿與停止原因
