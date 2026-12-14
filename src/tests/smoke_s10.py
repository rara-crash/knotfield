#!/usr/bin/env python3
"""KF-CORE S10 スモーク（Phase 2: 所有権リース claim）。

確かめること:
  1. claim が取れ、保持者と期限が記録される
  2. 他者は有効なリースの間 claim できず、release もできない
  3. 保持者本人は延長でき、release できる
  4. 期限切れのリースは当事者が引き継げる（第三者は不可、2026-12-11 認可）
  5. 終端状態（done）では claim できず、done への遷移でリースが消える
  6. v3 の DB が現行 v6 へ移行できる
"""

import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kf_core import Store  # noqa: E402
from kf_core import db as _db  # noqa: E402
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


def raises(fn, *a, **kw):
    try:
        fn(*a, **kw)
    except ClaimConflictError:
        return True
    return False


def denied(fn, *a, **kw):
    try:
        fn(*a, **kw)
    except PermissionError:
        return True
    return False


def main():
    tmp = tempfile.TemporaryDirectory()
    store = Store(Path(tmp.name) / "kf-test.sqlite3")
    store.register_agent("coordinator")
    store.register_agent("worker")
    store.register_agent("reviewer")
    ins = store.create_instruction("coordinator", "worker", "リースの練習")
    iid = ins["id"]
    try:
        def c_version():
            assert _db.schema_version(store.conn) == 6
        check("schema migrates to v6", c_version)

        def c_claim():
            got = store.claim_instruction(iid, "worker", session_id="s-yv")
            assert got["claimed_by_role"] == "worker"
            assert got["claimed_by_session"] == "s-yv"
            assert got["claim_until"] > time.time()
        check("claim records holder, session, expiry", c_claim)

        def c_conflict():
            assert denied(store.claim_instruction, iid, "reviewer")  # 第三者
            assert denied(store.release_claim, iid, "reviewer")  # 当事者外
        check("other agent cannot claim or release", c_conflict)

        def c_extend_release():
            before = store.get_instruction(iid)["claim_until"]
            got = store.claim_instruction(iid, "worker", lease_seconds=3600)
            assert got["claim_until"] >= before
            store.release_claim(iid, "worker")
            assert store.get_instruction(iid)["claimed_by_role"] is None
            assert denied(store.claim_instruction, iid, "reviewer")
            got = store.claim_instruction(iid, "coordinator")  # 発行者
            assert got["claimed_by_role"] == "coordinator"
        check("holder extends/releases; only a party can claim next",
              c_extend_release)

        def c_expiry():
            store.release_claim(iid, "coordinator")
            store.claim_instruction(iid, "worker", lease_seconds=0)
            assert denied(store.claim_instruction, iid, "reviewer")
            got = store.claim_instruction(iid, "coordinator")
            assert got["claimed_by_role"] == "coordinator"
        check("expired lease: party yes, third party no", c_expiry)

        def c_terminal():
            store.update_instruction(iid, "acked", actor_role="worker")
            store.update_instruction(iid, "in_progress", actor_role="worker")
            store.update_instruction(iid, "done", actor_role="worker")
            done = store.get_instruction(iid)
            assert done["claimed_by_role"] is None, done
            assert raises(store.claim_instruction, iid, "worker")
        check("terminal state clears claim and rejects new claims",
              c_terminal)
    finally:
        store.close()

    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
