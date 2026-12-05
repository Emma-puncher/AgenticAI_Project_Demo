"""協定日誌：記錄 MCP tools/call（JSON-RPC 2.0）與 A2A 訊息，供展示介面列出。

單人展示用，模組層級的 list；重新開始或切換案例時呼叫 reset()。
注意：展示用日誌會顯示完整 JSON（含財務數字）；正式環境的 MCP 日誌只記工具名稱、參數雜湊與 calc_version。
"""
import copy
import json

A2A_VERSION = "1.0"  # A2A 規格要求 client 以 header 帶版本（body 內沒有），此處記在 transport

CH_MAIN = "主系統 ↔ Agent 4"
CH_INTERNAL = "Agent 4 內部（模擬）"

LOG: list = []
_mcp_id = 0


def reset() -> None:
    global _mcp_id
    LOG.clear()
    _mcp_id = 0


def call_mcp_tool(server: str, tool: str, fn, arguments: dict):
    """執行工具函式，並記錄 MCP 格式的 tools/call 請求與回應。回傳工具的結果（dict）。

    展示版不架設真的 MCP Server：fn 是一般 Python 函式，server 名稱只用於標示。
    """
    global _mcp_id
    _mcp_id += 1
    request = {"jsonrpc": "2.0", "id": _mcp_id, "method": "tools/call",
               "params": {"name": tool, "arguments": arguments}}
    result = fn(**arguments)
    response = {"jsonrpc": "2.0", "id": _mcp_id,
                "result": {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                           "structuredContent": result, "isError": False}}
    LOG.append({"seq": len(LOG) + 1, "kind": "MCP", "server": server, "tool": tool,
                "request": copy.deepcopy(request), "response": copy.deepcopy(response)})
    return result


def log_a2a(direction: str, body: dict, channel: str = CH_MAIN, note: str | None = None) -> None:
    """記錄一筆 A2A 訊息。direction 例如「主系統 → Agent 4」。"""
    LOG.append({"seq": len(LOG) + 1, "kind": "A2A", "channel": channel, "direction": direction,
                "transport": {"A2A-Version": A2A_VERSION}, "note": note,
                "body": copy.deepcopy(body)})
