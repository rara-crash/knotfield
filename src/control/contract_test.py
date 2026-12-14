#!/usr/bin/env python3
"""KNOTFIELD 契約セルフテスト（参加の合格ライン）。

稼働中のハブに対して、使い捨ての probe エージェントで REST 口の
往復を一通り確かめ、項目ごとに GREEN / RED を出す。セットアップ
ウィザードの最終段と、新規参加者の受け入れ判定に使う。

  python3 contract_test.py [--url http://127.0.0.1:8790] [--db PATH]

probe の後始末: セッションとエージェント行は削除する（probe 宛ての
連絡・指示は監査として残る）。
"""
import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kf_core import Store  # noqa: E402

PROBE = "contract-probe"
RESULTS = []


def check(name, fn):
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        RESULTS.append(False)
        print(f"RED    {name}: {type(e).__name__}: {e}")
    else:
        RESULTS.append(True)
        print(f"GREEN  {name}")


def rest(base, token, tool, args=None, expect=200):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        f"{base}/v1/{tool}",
        data=json.dumps(args or {}).encode("utf-8"), method="POST",
        headers=headers)
    try:
        with urllib.request.urlopen(req) as r:
            assert r.status == expect, r.status
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8")
        assert e.code == expect, f"{tool}: HTTP {e.code} {body}"
        return json.loads(body) if body else {}


def get(base, path, token=None, expect=200):
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(f"{base}{path}", method="GET",
                                 headers=headers)
    try:
        with urllib.request.urlopen(req) as r:
            assert r.status == expect, r.status
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        assert e.code == expect, f"GET {path}: HTTP {e.code}"
        return {}


def cleanup(store):
    with store.conn:
        store.conn.execute(
            "DELETE FROM sessions WHERE role = ?", (PROBE,))
        store.conn.execute(
            "DELETE FROM agents WHERE role = ?", (PROBE,))
        store.conn.execute(
            "DELETE FROM memory WHERE key = ?",
            ("contract-probe/last-run",))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8790")
    ap.add_argument("--db", default=str(
        Path(__file__).resolve().parents[2] / "data" / "kf-core.sqlite3"))
    a = ap.parse_args()

    store = Store(a.db)
    cleanup(store)  # 前回の残りがあっても素の状態から始める
    token = store.register_agent(PROBE, _internal=True)
    run = str(int(time.time()))
    try:
        def c_health():
            h = get(a.url, "/health")
            assert h["status"] == "ok" and h["db_ok"], h
        check("hub health ok", c_health)

        def c_auth():
            get(a.url, "/v1/tools", expect=401)
            get(a.url, "/v1/tools", token="bogus", expect=401)
        check("unauthenticated / bogus token rejected (401)", c_auth)

        def c_tools():
            tools = get(a.url, "/v1/tools", token=token)["tools"]
            assert len(tools) == 14, len(tools)
        check("tools list = 14", c_tools)

        sid = {}

        def c_session():
            reg = rest(a.url, token, "register_session",
                       {"kind": "rest", "machine": "contract-test"})
            sid["id"] = reg["session_id"]
            rest(a.url, token, "heartbeat", {"session_id": sid["id"]})
        check("register_session + heartbeat", c_session)

        mid = {}

        def c_message():
            msg = rest(a.url, token, "post_message",
                       {"to_role": PROBE, "body": "契約テスト往復",
                        "idem_key": f"probe-{run}"})
            mid["id"] = msg["id"]
            inbox = rest(a.url, token, "fetch_inbox", {})
            hit = [m for m in inbox["messages"] if m["id"] == mid["id"]]
            assert hit, inbox
            rest(a.url, token, "ack", {"message_id": mid["id"]})
            again = rest(a.url, token, "fetch_inbox", {})
            assert not any(m["id"] == mid["id"]
                           for m in again["messages"])
        check("post -> fetch -> ack roundtrip", c_message)

        def c_dedup():
            msg = rest(a.url, token, "post_message",
                       {"to_role": PROBE, "body": "契約テスト往復",
                        "idem_key": f"probe-{run}"})
            assert msg["id"] == mid["id"], msg
        check("same idem_key deduplicates", c_dedup)

        iid = {}

        def c_instruction():
            ins = rest(a.url, token, "create_instruction",
                       {"assignee_role": PROBE, "body": "契約テスト指示"})
            iid["id"] = ins["id"]
            rest(a.url, token, "claim_instruction",
                 {"instruction_id": iid["id"], "lease_seconds": 60})
            rest(a.url, token, "update_instruction",
                 {"instruction_id": iid["id"], "state": "acked"})
            rest(a.url, token, "update_instruction",
                 {"instruction_id": iid["id"], "state": "input_required"})
            rest(a.url, token, "update_instruction",
                 {"instruction_id": iid["id"], "state": "in_progress"})
            done = rest(a.url, token, "update_instruction",
                        {"instruction_id": iid["id"], "state": "done"})
            assert done["state"] == "done"
            assert done["claimed_by_role"] is None, done
        check("instruction lifecycle incl. claim + input_required",
              c_instruction)

        def c_memory():
            rest(a.url, token, "remember",
                 {"key": "contract-probe/last-run", "value": run})
            got = rest(a.url, token, "recall",
                       {"key": "contract-probe/last-run"})
            assert got["value"] == run, got
        check("remember / recall roundtrip", c_memory)
    finally:
        cleanup(store)
        store.close()

    ok = sum(RESULTS)
    print(f"\n{ok}/{len(RESULTS)} GREEN")
    print("CONTRACT: PASS" if ok == len(RESULTS) else "CONTRACT: FAIL")
    return 0 if ok == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
