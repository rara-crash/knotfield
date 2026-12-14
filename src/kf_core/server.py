"""KF-CORE: MCP 口（Streamable HTTP の最小実装、S2＋S3）。

設計上の MCP 口。Python 公式 MCP SDK がこの環境に入っていないため、
標準ライブラリ（http.server）だけで Streamable HTTP 相当の最小形を実装する:
- POST /mcp で JSON-RPC を受け、応答は application/json で返す
  （サーバー側から SSE で押し出すメソッドは持たない。
  GET /mcp は 405 を返す＝仕様上許される形）
- initialize / notifications/initialized / ping / tools/list / tools/call
- 認証はエージェントごとの Bearer トークン（store のハッシュ照合）。
  トークン無し・不正は 401。バインドは既定で 127.0.0.1 のみ（公開しない）
- 道具は store 層への対応づけだけを行い、読み書きは store に閉じる
- fetch_inbox の返却には store が付けた境界文言がそのまま乗る

S3 の配送（wake の統一）:
- サーバー発 SSE の代わりに、fetch_inbox のロングポールで wake を統一する。
  fetch_inbox に wait_seconds を渡すと、未着があれば即返し、無ければ
  最大その秒数だけ待ち、新規投稿の瞬間に起床通知（threading.Condition）で
  起こされて即返す。長接続を持てる参加者も持てない参加者も、この
  「待てる fetch」に寄せることで配送経路を1本に揃える。
- 起床通知が無い場合でも wake_recheck_seconds ごとに inbox を再確認する
  ので、リース期限切れで再配送可能になったメッセージも拾える。
- 未 ack の再配送そのものは S1 のリース基盤（store.fetch_inbox）が担う。
  受け手はメッセージ ID で重複排除する（at-least-once の受け手側の約束）。
- 計測（品質ゲート6）は道具を増やさず（14道具の契約を守る）、
  GET /admin/metrics で出す。配送系は store.delivery_metrics() の集計、
  起床回数・ロングポール回数はこの Hub が数える。

S4 のヘルスチェック:
- GET /health は認証なしで最小限（status / DB 健全性 / スキーマ版 /
  件数概要）だけを返す。systemd や監視スクリプトがトークン無しで
  叩くための口で、本文・トークン・個人情報は一切含まない。
  DB が壊れていれば 503 を返す。MCP の道具は増やさない（契約維持）。

接続スニペット生成（セットアップ支援）:
make_claude_code_snippet() が Claude Code 向け MCP 設定 JSON を組み立てる。
エンドポイント GET /admin/snippet は、呼び出し側自身の Bearer トークンで
認証し、そのトークン自身を含むスニペットだけを返す（他人の分は作れない）。

ウェブ管理コンソール:
GET /admin で単一画面（kf_core.console.CONSOLE_HTML）を配信し、
/admin/api/* で管理操作を受ける。認証は参加者 role と分けた
管理専用資格だけ（参加者トークン、coordinator 含む、では開かない）。画面の殻は秘密を含まないため無認証で
配り、データと操作は全部 API 側で認証する。実体は console.py に置き、
ここはルーティングと HTTP の細部だけを持つ。
"""

import argparse
import json
import os
import socket
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

if __package__ in (None, ""):  # python3 server.py でも起動できるように
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from kf_core import console
    from kf_core.store import (AWAY_WITHIN, COORDINATOR_ROLE,
                               ONLINE_WITHIN, Store)
else:
    from . import console
    from .store import AWAY_WITHIN, COORDINATOR_ROLE, ONLINE_WITHIN, Store

SERVER_NAME = "kf-core"
SERVER_VERSION = "0.1.0"
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8790
# POST 本文の上限。長いブリーフでも数十KBなので 1MiB は運用に触れず、
# Content-Length をそのまま読むことによるメモリ圧迫だけを止める。
MAX_REQUEST_BYTES = 1024 * 1024
# 413 応答後に読み捨てる本文の上限。送信中のクライアントが接続リセットで
# 応答を失う競合を避けるが、無制限には読まない。
MAX_DRAIN_BYTES = 4 * 1024 * 1024

# ---- 配送ポリシー（S3）: 値はここに集約し、コード各所に直書きしない ----
DELIVERY_POLICY = {
    "default_lease_seconds": 60,   # fetch_inbox のリース既定値
    "default_wait_seconds": 0,     # 0 = ロングポールしない（即返し）
    "max_wait_seconds": 30,        # ロングポールの上限（接続を抱えすぎない）
    "wake_recheck_seconds": 1.0,   # 通知が無くてもこの間隔で再確認する
}

# ---- 道具の定義（契約: 品質ゲート2。名前と入出力スキーマを固定する） ----
_TOOL_SCHEMAS = {
    "register_session": {
        "description": "自分のセッションを登録する（役割名はトークンから決まる）",
        "properties": {
            "kind": {"type": "string", "enum": ["mcp", "rest"],
                     "default": "mcp"},
            "machine": {"type": "string"},
            "skills": {"type": "string", "description": "得意分野メモ"},
        },
    },
    "heartbeat": {
        "description": "セッションの生存を知らせる",
        "properties": {
            "session_id": {"type": "string"},
        },
        "required": ["session_id"],
    },
    "list_sessions": {
        "description": "全セッションと在席（online/away/offline）、窓口 role を見る",
        "properties": {},
    },
    "post_message": {
        "description": "宛先（役割名）またはルームへメッセージを送る",
        "properties": {
            "body": {"type": "string"},
            "to_role": {"type": "string"},
            "room_id": {"type": "string"},
            "thread": {"type": "string"},
            "idem_key": {"type": "string",
                         "description": "送信の冪等キー（再送の重複排除）"},
        },
        "required": ["body"],
    },
    "fetch_inbox": {
        "description": "自分宛ての未読をリース付きで取る（at-least-once）。"
                       "wait_seconds を渡すと未着の間は待ち、新規到着で"
                       "即返る（ロングポール＝wake の統一形）",
        "properties": {
            "lease_seconds": {"type": "integer", "default": 60},
            "limit": {"type": "integer", "default": 100},
            "wait_seconds": {"type": "integer", "default": 0,
                             "description": "未着時に待つ最大秒数"
                                            "（上限はサーバー側ポリシー）"},
            "peek": {"type": "boolean", "default": False,
                     "description": "true で覗き見（リース・状態変更なし。"
                                    "呼び鈴 watcher 用）"},
        },
    },
    "ack": {
        "description": "メッセージを既読にする",
        "properties": {
            "message_id": {"type": "integer"},
        },
        "required": ["message_id"],
    },
    "create_instruction": {
        "description": "指示オブジェクトを発出する（状態: issued）",
        "properties": {
            "assignee_role": {"type": "string"},
            "body": {"type": "string"},
            "origin": {"type": "string", "enum": ["user", "agent"],
                       "default": "agent",
                       "description": "本人の言葉か agent の言葉か"},
        },
        "required": ["assignee_role", "body"],
    },
    "get_instruction": {
        "description": "指示オブジェクトを1件読む（自分が発出者か担当者のものだけ）",
        "properties": {
            "instruction_id": {"type": "integer"},
        },
        "required": ["instruction_id"],
    },
    "list_instructions": {
        "description": "自分が関係する指示オブジェクトの一覧を読む"
                       "（新しい順。state で絞れる）",
        "properties": {
            "state": {"type": "string",
                      "enum": ["issued", "acked", "in_progress", "done",
                               "failed", "canceled", "input_required"]},
            "limit": {"type": "integer", "default": 100},
        },
    },
    "remember": {
        "description": "共通記憶へ key/value を書く（全員が読める共有メモ。"
                       "同じ key は上書き）",
        "properties": {
            "key": {"type": "string"},
            "value": {"type": "string"},
        },
        "required": ["key", "value"],
    },
    "recall": {
        "description": "共通記憶を読む（key を渡せば1件、無ければ全件）",
        "properties": {
            "key": {"type": "string"},
        },
    },
    "update_instruction": {
        "description": "指示の状態を進める（遷移表に無い遷移は拒否される）",
        "properties": {
            "instruction_id": {"type": "integer"},
            "state": {"type": "string",
                      "enum": ["acked", "in_progress", "done", "failed",
                               "canceled", "input_required"]},
            "artifact_path": {"type": "string",
                              "description": "成果物の場所"},
        },
        "required": ["instruction_id", "state"],
    },
    "claim_instruction": {
        "description": "指示の所有権リースを取る（二重作業の防止。"
                       "他者の有効なリースがある間は取れない）",
        "properties": {
            "instruction_id": {"type": "integer"},
            "lease_seconds": {"type": "integer", "default": 900},
        },
        "required": ["instruction_id"],
    },
    "release_claim": {
        "description": "自分が持つ指示の所有権リースを手放す",
        "properties": {
            "instruction_id": {"type": "integer"},
        },
        "required": ["instruction_id"],
    },
}

# 帰属が必要な道具には任意の session_id を足す（監査とリースへ記録）
for _name in ("post_message", "fetch_inbox", "ack", "create_instruction",
              "update_instruction", "claim_instruction"):
    _TOOL_SCHEMAS[_name].setdefault("properties", {})["session_id"] = {
        "type": "string",
        "description": "自分のセッション ID（任意。監査・リースへの帰属用）",
    }

TOOL_NAMES = tuple(_TOOL_SCHEMAS.keys())


def tools_list():
    return [
        {
            "name": name,
            "description": spec["description"],
            "inputSchema": {
                "type": "object",
                "properties": spec.get("properties", {}),
                "required": spec.get("required", []),
            },
        }
        for name, spec in _TOOL_SCHEMAS.items()
    ]


def make_claude_code_snippet(server_url, token, server_name=SERVER_NAME):
    """Claude Code 向け MCP 設定スニペット（発行済みトークンを含む形）。

    返す dict をそのまま .mcp.json 等へ貼れる形にする。トークン平文を
    含むので、呼び出し側は画面表示・ファイル保存の扱いに注意すること
    （このモジュール自体は保存も表示もしない）。
    """
    return {
        "mcpServers": {
            server_name: {
                "type": "http",
                "url": server_url,
                "headers": {"Authorization": f"Bearer {token}"},
            }
        }
    }


class ToolError(Exception):
    """道具の実行エラー（MCP の isError として返す）。"""


class Hub:
    """store への道具ディスパッチ。スレッド間はロックで直列化する。

    S3: wake は threading.Condition で統一する。投稿のたびに世代番号を
    進めて全待機者を起こす（待機者は自分の inbox だけを見るので、
    他人宛ての起床は空振りで終わる）。世代番号で「inbox を確認してから
    待機に入るまでの間に来た投稿」を取りこぼさない。
    """

    def __init__(self, db_path):
        self.store = Store(db_path, check_same_thread=False)
        self.lock = threading.Lock()
        self._wake_cond = threading.Condition()
        self._wake_gen = 0
        self._metrics_lock = threading.Lock()
        self._wake_metrics = {
            "wake_events": 0,        # 起床通知で待機が解けた回数
            "long_polls": 0,         # wait_seconds > 0 で呼ばれた回数
            "long_poll_timeouts": 0,  # 何も来ずに待ち切った回数
        }

    def close(self):
        with self.lock:
            self.store.close()

    # ---------- wake / 計測 ----------
    def _notify_posted(self):
        with self._wake_cond:
            self._wake_gen += 1
            self._wake_cond.notify_all()

    def _count_metric(self, key):
        with self._metrics_lock:
            self._wake_metrics[key] += 1

    def metrics(self):
        """計測の読み取り（品質ゲート6）。GET /admin/metrics が使う。"""
        with self._metrics_lock:
            wake = dict(self._wake_metrics)
        with self.lock:
            delivery = self.store.delivery_metrics()
        return {"delivery": delivery, "wake": wake}

    def overview(self):
        """ダッシュボード用集約。GET /admin/overview が使う。"""
        with self.lock:
            return self.store.overview()

    def health(self):
        """ヘルスチェック（S4）。GET /health が使う。

        返すのは生死と DB 健全性の最小限だけ（store.health() の集計値）。
        """
        with self.lock:
            h = self.store.health()
        return {
            "status": "ok" if h["db_ok"] else "degraded",
            "server": SERVER_NAME,
            "version": SERVER_VERSION,
            **h,
        }

    def admin_selftest(self):
        """コンソール用セルフテスト（セットアップウィザードの最終段）。

        契約テスト（src/control/contract_test.py）と同じ項目を、
        使い捨て probe でプロセス内ディスパッチ（call_tool）経由に
        確かめる。HTTP 層そのものの確認は CLI の契約テストが担う。
        probe の後始末は契約テストと同じ（セッションとエージェント行と
        probe の記憶キーを消し、連絡・指示は監査として残る）。
        """
        probe = "console-probe"
        run = str(int(time.time()))
        results = []

        def step(name, fn):
            try:
                fn()
            except Exception as e:  # noqa: BLE001
                results.append({"name": name, "ok": False,
                                "detail": f"{type(e).__name__}: {e}"})
            else:
                results.append({"name": name, "ok": True, "detail": ""})

        def cleanup():
            with self.lock:
                with self.store.conn:
                    self.store.conn.execute(
                        "DELETE FROM sessions WHERE role = ?", (probe,))
                    self.store.conn.execute(
                        "DELETE FROM agents WHERE role = ?", (probe,))
                    self.store.conn.execute(
                        "DELETE FROM memory WHERE key = ?",
                        (f"{probe}/last-run",))

        cleanup()
        with self.lock:
            self.store.register_agent(probe, _internal=True)
        try:
            def c_health():
                assert self.health()["db_ok"]
            step("hub health ok", c_health)

            def c_tools():
                assert len(tools_list()) == 14, len(tools_list())
            step("tools list = 14", c_tools)

            sid = {}

            def c_session():
                reg = self.call_tool(probe, "register_session",
                                     {"kind": "rest",
                                      "machine": "console-selftest"})
                sid["id"] = reg["session_id"]
                self.call_tool(probe, "heartbeat",
                               {"session_id": sid["id"]})
            step("register_session + heartbeat", c_session)

            mid = {}

            def c_message():
                msg = self.call_tool(probe, "post_message",
                                     {"to_role": probe,
                                      "body": "セルフテスト往復",
                                      "idem_key": f"probe-{run}"})
                mid["id"] = msg["id"]
                inbox = self.call_tool(probe, "fetch_inbox", {})
                assert any(m["id"] == mid["id"]
                           for m in inbox["messages"]), inbox
                self.call_tool(probe, "ack", {"message_id": mid["id"]})
                again = self.call_tool(probe, "fetch_inbox", {})
                assert not any(m["id"] == mid["id"]
                               for m in again["messages"])
            step("post -> fetch -> ack roundtrip", c_message)

            def c_dedup():
                msg = self.call_tool(probe, "post_message",
                                     {"to_role": probe,
                                      "body": "セルフテスト往復",
                                      "idem_key": f"probe-{run}"})
                assert msg["id"] == mid["id"], msg
            step("same idem_key deduplicates", c_dedup)

            def c_instruction():
                ins = self.call_tool(probe, "create_instruction",
                                     {"assignee_role": probe,
                                      "body": "セルフテスト指示"})
                iid = ins["id"]
                self.call_tool(probe, "claim_instruction",
                               {"instruction_id": iid, "lease_seconds": 60})
                for state in ("acked", "input_required", "in_progress"):
                    self.call_tool(probe, "update_instruction",
                                   {"instruction_id": iid, "state": state})
                done = self.call_tool(probe, "update_instruction",
                                      {"instruction_id": iid,
                                       "state": "done"})
                assert done["state"] == "done"
                assert done["claimed_by_role"] is None, done
            step("instruction lifecycle incl. claim + input_required",
                 c_instruction)

            def c_memory():
                self.call_tool(probe, "remember",
                               {"key": f"{probe}/last-run", "value": run})
                got = self.call_tool(probe, "recall",
                                     {"key": f"{probe}/last-run"})
                assert got["value"] == run, got
            step("remember / recall roundtrip", c_memory)
        finally:
            cleanup()
        ok = all(r["ok"] for r in results)
        with self.lock:
            self.store.log_admin_action("admin",
                                        "admin_selftest", {"ok": ok})
        return {"ok": ok, "results": results}

    # ---------- 道具の実体 ----------
    def call_tool(self, role, name, args):
        args = args or {}
        try:
            if name == "fetch_inbox":
                # ロングポールは待機中に全体ロックを握らない
                # （握ると投稿側が起床通知を出せなくなる）。
                # ハンドラ側が store 呼び出しの単位でロックを取る。
                return self._tool_fetch_inbox(role, args)
            with self.lock:
                return getattr(self, f"_tool_{name}")(role, args)
        except (KeyError, PermissionError, ValueError) as e:
            raise ToolError(f"{type(e).__name__}: {e}") from e

    def _tool_register_session(self, role, args):
        session_id = self.store.register_session(
            role,
            kind=args.get("kind", "mcp"),
            machine=args.get("machine"),
            skills=args.get("skills"),
        )
        return {"session_id": session_id, "role": role}

    def _tool_heartbeat(self, role, args):
        session_id = args["session_id"]
        for s in self.store.list_sessions():
            if s["session_id"] == session_id:
                if s["role"] != role:
                    raise PermissionError(
                        f"session {session_id} is not yours"
                    )
                break
        else:
            raise KeyError(f"unknown session: {session_id}")
        self.store.heartbeat(session_id)
        return {"ok": True, "session_id": session_id}

    def _tool_list_sessions(self, role, args):
        return {"sessions": self.store.list_sessions(),
                "coordinator_role": COORDINATOR_ROLE}

    def _tool_post_message(self, role, args):
        message = self.store.post_message(
            role,
            args["body"],
            to_role=args.get("to_role"),
            room_id=args.get("room_id"),
            thread=args.get("thread"),
            idem_key=args.get("idem_key"),
            session_id=args.get("session_id"),
        )
        # 保存してから起こす（store-before-response の順序を守る）。
        # 冪等で潰れた再送でも起こしてよい（受け手は ID で重複排除する）。
        self._notify_posted()
        return message

    def _tool_fetch_inbox(self, role, args):
        """inbox 取得。wait_seconds > 0 のときはロングポール（S3）。

        未着があれば即返し。無ければ起床通知か再確認間隔で目覚めて
        確認し直し、期限まで何も無ければ空で返す。リース切れで
        再配送可能になった分も、再確認のたびに store が拾う。
        """
        lease = args.get("lease_seconds",
                         DELIVERY_POLICY["default_lease_seconds"])
        limit = args.get("limit", 100)
        wait = args.get("wait_seconds",
                        DELIVERY_POLICY["default_wait_seconds"])
        wait = max(0, min(int(wait), DELIVERY_POLICY["max_wait_seconds"]))
        if wait > 0:
            self._count_metric("long_polls")
        deadline = time.monotonic() + wait
        with self._wake_cond:
            gen = self._wake_gen
        peek = bool(args.get("peek", False))
        while True:
            with self.lock:
                messages = self.store.fetch_inbox(
                    role, lease_seconds=lease, limit=limit, peek=peek,
                    session_id=args.get("session_id"),
                )
            if messages or wait <= 0:
                return {"messages": messages}
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._count_metric("long_poll_timeouts")
                return {"messages": []}
            with self._wake_cond:
                if self._wake_gen != gen:
                    # 確認と待機の間に投稿が来ていた。待たずに確認し直す
                    gen = self._wake_gen
                    continue
                woke = self._wake_cond.wait(
                    timeout=min(remaining,
                                DELIVERY_POLICY["wake_recheck_seconds"])
                )
                if woke:
                    self._count_metric("wake_events")
                gen = self._wake_gen

    def _tool_ack(self, role, args):
        self.store.ack_message(args["message_id"], role,
                               session_id=args.get("session_id"))
        return {"ok": True, "message_id": args["message_id"]}

    def _tool_create_instruction(self, role, args):
        return self.store.create_instruction(
            role,
            args["assignee_role"],
            args["body"],
            origin=args.get("origin", "agent"),
            session_id=args.get("session_id"),
        )

    def _tool_remember(self, role, args):
        return self.store.remember(args["key"], args["value"], role)

    def _tool_recall(self, role, args):
        key = args.get("key")
        if key:
            return self.store.recall(key)
        return {"entries": self.store.recall()}

    def _tool_get_instruction(self, role, args):
        ins = self.store.get_instruction(args["instruction_id"])
        if role not in (ins["issuer_role"], ins["assignee_role"],
                        COORDINATOR_ROLE):
            raise KeyError(f"unknown instruction: {args['instruction_id']}")
        return ins

    def _tool_list_instructions(self, role, args):
        return {"instructions": self.store.list_instructions(
            role=role,
            state=args.get("state"),
            limit=args.get("limit", 100),
        )}

    def _tool_update_instruction(self, role, args):
        return self.store.update_instruction(
            args["instruction_id"],
            args["state"],
            actor_role=role,
            artifact_path=args.get("artifact_path"),
            session_id=args.get("session_id"),
        )

    def _tool_claim_instruction(self, role, args):
        return self.store.claim_instruction(
            args["instruction_id"],
            actor_role=role,
            session_id=args.get("session_id"),
            lease_seconds=args.get("lease_seconds"),
        )

    def _tool_release_claim(self, role, args):
        return self.store.release_claim(args["instruction_id"],
                                        actor_role=role)

    # ---------- JSON-RPC ----------
    def handle_rpc(self, role, payload):
        """1 件の JSON-RPC を処理し、応答 dict を返す。

        通知（id 無し）は None を返す（HTTP 202 で応答する）。
        """
        method = payload.get("method", "")
        req_id = payload.get("id")
        params = payload.get("params") or {}
        if req_id is None:
            # notifications/initialized 等の通知は受理だけする
            return None
        try:
            if method == "initialize":
                result = {
                    "protocolVersion": params.get(
                        "protocolVersion", DEFAULT_PROTOCOL_VERSION
                    ),
                    "capabilities": {"tools": {}},
                    "serverInfo": {
                        "name": SERVER_NAME,
                        "version": SERVER_VERSION,
                    },
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": tools_list()}
            elif method == "tools/call":
                name = params.get("name", "")
                if name not in _TOOL_SCHEMAS:
                    return self._rpc_error(req_id, -32602,
                                           f"unknown tool: {name}")
                try:
                    value = self.call_tool(role, name,
                                           params.get("arguments"))
                except ToolError as e:
                    result = {
                        "content": [{"type": "text", "text": str(e)}],
                        "isError": True,
                    }
                else:
                    result = {
                        "content": [{
                            "type": "text",
                            "text": json.dumps(value, ensure_ascii=False),
                        }],
                        "structuredContent": value,
                        "isError": False,
                    }
            else:
                return self._rpc_error(req_id, -32601,
                                       f"method not found: {method}")
        except Exception as e:  # noqa: BLE001
            return self._rpc_error(req_id, -32603,
                                   f"internal error: {type(e).__name__}")
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _rpc_error(req_id, code, message):
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        }


def make_server(db_path, host=DEFAULT_HOST, port=DEFAULT_PORT):
    hub = Hub(db_path)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):  # アクセスログは出さない（トークン混入防止）
            pass

        # --- 小物 ---
        def _send_json(self, status, obj, extra_headers=None):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _bearer_token(self):
            header = self.headers.get("Authorization", "")
            if header.startswith("Bearer "):
                return header[7:].strip() or None
            return None

        def _authenticate(self):
            """参加者 Bearer トークン → 役割名。失敗したら 401。"""
            token = self._bearer_token()
            with hub.lock:
                role = hub.store.authenticate(token) if token else None
            if role is None:
                self.close_connection = True  # 未読本文と同期ずれさせない
                self._send_json(401, {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32001,
                              "message": "unauthorized: valid Bearer "
                                         "token required"},
                })
                return None, None
            return role, token

        def _send_html(self, status, text):
            body = text.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _send_bytes(self, status, data, content_type, filename=None):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            if filename:
                self.send_header("Content-Disposition",
                                 f'attachment; filename="{filename}"')
            self.end_headers()
            self.wfile.write(data)

        def _require_admin(self):
            """管理操作用: 参加者と分けた管理専用資格だけを通す。

            ループバックであることは認証の代わりにならない。旧
            KF_ADMIN_NOAUTH の経路自体を撤去済みで、環境変数が残って
            いても効かない。有効な参加者トークンは 403、それ以外は 401。
            """
            token = self._bearer_token()
            with hub.lock:
                if hub.store.verify_admin_credential(token):
                    return "admin"
                participant = hub.store.authenticate(token) if token else None
            self.close_connection = True
            if participant is not None:
                self._send_json(403, {"error": "admin credential required"})
            else:
                self._send_json(401, {"error": "admin credential required"})
            return None

        def _read_json_body(self, parse_error=None, empty_ok=True):
            """POST の JSON 本文を読む（全 POST 口共通）。

            上限超過は 413 を返して接続を閉じる。応答後に上限付きで
            送信済み本文を読み捨て、接続リセットで 413 が失われる競合を
            避ける。解釈失敗は 400 で None。
            """
            parse_error = parse_error or {"error": "parse error"}
            if self.headers.get("Transfer-Encoding"):
                # chunked 等は未対応。無検査で空本文として受理すると
                # keep-alive 接続に未読チャンクが残るため、閉じて拒否する
                self.close_connection = True
                self._send_json(400, {"error": "Transfer-Encoding is not "
                                               "supported; send "
                                               "Content-Length"},
                                {"Connection": "close"})
                return None
            lengths = self.headers.get_all("Content-Length") or []
            try:
                if len(lengths) > 1:
                    raise ValueError("duplicate Content-Length")
                if lengths and (not lengths[0] or any(
                        ch not in "0123456789" for ch in lengths[0])):
                    # int() は +2 や 1_0 等、HTTP の数字列ではない値も
                    # 受理するため、変換前に ASCII 数字のみへ固定する
                    raise ValueError("invalid Content-Length")
                length = int(lengths[0]) if lengths else 0
            except ValueError:
                # 本文の境界を特定できないため、未読バイトを後続
                # リクエストとして解釈させず接続ごと閉じる
                self.close_connection = True
                self._send_json(400, parse_error,
                                {"Connection": "close"})
                return None
            if length > MAX_REQUEST_BYTES:
                self.close_connection = True
                self._send_json(413, {"error": "request body too large"},
                                {"Connection": "close"})
                try:
                    self.wfile.flush()
                    self.connection.shutdown(socket.SHUT_WR)
                    # 2 秒は合計期限。受信ごとのタイムアウトにすると
                    # 遅延送信でスレッドを長時間拘束できるため、
                    # deadline から残り時間を毎回計算し read1 で読む
                    deadline = time.monotonic() + 2.0
                    remaining = min(length, MAX_DRAIN_BYTES)
                    while remaining > 0:
                        rem_t = deadline - time.monotonic()
                        if rem_t <= 0:
                            break
                        self.connection.settimeout(rem_t)
                        chunk = self.rfile.read1(min(65536, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                except OSError:
                    pass
                return None
            try:
                raw = self.rfile.read(length) if length else b""
                if not raw and empty_ok:
                    return {}
                return json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self._send_json(400, parse_error)
                return None

        # --- ルーティング ---
        def do_POST(self):
            path0 = self.path.split("?")[0]
            if path0.startswith("/admin/api/"):
                # ウェブ管理コンソールの操作口（Phase 3）。
                # 参加者と分けた管理専用資格だけ
                if self._require_admin() is None:
                    return
                body = self._read_json_body()
                if body is None:
                    return
                try:
                    if path0 == "/admin/api/settings":
                        result = console.save_settings(hub, body)
                    elif path0 == "/admin/api/agents/issue":
                        host = self.headers.get(
                            "Host", f"{DEFAULT_HOST}:{DEFAULT_PORT}")
                        result = console.issue_agent(
                            hub, body, f"http://{host}/mcp")
                    elif path0 == "/admin/api/agents/revoke":
                        result = console.revoke_agent(hub, body)
                    elif path0 == "/admin/api/selftest":
                        result = hub.admin_selftest()
                    elif path0 == "/admin/api/maintenance/prune-sessions":
                        result = console.prune_sessions(hub, body)
                    elif path0 == "/admin/api/maintenance/dashboard":
                        result = console.regenerate_dashboard(hub)
                    else:
                        self._send_json(404, {"error": "not found"})
                        return
                except (ValueError, KeyError) as e:
                    self._send_json(400, {
                        "error": f"{type(e).__name__}: {e}"})
                    return
                self._send_json(200, result)
                return
            if path0.startswith("/v1/"):
                # REST口（Phase 2）: POST /v1/<tool> に引数の JSON を渡すと
                # MCP口と同じ道具が使える。認証は同じ Bearer トークン。
                name = path0[len("/v1/"):]
                if name not in _TOOL_SCHEMAS:
                    self.close_connection = True
                    self._send_json(404, {"error": f"unknown tool: {name}"})
                    return
                role, _token = self._authenticate()
                if role is None:
                    return
                args = self._read_json_body()
                if args is None:
                    return
                try:
                    value = hub.call_tool(role, name, args)
                except ToolError as e:
                    self._send_json(400, {"error": str(e)})
                    return
                self._send_json(200, value)
                return
            if path0 != "/mcp":
                self.close_connection = True
                self._send_json(404, {"error": "not found"})
                return
            role, _token = self._authenticate()
            if role is None:
                return
            payload = self._read_json_body(
                parse_error={"jsonrpc": "2.0", "id": None,
                             "error": {"code": -32700,
                                       "message": "parse error"}},
                empty_ok=False)
            if payload is None:
                return
            if isinstance(payload, list):  # バッチ（旧式）も一応受ける
                responses = [r for r in
                             (hub.handle_rpc(role, p) for p in payload)
                             if r is not None]
                if not responses:
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self._send_json(200, responses)
                return
            response = hub.handle_rpc(role, payload)
            if response is None:  # 通知
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            headers = {}
            if payload.get("method") == "initialize":
                headers["Mcp-Session-Id"] = uuid.uuid4().hex
            self._send_json(200, response, headers)

        def do_GET(self):
            path = self.path.split("?")[0]
            if path in ("/admin", "/admin/"):
                # ウェブ管理コンソールの殻（Phase 3）。秘密を含まない
                # 静的 HTML なので無認証で配る。データと操作は
                # /admin/api/* が全部管理専用資格を通す
                self._send_html(200, console.CONSOLE_HTML)
                return
            if path.startswith("/admin/icon/"):
                # 参加者アイコン（コンソールの全体図・チャンネル用）。
                # 殻と同じく秘密を含まない静的素材なので無認証で配る
                asset = console.icon_asset(path[len("/admin/icon/"):])
                if asset is None:
                    self._send_json(404, {"error": "unknown icon"})
                    return
                data, content_type = asset
                self._send_bytes(200, data, content_type)
                return
            if path == "/admin/api/state":
                if self._require_admin() is None:
                    return
                info = {
                    "server": SERVER_NAME,
                    "version": SERVER_VERSION,
                    "delivery_policy": DELIVERY_POLICY,
                    "online_within": ONLINE_WITHIN,
                    "away_within": AWAY_WITHIN,
                    "claim_lease_seconds": hub.store.CLAIM_LEASE_SECONDS,
                    "tools": list(TOOL_NAMES),
                }
                self._send_json(200, console.get_state(hub, info))
                return
            if path == "/admin/api/integrity":
                if self._require_admin() is None:
                    return
                self._send_json(200, console.run_integrity(hub))
                return
            if path == "/admin/api/backup":
                if self._require_admin() is None:
                    return
                data = console.make_backup(hub)
                stamp = time.strftime("%Y%m%d-%H%M%S")
                self._send_bytes(200, data, "application/octet-stream",
                                 filename=f"kf-core-backup-{stamp}.sqlite3")
                return
            if path == "/health":
                # ヘルスチェック口（S4）。認証なし・最小限のみ
                # （systemd / 監視から叩くため。秘密情報は含まない）
                h = hub.health()
                self._send_json(200 if h["db_ok"] else 503, h)
                return
            if path == "/admin/snippet":
                role, token = self._authenticate()
                if role is None:
                    return
                host = self.headers.get("Host", f"{DEFAULT_HOST}:"
                                                 f"{DEFAULT_PORT}")
                snippet = make_claude_code_snippet(
                    f"http://{host}/mcp", token
                )
                self._send_json(200, snippet)
                return
            if path == "/admin/metrics":
                # 計測の読み取り口（品質ゲート6）。認証は自分のトークンで、
                # 返すのは集計値だけ（本文・トークンは含まない）
                role, _token = self._authenticate()
                if role is None:
                    return
                self._send_json(200, hub.metrics())
                return
            if path == "/admin/overview":
                # 読み取り専用の集約。既存の coordinator 経路を壊さず、管理専用
                # 資格でも開ける。管理「操作」(/admin/api/*) は後者だけ。
                token = self._bearer_token()
                with hub.lock:
                    is_admin = hub.store.verify_admin_credential(token)
                    role = hub.store.authenticate(token) if token else None
                if not is_admin and role != COORDINATOR_ROLE:
                    self._send_json(403 if role else 401,
                                    {"error": "owner only"})
                    return
                self._send_json(200, hub.overview())
                return
            if path == "/v1/tools":
                role, _token = self._authenticate()
                if role is None:
                    return
                self._send_json(200, {"tools": tools_list()})
                return
            if path == "/mcp":
                # サーバー発の SSE ストリームは S2 では持たない（405 は仕様可）
                self._send_json(405, {"error": "method not allowed"})
                return
            self._send_json(404, {"error": "not found"})

        def do_DELETE(self):
            self._send_json(405, {"error": "method not allowed"})

    server = ThreadingHTTPServer((host, port), Handler)
    server.hub = hub
    return server


def default_db_path():
    env = os.environ.get("KF_CORE_DB")
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[2] / "data" / "kf-core.sqlite3"


def main(argv=None):
    parser = argparse.ArgumentParser(description="KF-CORE hub (MCP口)")
    parser.add_argument("--host", default=os.environ.get(
        "KF_CORE_HOST", DEFAULT_HOST))
    parser.add_argument("--port", type=int, default=int(os.environ.get(
        "KF_CORE_PORT", DEFAULT_PORT)))
    parser.add_argument("--db", default=str(default_db_path()))
    args = parser.parse_args(argv)
    Path(args.db).parent.mkdir(parents=True, exist_ok=True)
    server = make_server(args.db, host=args.host, port=args.port)
    print(f"kf-core listening on http://{args.host}:{args.port}/mcp"
          f" (db: {args.db})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.hub.close()
        server.server_close()


if __name__ == "__main__":
    main()
