"""KF-CORE: SQLite 接続と append-only マイグレーション。

設計上の借り物1: WAL / synchronous=NORMAL / foreign_keys=ON /
busy_timeout=5000 で初期化し、schema_version テーブル＋配列による
append-only マイグレーションでスキーマを育てる（既存 migration は書き換えない）。
"""

import sqlite3

# 各要素が 1 版分の DDL。末尾に足すだけ（append-only）。既存要素の改変禁止。
MIGRATIONS = [
    # --- version 1: 初期スキーマ（設計上の） ---
    """
    CREATE TABLE agents (
        role       TEXT PRIMARY KEY,
        token_hash TEXT NOT NULL,
        skills     TEXT,
        revoked    INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    );

    CREATE TABLE sessions (
        session_id     TEXT PRIMARY KEY,
        role           TEXT NOT NULL REFERENCES agents(role),
        kind           TEXT NOT NULL CHECK (kind IN ('mcp', 'rest')),
        machine        TEXT,
        skills         TEXT,
        last_heartbeat REAL NOT NULL,
        created_at     REAL NOT NULL
    );
    CREATE INDEX idx_sessions_role ON sessions(role);

    CREATE TABLE rooms (
        room_id    TEXT PRIMARY KEY,
        name       TEXT,
        created_at REAL NOT NULL
    );

    CREATE TABLE messages (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        from_role      TEXT NOT NULL,
        to_role        TEXT,
        room_id        TEXT REFERENCES rooms(room_id),
        thread         TEXT,
        body           TEXT NOT NULL,
        idem_key       TEXT,
        status         TEXT NOT NULL DEFAULT 'queued'
                       CHECK (status IN ('queued', 'delivered', 'read')),
        created_at     REAL NOT NULL,
        delivered_at   REAL,
        read_at        REAL,
        lease_until    REAL,
        delivery_count INTEGER NOT NULL DEFAULT 0
    );
    -- 借り物2: (from, idem_key) の部分ユニーク索引で送信を冪等化する
    CREATE UNIQUE INDEX idx_messages_idem
        ON messages(from_role, idem_key) WHERE idem_key IS NOT NULL;
    CREATE INDEX idx_messages_inbox ON messages(to_role, status);

    CREATE TABLE instructions (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        issuer_role   TEXT NOT NULL,
        assignee_role TEXT NOT NULL,
        body          TEXT NOT NULL,
        state         TEXT NOT NULL DEFAULT 'issued'
                      CHECK (state IN ('issued', 'acked', 'in_progress',
                                       'done', 'failed', 'canceled')),
        origin        TEXT NOT NULL CHECK (origin IN ('user', 'agent')),
        artifact_path TEXT,
        created_at    REAL NOT NULL,
        updated_at    REAL NOT NULL
    );
    CREATE INDEX idx_instructions_assignee ON instructions(assignee_role, state);

    CREATE TABLE audit_log (
        id     INTEGER PRIMARY KEY AUTOINCREMENT,
        ts     REAL NOT NULL,
        actor  TEXT,
        action TEXT NOT NULL,
        detail TEXT
    );
    -- 監査ログは append-only: UPDATE / DELETE をトリガーで禁止する
    CREATE TRIGGER audit_log_no_update BEFORE UPDATE ON audit_log
    BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
    CREATE TRIGGER audit_log_no_delete BEFORE DELETE ON audit_log
    BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
    """,
    # --- version 2: セッション帰属＋共通記憶ストア ---
    """
    ALTER TABLE messages ADD COLUMN leased_by_session TEXT;

    CREATE TABLE memory (
        key         TEXT PRIMARY KEY,
        value       TEXT NOT NULL,
        author_role TEXT,
        created_at  REAL NOT NULL,
        updated_at  REAL NOT NULL
    );
    """,
    # --- version 3: input_required の実装（Phase 2） ---
    # SQLite は CHECK 制約を変更できないため、表を作り替える
    """
    CREATE TABLE instructions_v3 (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        issuer_role   TEXT NOT NULL,
        assignee_role TEXT NOT NULL,
        body          TEXT NOT NULL,
        state         TEXT NOT NULL DEFAULT 'issued'
                      CHECK (state IN ('issued', 'acked', 'in_progress',
                                       'done', 'failed', 'canceled',
                                       'input_required')),
        origin        TEXT NOT NULL CHECK (origin IN ('user', 'agent')),
        artifact_path TEXT,
        created_at    REAL NOT NULL,
        updated_at    REAL NOT NULL
    );
    INSERT INTO instructions_v3
        (id, issuer_role, assignee_role, body, state, origin,
         artifact_path, created_at, updated_at)
        SELECT id, issuer_role, assignee_role, body, state, origin,
               artifact_path, created_at, updated_at FROM instructions;
    DROP TABLE instructions;
    ALTER TABLE instructions_v3 RENAME TO instructions;
    CREATE INDEX idx_instructions_assignee
        ON instructions(assignee_role, state);
    """,
    # --- version 4: 所有権リース claim（Phase 2） ---
    """
    ALTER TABLE instructions ADD COLUMN claimed_by_role TEXT;
    ALTER TABLE instructions ADD COLUMN claimed_by_session TEXT;
    ALTER TABLE instructions ADD COLUMN claim_until REAL;
    """,    # --- version 5: 参加者と分けた管理専用資格（2026-12-11） ---
    """
    CREATE TABLE admin_credentials (
        id         INTEGER PRIMARY KEY CHECK (id = 1),
        token_hash TEXT NOT NULL,
        revoked    INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    );
    """,
    # --- version 6: 最終接触集計用の監査索引（2026-12-11） ---
    """
    CREATE INDEX idx_audit_actor_action_ts
        ON audit_log(actor, action, ts);
    """,
]


def connect(db_path, check_same_thread=True):
    """PRAGMA を揃えた接続を返す（借り物1）。

    check_same_thread=False は S2 の HTTP サーバー（複数スレッド＋
    ストア側ロックで直列化）から使うときだけ指定する。
    """
    conn = sqlite3.connect(str(db_path), check_same_thread=check_same_thread)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def migrate(conn):
    """schema_version を見て、未適用の migration だけを順に適用する。"""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)"
    )
    row = conn.execute("SELECT version FROM schema_version").fetchone()
    current = row["version"] if row else 0
    if row is None:
        conn.execute("INSERT INTO schema_version (version) VALUES (0)")
    for i, ddl in enumerate(MIGRATIONS, start=1):
        if i <= current:
            continue
        conn.executescript(ddl)
        conn.execute("UPDATE schema_version SET version = ?", (i,))
        conn.commit()
    return len(MIGRATIONS)


def schema_version(conn):
    row = conn.execute("SELECT version FROM schema_version").fetchone()
    return row["version"] if row else 0
