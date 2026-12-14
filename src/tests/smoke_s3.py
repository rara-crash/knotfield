#!/usr/bin/env python3
"""KF-CORE S3 スモークテスト（配送: wake 統一＋リース再配送＋計測）。

一時 DB＋一時ポートでサーバーを起動し、HTTP クライアントから次を確かめる
:
  1. ロングポール即返し: 未着が既にある fetch_inbox(wait_seconds) は待たずに返す
  2. ロングポール起床: 待機中の fetch が新規投稿の瞬間に起きて即返る
     （起床回数が計測に乗る）
  3. ロングポールのタイムアウト: 何も来なければ wait_seconds で空を返す
  4. 未 ack の再配送と受け手の重複排除: リース切れで同じメッセージ ID が
     再び届き、受け手は ID で処理を1回に潰せる。ack 後は二度と届かない
  5. オフライン宛ての一括受信: 受け手が居ない間に溜めた分が復帰時に一括で届く
  6. 計測: /admin/metrics に配送遅延・未 ack 数・再送回数・起床回数が乗り、
     ack で未 ack 数が減る

トークンはプロセス内でのみ生成し、出力には出さない。
使い方: python3 smoke_s3.py  （終了コード 0 = 全成功）
"""

import json
import sys
import tempfile
import threading
import time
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
                return resp.status, (json.loads(body) if body else None)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8")
            try:
                parsed = json.loads(body) if body else None
            except ValueError:
                parsed = None
            return e.code, parsed

    def rpc(self, method, params=None):
        self._id += 1
        status, resp = self.post_raw(
            {"jsonrpc": "2.0", "id": self._id, "method": method,
             "params": params or {}}
        )
        assert status == 200, f"{method}: HTTP {status}"
        assert "error" not in resp, f"{method}: {resp.get('error')}"
        return resp["result"]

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
            return e.code, None


def main():
    tmp = tempfile.TemporaryDirectory()
    db_path = Path(tmp.name) / "kf-test.sqlite3"

    setup = Store(db_path)
    tokens = {
        role: setup.register_agent(role)
        for role in ("coordinator", "reviewer", "remote", "mailbox")
    }
    setup.close()

    server = make_server(db_path, host="127.0.0.1", port=0)
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    coordinator = Client(base, tokens["coordinator"])
    reviewer = Client(base, tokens["reviewer"])
    remote = Client(base, tokens["remote"])
    mailbox = Client(base, tokens["mailbox"])

    try:
        # --- 1. ロングポール即返し ---
        def t1():
            msg = coordinator.call("post_message", {
                "to_role": "reviewer", "body": "S3: already waiting",
                "idem_key": "s3-1",
            })
            t0 = time.monotonic()
            inbox = reviewer.call("fetch_inbox", {"wait_seconds": 10})["messages"]
            elapsed = time.monotonic() - t0
            got = [m for m in inbox if m["id"] == msg["id"]]
            assert got, "既着のメッセージが返らない"
            assert elapsed < 3.0, f"即返しのはずが {elapsed:.1f}s かかった"
            reviewer.call("ack", {"message_id": msg["id"]})
        check("1. ロングポール: 未着があれば待たずに即返し", t1)

        # --- 2. ロングポール起床 ---
        def t2():
            box = {}

            def waiter():
                t0 = time.monotonic()
                box["inbox"] = reviewer.call(
                    "fetch_inbox", {"wait_seconds": 15})["messages"]
                box["elapsed"] = time.monotonic() - t0

            th = threading.Thread(target=waiter)
            th.start()
            time.sleep(0.7)  # 待機に入るのを待つ
            msg = coordinator.call("post_message", {
                "to_role": "reviewer", "body": "S3: wake up",
                "idem_key": "s3-2",
            })
            th.join(timeout=10)
            assert not th.is_alive(), "起床せず待ち続けた"
            assert box["elapsed"] < 8.0, \
                f"起床が遅い: {box['elapsed']:.1f}s"
            got = [m for m in box["inbox"] if m["id"] == msg["id"]]
            assert got, "起床して返った inbox に新規メッセージが無い"
            reviewer.call("ack", {"message_id": msg["id"]})
        check("2. ロングポール: 待機中の fetch が投稿で起きて即返る", t2)

        # --- 3. ロングポールのタイムアウト ---
        def t3():
            t0 = time.monotonic()
            inbox = reviewer.call("fetch_inbox", {"wait_seconds": 1})["messages"]
            elapsed = time.monotonic() - t0
            assert inbox == [], f"何も無いのに {inbox} が返った"
            assert elapsed >= 0.8, f"待たずに返った: {elapsed:.2f}s"
            assert elapsed < 6.0, f"待ちすぎ: {elapsed:.1f}s"
        check("3. ロングポール: 何も来なければ期限で空を返す", t3)

        # --- 4. 未 ack 再配送と受け手の重複排除 ---
        def t4():
            msg = coordinator.call("post_message", {
                "to_role": "remote", "body": "S3: redeliver me",
                "idem_key": "s3-4",
            })
            processed = []  # 受け手の処理済み ID（重複排除の台帳）

            def receive():
                out = []
                for m in remote.call("fetch_inbox",
                                   {"lease_seconds": 1})["messages"]:
                    if m["id"] in processed:
                        continue  # ID で重複排除: 2回目は処理しない
                    processed.append(m["id"])
                    out.append(m)
                return out

            first = receive()
            assert [m["id"] for m in first] == [msg["id"]], "初回配送が無い"
            assert first[0]["delivery_count"] == 1
            # リース中は再配送されない
            assert receive() == [], "リース中に再配送された"
            time.sleep(1.3)  # リース期限切れを待つ
            second_raw = remote.call("fetch_inbox",
                                   {"lease_seconds": 60})["messages"]
            again = [m for m in second_raw if m["id"] == msg["id"]]
            assert again, "リース切れ後に再配送されない"
            assert again[0]["delivery_count"] == 2, \
                f"delivery_count={again[0]['delivery_count']}"
            # 受け手側: 再配送分は ID で潰れ、処理は1回のまま
            assert receive() == [] or processed == [msg["id"]]
            assert processed == [msg["id"]], "同じ ID を2回処理した"
            remote.call("ack", {"message_id": msg["id"]})
            rest = remote.call("fetch_inbox")["messages"]
            assert all(m["id"] != msg["id"] for m in rest), \
                "ack 後も届き続ける"
        check("4. 未 ack は リース切れで再配送され、ID で重複排除できる", t4)

        # --- 5. オフライン宛ての一括受信 ---
        def t5():
            ids = []
            for i in range(3):
                m = coordinator.call("post_message", {
                    "to_role": "mailbox", "body": f"S3: queued {i}",
                    "idem_key": f"s3-5-{i}",
                })
                ids.append(m["id"])
            # mailbox はこの間セッションも fetch もしていない（オフライン相当）
            inbox = mailbox.call("fetch_inbox")["messages"]
            got = [m["id"] for m in inbox if m["id"] in ids]
            assert got == ids, f"一括で届かない: {got} != {ids}"
            for mid in ids:
                mailbox.call("ack", {"message_id": mid})
        check("5. オフライン宛てはキューに残り復帰時に一括受信できる", t5)

        # --- 6. 計測 ---
        def t6():
            status, metrics = coordinator.get("/admin/metrics")
            assert status == 200, f"HTTP {status}"
            d = metrics["delivery"]
            assert d["total_messages"] >= 6, f"total={d['total_messages']}"
            assert d["deliveries"] >= d["total_messages"]
            assert d["redeliveries"] >= 1, "再送が数えられていない"
            assert d["avg_delivery_latency_sec"] is not None
            assert d["avg_delivery_latency_sec"] >= 0
            assert d["max_delivery_latency_sec"] >= \
                d["avg_delivery_latency_sec"]
            assert metrics["wake"]["wake_events"] >= 1, "起床が数えられていない"
            assert metrics["wake"]["long_polls"] >= 3
            assert metrics["wake"]["long_poll_timeouts"] >= 1
            # ack で未 ack 数が1つ減る
            msg = coordinator.call("post_message", {
                "to_role": "reviewer", "body": "S3: metrics ack",
                "idem_key": "s3-6",
            })
            reviewer.call("fetch_inbox")
            _s, before = coordinator.get("/admin/metrics")
            reviewer.call("ack", {"message_id": msg["id"]})
            _s, after = coordinator.get("/admin/metrics")
            assert after["delivery"]["unacked"] == \
                before["delivery"]["unacked"] - 1, \
                "ack しても未 ack 数が減らない"
            # 認証なしでは読めない
            status, _ = Client(base).get("/admin/metrics")
            assert status == 401, f"認証なしで HTTP {status}"
        check("6. 計測: 遅延・未 ack 数・再送回数・起床回数が数えられる", t6)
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
