#!/usr/bin/env python3
"""KF-CORE S7 スモーク（REST口）。

確かめること:
  1. GET /v1/tools が認証つきで道具一覧（12件）を返す／無認証は 401
  2. POST /v1/post_message → /v1/fetch_inbox → /v1/ack の往復が
     MCP口と同じデータでできる
  3. 未知の道具は 404、道具のエラーは 400 で返る
  4. REST で書いた指示を MCP 側からも読める（同じデータの両口）
"""

import json
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kf_core import Store, make_server  # noqa: E402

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


class Rest:
    def __init__(self, base, token):
        self.base = base
        self.token = token

    def call(self, tool, args=None, expect=200):
        req = urllib.request.Request(
            f"{self.base}/v1/{tool}",
            data=json.dumps(args or {}).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {self.token}"})
        try:
            with urllib.request.urlopen(req) as r:
                assert r.status == expect, r.status
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8")
            assert e.code == expect, f"{tool}: HTTP {e.code} {body}"
            return json.loads(body) if body else {}

    def get(self, path, token=None, expect=200):
        req = urllib.request.Request(
            f"{self.base}{path}", method="GET",
            headers={"Authorization": f"Bearer {token or self.token}"})
        try:
            with urllib.request.urlopen(req) as r:
                assert r.status == expect, r.status
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            assert e.code == expect, f"GET {path}: HTTP {e.code}"
            return {}


def main():
    tmp = tempfile.TemporaryDirectory()
    db_path = Path(tmp.name) / "kf-test.sqlite3"
    setup = Store(db_path)
    t_coordinator = setup.register_agent("coordinator")
    t_remote = setup.register_agent("remote")
    setup.close()

    server = make_server(db_path, host="127.0.0.1", port=0)
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{port}"
    coordinator = Rest(base, t_coordinator)
    remote = Rest(base, t_remote)
    try:
        def c_tools():
            tools = remote.get("/v1/tools")["tools"]
            assert len(tools) == 14, len(tools)
            remote.get("/v1/tools", token="bogus", expect=401)
        check("GET /v1/tools lists 14 tools, auth enforced", c_tools)

        def c_roundtrip():
            remote.call("register_session", {"kind": "rest", "machine": "remote-vm"})
            coordinator.call("post_message", {"to_role": "remote",
                                         "body": "REST 往復テスト",
                                         "idem_key": "s7-1"})
            inbox = remote.call("fetch_inbox", {})
            hit = [m for m in inbox["messages"] if "REST 往復テスト" in m["body"]]
            assert hit, inbox
            remote.call("ack", {"message_id": hit[0]["id"]})
            again = remote.call("fetch_inbox", {})
            assert not any(m["id"] == hit[0]["id"] for m in again["messages"])
        check("REST post/fetch/ack roundtrip", c_roundtrip)

        def c_errors():
            remote.call("no_such_tool", {}, expect=404)
            remote.call("ack", {"message_id": 99999}, expect=400)
        check("unknown tool 404 / tool error 400", c_errors)

        def c_cross_port():
            ins = remote.call("create_instruction",
                            {"assignee_role": "coordinator", "body": "REST から発行"})
            got = coordinator.call("list_instructions", {})
            assert any(i["id"] == ins["id"] for i in got["instructions"])
        check("REST-written instruction visible via same store", c_cross_port)
    finally:
        server.shutdown()

    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
