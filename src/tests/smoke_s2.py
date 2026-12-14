#!/usr/bin/env python3
"""KF-CORE S2 スモークテスト（MCP口／Streamable HTTP 最小実装）。

一時 DB＋一時ポートでサーバーを起動し、HTTP クライアントから次を確かめる:
  1. initialize が通り、serverInfo と Mcp-Session-Id が返る
  2. tools/list に14道具がある（契約: 品質ゲート2）
  3. トークン無し／不正トークンは 401 で拒否される
  4. register_session→post_message→fetch_inbox→ack の往復
     （fetch_inbox には境界文言が乗り、ack 後は再び取れない）
  5. create_instruction→update_instruction で acked へ進む
  おまけ: notifications/initialized が 202 / 不正遷移は isError で返る /
          接続スニペットの形（値は表示しない）/ GET /mcp は 405

トークンはプロセス内でのみ生成し、出力には出さない。
使い方: python3 smoke_s2.py  （終了コード 0 = 全成功）
"""

import json
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kf_core import Store, make_claude_code_snippet, make_server  # noqa: E402
from kf_core.store import BOUNDARY_NOTICE  # noqa: E402

RESULTS = []
EXPECTED_TOOLS = {
    "register_session", "heartbeat", "list_sessions", "post_message",
    "fetch_inbox", "ack", "create_instruction", "update_instruction",
    "get_instruction", "list_instructions", "remember", "recall",
    "claim_instruction", "release_claim",
}


def check(name, fn):
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        RESULTS.append((name, False))
        print(f"FAIL  {name}: {type(e).__name__}: {e}")
    else:
        RESULTS.append((name, True))
        print(f"PASS  {name}")


class Client:
    def __init__(self, base_url, token=None):
        self.base_url = base_url
        self.token = token
        self._id = 0

    def _headers(self):
        h = {"Content-Type": "application/json",
             "Accept": "application/json, text/event-stream"}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

    def post_raw(self, payload):
        req = urllib.request.Request(
            self.base_url + "/mcp",
            data=json.dumps(payload).encode("utf-8"),
            headers=self._headers(),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req) as resp:
                body = resp.read().decode("utf-8")
                return resp.status, resp.headers, \
                    (json.loads(body) if body else None)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8")
            try:
                parsed = json.loads(body) if body else None
            except ValueError:
                parsed = None
            return e.code, e.headers, parsed

    def rpc(self, method, params=None):
        self._id += 1
        status, _headers, resp = self.post_raw(
            {"jsonrpc": "2.0", "id": self._id, "method": method,
             "params": params or {}}
        )
        assert status == 200, f"{method}: HTTP {status}"
        assert "error" not in resp, f"{method}: {resp.get('error')}"
        return resp["result"]

    def notify(self, method):
        status, _h, _r = self.post_raw(
            {"jsonrpc": "2.0", "method": method}
        )
        return status

    def call(self, name, arguments=None):
        result = self.rpc("tools/call",
                          {"name": name, "arguments": arguments or {}})
        assert not result.get("isError"), \
            f"{name} がエラー: {result['content'][0]['text']}"
        return result["structuredContent"]

    def get(self, path):
        req = urllib.request.Request(
            self.base_url + path, headers=self._headers(), method="GET"
        )
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8")
            try:
                parsed = json.loads(body) if body else None
            except ValueError:
                parsed = None
            return e.code, parsed


def main():
    tmp = tempfile.TemporaryDirectory()
    db_path = Path(tmp.name) / "kf-test.sqlite3"

    # エージェント登録とトークン発行はプロセス内だけ（管理操作の代わり）
    setup = Store(db_path)
    token_coordinator = setup.register_agent("coordinator", skills="coordinator")
    token_reviewer = setup.register_agent("reviewer", skills="implementation")
    setup.close()

    server = make_server(db_path, host="127.0.0.1", port=0)
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    coordinator = Client(base, token_coordinator)
    reviewer = Client(base, token_reviewer)
    anon = Client(base)
    bad = Client(base, "not-a-real-token")
    state = {}

    try:
        # --- 1. initialize ---
        def t1():
            status, headers, resp = coordinator.post_raw({
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-03-26",
                           "capabilities": {},
                           "clientInfo": {"name": "smoke", "version": "0"}},
            })
            assert status == 200, f"HTTP {status}"
            result = resp["result"]
            assert result["serverInfo"]["name"] == "kf-core"
            assert result["protocolVersion"] == "2025-03-26"
            assert headers.get("Mcp-Session-Id"), "session id header 無し"
            assert coordinator.notify("notifications/initialized") == 202
        check("1. initialize が通り通知が 202 で受理される", t1)

        # --- 2. tools/list ---
        def t2():
            result = coordinator.rpc("tools/list")
            names = {t["name"] for t in result["tools"]}
            assert names == EXPECTED_TOOLS, f"道具が合わない: {names}"
            for t in result["tools"]:
                assert t["inputSchema"]["type"] == "object"
        check("2. tools/list に14道具がある", t2)

        # --- 3. 認証 ---
        def t3():
            status, _h, _r = anon.post_raw(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert status == 401, f"トークン無しが HTTP {status}"
            status, _h, _r = bad.post_raw(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert status == 401, f"不正トークンが HTTP {status}"
        check("3. トークン無し／不正は 401 で拒否される", t3)

        # --- 4. メッセージ往復 ---
        def t4():
            reg = reviewer.call("register_session",
                            {"kind": "mcp", "machine": "test-pc"})
            state["reviewer_session"] = reg["session_id"]
            assert reg["role"] == "reviewer"
            hb = reviewer.call("heartbeat",
                           {"session_id": reg["session_id"]})
            assert hb["ok"]
            sessions = coordinator.call("list_sessions")["sessions"]
            mine = [s for s in sessions
                    if s["session_id"] == reg["session_id"]]
            assert mine and mine[0]["presence"] == "online"

            msg = coordinator.call("post_message", {
                "to_role": "reviewer", "body": "S2 smoke: hello reviewer",
                "idem_key": "smoke-s2-1",
            })
            state["message_id"] = msg["id"]
            inbox = reviewer.call("fetch_inbox")["messages"]
            got = [m for m in inbox if m["id"] == msg["id"]]
            assert got, "inbox に届いていない"
            assert got[0]["body"] == "S2 smoke: hello reviewer"
            assert got[0]["boundary_notice"] == BOUNDARY_NOTICE, \
                "境界文言が乗っていない"
            acked = reviewer.call("ack", {"message_id": msg["id"]})
            assert acked["ok"]
            inbox2 = reviewer.call("fetch_inbox")["messages"]
            assert all(m["id"] != msg["id"] for m in inbox2), \
                "ack 後も inbox に残っている"
        check("4. register→post→fetch→ack の往復（境界文言つき）", t4)

        # --- 5. 指示 ---
        def t5():
            ins = coordinator.call("create_instruction", {
                "assignee_role": "reviewer", "body": "S2 smoke instruction",
            })
            assert ins["state"] == "issued"
            updated = reviewer.call("update_instruction", {
                "instruction_id": ins["id"], "state": "acked",
            })
            assert updated["state"] == "acked"
            # 不正遷移（acked→done の飛ばし）は isError で返る
            result = reviewer.rpc("tools/call", {
                "name": "update_instruction",
                "arguments": {"instruction_id": ins["id"],
                              "state": "done"},
            })
            assert result.get("isError"), "不正遷移が拒否されていない"
        check("5. create→update_instruction で acked へ進む", t5)

        # --- おまけ: スニペットと GET ---
        def t6():
            snippet = make_claude_code_snippet(
                f"{base}/mcp", "dummy-token-for-shape-check")
            entry = snippet["mcpServers"]["kf-core"]
            assert entry["type"] == "http"
            assert entry["url"] == f"{base}/mcp"
            assert entry["headers"]["Authorization"].startswith("Bearer ")
            status, remote = reviewer.get("/admin/snippet")
            assert status == 200
            rentry = remote["mcpServers"]["kf-core"]
            assert rentry["url"].endswith("/mcp")
            assert rentry["headers"]["Authorization"].startswith("Bearer ")
            status, _ = reviewer.get("/mcp")
            assert status == 405, f"GET /mcp が {status}"
        check("おまけ. 接続スニペットの形と GET /mcp = 405", t6)
    finally:
        server.shutdown()
        server.hub.close()
        server.server_close()
        tmp.cleanup()

    failed = [n for n, ok in RESULTS if not ok]
    print()
    if failed:
        print(f"=== {len(RESULTS) - len(failed)}/{len(RESULTS)} 件成功"
              f"（失敗 {len(failed)} 件）===")
        return 1
    print(f"=== {len(RESULTS)}/{len(RESULTS)} 件成功 ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
