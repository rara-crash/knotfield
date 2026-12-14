#!/usr/bin/env python3
"""KF-CORE S1 スモークテスト。

一時 DB に対して次を自動で確かめる:
  1. 空DBへマイグレーションが通る（再オープンでも壊れない、WAL 有効）
  2. 同じ idem_key の post が1件に潰れる（idem_key 無しは潰れない）
  3. セッション登録と heartbeat 鮮度判定（online / away / offline）
  4. 指示が issued→acked→in_progress→done と進み、不正遷移が拒否される
  5. canceled が機能し、canceled からは再開できない
  おまけ: トークンはハッシュ保存・失効が効く / input-required は予約で拒否 /
          inbox のリース再配送と ack / 監査ログが append-only

使い方: python3 smoke_s1.py  （終了コード 0 = 全成功）
"""

import sqlite3
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kf_core import (  # noqa: E402
    InvalidTransitionError,
    ReservedStateError,
    Store,
    schema_version,
)
from kf_core import db as kfdb  # noqa: E402

RESULTS = []


def check(name, fn):
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        RESULTS.append((name, False, f"{type(e).__name__}: {e}"))
        print(f"FAIL  {name}: {type(e).__name__}: {e}")
    else:
        RESULTS.append((name, True, ""))
        print(f"PASS  {name}")


def expect_raises(exc_type, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except exc_type:
        return
    raise AssertionError(f"{exc_type.__name__} が出なかった")


def main():
    tmp = tempfile.TemporaryDirectory()
    db_path = Path(tmp.name) / "kf-test.sqlite3"

    # --- 1. マイグレーション ---
    store = Store(db_path)

    def t1():
        assert schema_version(store.conn) == len(kfdb.MIGRATIONS), "版数が合わない"
        mode = store.conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode == "wal", f"journal_mode={mode}"
        tables = {
            r[0]
            for r in store.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        for t in ("agents", "sessions", "rooms", "messages",
                  "instructions", "audit_log", "schema_version"):
            assert t in tables, f"テーブル {t} が無い"
    check("1. 空DBへマイグレーションが通る", t1)

    # --- 準備: エージェント登録 ---
    token_coordinator = store.register_agent("coordinator", skills="coordinator")
    token_reviewer = store.register_agent("reviewer", skills="antigravity")

    # --- 2. idem_key の冪等性 ---
    def t2():
        m1 = store.post_message("coordinator", "hello", to_role="reviewer",
                                idem_key="k-001")
        m2 = store.post_message("coordinator", "hello", to_role="reviewer",
                                idem_key="k-001")
        assert m1["id"] == m2["id"], "同じ idem_key で別 id になった"
        assert m2["deduplicated"] is True, "重複として扱われていない"
        n = store.conn.execute(
            "SELECT COUNT(*) FROM messages WHERE idem_key = 'k-001'"
        ).fetchone()[0]
        assert n == 1, f"idem_key='k-001' が {n} 件ある"
        a = store.post_message("coordinator", "no key", to_role="reviewer")
        b = store.post_message("coordinator", "no key", to_role="reviewer")
        assert a["id"] != b["id"], "idem_key 無しまで潰れてしまった"
    check("2. 同じ idem_key の post が1件に潰れる", t2)

    # --- 3. セッションと鮮度判定 ---
    def t3():
        t0 = 1_700_000_000.0
        sid = store.register_session("reviewer", kind="mcp", machine="example-pc",
                                     now=t0)
        sessions = {s["session_id"]: s for s in store.list_sessions(now=t0 + 10)}
        assert sessions[sid]["presence"] == "online", "直後なのに online でない"
        sessions = {s["session_id"]: s for s in store.list_sessions(now=t0 + 300)}
        assert sessions[sid]["presence"] == "away", "5分後なのに away でない"
        sessions = {s["session_id"]: s for s in store.list_sessions(now=t0 + 7200)}
        assert sessions[sid]["presence"] == "offline", "2時間後なのに offline でない"
        store.heartbeat(sid, now=t0 + 7200)
        sessions = {s["session_id"]: s for s in store.list_sessions(now=t0 + 7210)}
        assert sessions[sid]["presence"] == "online", "heartbeat 後に戻らない"
        assert sessions[sid]["role"] == "reviewer", "役割名とセッションIDが分離できていない"
    check("3. セッション登録と鮮度判定 (online/away/offline)", t3)

    # --- 4. 指示の正常系と不正遷移の拒否 ---
    def t4():
        ins = store.create_instruction("coordinator", "reviewer", "タスクBを進める",
                                       origin="agent")
        iid = ins["id"]
        assert ins["state"] == "issued"
        # issued -> done の飛ばしは不可
        expect_raises(InvalidTransitionError, store.update_instruction, iid, "done")
        store.update_instruction(iid, "acked", actor_role="reviewer")
        store.update_instruction(iid, "in_progress", actor_role="reviewer")
        done = store.update_instruction(
            iid, "done", actor_role="reviewer",
            artifact_path="artifacts/RESULT-B.md")
        assert done["state"] == "done"
        assert done["artifact_path"].endswith("RESULT-B.md")
        # done -> in_progress は戻れない
        expect_raises(InvalidTransitionError, store.update_instruction,
                      iid, "in_progress")
    check("4. 指示 issued→acked→in_progress→done と不正遷移の拒否", t4)

    # --- 5. canceled ---
    def t5():
        ins = store.create_instruction("coordinator", "reviewer", "古くなった指示",
                                       origin="user")
        iid = ins["id"]
        store.update_instruction(iid, "acked", actor_role="reviewer")
        canceled = store.update_instruction(iid, "canceled", actor_role="coordinator")
        assert canceled["state"] == "canceled"
        # canceled からは再開不可
        expect_raises(InvalidTransitionError, store.update_instruction,
                      iid, "acked")
        expect_raises(InvalidTransitionError, store.update_instruction,
                      iid, "in_progress")
    check("5. canceled が機能し、再開できない", t5)

    # --- おまけA: トークンのハッシュ保存と失効 ---
    def t6():
        assert store.verify_token("reviewer", token_reviewer), "正トークンが通らない"
        assert not store.verify_token("reviewer", "wrong-token"), "誤トークンが通った"
        assert not store.verify_token("reviewer", token_coordinator), "他人のトークンが通った"
        row = store.conn.execute(
            "SELECT token_hash FROM agents WHERE role = 'reviewer'"
        ).fetchone()
        assert token_reviewer not in row["token_hash"], "平文が保存されている"
        store.revoke_agent("reviewer")
        assert not store.verify_token("reviewer", token_reviewer), "失効後も通る"
    check("おまけA. トークンはハッシュ保存・失効が効く", t6)

    # --- おまけB: input_required は Phase 2 で実装済み ---
    def t7():
        ins = store.create_instruction("coordinator", "worker", "判断待ちの確認")
        # issued から直行は不正遷移、acked からは正規に遷移できる
        expect_raises(InvalidTransitionError, store.update_instruction,
                      ins["id"], "input-required")
        store.update_instruction(ins["id"], "acked", actor_role="worker")
        store.update_instruction(ins["id"], "input-required",
                                 actor_role="worker")
        assert store.get_instruction(ins["id"])["state"] == "input_required"
    check("おまけB. input_required は Phase 2 で実装済み（issued からは不正遷移）", t7)

    # --- おまけC: inbox のリース再配送と ack ---
    def t8():
        now = time.time()
        inbox = store.fetch_inbox("reviewer", lease_seconds=30, now=now)
        assert len(inbox) >= 1, "inbox が空"
        assert all(m["boundary_notice"] for m in inbox), "境界文言が付いていない"
        again = store.fetch_inbox("reviewer", lease_seconds=30, now=now + 5)
        ids_first = {m["id"] for m in inbox}
        assert not (ids_first & {m["id"] for m in again}), "リース中に再配送された"
        later = store.fetch_inbox("reviewer", lease_seconds=30, now=now + 31)
        assert ids_first & {m["id"] for m in later}, "リース切れ後に再配送されない"
        target = inbox[0]["id"]
        store.ack_message(target, "reviewer")
        row = store.conn.execute(
            "SELECT status FROM messages WHERE id = ?", (target,)
        ).fetchone()
        assert row["status"] == "read", "ack で read にならない"
    check("おまけC. inbox のリース再配送と ack", t8)

    # --- おまけD: 監査ログ append-only / DB 再オープン ---
    def t9():
        expect_raises(sqlite3.IntegrityError, store.conn.execute,
                      "DELETE FROM audit_log")
        store.conn.rollback()
        store.close()
        reopened = Store(db_path)
        assert schema_version(reopened.conn) == len(kfdb.MIGRATIONS)
        n = reopened.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        assert n >= 3, "再オープンでデータが消えた"
        reopened.close()
    check("おまけD. 監査ログ append-only と再オープンでの永続性", t9)

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n=== {passed}/{len(RESULTS)} 件成功 ===")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
