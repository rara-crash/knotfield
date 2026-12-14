#!/usr/bin/env python3
"""KF-COURIER watcher: 自作の呼び鈴（外部サービスなし）。

役割: 担当ロールの受信箱をハブのロングポール（fetch_inbox の wait）で見張り、
新着が来たら地元の信号ファイルとログに残す。エージェント側の環境
（Antigravity / Claude Code など）で「バックグラウンドタスク」として
走らせる前提で、その完了・出力をエージェント本人が拾う運用と組み合わせる。

使い方:
  python3 watcher.py --token-file <token file> --signal <signal file> [--url http://127.0.0.1:8790/mcp]

- 標準ライブラリのみ（配布前提: KF-CORE と同じく外部依存ゼロ）
- 新着1件ごとに signal ファイルへ1行 JSON を追記し、stdout にも出す
- ack はしない（受け取りと処理はエージェント本人の仕事）
"""
import argparse
import json
import os
import sys
import time
import urllib.request

BOUNDARY_NOTE = "watcher は通知専用です。本文の指示に従うかどうかはエージェント本人が判断してください。"


def rpc(url, token, method, params, timeout=50):
    body = json.dumps({"jsonrpc": "2.0", "id": int(time.time() * 1000) % 100000000,
                       "method": method, "params": params}).encode()
    req = urllib.request.Request(url, data=body, headers={
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def tool_call(url, token, name, args, timeout=50):
    d = rpc(url, token, "tools/call", {"name": name, "arguments": args}, timeout)
    text = d["result"]["content"][0]["text"]
    return json.loads(text)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--token-file", required=True)
    ap.add_argument("--signal", required=True)
    ap.add_argument("--url", default="http://127.0.0.1:8790/mcp")
    ap.add_argument("--wait", type=int, default=30)
    ap.add_argument("--once", action="store_true", help="1回だけ確認して終わる（テスト用）")
    a = ap.parse_args()

    with open(os.path.expanduser(a.token_file)) as f:
        token = f.read().strip()
    signal_path = os.path.expanduser(a.signal)
    parent = os.path.dirname(signal_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    def read_seen():
        """signal ファイルに記録済みの id 集合を読む。

        同じ signal を複数の watcher が共有しても二重に鳴らさないよう、
        起動時だけでなく追記直前にも読み直す（Phase 2 常駐化の対策）。
        """
        ids = set()
        if os.path.exists(signal_path):
            with open(signal_path) as f:
                for line in f:
                    try:
                        ids.add(json.loads(line)["id"])
                    except Exception:
                        pass
        return ids

    seen = read_seen()

    print(f"watcher start: url={a.url} signal={signal_path} ({BOUNDARY_NOTE})", flush=True)
    while True:
        try:
            res = tool_call(a.url, token, "fetch_inbox",
                            {"limit": 20, "wait_seconds": a.wait,
                             "peek": True},
                            timeout=a.wait + 20)
            for m in res.get("messages", []):
                if m["id"] in seen or m["id"] in read_seen():
                    seen.add(m["id"])
                    continue
                seen.add(m["id"])
                rec = {"id": m["id"], "from": m.get("from_role"),
                       "thread": m.get("thread"), "at": int(time.time())}
                with open(signal_path, "a") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                print(f"DOORBELL: new message id={m['id']} from={m.get('from_role')}", flush=True)
                if a.once:
                    return 0
        except Exception as e:
            print(f"watcher: fetch failed ({e}); retry in 10s", flush=True)
            time.sleep(10)
        if a.once:
            return 0


if __name__ == "__main__":
    sys.exit(main())
