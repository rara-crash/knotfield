#!/usr/bin/env python3
"""KNOTFIELD セットアップウィザード（セットアップの流れ、CLI 版）。

流れ: ハブの健康確認 → 参加者名簿の確認（未登録は登録してトークンを
0600 ファイルへ）→ 種類別の接続スニペット表示 → 既存トークンの
疎通確認 → 契約セルフテストで合格判定。

  python3 setup.py [--endpoint http://127.0.0.1:8790/mcp]
                   [--agents coordinator:mcp worker:mcp reviewer:mcp remote:rest]

ブラウザ版ウィザード（KF-CONTROL の初回画面）はこのフローを土台に
後から被せる。注意: MCP 接続スニペットには Bearer トークン平文が
含まれるため、このコマンドの標準出力は秘密として扱うこと
（ログや共有画面へ残さない）。トークンファイル自体は 0600。
"""
import argparse
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kf_core import Store  # noqa: E402
from kf_core.store import COORDINATOR_ROLE  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]


def snippet(role, kind, endpoint, token):
    if kind in ("mcp", "claude-code", "antigravity"):
        return json.dumps({"mcpServers": {"knotfield": {
            "url": endpoint,
            "headers": {"Authorization": f"Bearer {token}"}}}},
            ensure_ascii=False, indent=2)
    return (f"# REST 口: POST {endpoint.rsplit('/mcp', 1)[0]}/v1/<tool>\n"
            f"# Authorization: Bearer <token>"
            f"（トークンは data/{role}-token.txt）")


def http_ok(url, token=None):
    req = urllib.request.Request(url, method="GET")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status == 200
    except Exception:
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8790")
    ap.add_argument("--endpoint", default="http://127.0.0.1:8790/mcp",
                    help="スニペットに埋める接続先")
    ap.add_argument("--db", default=str(ROOT / "data" / "kf-core.sqlite3"))
    ap.add_argument("--agents", nargs="*", default=[],
                    help="role:kind 形式。未登録なら登録する")
    ap.add_argument("--skip-contract", action="store_true")
    a = ap.parse_args()

    print("== KNOTFIELD SETUP ==")
    print(f"[1/4] hub health ... ", end="", flush=True)
    if not http_ok(f"{a.url}/health"):
        print("NG: ハブが応答しません。kf-core の起動を確認してください")
        return 1
    print("OK", flush=True)

    store = Store(a.db)
    try:
        known = {r["role"] for r in store.list_agents()}
        print(f"[2/4] roster: {', '.join(sorted(known)) or '(none)'}")
        for spec in a.agents:
            role, _, kind = spec.partition(":")
            kind = kind or "mcp"
            token_file = ROOT / "data" / f"{role}-token.txt"
            if role not in known:
                token = store.register_agent(role)
                fd = os.open(token_file,
                             os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(token)
                os.chmod(token_file, 0o600)
                print(f"  + registered {role} "
                      f"(token -> data/{role}-token.txt, 0600)")
            else:
                token = (token_file.read_text(encoding="utf-8").strip()
                         if token_file.exists() else None)
                print(f"  = {role} already registered")
            if token:
                ok = http_ok(f"{a.url}/v1/tools", token)
                print(f"    authentication check (not operation permissions): "
                      f"{'OK' if ok else 'NG'}")
                print("    snippet (copy-paste):")
                for line in snippet(role, kind, a.endpoint,
                                    token).splitlines():
                    print(f"      {line}")
        if COORDINATOR_ROLE not in {r["role"]
                                    for r in store.list_agents()}:
            print(f"  ! coordinator role {COORDINATOR_ROLE!r} is not "
                  "registered; coordinator-only operations will have "
                  "no participant until you register it")
        admin_file = Path(a.db).parent / "admin-token.txt"
        if not store.has_admin_credential():
            admin_file.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(admin_file,
                         os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(store.issue_admin_credential() + "\n")
            os.chmod(admin_file, 0o600)
            print(f"  + admin credential -> {admin_file} (0600)")
        elif not admin_file.exists():
            print("  ! admin credential exists but its local file is "
                  "missing; rotate it explicitly with "
                  "kf_core.admin admin-issue")
        print("[3/4] dashboard snapshot: "
              f"{ROOT / 'data' / 'dashboard.html'}"
              "（python3 src/control/dashboard.py で再生成）")
    finally:
        store.close()

    if a.skip_contract:
        print("[4/4] contract test: skipped")
        return 0
    print("[4/4] contract self-test (independent reserved probe; "
          "restricted-role permissions are covered by smoke tests) ...",
          flush=True)
    proc = subprocess.run(
        [sys.executable, str(ROOT / "src" / "control" / "contract_test.py"),
         "--url", a.url, "--db", a.db])
    print("SETUP:", "READY" if proc.returncode == 0 else "CHECK FAILED")
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main())
