"""兩個 Streamlit 頁面共用：session_state 初始化、流程控制、對話區、回覆元件與報告。

這裡只定義函式與常數，匯入時不畫任何畫面。
"""
import uuid
from contextlib import nullcontext

import streamlit as st
from langgraph.types import Command

import graph as g
import protocol_log as plog

OCCUPATIONS = ("上班族", "自營業", "其他")            # 與 graph.normalize_occupation 的固定類別一致（啟動時檢查）
assert all(g.normalize_occupation(o) == o for o in OCCUPATIONS)
CONSENT_AGREE = [k for k in g.CONSENT_REPLIES if k != "同意"]   # 按鈕值直接取自 graph.py 的白名單
CONSENT_DECLINE = "不同意"                                        # 不在白名單內 → 視為不同意
CONFIRM_YES = "確認"
assert CONFIRM_YES in g.CONFIRM_REPLIES                            # 按鈕值必須在 graph.py 的白名單內
CONFIRM_NO = "不確認"

S = st.session_state


# =============================================================== 執行控制
def restart():
    """重新開始／切換案例／新 session：換新的 graph（含 MemorySaver）與 thread_id，並清空協定日誌。"""
    S.graph = g.build_graph(step=True)
    S.thread_id = f"demo-{uuid.uuid4().hex[:8]}"
    S.started, S.auto, S.error = False, False, None
    plog.reset()


def init_state():
    """每個頁面在畫面元件之前呼叫一次。

    case_key 不可當元件的 key：切換頁面時 Streamlit 會清掉未顯示元件的值。主頁下拉選單另用 case_select。
    """
    if "graph" not in S:
        S.case_key = list(g.CASES)[0]
        restart()


def cfg():
    return {"configurable": {"thread_id": S.thread_id}}


def snapshot():
    snap = S.graph.get_state(cfg())
    pending = [i.value for t in snap.tasks for i in t.interrupts]
    return snap, (pending[0] if pending else None)


def _run(fn):
    try:
        fn()
    except Exception as e:                     # 展示用：不讓例外把畫面弄壞
        S.error, S.auto = f"{type(e).__name__}: {e}", False


def do_step():
    if not S.started:
        S.started = True
        _run(lambda: S.graph.invoke(g.initial_state(S.case_key), cfg()))
    else:
        _run(lambda: S.graph.invoke(None, cfg()))


def do_reply(value):
    """送出回覆。訪談的自我迴圈由介面自動前進到下一題（只改介面，graph 不變）；其他節點仍逐步。"""
    _, pending = snapshot()
    _run(lambda: S.graph.invoke(Command(resume=value), cfg()))
    if not S.error and pending and pending["node"] == "agent1_interview":
        snap, _ = snapshot()
        if snap.next == ("agent1_interview",):
            _run(lambda: S.graph.invoke(None, cfg()))


def _scripted_interview_question(pending):
    return bool(pending) and pending["node"] == "agent1_interview" and pending["kind"] != "adjust"


def complete_interview():
    """用腳本回覆完成訪談剩下的提問；停在訪談之後，不執行後續節點。"""
    S.auto = False
    _, pending = snapshot()
    while _scripted_interview_question(pending) and not S.error:
        reply = g.script_reply(S.case_key, pending)
        if reply is None:
            break
        do_reply(reply)
        field = pending["field"]
        _, pending = snapshot()
        if pending and pending.get("field") == field:     # 腳本答案不被接受：交回使用者，避免無限重問
            break


def submit_free_text():
    text = (S.get("free_text") or "").strip()
    if text:
        do_reply(text)


# =============================================================== 對話區
def render_chat(snap, pending):
    box = st.container(height=420, border=True)
    with box:
        msgs = snap.values.get("messages", [])
        if not msgs and not pending:
            st.caption(g.CASES[S.case_key]["description"])
        for m in msgs:
            with st.chat_message("user" if m["role"] == "user" else "assistant"):
                st.write(m["text"])
        if pending:
            with st.chat_message("assistant"):
                st.write(pending["question"])
                st.caption("（等待你的回覆）")
    return pending


def render_reply_controls(pending, presenter_expander=False):
    """presenter_expander=True：「使用腳本回覆」收在預設收合的「簡報者工具」內。"""
    if not pending:
        return
    with st.container():
        if pending["kind"] == "consent":
            cols = st.columns(len(CONSENT_AGREE) + 1)
            for c, label in zip(cols, CONSENT_AGREE + [CONSENT_DECLINE]):
                c.button(label, key=f"consent-{label}", on_click=do_reply, args=(label,), width="stretch")
        elif pending["kind"] == "input_required":
            st.caption("銀行 B 要求補充職業類別（只允許以下類別，原始輸入文字不會送出）")
            cols = st.columns(len(OCCUPATIONS))
            for c, label in zip(cols, OCCUPATIONS):
                c.button(label, key=f"occ-{label}", on_click=do_reply, args=(label,), width="stretch")
        elif pending["kind"] == "confirm":
            cols = st.columns(2)
            cols[0].button(CONFIRM_YES, key="confirm-yes", on_click=do_reply, args=(CONFIRM_YES,), type="primary", width="stretch")
            cols[1].button(CONFIRM_NO, key="confirm-no", on_click=do_reply, args=(CONFIRM_NO,), width="stretch")
        elif pending["kind"] == "choice":                           # 訪談的固定選項
            cols = st.columns(len(pending["options"]))
            for c, label in zip(cols, pending["options"]):
                c.button(label, key=f"choice-{pending['field']}-{label}", on_click=do_reply, args=(label,), width="stretch")
        else:                                                       # 欄位追問、調整金額／期數：輸入框（空白無法送出）
            st.chat_input("請輸入回覆…（空白無法送出）", key="free_text", on_submit=submit_free_text)
        scripted = g.script_reply(S.case_key, pending)
        with st.expander("簡報者工具") if presenter_expander else nullcontext():
            if scripted is not None:                                # 使用者改答案後，案例可能沒有對應的腳本
                st.button(f"使用腳本回覆：「{scripted}」", key="script-reply", on_click=do_reply, args=(scripted,))
                if _scripted_interview_question(pending):
                    st.button("用腳本完成訪談", key="script-interview", on_click=complete_interview)


# =============================================================== 報告
def render_report(snap, require_compliance=False):
    """require_compliance=True：合規審核通過後才顯示（使用者介面頁）。"""
    v = snap.values
    if require_compliance and not v.get("compliance", {}).get("passed"):
        return
    status = v.get("final_status")
    if not v.get("report") and status != "stopped":
        return
    st.divider()
    st.header("報告")
    if v.get("report"):
        st.warning("本報告所有銀行報價均為**示範資料**，並非真實銀行利率；系統不核貸、不代為送件。")
    if status == "stopped":
        st.error(f"🛑 **流程已停止，未推薦任何方案。** 停止原因：{v.get('route_reason') or '重試次數超過上限'}")
        if v.get("report"):
            st.caption("以下報告未通過審核，未交付。")
    elif status == "confirmed":
        st.success("✅ 使用者已確認，報告已交付（示範）。")
    elif status == "not_confirmed":
        st.warning("使用者未確認：報告不標示為已交付。")
    elif v.get("report"):
        st.info("報告草稿：尚待合規審核與使用者確認。")
    if v.get("report"):
        st.markdown(v["report"]["markdown"])
