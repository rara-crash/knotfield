#!/usr/bin/env python3
"""KF-CORE S8 スモーク（Phase 2: /admin/overview ダッシュボード用データ口）。

確かめること:
  1. 無認証は 401、オーナー以外（coordinator 以外）は 403
  2. オーナーは集約（agents+sessions / instructions / messages /
     metrics / memory）を1回で取れる
  3. attention に失敗した指示が入る
  4. 応答のどこにもトークン平文・ハッシュが含まれない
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


def get(base, path, token=None, expect=200):
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(f"{base}{path}", method="GET",
                                 headers=headers)
    try:
        with urllib.request.urlopen(req) as r:
            assert r.status == expect, r.status
            return r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        assert e.code == expect, f"GET {path}: HTTP {e.code}"
        return e.read().decode("utf-8")


def main():
    tmp = tempfile.TemporaryDirectory()
    db_path = Path(tmp.name) / "kf-test.sqlite3"
    setup = Store(db_path)
    t_coordinator = setup.register_agent("coordinator")
    t_remote = setup.register_agent("remote")
    setup.register_session("remote", kind="rest", machine="remote-vm")
    setup.post_message("coordinator", "概要テスト本文", to_role="remote",
                       thread="s8", idem_key="s8-1")
    ins = setup.create_instruction("coordinator", "remote", "失敗する指示")
    setup.update_instruction(ins["id"], "acked", actor_role="remote")
    setup.update_instruction(ins["id"], "in_progress", actor_role="remote")
    setup.update_instruction(ins["id"], "failed", actor_role="remote")
    setup.remember("team/test", "s8", "coordinator")
    setup.close()

    server = make_server(db_path, host="127.0.0.1", port=0)
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{port}"
    try:
        def c_auth():
            get(base, "/admin/overview", expect=401)
            get(base, "/admin/overview", token=t_remote, expect=403)
        check("overview: 401 unauthenticated / 403 non-owner", c_auth)

        def c_shape():
            ov = json.loads(get(base, "/admin/overview", token=t_coordinator))
            for key in ("generated_at", "agents", "attention",
                        "instructions", "messages", "metrics", "memory"):
                assert key in ov, key
            remote = [a for a in ov["agents"] if a["role"] == "remote"]
            assert remote and remote[0]["sessions"], ov["agents"]
            assert remote[0]["sessions"][0]["presence"] in (
                "online", "away", "offline")
            assert any(m["body"] == "概要テスト本文"
                       for m in ov["messages"])
            assert any(i["id"] == ins["id"] for i in ov["instructions"])
        check("overview: aggregate shape with sessions/messages", c_shape)

        def c_attention():
            ov = json.loads(get(base, "/admin/overview", token=t_coordinator))
            failed = ov["attention"]["failed_instructions"]
            assert any(i["id"] == ins["id"] for i in failed), failed
        check("overview: failed instruction lands in attention", c_attention)

        def c_no_secrets():
            raw = get(base, "/admin/overview", token=t_coordinator)
            assert t_coordinator not in raw and t_remote not in raw
            assert "token_hash" not in raw
        check("overview: no token material anywhere", c_no_secrets)
    finally:
        server.shutdown()

    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
