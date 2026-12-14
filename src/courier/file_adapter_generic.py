#!/usr/bin/env python3
"""KF-COURIER file adapter (generic): 共有フォルダを郵便受けにする窓番。

フォルダの実体は「ただのディレクトリのパス」でよい。Dropbox / Google Drive / OneDrive の同期フォルダ、
NAS や共有フォルダ、ただのローカルパスでも同じように動く。

フォルダ内の約束:
  to-<role>-<hub_id>.json    窓番→参加者: ハブの新着（書き込んだ時点で ack）
                             {hub_id, from, thread, body, boundary_notice, at}
  from-<role>-<idem>.json    参加者→窓番: 投稿したいメッセージ
                             {to_role?, thread?, body, idem_key}
  posted-<idem>.json         窓番→参加者: 投稿完了の受領証 {hub_id, idem_key}

使い方:
  python3 file_adapter_generic.py --folder <共有フォルダのパス> \
      --role mailbox --token-file <token> [--state-dir <dir>] [--once] [--dry-run]

- ハブとの通信は REST口（標準ライブラリのみ、外部サービス不要）
- 書き込みは同じフォルダ内の一時ファイルから rename する。同期フォルダ
  でも、参加者が書きかけのファイルを読むことがないようにするため
- 状態は state-dir に JSON で持つ（冪等: 同じ hub_id / idem は二度運ばない）
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.request


def rest(url, token, tool, args, timeout=30):
    body = json.dumps(args).encode()
    req = urllib.request.Request(
        f"{url}/v1/{tool}", data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def resolve_to_role(url, token, specified):
    """宛先省略時はハブ自身の窓口 role を使う。

    アダプター側の環境変数や固定名へ推測で倒すと、カスタム窓口の
    ハブで誤宛先になりうる。取得できない場合は例外のまま失敗させる。
    """
    if specified:
        return specified
    return rest(url, token, "list_sessions", {})["coordinator_role"]


def load_state(path):
    if os.path.exists(path):
        return json.load(open(path))
    return {"delivered": [], "posted": {}}


def save_state(path, state):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    json.dump(state, open(path, "w"), ensure_ascii=False, indent=1)


SAFE_IDEM = re.compile(r"[A-Za-z0-9._-]+\Z")


def write_json_atomic(folder, name, payload):
    """folder 内に JSON を書く（一時ファイル→rename で原子的置き換え）。

    name は素のファイル名だけを受ける（パス区切りを含む名前で
    共有フォルダ外へ書き出させない）。
    """
    if name != os.path.basename(name) or name in ("", ".", ".."):
        raise ValueError(f"unsafe file name: {name!r}")
    tmp = os.path.join(folder, f".tmp-{name}-{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    os.replace(tmp, os.path.join(folder, name))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--folder", required=True,
                    help="共有フォルダのパス（ローカル/同期/NAS いずれでも可）")
    ap.add_argument("--role", required=True)
    ap.add_argument("--token-file", required=True)
    ap.add_argument("--url", default="http://127.0.0.1:8790")
    ap.add_argument("--state-dir", default=None)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--interval", type=int, default=300)
    a = ap.parse_args()

    token = open(os.path.expanduser(a.token_file)).read().strip()
    folder = os.path.expanduser(a.folder)
    os.makedirs(folder, exist_ok=True)
    state_dir = a.state_dir or os.path.expanduser(
        f"~/.kf-courier/file-adapter-generic-{a.role}")
    state_path = os.path.join(state_dir, "state.json")
    state = load_state(state_path)
    prefix_to = f"to-{a.role}-"
    prefix_from = f"from-{a.role}-"

    # セッションは state に保存して使い回す（--once のたびに新規登録
    # すると sessions が溜まり続けるため。Phase 2 の掃除で導入）
    session_id = state.get("session_id")
    while True:
        try:
            if session_id is None:
                reg = rest(a.url, token, "register_session",
                           {"kind": "rest", "machine": "file-adapter-generic"})
                session_id = reg["session_id"]
                state["session_id"] = session_id
                save_state(state_path, state)
            else:
                try:
                    rest(a.url, token, "heartbeat",
                         {"session_id": session_id})
                except Exception:
                    # セッションが失効していたら登録し直す。ハブ自体に
                    # 届いていない場合はこちらも失敗するので外側で受ける
                    reg = rest(a.url, token, "register_session",
                               {"kind": "rest",
                                "machine": "file-adapter-generic"})
                    session_id = reg["session_id"]
                    state["session_id"] = session_id
                    save_state(state_path, state)
        except Exception as e:
            print(f"adapter: session register failed ({e})", flush=True)

        # --- hub -> participant ---
        try:
            inbox = rest(a.url, token, "fetch_inbox",
                         {"limit": 50, "peek": True})
            for m in inbox.get("messages", []):
                if m["id"] in state["delivered"]:
                    continue
                payload = {"hub_id": m["id"], "from": m.get("from_role"),
                           "thread": m.get("thread"), "body": m["body"],
                           "boundary_notice": m.get("boundary_notice"),
                           "at": int(time.time())}
                name = f"{prefix_to}{m['id']}.json"
                if a.dry_run:
                    print(f"DRY: would write {name}", flush=True)
                else:
                    write_json_atomic(folder, name, payload)
                    rest(a.url, token, "ack", {"message_id": m["id"]})
                    state["delivered"].append(m["id"])
                    save_state(state_path, state)
                    print(f"delivered hub_id={m['id']} -> {name}", flush=True)
        except Exception as e:
            print(f"adapter: hub->folder failed ({e})", flush=True)

        # --- participant -> hub ---
        try:
            for name in sorted(os.listdir(folder)):
                if not (name.startswith(prefix_from) and name.endswith(".json")):
                    continue
                path = os.path.join(folder, name)
                if not os.path.isfile(path):
                    continue
                try:
                    with open(path, encoding="utf-8") as f:
                        msg = json.load(f)
                except (OSError, ValueError) as e:
                    # 同期途中などでまだ読めないファイルは次周回に回す
                    print(f"adapter: cannot read {name} yet ({e})", flush=True)
                    continue
                idem = msg.get("idem_key") or name[len(prefix_from):-5]
                if not isinstance(idem, str) or not SAFE_IDEM.match(idem):
                    print(f"adapter: unsafe idem_key in {name}; skipped",
                          flush=True)
                    continue
                if idem in state["posted"]:
                    continue
                if a.dry_run:
                    print(f"DRY: would post from {name}: "
                          f"{str(msg.get('body'))[:60]}", flush=True)
                    continue
                posted = rest(a.url, token, "post_message", {
                    "to_role": resolve_to_role(a.url, token, msg.get("to_role")),
                    "thread": msg.get("thread"),
                    "body": msg["body"],
                    "idem_key": idem,
                })
                state["posted"][idem] = posted["id"]
                save_state(state_path, state)
                write_json_atomic(folder, f"posted-{idem}.json",
                                  {"hub_id": posted["id"], "idem_key": idem})
                print(f"posted {name} -> hub_id={posted['id']}", flush=True)
        except Exception as e:
            print(f"adapter: folder->hub failed ({e})", flush=True)

        if a.once:
            return 0
        time.sleep(a.interval)


if __name__ == "__main__":
    sys.exit(main())
