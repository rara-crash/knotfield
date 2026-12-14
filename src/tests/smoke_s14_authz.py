#!/usr/bin/env python3
"""KF-CORE S14 スモーク（認可 P1、2026-12-11 監査）。

「穴が塞がる」と「通常運用が通る」の両方を見る。一時DB＋ダミー
トークン＋127.0.0.1:0 のみで、本番には触れない。
  1. origin="user" は coordinator のみ（他参加者・restricted は拒否）
  2. remember: rules/・system/・profiles/ と他人の名前空間は保護、
     自分の名前空間・共有キー・coordinator/admin は従来どおり
  3. 指示の update/claim は当事者＋窓口のみ（第三者の done/canceled/
     横取り拒否、担当・発行者・窓口は従来どおり）
  4. restricted: 指示発行・remember・coordinator 以外への投稿は不可、
     coordinator 発行指示の claim/update と coordinator への結果投稿は可
  5. HTTP: 1MiB 超は 413、通常の長文ブリーフ（約100KB）は通る、
     REST 経由でも認可が効く
"""

import importlib.util
import json
import os
import socket
import time
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kf_core import Store, make_server  # noqa: E402
from kf_core.store import ClaimConflictError  # noqa: E402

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


def denied(fn, *a, **kw):
    try:
        fn(*a, **kw)
    except PermissionError:
        return True
    return False


def main():
    tmp = tempfile.TemporaryDirectory()
    db_path = Path(tmp.name) / "kf-test.sqlite3"
    store = Store(db_path)
    tokens = {r: store.register_agent(r) for r in
              ("coordinator", "worker", "reviewer", "restricted")}
    tokens["contract-probe"] = store.register_agent(
        "contract-probe", _internal=True)
    try:
        def c_origin():
            ins = store.create_instruction("coordinator", "worker", "本人指示",
                                           origin="user")
            assert ins["origin"] == "user"
            for role in ("worker", "reviewer", "restricted"):
                assert denied(store.create_instruction, role, "reviewer",
                              "自称", origin="user"), role
            # agent 発案の相互指示は従来どおり自由
            assert store.create_instruction("reviewer", "worker", "相談")
            assert store.create_instruction("worker", "reviewer", "依頼",
                                            origin="agent")
        check("origin=user: coordinator only; agent instructions still free",
              c_origin)

        def c_remember():
            store.remember("rules/half-auto", "正本", "coordinator")
            store.remember("system/hub-name", "テスト", "admin")
            for key in ("rules/half-auto", "rules/new", "system/hub-name",
                        "profiles/reviewer", "rules", "system", "profiles",
                        "worker/status", "coordinator/notes"):
                assert denied(store.remember, key, "書き換え", "reviewer"), key
            assert store.recall("rules/half-auto")["value"] == "正本"
            # 自分の名前空間・共有キー・セルフテストの型は従来どおり
            store.remember("reviewer/status", "作業中", "reviewer")
            store.remember("team/board", "共有", "reviewer")
            store.remember("team/board", "共有2", "worker")
            store.remember("contract-probe/last-run", "1", "contract-probe")
            store.remember("profiles/reviewer", "窓口が更新", "coordinator")
            assert denied(store.remember, "restricted/x", "x", "restricted")
        check("remember: protected/other namespaces closed, shared open",
              c_remember)

        def c_party():
            ins = store.create_instruction("coordinator", "worker", "本題")
            iid = ins["id"]
            assert denied(store.claim_instruction, iid, "reviewer")
            assert denied(store.update_instruction, iid, "canceled",
                          actor_role="reviewer")
            assert denied(store.update_instruction, iid, "acked",
                          actor_role=None)  # actor 無しも fail-closed
            assert store.get_instruction(iid)["state"] == "issued"
            # 担当の通常ライフサイクル
            store.claim_instruction(iid, "worker")
            store.update_instruction(iid, "acked", actor_role="worker")
            store.update_instruction(iid, "in_progress", actor_role="worker")
            assert denied(store.update_instruction, iid, "done",
                          actor_role="reviewer")
            store.update_instruction(iid, "done", actor_role="worker")
            # 発行者による取り消し、窓口による当事者外指示の手当て
            i2 = store.create_instruction("reviewer", "worker", "古い依頼")["id"]
            store.update_instruction(i2, "canceled", actor_role="reviewer")
            i3 = store.create_instruction("reviewer", "worker", "滞留")["id"]
            store.update_instruction(i3, "canceled", actor_role="coordinator")
        check("instruction update/claim: parties+coordinator only", c_party)

        def c_restricted():
            assert denied(store.create_instruction, "restricted", "reviewer", "指示")
            assert denied(store.post_message, "restricted", "x", to_role="reviewer")
            assert denied(store.post_message, "restricted", "x", room_id="all")
            # ランナーの実利用（coordinator 発行→claim→update→結果投稿）は通る
            iid = store.create_instruction("coordinator", "restricted", "下調べ")["id"]
            store.claim_instruction(iid, "restricted")
            store.update_instruction(iid, "acked", actor_role="restricted")
            store.update_instruction(iid, "in_progress", actor_role="restricted")
            store.post_message("restricted", "結果", to_role="coordinator",
                               thread=f"restricted-instruction-{iid}")
            store.update_instruction(iid, "done", actor_role="restricted")
            # 他参加者の部屋投稿・相互メッセージは従来どおり
            store.create_room("all")
            store.post_message("reviewer", "討論", room_id="all")
            store.post_message("reviewer", "直接", to_role="worker")
        check("restricted restricted to runner shape; others unaffected",
              c_restricted)
        def c_role_validation():
            for bad in ("", "Bad", "a b", "a'b", 'a"b', "-x", "a/b"):
                for fn, args in (
                        (store.register_agent, (bad,)),
                        (store.post_message, ("coordinator", "x")),
                        (store.create_instruction, ("coordinator", bad, "x"))):
                    try:
                        if fn is store.post_message:
                            fn(*args, to_role=bad)
                        else:
                            fn(*args)
                    except ValueError:
                        pass
                    else:
                        raise AssertionError(f"accepted bad role {bad!r}")
            for reserved in ("admin", "contract-probe", "console-probe"):
                try:
                    store.register_agent(reserved)
                except ValueError:
                    pass
                else:
                    raise AssertionError(f"accepted reserved {reserved}")
            # 未登録でも正しい文字種なら将来参加者宛てに保管できる
            assert store.post_message("coordinator", "later",
                                      to_role="future-agent")
        check("role identifiers validated; reserved roles closed",
              c_role_validation)

        def c_custom_roles():
            code = (
                "import sys,tempfile; sys.path.insert(0, sys.argv[1]);"
                "from kf_core import Store;"
                "s=Store(tempfile.mktemp());"
                "[s.register_agent(r) for r in ('alice','bob','helper')];"
                "assert s.create_instruction('alice','bob','x',origin='user');"
                "s.remember('rules/x','ok','alice');"
                "exec(\"try:\\n s.create_instruction('helper','bob','no')\\n"
                "except PermissionError: pass\\nelse: raise AssertionError\")"
            )
            env = dict(os.environ, KF_COORDINATOR_ROLE="alice",
                       KF_RESTRICTED_ROLES="helper")
            proc = subprocess.run(
                [sys.executable, "-c", code,
                 str(Path(__file__).resolve().parents[1])],
                env=env, capture_output=True, text=True)
            assert proc.returncode == 0, proc.stderr
        check("custom coordinator/restricted roles from environment",
              c_custom_roles)

        def c_release_claim():
            # 未 claim でも当事者外には本文を返さない（レビュー指摘）
            iid = store.create_instruction("coordinator", "worker",
                                           "秘密の本題")["id"]
            assert denied(store.release_claim, iid, "reviewer")
            assert denied(store.release_claim, iid, "restricted")
            # 当事者の未 claim 解放は無害な no-op、本人のリースは手放せる
            assert store.release_claim(iid, "worker")["id"] == iid
            store.claim_instruction(iid, "worker")
            assert denied(store.release_claim, iid, "reviewer")
            assert store.release_claim(iid, "worker")["claimed_by_role"] is None
            # 窓口でも他者の有効なリースは強制解放・横取りできない。
            # 滞留の手当ては取り消して出し直す形で、取り消しがリースを消す
            i2 = store.create_instruction("reviewer", "worker", "滞留")["id"]
            store.claim_instruction(i2, "worker")
            for fn in (store.release_claim, store.claim_instruction):
                try:
                    fn(i2, "coordinator")
                except ClaimConflictError:
                    pass
                else:
                    raise AssertionError("coordinator stole a valid lease")
            store.update_instruction(i2, "canceled", actor_role="coordinator")
            assert store.get_instruction(i2)["claimed_by_role"] is None
        check("release_claim: parties only, even when unclaimed",
              c_release_claim)

        def c_file_adapter_boundary():
            spec = importlib.util.spec_from_file_location(
                "file_adapter_generic",
                Path(__file__).resolve().parents[1]
                / "courier" / "file_adapter_generic.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            assert mod.SAFE_IDEM.match("req-001")
            for bad in ("../escape", "a/b", "a\\b", "", "a b"):
                assert not mod.SAFE_IDEM.match(bad), bad
            folder = Path(tmp.name) / "mailbox"
            folder.mkdir()
            try:
                mod.write_json_atomic(str(folder), "../escaped.json", {})
            except ValueError:
                pass
            else:
                raise AssertionError("path traversal accepted")
            assert not (Path(tmp.name) / "escaped.json").exists()
            mod.write_json_atomic(str(folder), "posted-req-001.json",
                                  {"hub_id": 1})
            assert (folder / "posted-req-001.json").exists()
        check("file adapter: idem/name cannot escape shared folder",
              c_file_adapter_boundary)

        def c_adapter_default_recipient():
            for name in ("file_adapter_generic", "mail_adapter_generic"):
                spec = importlib.util.spec_from_file_location(
                    name, Path(__file__).resolve().parents[1]
                    / "courier" / f"{name}.py")
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                calls = []
                def fake_rest(url, token, tool, args, timeout=30):
                    calls.append(tool)
                    return {"sessions": [], "coordinator_role": "alice"}
                mod.rest = fake_rest
                # カスタム窓口でも固定名へ倒れず、明示宛先は問い合わせ不要
                assert mod.resolve_to_role("http://hub", "t", None) == "alice"
                assert mod.resolve_to_role("http://hub", "t", "bob") == "bob"
                assert calls == ["list_sessions"], calls
        check("adapters: omitted to_role comes from the hub",
              c_adapter_default_recipient)
    finally:
        store.close()

    server = make_server(db_path, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def post(path, token, data):
        req = urllib.request.Request(
            base + path, data=data, method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8")

    try:
        def c_http():
            code, body = post("/v1/list_sessions", tokens["worker"], b"{}")
            assert code == 200, (code, body[:200])
            assert json.loads(body)["coordinator_role"] == "coordinator"
            big = json.dumps({"to_role": "worker",
                              "body": "x" * (1024 * 1024)}).encode()
            code, _ = post("/v1/post_message", tokens["coordinator"], big)
            assert code == 413, code
            code, _ = post("/mcp", tokens["coordinator"], big)
            assert code == 413, code
            # 約100KB の長文ブリーフは通る（上限が運用に触れない）
            brief = json.dumps(
                {"assignee_role": "worker", "body": "ブ" * 34000},
                ensure_ascii=False).encode("utf-8")
            assert 90_000 < len(brief) < 1024 * 1024
            code, body = post("/v1/create_instruction", tokens["coordinator"],
                              brief)
            assert code == 200, (code, body[:200])
            # REST 経由の自称も拒否される（store 層で効く）
            code, body = post("/v1/create_instruction", tokens["reviewer"],
                              json.dumps({"assignee_role": "worker",
                                          "body": "自称",
                                          "origin": "user"}).encode())
            assert code == 400 and "PermissionError" in body, (code, body)
        check("HTTP: >1MiB 413, ~100KB brief ok, REST authz enforced",
              c_http)

        def c_http_hardening():
            port = server.server_address[1]
            auth = f"Authorization: Bearer {tokens['coordinator']}\r\n"
            # chunked POST は空本文として受理せず拒否する
            with socket.create_connection(("127.0.0.1", port),
                                          timeout=5) as s:
                s.sendall(("POST /v1/list_sessions HTTP/1.1\r\n"
                           "Host: x\r\n" + auth
                           + "Transfer-Encoding: chunked\r\n\r\n"
                           "2\r\n{}\r\n0\r\n\r\n").encode())
                resp = s.recv(4096).decode("utf-8", "replace")
                assert " 400 " in resp.splitlines()[0], resp[:200]
            # 不正・負・重複 Content-Length は本文境界が不明なので、
            # 未読本文を残した keep-alive にせず接続を閉じる。
            # +2 / 1_0 は Python の int() が受理しても HTTP の
            # 数字列ではないため、同じく 400 + close + EOF にする
            for length_headers in (
                    "Content-Length: nope\r\n",
                    "Content-Length: -1\r\n",
                    "Content-Length: +2\r\n",
                    "Content-Length: 1_0\r\n",
                    "Content-Length: 2\r\nContent-Length: 2\r\n"):
                with socket.create_connection(("127.0.0.1", port),
                                              timeout=5) as s:
                    s.sendall(("POST /v1/list_sessions HTTP/1.1\r\n"
                               "Host: x\r\n" + auth + length_headers
                               + "\r\n{}").encode())
                    resp = b""
                    while True:
                        chunk = s.recv(4096)
                        if not chunk:
                            break
                        resp += chunk
                    assert b" 400 " in resp.splitlines()[0], resp[:200]
                    assert b"Connection: close" in resp, resp[:300]
            # 413 後の読み捨ては合計期限: 遅延送信でも接続が閉じる
            s = socket.create_connection(("127.0.0.1", port), timeout=5)
            try:
                s.sendall(("POST /v1/post_message HTTP/1.1\r\n"
                           "Host: x\r\n" + auth
                           + "Content-Type: application/json\r\n"
                           f"Content-Length: {2 * 1024 * 1024}\r\n\r\n"
                           ).encode())
                resp = b""
                while b"\r\n\r\n" not in resp:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    resp += chunk
                assert b" 413 " in resp.splitlines()[0], resp[:200]
                start = time.monotonic()
                closed = False
                while time.monotonic() - start < 6:
                    try:
                        s.sendall(b"x")
                    except OSError:
                        closed = True
                        break
                    time.sleep(0.3)
                assert closed, "slow drain was not cut off by total deadline"
            finally:
                s.close()
        check("HTTP: bad framing closed; 413 drain has total deadline",
              c_http_hardening)
    finally:
        server.shutdown()

    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
