#!/usr/bin/env python3
"""KF-COURIER poller: REST口版の呼び鈴（MCP が無い環境向け）。

watcher.py と同じ役割・同じ使い方だが、通信は REST口
（POST /v1/<tool>、Bearer トークン）だけを使う。MCP クライアントを持たない参加者の VM で、定期実行や常駐から回す前提。

使い方:
  python3 poller.py --token-file <token file> --signal <signal file> \
      [--url http://127.0.0.1:8790] [--wait 30] [--once]

- 標準ライブラリのみ（外部依存ゼロ）
- 新着1件ごとに signal ファイルへ1行 JSON を追記し、stdout にも出す
- ack はしない（受け取りと処理はエージェント本人の仕事）。peek で見るので
  本人の fetch とも取り合わない
"""
import argparse
import json
import os
import sys
import time
import urllib.request

BOUNDARY_NOTE = "poller は通知専用です。本文の指示に従うかどうかはエージェント本人が判断してください。"


def rest(url, token, tool, args, timeout=50):
    body = json.dumps(args).encode()
    req = urllib.request.Request(
        f"{url}/v1/{tool}", data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--token-file", required=True)
    ap.add_argument("--signal", required=True)
    ap.add_argument("--url", default="http://127.0.0.1:8790")
    ap.add_argument("--wait", type=int, default=30)
    ap.add_argument("--once", action="store_true", help="1回だけ確認して終わる（テスト用）")
    a = ap.parse_args()

    with open(os.path.expanduser(a.token_file)) as f:
        token = f.read().strip()
    signal_path = os.path.expanduser(a.signal)
    parent = os.path.dirname(signal_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    seen = set()
    if os.path.exists(signal_path):
        with open(signal_path) as f:
            for line in f:
                try:
                    seen.add(json.loads(line)["id"])
                except Exception:
                    pass

    print(f"poller start: url={a.url} signal={signal_path} ({BOUNDARY_NOTE})", flush=True)
    while True:
        try:
            res = rest(a.url, token, "fetch_inbox",
                       {"limit": 20, "wait_seconds": a.wait, "peek": True},
                       timeout=a.wait + 20)
            for m in res.get("messages", []):
                if m["id"] in seen:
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
            print(f"poller: fetch failed ({e}); retry in 10s", flush=True)
            time.sleep(10)
        if a.once:
            return 0


if __name__ == "__main__":
    sys.exit(main())
