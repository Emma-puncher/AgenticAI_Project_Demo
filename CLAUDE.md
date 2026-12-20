# CLAUDE.md（系統展示版）

本專案的目標是**系統展示**，不是完整實作。請以「讓觀眾在幾分鐘內看懂 Multi-Agent 協作與協定如何運作」為唯一目標，只寫展示需要的程式碼。

## 專案背景

**個人債務整合需求分析與個人化信貸方案決策支援系統**：協助持有多筆無擔保債務的使用者整理債務、評估還款負擔、比較整合方案，產出附計算依據與風險說明的報告。系統不核貸、不代為送件。

展示要讓觀眾看到三件事：

1. **LangGraph**：流程如何在節點之間移動、判斷點如何決定路徑、在哪裡暫停等待使用者。
2. **MCP**：Agent 如何呼叫工具（例如試算引擎），以及數字是由程式算出、不是 LLM 產生的。
3. **A2A**：主系統如何委派任務給 Agent 4、Agent 4 如何向銀行端 Agent 詢價，包括 INPUT_REQUIRED 多輪互動。

完整設計見 `docs/MultiAgent_框架與協定設計.docx`。展示內容必須與設計文件一致，**但不需要實作設計文件中的每個元件**。

規格優先順序：展示版要做哪些、哪些用模擬代替，以本檔案為準；系統設計以設計文件為準。兩者矛盾時先提出來討論，不要自行假設。

## 實作範圍

### 要真的做

| 項目 | 理由 |
|---|---|
| LangGraph 主流程：State、節點、conditional edges、`interrupt()`、checkpointer | 這是展示的核心，用真的框架跑，觀眾才看得到真實的流程移動 |
| 所有路由函式（同意、訪談、判斷點 A/B/C、A2A 狀態、validation、合規） | 簡短的確定性函式，能真實呈現「控制 Agent 的判斷規則」 |
| 貸款試算函式（攤還、總成本、break-even APR、划算判斷） | 程式量小，而且展示時數字必須正確 |
| `audit_log`（reducer 只能附加） | 展示稽核軌跡 |
| 展示介面（Streamlit） | 觀眾看的就是這個 |

### 用模擬代替（不要實作）

| 項目 | 展示時的做法 |
|---|---|
| LLM（意圖辨識、訪談對話、報告文字、語意審核） | **不串接任何 LLM API。** 以預先寫好的腳本回覆或固定模板產生文字 |
| 各 Agent 的內部 subgraph | 每個 Agent 只寫成**一個節點函式**，直接回傳展示需要的結果 |
| MCP Server | **不架設真的 MCP Server。** 工具寫成一般 Python 函式，經過 `call_mcp_tool()` 包裝：執行函式，並把 MCP 格式的 `tools/call` 請求與回應記錄到協定日誌 |
| Agent 4 內部流程、產品資料庫、網頁擷取 | **不實作。** `agent4_a2a_submit` 與 `agent4_a2a_client` 讀取 `fixtures/` 中預先準備的 A2A 訊息序列 |
| 銀行端 Agent | **不實作。** 預審報價、INPUT_REQUIRED 的提問都寫在 fixture 中 |
| OCR、RAG、規則引擎 | 不實作。需要的結果直接寫在 fixture 或函式中 |
| 驗證、授權、資料庫、部署 | 不需要 |

判斷標準：**觀眾看不到內部、只看得到輸入輸出的元件，一律用模擬。** 不要為了「看起來完整」而建立多餘的類別、介面、設定檔或抽象層。

## 目錄結構

```
app.py                  # Streamlit 展示介面（主頁）
ui_common.py            # 兩個頁面共用的流程控制、對話區、回覆元件與報告
pages/
  user_interface.py     # 使用者介面頁：對話、流程控制與報告（合規通過後顯示），與主頁共用 session_state
graph.py                # State、節點、路由函式、build_graph()
calc.py                 # 貸款試算（真實計算）
protocol_log.py         # call_mcp_tool()、記錄 A2A 訊息
fixtures/
  cases.json            # 三個展示案例的使用者輸入與腳本回覆
  a2a_case1.json        # 案例 1 的 A2A 訊息序列（含 INPUT_REQUIRED）
  report_template.md    # 報告文字模板
tests/
  test_routing.py
  test_calc.py
requirements.txt        # langgraph、streamlit、pytest（鎖定版本）
docs/                   # 設計文件
```

保持在這個規模。如果覺得需要新增檔案，先確認展示是否真的需要。

## 展示介面

畫面分成四個區塊：

1. **對話區**：顯示使用者與系統的對話。`interrupt()` 發生時顯示問題與輸入框（或「使用腳本回覆」按鈕）。
2. **流程圖**：用 `st.graphviz_chart` 畫出主流程，**當前節點上色**，走過的路徑加粗。判斷點分支要看得出來。
3. **協定日誌**：依時間列出每一筆 MCP 與 A2A 訊息，用標籤區分（MCP 金色、A2A 紫色），可展開看 JSON 內容。
4. **State／audit_log**：顯示目前的 State 重點欄位與 audit_log。

最後顯示報告：方案比較表（以「維持現況」為基準）、划算判斷、資料來源與 confidence、免責聲明。

控制項：案例選擇、「下一步」（逐步執行）、「自動播放」、「重新開始」。

## 主流程（與設計文件一致）

```
START → consent〔interrupt〕 → intent_router → agent1_interview〔interrupt，自我迴圈〕
  → precheck → [判斷點 A] → agent2_analysis → [判斷點 B]
  → agent3_scenario → agent4_a2a_submit → agent4_a2a_client〔INPUT_REQUIRED 時 interrupt，自我迴圈〕→ [判斷點 C]
  → agent3_product_recalc → agent5_report → [validation] → compliance_review → [合規]
  → user_confirm〔interrupt〕→ END
停止路徑（含迴圈超限）→ refer_and_stop → END
```

| 判斷點 | 寫入依據的節點 | 路由規則 |
|---|---|---|
| 同意 | `consent` → `consent`、`route_reason` | 同意 → `intent_router`；否則 → `refer_and_stop` |
| 訪談 | `agent1_interview` → `scope`、`completeness`、`route_reason` | `out_of_scope` → `refer_and_stop`；不完整 → `agent1_interview`；否則 → `precheck` |
| A | `precheck` → `risk_flag`、`route_reason` | red → `refer_and_stop`；其他 → `agent2_analysis` |
| B | `agent2_analysis` → `assessment`、`route_reason` | 依序：DBR ≥ 22 且不符例外 → `refer_and_stop`；非整合／轉貸或無現有債務 → `agent5_report`；否則 → `agent3_scenario` |
| A2A 狀態 | `agent4_a2a_submit`、`agent4_a2a_client` → `a2a_task` | `agent4_a2a_submit` 固定接 `agent4_a2a_client`；其後 `INPUT_REQUIRED` → 回到 `agent4_a2a_client`；`COMPLETED` → 判斷點 C |
| C | `agent4_a2a_client` → `product_candidates`、`route_reason`、`retry_counts` | 有方案 → `agent3_product_recalc`；無方案且次數 ≤ 2 → `agent1_interview`；否則 → `refer_and_stop` |
| validation | `agent5_report` → `validation` | 通過 → `compliance_review`；未通過且已退回次數 < 2 → `retry_router`；否則 → `refer_and_stop` |
| 合規 | `compliance_review` → `compliance`、`retry_counts` | 通過 → `user_confirm`；未通過且次數 ≤ 2 → `agent5_report`；否則 → `refer_and_stop` |

### 迴圈上限（展示版範圍）

- 實作判斷點 C、validation、合規的次數累加與超限分支；`retry_router`、`agent4_a2a_client`、`compliance_review` 各自累加次數。
- 因無方案返回時，`agent1_interview` 依 `route_reason` 詢問是否調整金額或期數。
- 超限分支以單元測試驗證，不新增展示案例。
- A2A 失敗重送、降級、授權重試，以及訪談同一欄位重問上限，展示版不實作（使用固定腳本）。
- 使用者輸入無法解析時不寫入並重問。

### 分流與意圖（展示版範圍）

- 實作不同意揭露、非無擔保信貸、非整合用途三個路由分支，以單元測試驗證，不新增展示案例。
- `intent` 固定為 `full_report`。`collect`、`analyze`、`simulate` 的部分報告路徑是完整設計的內容，展示版不實作。
- 判斷點 B 的例外：用途為整合／轉貸，且申請金額不超過擬清償的舊債本金（展示版視為全部現有無擔保債務）。由 `agent2_analysis` 判定並寫入 `assessment`。

## 展示案例

### 訪談（三個案例共通）

流程從空的 State 開始（只預填 `loan_type`、`term_options`、`assumed_origination_fee`），由 `agent1_interview` 一次問一題：資金用途 → 月收入 → 逐筆債務（類型、餘額、APR；卡債問月付，信貸問剩餘期數、不問月付）→「還有其他債務嗎？」→ 在職年資 → 近 12 個月是否遲繳。用途、債務類型等固定選項用按鈕。`requested_amount` 為債務餘額合計。用途屬紅旗（與 `precheck` 同一清單）時訪談立即結束，不再提問其他欄位，仍經 `precheck` 停止。`cases.json` 的案例資料只作為腳本回覆來源，不預先寫入 State。

介面在訪談的自我迴圈自動前進到下一題，簡報者工具提供「用腳本完成訪談」（只完成訪談提問，不執行後續節點）；graph 路由不因此改變。

### 案例 1：完整流程（主要展示）

依序展示：揭露同意 → 逐欄位訪談 → 判斷點 A green → DBR 8.65 倍 → break-even APR → A2A 詢價（`agent4_a2a_submit` 送出任務；銀行 B 回 INPUT_REQUIRED 要求職業類別，在 `agent4_a2a_client` 節點轉問使用者）→ 重算 → 報告 → 合規 → 確認。

| 項目 | 值 |
|---|---|
| 月收入 | 52,000 |
| 卡債 A | 120,000，APR 15%，每月繳 5,000 |
| 卡債 B | 80,000，APR 12%，每月繳 3,500 |
| 信貸 C | 250,000，APR 8%，剩餘 36 期，月付 7,834 |
| 維持現況 | 每月 16,334；剩餘總還款 516,877 |
| break-even APR（開辦費 5,000） | 36 期 8.56%；60 期 5.19% |
| 銀行 A 5.5%（bank_quote） | 36 期：月付 13,588、總成本 494,174（有利）；60 期：8,596、520,731（需取捨） |
| 銀行 B 7.0%（bank_quote） | 36 期：月付 13,895、總成本 505,209（有利）；60 期：8,911、539,632（需取捨） |
| 銀行 C 9.5%（public_data） | 被 break-even 門檻篩除，不進入重算 |

`calc.py` 必須算出與上表一致的數字（到元），並以測試確保。

### 案例 2：判斷點 A 紅旗

資金用途為「投資」→ `precheck` 寫入 red 與原因 → `refer_and_stop`。展示重點：流程在第一個關卡就停下，並說明原因。

### 案例 3：判斷點 B 超過上限

月收入 20,000、無擔保債務同案例 1（合計 450,000）、用途「生活週轉」（申請無擔保信用貸款，非整合／轉貸）→ 判斷點 A green → DBR 22.5 倍，超過上限且不符例外 → `refer_and_stop`，原因由 `agent2_analysis` 寫入。

預期節點順序：`consent` → `intent_router` → `agent1_interview` → `precheck` → `agent2_analysis` → `refer_and_stop`。`agent1_interview` 若有追問，會重複出現。

展示重點：數字由程式算出、規則明確。判斷點 B 先檢查 DBR 上限，再判斷用途，因此本案例的停止原因是超過上限。

## 必須遵守的規則

即使是展示版，以下規則仍要遵守，因為展示的就是這些設計原則：

1. **報告中的數字一律來自 `calc.py`**，不可寫死在模板或 fixture 中。fixture 只放輸入資料與銀行報價。
   - 金額計算使用 `Decimal`，計算過程保留完整精度，只在輸出時以四捨五入（`ROUND_HALF_UP`）取到元。
   - 總成本、break-even APR 與划算判斷一律以未捨入值計算，不得用捨入後的月付再推算。
   - 划算判斷規則（以未捨入值比較）：月付與總成本皆降低 → 有利；兩者皆未降低（含持平）→ 不建議；其他組合 → 需取捨。報告呈現「需取捨」時，須依實際方向說明（月付降低但總成本增加，或月付增加但總成本降低），不可寫死。
   - 系統產出的報告須註明：「各金額分別四捨五入，月付乘以期數可能與總成本有數元差異。」
   - 報告中的差額（例如月付降幅、總成本差）以未捨入值計算後再四捨五入，報告須註明：「差額以未捨入值計算後四捨五入，與表列金額相減可能差 1 元。」
   - `calc.py` 定義 `CALC_VERSION`，每筆計算結果附 `calc_version`，並出現在 MCP 回應與 `audit_log`。
   - `agent5_report` 的驗證必須透過 `call_mcp_tool()` 呼叫同一個 `amortize`、以相同參數重算比對，不得另寫一份計算邏輯。不一致時寫入 `validation` 與 `return_to`，不自行修正。
2. **路由函式只讀 State、只回傳下一個節點名稱**，判斷原因在節點中寫入 `route_reason`。
3. 每個節點最多呼叫一次 `interrupt()`；多輪追問用 conditional edge 回到同一節點。
   - A2A 任務只在 `agent4_a2a_submit` 送出。`agent4_a2a_client` 在 `interrupt()` 之前不得送訊息或寫協定日誌，恢復後以同一 `taskId` 回覆。測試須確認任務只送出一次。
4. `audit_log` 使用 `Annotated[list, operator.add]`，每個節點附加一筆，不記錄原始財務數字。
5. 跨 A2A 的訊息只含級距（`profile_band`），fixture 中的 A2A 訊息也要符合這個格式，因為觀眾會看到 JSON。
6. A2A 訊息依 A2A v1.0 JSON-RPC 格式。協定日誌的 JSON 中，任務狀態寫完整值（TASK_STATE_SUBMITTED、TASK_STATE_WORKING、TASK_STATE_INPUT_REQUIRED、TASK_STATE_COMPLETED）；State、路由與介面標籤使用簡稱。首次送出的訊息不帶 taskId（由 Agent 4 產生），回覆時帶同一 taskId 與 contextId。
7. 介面上要清楚標示模擬的部分：銀行報價標示「示範資料」，避免觀眾誤以為是真實銀行利率。
8. 報告必須包含免責聲明，不得出現「保證核貸」「最划算」等用語。

## 不要做的事

- 不要串接 OpenAI、Anthropic、Gemini 等任何 LLM API，也不要加 API key 設定。
- 不要建立真的 MCP Server、A2A Server 或任何網路服務。
- 不要實作 Agent 4 或銀行端 Agent 的內部邏輯。
- 不要為各 Agent 建立 subgraph、基底類別或 plugin 架構。
- 不要加資料庫、使用者帳號、Docker、CI 設定。
- 不要為了展示「可擴充性」而預留介面或設定。

## 測試

只測展示會出錯的地方：

- `test_calc.py`：案例 1 的所有數字與上表一致。
- `test_routing.py`：每個路由函式的每一條分支。
- 三個案例各跑一次完整流程，確認走過的節點順序正確。

## 執行

使用 Python 3.11 以上。`requirements.txt` 的套件版本以 `==` 鎖定；`langgraph` 使用 1.2.25，其他套件鎖定實作時安裝並通過測試的版本。

```bash
pip install -r requirements.txt
streamlit run app.py
pytest
```

啟動方式固定為 `streamlit run app.py`，使用者介面頁由主頁或側邊欄切換進入；不要直接啟動 `pages/user_interface.py`（返回主頁的按鈕會找不到 `app.py`）。
