#!/usr/bin/env python3
"""KF-CORE S4 スモークテスト（常駐化まわりのうち、自動で回せる分）。

一時 DB＋一時ポートで次を確かめる:
  1. 管理 CLI の health が通り、DB 健全（quick_check=ok）が返る
  2. 管理 CLI の issue で発行 → list に載る（平文は検証用にだけ使い、
     出力には出さない）
  3. 管理 CLI の revoke で失効 → そのトークンは 401 になる
  4. GET /health が認証なしで 200・status=ok を返し、秘密情報を含まない
  5. サーバーを落として同じ DB で立て直すと、エージェント・セッション・
     在席判定（presence）が保持される（VM 入れ替え相当の永続性）
  おまけ: --token-out で書いたファイルが mode 0600 で、標準出力に
          平文が出ないこと

systemd そのもの（enable／Restart）の確認は実機で別途行い、
結果の記録はこのスクリプトの対象外。

トークンはプロセス内でのみ生成し、出力には出さない。
使い方: python3 smoke_s4.py  （終了コード 0 = 全成功）
"""

import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

SRC = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SRC))

from kf_core import make_server  # noqa: E402

RESULTS = []


def check(name, fn):
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        RESULTS.append((name, False))
        print(f"FAIL  {name}: {type(e).__name__}: {e}")
    else:
        RESULTS.append((name, True))
        print(f"PASS  {name}")


def run_admin(db_path, *argv, expect_ok=True):
    """管理 CLI をサブプロセスで実行する（実運用と同じ入口）。"""
    proc = subprocess.run(
        [sys.executable, "-m", "kf_core.admin", "--db", str(db_path),
         *argv],
        cwd=str(SRC), capture_output=True, text=True,
    )
    if expect_ok and proc.returncode != 0:
        raise AssertionError(
            f"admin {argv} failed: rc={proc.returncode} {proc.stderr}"
        )
    return proc


class Server:
    """一時ポートでサーバーを立て、閉じられるようにする小物。"""

    def __init__(self, db_path):
        self.httpd = make_server(db_path, host="127.0.0.1", port=0)
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True
        )
        self.thread.start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.hub.close()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    def rpc(self, token, method, params=None, req_id=1):
        payload = {"jsonrpc": "2.0", "id": req_id, "method": method,
                   "params": params or {}}
        req = urllib.request.Request(
            self.base + "/mcp",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {token}"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, None

    def call_tool(self, token, name, arguments=None):
        status, body = self.rpc(token, "tools/call",
                                {"name": name, "arguments": arguments or {}})
        assert status == 200, f"{name}: HTTP {status}"
        result = body["result"]
        assert not result["isError"], f"{name}: {result['content']}"
        return result["structuredContent"]

    def get_health(self):
        req = urllib.request.Request(self.base + "/health", method="GET")
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))


def main():
    tmp = Path(tempfile.mkdtemp(prefix="kf-s4-"))
    db_path = tmp / "test.sqlite3"

    # --- CLI: health（空 DB でも健全） ---
    def t1_cli_health():
        proc = run_admin(db_path, "health")
        assert "db=ok" in proc.stdout, proc.stdout
        assert "schema_version=6" in proc.stdout, proc.stdout

    check("1. 管理 CLI health: DB 健全が返る", t1_cli_health)

    # --- CLI: issue → list ---
    holder = {}

    def t2_cli_issue_and_list():
        proc = run_admin(db_path, "issue", "--role", "alice",
                         "--skills", "testing")
        token = proc.stdout.strip()
        assert token, "no token issued"
        holder["alice_token"] = token
        proc = run_admin(db_path, "list")
        assert "alice" in proc.stdout and "active" in proc.stdout, \
            proc.stdout
        assert token not in proc.stdout, "list must not leak the token"

    check("2. 管理 CLI issue → list（平文は list に出ない）", t2_cli_issue_and_list)

    # --- CLI: --token-out は 0600 で、stdout に平文を出さない ---
    def t3_token_out():
        out_file = tmp / "bob-token.txt"
        proc = run_admin(db_path, "issue", "--role", "bob",
                         "--token-out", str(out_file))
        mode = stat.S_IMODE(os.stat(out_file).st_mode)
        assert mode == 0o600, f"mode is {oct(mode)}"
        token = out_file.read_text(encoding="utf-8").strip()
        assert token, "token file is empty"
        assert token not in proc.stdout, "--token-out leaked token to stdout"
        holder["bob_token"] = token

    check("おまけ. --token-out は mode 0600・stdout に平文なし", t3_token_out)

    # --- サーバー: /health と往復、再起動で保持 ---
    server = Server(db_path)

    def t4_health_endpoint():
        status, h = server.get_health()
        assert status == 200, status
        assert h["status"] == "ok" and h["db_ok"] is True, h
        assert h["agents"] == 2, h
        blob = json.dumps(h)
        assert holder["alice_token"] not in blob
        assert "token" not in blob and "body" not in blob

    check("4. GET /health: 認証なし 200・秘密情報を含まない",
          t4_health_endpoint)

    session_holder = {}

    def t5_roundtrip_before_restart():
        out = server.call_tool(holder["alice_token"], "register_session",
                               {"machine": "smoke-s4"})
        session_holder["session_id"] = out["session_id"]
        sessions = server.call_tool(
            holder["alice_token"], "list_sessions")["sessions"]
        mine = [s for s in sessions
                if s["session_id"] == out["session_id"]]
        assert mine and mine[0]["presence"] == "online", sessions

    check("5a. 再起動前: セッション登録と在席 online", t5_roundtrip_before_restart)

    server.stop()
    server2 = Server(db_path)  # 同じ DB で立て直し（VM 入れ替え相当）

    def t6_persistence_after_restart():
        sessions = server2.call_tool(
            holder["alice_token"], "list_sessions")["sessions"]
        mine = [s for s in sessions
                if s["session_id"] == session_holder["session_id"]]
        assert mine, "session lost across restart"
        # heartbeat 直後相当の鮮度で判定が戻ること（登録時の時刻で判定）
        assert mine[0]["presence"] == "online", mine
        status, h = server2.get_health()
        assert status == 200 and h["sessions"] == 1, h

    check("5b. 再起動後: エージェント・セッション・在席判定が保持される",
          t6_persistence_after_restart)

    # --- CLI: revoke → 401 ---
    def t7_revoke():
        run_admin(db_path, "revoke", "--role", "alice")
        proc = run_admin(db_path, "list")
        line = [ln for ln in proc.stdout.splitlines()
                if ln.startswith("alice")]
        assert line and "revoked" in line[0], proc.stdout
        status, _ = server2.rpc(holder["alice_token"], "tools/list")
        assert status == 401, status
        # 他人（bob）は影響を受けない
        server2.call_tool(holder["bob_token"], "list_sessions")

    check("3. 管理 CLI revoke → 失効トークンは 401・他者は無事", t7_revoke)

    server2.stop()

    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n=== {len(RESULTS) - len(failed)}/{len(RESULTS)} 件成功 ===")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
