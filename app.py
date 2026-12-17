"""Streamlit 展示介面：對話區、流程圖、協定日誌、State／audit_log、報告。

所有資料都是示範資料；LLM、MCP Server、Agent 4、銀行端 Agent 皆為模擬（見 CLAUDE.md）。
啟動：streamlit run app.py
"""
import inspect
import json
import time
import uuid

import streamlit as st
from langgraph.types import Command

import graph as g
import protocol_log as plog

import pages

st.set_page_config(page_title="債務整合決策支援系統（系統展示）",
                   layout="wide",
                   initial_sidebar_state="collapsed")

START, END = "__start__", "__end__"
OCCUPATIONS = ("上班族", "自營業", "其他")            # 與 graph.normalize_occupation 的固定類別一致（啟動時檢查）
assert all(g.normalize_occupation(o) == o for o in OCCUPATIONS)
CONSENT_AGREE = [k for k in g.CONSENT_REPLIES if k != "同意"]   # 按鈕值直接取自 graph.py 的白名單
CONSENT_DECLINE = "不同意"                                        # 不在白名單內 → 視為不同意
CONFIRM_YES = "確認"
assert CONFIRM_YES in g.CONFIRM_REPLIES                            # 按鈕值必須在 graph.py 的白名單內
CONFIRM_NO = "不確認"

# 路由函式 → 流程圖上菱形（判斷點）的標籤；菱形本身由 graph.CONDITIONAL 產生
ROUTER_LABEL = {
    "route_after_consent": "同意？", "route_after_interview": "訪談\n完整？", "route_after_precheck": "判斷點 A",
    "route_after_analysis": "判斷點 B", "route_after_a2a": "A2A 狀態\n→ 判斷點 C",
    "route_after_validation": "validation\n通過？", "route_retry": "退回哪個\n節點？",
    "route_after_compliance": "合規\n通過？"}

C_WAIT, C_LAST, C_DONE, C_STOP = "#FFB74D", "#4FC3F7", "#C8E6C9", "#FFCDD2"
C_MCP, C_A2A, C_A2A_INTERNAL = "#C9A227", "#7E57C2", "#B39DDB"
S = st.session_state


# =============================================================== 執行控制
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
    except Exception as e:                     # 展示用：不讓例外把畫面弄壞
        S.error, S.auto = f"{type(e).__name__}: {e}", False


def do_step():
    if not S.started:
        S.started = True
        _run(lambda: S.graph.invoke(g.initial_state(S.case_key), cfg()))
    else:
        _run(lambda: S.graph.invoke(None, cfg()))


def do_reply(value):
    _run(lambda: S.graph.invoke(Command(resume=value), cfg()))


def toggle_auto():
    S.auto = not S.auto


def submit_free_text():
    text = (S.get("free_text") or "").strip()
    if text:
        do_reply(text)


if "graph" not in S:
    S.case_key = list(g.CASES)[0]
    restart()



if st.button("切換至使用者介面"):
    st.switch_page("pages/user_interface.py")



# =============================================================== 流程圖（由 graph.FIXED / CONDITIONAL 產生）
def _can_interrupt(name):
    return "interrupt(" in inspect.getsource(g.NODES[name])


STOP_NODE = "refer_and_stop"
BACK_LABEL = {"agent1_interview": "訪談", "agent5_report": "報告"}      # 回頭標記的短標籤（其餘用節點名稱）
COLUMN_BREAK = ("agent3_scenario", "agent4_a2a_submit")      # 版面：第二段（A2A 之後）排到右欄


def build_dot(executed, waiting, next_nodes, done):
    """由 graph.FIXED / CONDITIONAL 產生流程圖。

    版面規則（只影響畫法，不影響路由）：
    - 尚未走到的 → refer_and_stop 邊：改接到判斷點下方的紅色「停止」小標記；走到時畫出到 refer_and_stop 的粗線（標記隱形，版面不變）。
    - 尚未走到的回頭邊（目的地在主線較前面，如判斷點 C 返回訪談、retry_router 退回）：改用短標記「↩ …」；走到時畫出完整的邊。
    - 判斷點的條件邊若通往「已有固定邊進入」的節點（B → agent5_report）：畫成虛線、不影響排版。
    主線順序取自 graph.NODES 的定義順序。
    """
    cond = {src: (router, dests) for src, router, dests in g.CONDITIONAL}
    fixed = set(g.FIXED)
    fixed_in = {b for _, b in g.FIXED}
    order = {n: i for i, n in enumerate(g.NODES)}
    diamond = {src: f"judge_{src}" for src in cond}

    def kind(src, dest):
        if dest == STOP_NODE:
            return "stop"
        if order[dest] < order[src]:
            return "back"
        return "shortcut" if dest in fixed_in else "normal"

    # 走過的路徑：以實際執行順序串起來；等待中的節點也算已走到
    seq = [START] + executed + ([waiting] if waiting else []) + ([END] if done else [])
    taken = set()
    for x, y in zip(seq, seq[1:]):
        if (x, y) in fixed:
            taken.add((x, y))
        if x in cond and y in cond[x][1]:
            taken |= {(x, diamond[x]), (diamond[x], y)}
    chosen = set()                              # 剛走完、即將執行的分支
    last = executed[-1] if executed else None
    for y in next_nodes:
        if (last, y) in fixed:
            chosen.add((last, y))
        if last in cond and y in cond[last][1]:
            chosen |= {(last, diamond[last]), (diamond[last], y)}
        if last is None and (START, y) in fixed:
            chosen.add((START, y))

    def q(n):
        return '"' + n + '"'

    font = 'fontname="Helvetica, PingFang TC, Microsoft JhengHei, sans-serif"'
    nodes = [n for pair in g.FIXED for n in pair] + [d for _, _, ds in g.CONDITIONAL for d in ds] + [s for s, _, _ in g.CONDITIONAL]
    names = list(dict.fromkeys(n for n in nodes if n not in (START, END)))
    out = ['digraph G {', 'newrank=true; rankdir=TB; nodesep=0.25; ranksep=0.22;',
           f'node [{font}, fontsize=14, shape=box, style="rounded,filled", fillcolor="#FFFFFF", margin="0.12,0.05"];',
           f'edge [{font}, color="#9E9E9E", arrowsize=0.7];']
    for n, label in ((START, "START"), (END, "END")):
        out.append(f'{q(n)} [label="{label}", shape=circle, width=0.4, height=0.4, fixedsize=true, fontsize=8, margin=0, fillcolor="#424242", fontcolor="white", style=filled];')
    for n in names:
        label = n + ("\\n〔interrupt〕" if _can_interrupt(n) else "")
        fill, pen, style = "#FFFFFF", "1", "rounded,filled"
        if n == STOP_NODE:
            fill = C_STOP
        if n in executed:
            fill = C_DONE if n != STOP_NODE else C_STOP
        if n == last and not waiting:
            fill, pen = C_LAST, "3"
        if n == waiting:
            fill, pen = C_WAIT, "3"
        if n in next_nodes and not waiting:
            style, pen = "rounded,filled,dashed", "3"
        out.append(f'{q(n)} [label="{label}", fillcolor="{fill}", penwidth={pen}, style="{style}"];')
    for src, (router, _) in cond.items():
        label = ROUTER_LABEL.get(router.__name__, router.__name__).replace("\n", "\\n")
        out.append(f'{q(diamond[src])} [label="{label}", shape=diamond, style=filled, fillcolor="#FFF9C4", fontsize=12, margin="0.02,0.02"];')

    def edge(a, b, extra=""):
        if (a, b) in taken:
            return f'{q(a)} -> {q(b)} [penwidth=3.5, color="#212121"{extra}];'
        if (a, b) in chosen:
            return f'{q(a)} -> {q(b)} [penwidth=3.5, color="#E65100", style=dashed{extra}];'
        return f'{q(a)} -> {q(b)} [{extra.lstrip(", ")}];' if extra else f'{q(a)} -> {q(b)};'

    free = ", constraint=false"
    for a, b in g.FIXED:
        out.append(edge(a, b, free if (a, b) == COLUMN_BREAK or STOP_NODE in (a, b) else ""))
    out.append(f'{{rank=same; {q(START)}; {q(COLUMN_BREAK[1])};}}')      # 第二段從右欄最上方開始
    out.append(f'{q(COLUMN_BREAK[0])} -> {q(STOP_NODE)} [style=invis];')    # 停止節點放在左欄最下方
    for src, (_, dests) in cond.items():
        d = diamond[src]
        out.append(edge(src, d))
        back_left = []
        back_any = False
        for dest in dests:
            k = kind(src, dest)
            on_path = (d, dest) in taken or (d, dest) in chosen
            if k == "stop":
                # 標記一律保留在版面中（走到時改為隱形），這樣版面不會隨步驟跳動
                hide = ",invis" if on_path else ""
                out.append(f'"stop_{d}" [label="停止", fontsize=11, fillcolor="{C_STOP}", fontcolor="#B71C1C", color="#E57373", margin="0.06,0.02", style="rounded,filled{hide}"];')
                out.append(f'"{d}" -> "stop_{d}" [style={"invis" if on_path else "dotted"}, color="#E57373", arrowhead=none];')
                if on_path:
                    out.append(edge(d, dest, free))
            elif k == "back":
                back_any = True
                if on_path:
                    out.append(edge(d, dest, free))
                else:
                    back_left.append(dest)
            elif k == "shortcut":
                out.append(edge(d, dest, free + (", style=dashed" if not on_path else "")))
            else:
                out.append(edge(d, dest))
        if back_any:
            label = f"↩ {BACK_LABEL.get(back_left[0], back_left[0])}" if len(back_left) == 1 else "↩ 退回"
            hide = "" if back_left else ",invis"
            out.append(f'"back_{d}" [label="{label}", fontsize=11, fillcolor="#ECEFF1", color="#90A4AE", margin="0.06,0.02", style="rounded,filled{hide}"];')
            out.append(f'"{d}" -> "back_{d}" [style={"invis" if not back_left else "dotted"}, color="#90A4AE", arrowhead=none];')
    out.append("}")
    return "\n".join(out)


# =============================================================== 各區塊
def render_status(snap, pending, done):
    executed = [e["node"] for e in snap.values.get("audit_log", [])]
    if not S.started:
        st.info("尚未開始。按「下一步」開始逐步執行，或按「自動播放」。")
    elif pending:
        st.warning(f"⏸ **等待使用者輸入：`{pending['node']}`**（流程暫停中）　｜　剛執行完：`{executed[-1] if executed else '—'}`")
    elif done:
        st.success(f"🏁 流程已結束　｜　最後執行的節點：`{executed[-1] if executed else '—'}`")
    else:
        st.success(f"✅ **剛執行完：`{executed[-1]}`**　→　下一個節點：`{'、'.join(snap.next)}`")
    return executed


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
        else:                                                       # 欄位追問、調整金額／期數：輸入框（空白無法送出）
            st.chat_input("請輸入回覆…（空白無法送出）", key="free_text", on_submit=submit_free_text)
        scripted = g.script_reply(S.case_key, pending)
        st.button(f"使用腳本回覆：「{scripted}」", key="script-reply", on_click=do_reply, args=(scripted,))


def render_log():
    st.subheader("協定日誌")
    st.caption("示範用，正式環境僅記雜湊。銀行報價與所有 A2A／MCP 內容均為**示範資料**（模擬）。最新的在最上面。")
    box = st.container(height=560, border=True)
    with box:
        if not plog.LOG:
            st.caption("尚無協定訊息。")
        for e in reversed(plog.LOG):
            if e["kind"] == "MCP":
                version = e["response"]["result"]["structuredContent"].get("calc_version")
                head = (f'{_badge("MCP", C_MCP)} <b>#{e["seq"]}</b> {e["server"]} / <code>{e["tool"]}</code>'
                        + (f' <small>calc_version={version}</small>' if version else ""))
                body = {"request": e["request"], "response": e["response"]}
            else:
                internal = e["channel"] == plog.CH_INTERNAL
                head = (f'{_badge("A2A", C_A2A_INTERNAL if internal else C_A2A, dark=internal)} <b>#{e["seq"]}</b> '
                        f'<small>[{e["channel"]}]</small> {e["direction"]}'
                        + (f'<br><small>📝 {e["note"]}</small>' if e["note"] else ""))
                body = e["body"]
            st.markdown(head, unsafe_allow_html=True)
            with st.expander("JSON"):
                if e["kind"] == "A2A":
                    st.caption(f'transport: {json.dumps(e["transport"])}')
                st.json(body)


def _badge(text, color, dark=False):
    fg = "#311B92" if dark else "#FFFFFF"
    return (f'<span style="background:{color};color:{fg};padding:1px 8px;border-radius:4px;'
            f'font-weight:700;font-size:0.8em">{text}</span>')


def render_state(snap):
    st.subheader("State")
    v = snap.values
    keys = ["consent", "intent", "risk_flag", "route_reason", "completeness", "scope", "retry_counts",
            "a2a_task", "final_status"]
    summary = {k: v[k] for k in keys if v.get(k) is not None}
    if "assessment" in v:
        a = v["assessment"]
        summary["assessment"] = {k: a[k] for k in ("dbr_display", "dbr_limit", "burden_rating", "exception_met")}
    if "scenario_result" in v:
        summary["max_apr_by_term"] = v["scenario_result"]["max_apr_by_term"]
    if "validation" in v:
        summary["validation"] = v["validation"]
    if "compliance" in v:
        summary["compliance"] = {"passed": v["compliance"]["passed"], "semantic": v["compliance"]["semantic"]}
    st.json(summary, expanded=False)


def render_audit(snap):
    st.subheader("audit_log")
    st.caption("只能附加；每個節點一筆，不記錄原始財務數字。")
    rows = [{"節點": e["node"], "事件": e["event"], "結果": e["result"], "原因": e["reason"],
             "工具／calc_version": "、".join(f'{t["tool"]}' + (f'@{t["calc_version"]}' if t["calc_version"] else "")
                                          for t in e["tools"]) or "—"} for e in snap.values.get("audit_log", [])]
    if rows:
        st.table(rows)          # st.table 會換行，內容完整顯示（st.dataframe 會截斷）
    else:
        st.caption("尚無紀錄。")


def render_report(snap, done):
    v = snap.values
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


# =============================================================== 版面
st.title("個人債務整合需求分析與個人化信貸方案決策支援系統")
st.caption("系統展示版：LangGraph 流程 ／ MCP 工具呼叫 ／ A2A 委派。LLM、MCP Server、Agent 4、銀行端 Agent 皆為模擬。")

snap, pending = snapshot()
done = S.started and not snap.next

top = st.columns([3, 1.2, 1.2, 1.2])
top[0].selectbox("案例", list(g.CASES), format_func=lambda k: g.CASES[k]["title"], key="case_key", on_change=restart)
top[1].button("下一步", on_click=do_step, disabled=bool(pending) or done, width="stretch", type="primary")
top[2].button("⏸ 暫停自動播放" if S.auto else "▶ 自動播放", on_click=toggle_auto, disabled=done, width="stretch")
top[3].button("重新開始", on_click=restart, width="stretch")
if done and S.auto:
    S.auto = False
if S.error:
    st.error(f"執行時發生例外：{S.error}")
st.caption(g.CASES[S.case_key]["description"])
with st.expander("案例資料（唯讀，示範）"):
    st.json(g.CASES[S.case_key]["user_profile"] | {"debts": g.CASES[S.case_key]["debts"]}, expanded=False)

executed = render_status(snap, pending, done)

left, right = st.columns([1, 1.6])
with left:
    st.subheader("對話區")
    render_chat(snap, pending)
    render_reply_controls(pending)
    if S.auto and pending:
        st.caption("自動播放已暫停，等待你的回覆後會繼續。")
with right:
    st.subheader("流程圖")
    st.caption("🟧 等待輸入　🟦 剛執行完　🟩 走過　粗黑線＝走過的路徑　橘色虛線＝即將走的分支　〔interrupt〕＝會暫停等使用者　"
               "紅色「停止」＝該判斷點可導向 refer_and_stop（走到時改畫粗線）　「↩ …」＝回頭分支（走到時畫出完整的邊）　"
               "灰色虛線＝判斷點 B 直接到 agent5_report 的捷徑")
    waiting = pending["node"] if pending else None
    st.graphviz_chart(build_dot(executed, waiting, [] if pending else list(snap.next), done), width="stretch")

low_l, low_r = st.columns([1.15, 1])
with low_l:
    render_log()
with low_r:
    render_state(snap)
render_audit(snap)
render_report(snap, done)

# 自動播放：遇到 interrupt 或流程結束就停；否則每隔一小段時間走一步
if S.auto and not pending and not done and not S.error:
    time.sleep(0.8)
    do_step()
    st.rerun()
