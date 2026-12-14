"""KF-CORE: トークン管理 CLI（S4 常駐化の管理コマンド）。

ハブを運用する側（オーナー／窓口）だけがローカルで使う小さな道具。
MCP の14道具（参加者向け契約）とは別系統で、ネットワークには出さない。

サブコマンド:
  issue   エージェントのトークンを発行する（既存 role は再発行＝
          ローテーションになり、失効フラグは解除される）
  revoke  エージェントのトークンを失効する
  list    登録済みエージェントの一覧（トークン・ハッシュは出さない）
  health  DB の健全性チェック（quick_check／スキーマ版／件数）
  admin-issue  参加者と分けた管理専用資格を発行／ローテーション
               （--token-out 必須。平文を標準出力へ出さない）
  admin-revoke 管理専用資格を失効

トークン平文の扱い（絶対条件）:
- 平文は store.register_agent が返すこの場でしか存在しない。
- 既定では標準出力に1回だけ出す（発行した本人がその場で受け取る用）。
- --token-out FILE を付けると平文はファイルにだけ書き（mode 0600）、
  標準出力には保存先パスしか出さない。本番 DB の発行はこの形を使う。
- ログ・監査・コミット対象ファイルには絶対に書かない。

使い方:
  python3 -m kf_core.admin [--db PATH] issue --role coordinator \
      [--skills "..."] [--token-out FILE]
  python3 -m kf_core.admin [--db PATH] revoke --role ROLE
  python3 -m kf_core.admin [--db PATH] list
  python3 -m kf_core.admin [--db PATH] health
DB の既定値は server.default_db_path()（環境変数 KF_CORE_DB か
リポジトリの data/kf-core.sqlite3）。
"""

import argparse
import os
import sys
import time
from pathlib import Path

if __package__ in (None, ""):  # python3 admin.py でも動くように
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from kf_core.server import default_db_path
    from kf_core.store import Store
else:
    from .server import default_db_path
    from .store import Store


def _open_store(args):
    Path(args.db).parent.mkdir(parents=True, exist_ok=True)
    return Store(args.db)


def _write_token_file(path, token):
    """トークンを mode 0600 のファイルにだけ書く（既存があれば置き換え）。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(token + "\n")
    os.chmod(p, 0o600)  # 既存ファイルが緩い権限だった場合の締め直し
    return p


def cmd_issue(args):
    store = _open_store(args)
    try:
        token = store.register_agent(args.role, skills=args.skills)
    finally:
        store.close()
    if args.token_out:
        p = _write_token_file(args.token_out, token)
        # 平文は出さない。保存先だけを伝える
        print(f"issued: role={args.role} token saved to {p} (mode 0600)")
    else:
        print(token)
    return 0


def cmd_admin_issue(args):
    store = _open_store(args)
    try:
        token = store.issue_admin_credential()
    finally:
        store.close()
    p = _write_token_file(args.token_out, token)
    print(f"issued: admin credential saved to {p} (mode 0600)")
    return 0


def cmd_admin_revoke(args):
    store = _open_store(args)
    try:
        store.revoke_admin_credential()
    finally:
        store.close()
    print("revoked: admin credential")
    return 0


def cmd_revoke(args):
    store = _open_store(args)
    try:
        store.revoke_agent(args.role)
    finally:
        store.close()
    print(f"revoked: role={args.role}")
    return 0


def cmd_list(args):
    store = _open_store(args)
    try:
        agents = store.list_agents()
    finally:
        store.close()
    if not agents:
        print("(no agents)")
        return 0
    for a in agents:
        created = time.strftime(
            "%Y-%m-%d %H:%M:%S", time.localtime(a["created_at"])
        )
        state = "revoked" if a["revoked"] else "active"
        skills = a["skills"] or "-"
        print(f"{a['role']}\t{state}\tskills={skills}\tsince {created}")
    return 0


def cmd_health(args):
    store = _open_store(args)
    try:
        h = store.health()
    finally:
        store.close()
    status = "ok" if h["db_ok"] else "DEGRADED"
    print(
        f"db={status} integrity={h['integrity']}"
        f" schema_version={h['schema_version']}"
        f" agents={h['agents']} sessions={h['sessions']}"
    )
    return 0 if h["db_ok"] else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description="KF-CORE 管理 CLI")
    parser.add_argument(
        "--db", default=str(default_db_path()),
        help="DB ファイルのパス（既定: KF_CORE_DB か data/kf-core.sqlite3）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_issue = sub.add_parser("issue", help="トークンを発行（再発行）する")
    p_issue.add_argument("--role", required=True)
    p_issue.add_argument("--skills", default=None, help="得意分野メモ")
    p_issue.add_argument(
        "--token-out", default=None,
        help="平文をこのファイルにだけ書く（mode 0600）。"
             "指定時は標準出力に平文を出さない",
    )
    p_issue.set_defaults(func=cmd_issue)

    p_revoke = sub.add_parser("revoke", help="トークンを失効する")
    p_revoke.add_argument("--role", required=True)
    p_revoke.set_defaults(func=cmd_revoke)

    p_list = sub.add_parser("list", help="エージェント一覧")
    p_list.set_defaults(func=cmd_list)

    p_admin_issue = sub.add_parser(
        "admin-issue", help="管理専用資格を発行（再発行）する")
    p_admin_issue.add_argument("--token-out", required=True,
                               help="平文をこのファイルにだけ書く（mode 0600）")
    p_admin_issue.set_defaults(func=cmd_admin_issue)

    p_admin_revoke = sub.add_parser(
        "admin-revoke", help="管理専用資格を失効する")
    p_admin_revoke.set_defaults(func=cmd_admin_revoke)

    p_health = sub.add_parser("health", help="DB の健全性チェック")
    p_health.set_defaults(func=cmd_health)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except KeyError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
