#!/usr/bin/env python3
"""KF-CORE S11 スモーク（Phase 3: ウェブ管理コンソール /admin）。

確かめること:
  1. GET /admin は無認証で殻（HTML）を返し、秘密は含まれない
  2. /admin/api/state は 401（無認証）/ 403（参加者、coordinator含む）/ 200（管理専用資格）。旧KF_ADMIN_NOAUTH=1でも開かない
     で、応答にトークン平文・ハッシュが含まれない
  3. 設定の保存（ハブ名・オーナー名）が共通記憶に実体化し、監査に残る
  4. 参加者の発行: トークンは発行応答で一度だけ返り、そのトークンで
     認証でき、状態の再取得には決して含まれない。スニペットに含まれる
  5. 失効: 失効したトークンは 401 になる。オーナー自身の失効は拒否
  6. セルフテストが全項目 GREEN で返る
  7. セッション掃除: 古いセッションだけが消える
  8. バックアップ: SQLite として開ける複製が返り、監査に残る
  9. ダッシュボード再生成: DB と同じフォルダに dashboard.html が出る
 10. 整合性チェックが ok で返る
 11. 素材なし既定ではアイコンは 404 で、画面は頭文字タイルへ代替する
"""

import json
import os
import sqlite3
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


def req(base, method, path, token=None, body=None, expect=200):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    r = urllib.request.Request(f"{base}{path}", data=data, method=method,
                               headers=headers)
    try:
        with urllib.request.urlopen(r) as resp:
            assert resp.status == expect, resp.status
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        assert e.code == expect, f"{method} {path}: HTTP {e.code}"
        return e.code, e.read()


def get_json(base, path, token=None, expect=200):
    _st, raw = req(base, "GET", path, token=token, expect=expect)
    return json.loads(raw.decode("utf-8"))


def post_json(base, path, token=None, body=None, expect=200):
    _st, raw = req(base, "POST", path, token=token, body=body or {},
                   expect=expect)
    return json.loads(raw.decode("utf-8"))


def main():
    tmp = tempfile.TemporaryDirectory()
    db_path = Path(tmp.name) / "kf-test.sqlite3"
    setup = Store(db_path)
    t_coordinator = setup.register_agent("coordinator")
    t_remote = setup.register_agent("remote")
    t_admin = setup.issue_admin_credential()
    setup.register_session("remote", kind="rest", machine="remote-vm")
    old_sid = setup.register_session("remote", kind="rest", machine="old-vm")
    # 片方だけ「3日前から無音」の古いセッションにする
    with setup.conn:
        setup.conn.execute(
            "UPDATE sessions SET last_heartbeat = ? WHERE session_id = ?",
            (time.time() - 3 * 86400, old_sid))
    setup.close()

    server = make_server(db_path, host="127.0.0.1", port=0)
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{port}"
    issued = {}
    try:
        def c_shell():
            _st, raw = req(base, "GET", "/admin")
            html = raw.decode("utf-8")
            assert "KNOTFIELD" in html and "login-token" in html
            assert t_coordinator not in html and t_remote not in html and t_admin not in html
            assert "token_hash" not in html
        check("console shell served without auth, no secrets", c_shell)

        def c_state_auth():
            os.environ["KF_ADMIN_NOAUTH"] = "1"  # 撤去済み経路は復活しない
            get_json(base, "/admin/api/state", expect=401)
            get_json(base, "/admin/api/state", token=t_remote, expect=403)
            get_json(base, "/admin/api/state", token=t_coordinator, expect=403)
            post_json(base, "/admin/api/agents/issue", token=t_coordinator,
                      body={"role": "should-not-exist"}, expect=403)
            get_json(base, "/v1/tools", token=t_admin, expect=401)
            st = get_json(base, "/admin/api/state", token=t_admin)
            for key in ("overview", "health", "wake", "audit",
                        "settings", "server_info"):
                assert key in st, key
            assert st["server_info"]["tools"].__len__() == 14
            assert st["settings"]["setup_complete"] is False
        check("state: 401/403/200 + shape", c_state_auth)

        def c_state_no_secrets():
            _st, raw = req(base, "GET", "/admin/api/state", token=t_admin)
            text = raw.decode("utf-8")
            assert t_coordinator not in text and t_remote not in text and t_admin not in text
            assert "token_hash" not in text
        check("state: no token material anywhere", c_state_no_secrets)

        def c_settings():
            r = post_json(base, "/admin/api/settings", token=t_admin,
                          body={"hub_name": "テストハブ",
                                "owner_name": "テストオーナー"})
            assert r["settings"]["hub_name"] == "テストハブ"
            st = get_json(base, "/admin/api/state", token=t_admin)
            assert st["settings"]["owner_name"] == "テストオーナー"
            assert st["settings"]["setup_complete"] is True
            actions = [a["action"] for a in st["audit"]]
            assert "admin_save_settings" in actions, actions
            store = Store(db_path)
            try:
                assert store.recall("system/hub-name")["value"] == "テストハブ"
            finally:
                store.close()
        check("settings saved to shared memory + audited", c_settings)

        def c_issue():
            r = post_json(base, "/admin/api/agents/issue", token=t_admin,
                          body={"role": "newagent", "kind": "mcp",
                                "skills": "テスト"})
            issued["token"] = r["token"]
            assert r["rotated"] is False
            assert r["token"] in r["snippet_mcp"]
            # 発行されたトークンで実際に認証できる
            get_json(base, "/v1/tools", token=r["token"])
            # 状態の再取得には含まれない
            _st, raw = req(base, "GET", "/admin/api/state", token=t_admin)
            assert r["token"] not in raw.decode("utf-8")
            st = get_json(base, "/admin/api/state", token=t_admin)
            actions = [a["action"] for a in st["audit"]]
            assert "admin_issue_token" in actions, actions
            # 不正な role は 400
            post_json(base, "/admin/api/agents/issue", token=t_admin,
                      body={"role": "Bad Role!"}, expect=400)
        check("issue: token once, works, never in state, audited", c_issue)

        def c_revoke():
            post_json(base, "/admin/api/agents/revoke", token=t_admin,
                      body={"role": "newagent"})
            get_json(base, "/v1/tools", token=issued["token"], expect=401)
            # オーナー自身はコンソールから失効できない
            post_json(base, "/admin/api/agents/revoke", token=t_admin,
                      body={"role": "coordinator"}, expect=400)
            get_json(base, "/v1/tools", token=t_coordinator)  # まだ生きている
        check("revoke: token dies, owner protected", c_revoke)

        def c_selftest():
            r = post_json(base, "/admin/api/selftest", token=t_admin)
            assert r["ok"], r["results"]
            assert len(r["results"]) == 7, r["results"]
            st = get_json(base, "/admin/api/state", token=t_admin)
            roles = {a["role"] for a in st["overview"]["agents"]}
            assert "console-probe" not in roles  # 後始末されている
            actions = [a["action"] for a in st["audit"]]
            assert "admin_selftest" in actions, actions
        check("selftest: all green, probe cleaned up, audited", c_selftest)

        def c_prune():
            before = get_json(base, "/admin/api/state", token=t_admin)
            n_before = before["health"]["sessions"]
            r = post_json(base, "/admin/api/maintenance/prune-sessions",
                          token=t_admin, body={"older_than_hours": 24})
            assert r["deleted"] == 1, r
            after = get_json(base, "/admin/api/state", token=t_admin)
            assert after["health"]["sessions"] == n_before - 1
        check("prune: only the stale session is deleted", c_prune)

        def c_backup():
            _st, raw = req(base, "GET", "/admin/api/backup", token=t_admin)
            assert raw[:16].startswith(b"SQLite format 3"), raw[:16]
            bpath = Path(tmp.name) / "backup-copy.sqlite3"
            bpath.write_bytes(raw)
            conn = sqlite3.connect(str(bpath))
            try:
                roles = {r[0] for r in conn.execute(
                    "SELECT role FROM agents").fetchall()}
                assert "coordinator" in roles and "remote" in roles, roles
            finally:
                conn.close()
            st = get_json(base, "/admin/api/state", token=t_admin)
            actions = [a["action"] for a in st["audit"]]
            assert "admin_backup_download" in actions, actions
        check("backup: valid sqlite copy + audited", c_backup)

        def c_dashboard():
            r = post_json(base, "/admin/api/maintenance/dashboard",
                          token=t_admin)
            out = Path(r["path"])
            assert out.name == "dashboard.html" and out.exists()
            assert "KF-CONTROL" in out.read_text(encoding="utf-8")
        check("dashboard snapshot regenerated", c_dashboard)

        def c_icons():
            # 公開版は素材なしが既定。登録済み・未知のどちらも 404 で、
            # 画面側の空のアイコン表により頭文字タイルが使われる。
            req(base, "GET", "/admin/icon/coordinator", expect=404)
            req(base, "GET", "/admin/icon/nobody", expect=404)
            _st, raw = req(base, "GET", "/admin")
            shell = raw.decode("utf-8")
            assert "buildDiagram" in shell
            assert "const DISPLAY = {};" in shell
            assert "const ICON_ROLES = {};" in shell
        check("icons: asset-free default uses initial tiles", c_icons)

        def c_integrity():
            r = get_json(base, "/admin/api/integrity", token=t_admin)
            assert r["ok"] is True, r
            get_json(base, "/admin/api/integrity", token=t_remote, expect=403)
        check("integrity check ok + admin only", c_integrity)
    finally:
        server.shutdown()

    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
