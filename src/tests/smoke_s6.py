#!/usr/bin/env python3
"""KF-CORE S6 スモーク（指示の読み道具＋文字コードの固定）。

発端: 実装担当からの報告（2026-11-27）— (1) 指示オブジェクトを読む道具が
無く、担当者が本文を確認できない。(2) 応答の Content-Type に charset が無く、
クライアント側（PowerShell 5.1 等）が日本語を誤読する。

確かめること:
  1. tools/list に10道具ある（8＋get_instruction/list_instructions）
  2. 応答ヘッダー Content-Type に charset=utf-8 が付く
  3. get_instruction で担当者が本文を読める／無関係のロールは読めない
  4. list_instructions は自分の関係分だけを返し、state で絞れる
  5. 日本語の往復（post→fetch）が化けずに一致する
"""

import json
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from kf_core import Store, make_server  # noqa: E402
from smoke_s2 import Client  # noqa: E402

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


def main():
    tmp = tempfile.TemporaryDirectory()
    db_path = Path(tmp.name) / "kf-test.sqlite3"
    setup = Store(db_path)
    t_coordinator = setup.register_agent("coordinator")
    t_worker = setup.register_agent("worker")
    t_reviewer = setup.register_agent("reviewer")
    setup.close()

    server = make_server(db_path, host="127.0.0.1", port=0)
    port = server.server_address[1]
    import threading
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{port}"
    coordinator = Client(base, t_coordinator)
    worker = Client(base, t_worker)
    reviewer = Client(base, t_reviewer)
    try:
        coordinator.rpc("initialize", {})

        def c_tools_count():
            names = {t["name"] for t in coordinator.rpc("tools/list")["tools"]}
            assert "get_instruction" in names and "list_instructions" in names, names
            assert "remember" in names and "recall" in names, names
            assert len(names) == 14, names
        check("tools/list has 14 tools incl. claim + memory", c_tools_count)

        def c_memory_roundtrip():
            coordinator.call("remember", {"key": "team/name-cli",
                                     "value": "CLI担当"})
            got = worker.call("recall", {"key": "team/name-cli"})
            assert got["value"] == "CLI担当", got
            assert got["author_role"] == "coordinator", got
            reviewer.call("remember", {"key": "team/name-cli",
                                   "value": "CLI担当（上書き）"})
            got2 = coordinator.call("recall", {"key": "team/name-cli"})
            assert got2["value"] == "CLI担当（上書き）", got2
            all_entries = coordinator.call("recall", {})
            assert any(e["key"] == "team/name-cli"
                       for e in all_entries["entries"])
        check("shared memory remember/recall + overwrite", c_memory_roundtrip)

        def c_session_attribution():
            worker.call("register_session",
                        {"kind": "mcp", "machine": "attr-test"})
            sessions = worker.call("list_sessions", {})
            mine = [s for s in sessions["sessions"]
                    if s["role"] == "worker" and s.get("machine") == "attr-test"]
            assert mine, sessions
            sid = mine[0]["session_id"]
            coordinator.call("post_message", {"to_role": "worker",
                                         "body": "帰属テスト",
                                         "idem_key": "s6-attr-1"})
            inbox = worker.call("fetch_inbox", {"session_id": sid})
            hit = [m for m in inbox["messages"] if "帰属テスト" in m["body"]]
            assert hit, inbox
            assert hit[0].get("leased_by_session") == sid, hit[0]
        check("fetch lease records session_id (s29)", c_session_attribution)

        def c_charset():
            _s, headers, _r = coordinator.post_raw(
                {"jsonrpc": "2.0", "id": 99, "method": "tools/list"})
            ct = headers.get("Content-Type", "")
            assert "charset=utf-8" in ct, ct
        check("Content-Type carries charset=utf-8", c_charset)

        ins = coordinator.call("create_instruction", {
            "assignee_role": "worker",
            "body": "点呼: 自己紹介を1行で投稿してください",
        })

        def c_get_by_assignee():
            got = worker.call("get_instruction", {"instruction_id": ins["id"]})
            assert got["body"] == ins["body"], got
            assert got["state"] == "issued"
        check("assignee can read instruction body", c_get_by_assignee)

        def c_get_by_stranger():
            result = reviewer.rpc("tools/call", {
                "name": "get_instruction",
                "arguments": {"instruction_id": ins["id"]}})
            assert result.get("isError"), result
        check("unrelated role cannot read instruction", c_get_by_stranger)

        def c_list_scope():
            mine = worker.call("list_instructions", {})
            assert any(i["id"] == ins["id"] for i in mine["instructions"])
            other = reviewer.call("list_instructions", {})
            assert all(i["id"] != ins["id"] for i in other["instructions"])
            only_done = worker.call("list_instructions", {"state": "done"})
            assert all(i["state"] == "done" for i in only_done["instructions"])
        check("list_instructions scoped to caller + state filter", c_list_scope)

        def c_peek_no_lease():
            coordinator.call("post_message", {"to_role": "worker",
                                         "body": "peek 確認用",
                                         "idem_key": "s6-peek-1"})
            peeked = worker.call("fetch_inbox", {"peek": True})
            hit = [m for m in peeked["messages"]
                   if "peek 確認用" in m["body"]]
            assert hit, peeked
            assert hit[0]["status"] == "queued", hit[0]["status"]
            assert hit[0]["delivery_count"] == 0, hit[0]["delivery_count"]
            real = worker.call("fetch_inbox", {})
            assert any("peek 確認用" in m["body"]
                       for m in real["messages"]), real
        check("peek returns without leasing or state change", c_peek_no_lease)

        def c_japanese_roundtrip():
            body = "文字化け確認: 「点呼」〜テスト123"
            coordinator.call("post_message", {"to_role": "worker", "body": body,
                                         "idem_key": "s6-jp-1"})
            inbox = worker.call("fetch_inbox", {})
            texts = [m["body"] for m in inbox["messages"]]
            assert any(body in t for t in texts), texts
        check("japanese message round-trips intact", c_japanese_roundtrip)
    finally:
        server.shutdown()

    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
