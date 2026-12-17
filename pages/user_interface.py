import os
import sys
import uuid

import streamlit as st
from langgraph.types import Command

from app import restart

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import graph as g
import protocol_log as plog

st.set_page_config(
    page_title="User Interface | Agentic AI",
    page_icon="LT",
    layout="wide"
)

# =============================================================== 常數（照搬自 app.py）
OCCUPATIONS = ("上班族", "自營業", "其他")
assert all(g.normalize_occupation(o) == o for o in OCCUPATIONS)
CONSENT_AGREE = [k for k in g.CONSENT_REPLIES if k != "同意"]
CONSENT_DECLINE = "不同意"
CONFIRM_YES = "確認"
assert CONFIRM_YES in g.CONFIRM_REPLIES
CONFIRM_NO = "不確認"

S = st.session_state

if "case_key" not in S:
    S.case_key = list(g.CASES)[0]
if "graph" not in S:
    restart()

# =============================================================== 執行控制（照搬自 app.py）
def restart():
    """重新開始／切換案例／新 session：換新的 graph（含 MemorySaver）與 thread_id，並清空協定日誌。"""
    S.graph = g.build_graph(step=True)
    S.thread_id = f"demo-{uuid.uuid4().hex[:8]}"
    S.started, S.auto, S.error = False, False, None
    plog.reset()


def cfg():
    return {"configurable": {"thread_id": S.thread_id}}


def snapshot():
    snap = S.graph.get_state(cfg())
    pending = [i.value for t in snap.tasks for i in t.interrupts]
    return snap, (pending[0] if pending else None)


def _run(fn):
    try:
        fn()
    except Exception as e:
        S.error, S.auto = f"{type(e).__name__}: {e}", False


def do_reply(value):
    _run(lambda: S.graph.invoke(Command(resume=value), cfg()))


def submit_free_text():
    text = (S.get("free_text") or "").strip()
    if text:
        do_reply(text)


if "graph" not in S:
    S.case_key = list(g.CASES)[0]
    restart()


# =============================================================== 對話區（照搬自 app.py）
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


def render_reply_controls(pending):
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
        else:
            st.chat_input("請輸入回覆…（空白無法送出）", key="free_text", on_submit=submit_free_text)
        scripted = g.script_reply(S.case_key, pending)
        st.button(f"使用腳本回覆：「{scripted}」", key="script-reply", on_click=do_reply, args=(scripted,))


# =============================================================== 版面
_, center_col, _ = st.columns([1, 1.4, 1])

with center_col:
    st.markdown(
        '<div style="text-align:center; margin-bottom:24px;">'
        '<h1 style="font-size:1.8rem; margin-top:8px;">Hello!</h1>'
        '<p class="muted">這裡是銀行產品與研究比對Agent</p>'
        '</div>',
        unsafe_allow_html=True,
    )

    if st.button("返回系統展示頁面"):
        st.switch_page("app.py")

    snap, pending = snapshot()

    st.subheader("對話區")
    render_chat(snap, pending)
    render_reply_controls(pending)

    if S.error:
        st.error(f"執行時發生例外：{S.error}")

