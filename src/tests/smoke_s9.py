#!/usr/bin/env python3
"""KF-CORE S9 スモーク（Phase 2: input_required の実装）。

確かめること:
  1. v2 の DB が v3 へ移行でき、既存の指示が保持される
  2. acked / in_progress から input_required へ遷移でき、
     input_required から in_progress へ戻れる（再開）
  3. issued から input_required への直行は不正遷移で拒否される
  4. 表記ゆれ（input-required）も受理される
  5. overview の attention に input_required の指示が入る
  6. contract-probe は履歴・監査に残るが overview には出ない
"""

import json
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kf_core import Store  # noqa: E402
from kf_core import db as _db  # noqa: E402
from kf_core.store import InvalidTransitionError  # noqa: E402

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


def main():
    tmp = tempfile.TemporaryDirectory()
    db_path = Path(tmp.name) / "kf-test.sqlite3"

    # v2 まで適用した DB を手で作り、指示を1件入れておく
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE schema_version (version INTEGER NOT NULL)")
    conn.execute("INSERT INTO schema_version (version) VALUES (0)")
    for ddl in _db.MIGRATIONS[:2]:
        conn.executescript(ddl)
    conn.execute("UPDATE schema_version SET version = 2")
    conn.commit()
    conn.execute(
        "INSERT INTO agents (role, token_hash, created_at, updated_at)"
        " VALUES ('coordinator', 'x', 0, 0), ('remote', 'y', 0, 0)")
    conn.execute(
        "INSERT INTO instructions (issuer_role, assignee_role, body,"
        " state, origin, created_at, updated_at) VALUES"
        " ('coordinator', 'remote', '移行前の指示', 'issued', 'agent', 0, 0)")
    conn.commit()
    conn.close()

    store = Store(db_path)
    try:
        def c_migrate():
            assert _db.schema_version(store.conn) == 6
            ins = store.list_instructions()
            assert len(ins) == 1 and ins[0]["body"] == "移行前の指示", ins
        check("v2 DB migrates to latest, instructions preserved", c_migrate)

        iid = store.list_instructions()[0]["id"]

        def c_flow():
            store.update_instruction(iid, "acked", actor_role="remote")
            store.update_instruction(iid, "input_required",
                                     actor_role="remote")
            assert store.get_instruction(iid)["state"] == "input_required"
            store.update_instruction(iid, "in_progress", actor_role="remote")
            store.update_instruction(iid, "done", actor_role="remote")
        check("acked -> input_required -> in_progress -> done", c_flow)

        def c_invalid():
            ins2 = store.create_instruction("coordinator", "remote", "直行テスト")
            try:
                store.update_instruction(ins2["id"], "input_required",
                                         actor_role="remote")
            except InvalidTransitionError:
                return
            raise AssertionError("issued -> input_required was allowed")
        check("issued -> input_required rejected", c_invalid)

        def c_hyphen():
            ins3 = store.create_instruction("coordinator", "remote", "表記ゆれ")
            store.update_instruction(ins3["id"], "acked", actor_role="remote")
            store.update_instruction(ins3["id"], "input-required",
                                     actor_role="remote")
            assert store.get_instruction(
                ins3["id"])["state"] == "input_required"
            return ins3["id"]
        check("hyphenated 'input-required' accepted", c_hyphen)

        def c_attention():
            ov = store.overview()
            ids = [i["id"] for i in
                   ov["attention"]["input_required_instructions"]]
            assert ids, ov["attention"]
        check("overview attention lists input_required", c_attention)

        def c_probe_hidden():
            store.register_agent("contract-probe", _internal=True)
            store.register_session("contract-probe", kind="rest")
            store.post_message("contract-probe", "契約テスト往復",
                               to_role="contract-probe")
            probe = store.create_instruction(
                "contract-probe", "contract-probe", "契約テスト指示")
            store.remember("contract-probe/last-run", "1", "contract-probe")
            assert "contract-probe" not in json.dumps(
                store.overview(), ensure_ascii=False)
            # 表示除外だけ。履歴と監査はそのまま残る
            assert store.get_instruction(probe["id"])["assignee_role"] \
                == "contract-probe"
            assert any(a["actor"] == "contract-probe"
                       for a in store.list_audit())
        check("contract-probe hidden from overview, history kept",
              c_probe_hidden)
    finally:
        store.close()

    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
