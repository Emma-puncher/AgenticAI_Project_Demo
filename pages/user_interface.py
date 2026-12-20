"""使用者介面頁：只有對話與流程控制，與主頁（app.py）共用 st.session_state。"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))     # 必須在專案匯入之前

import streamlit as st

from ui_common import S, do_step, init_state, render_chat, render_reply_controls, render_report, restart, snapshot

st.set_page_config(
    page_title="User Interface | Agentic AI",
    page_icon="LT",
    layout="wide"
)

init_state()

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
    done = S.started and not snap.next

    cols = st.columns(2)
    cols[0].button("下一步" if S.started else "開始", key="ui-step", on_click=do_step,
                   disabled=bool(pending) or done, width="stretch", type="primary")
    cols[1].button("重新開始", key="ui-restart", on_click=restart, width="stretch")

    st.subheader("對話區")
    render_chat(snap, pending)
    render_reply_controls(pending, presenter_expander=True)
    if done:
        st.info("流程已結束。可按「重新開始」。")

    if S.error:
        st.error(f"執行時發生例外：{S.error}")

render_report(snap, require_compliance=True)     # 放在置中欄之外，使用整頁寬度
