"""SQLite 连接、建表与事务助手。"""

import os
import sqlite3
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS state (
    id               INTEGER PRIMARY KEY CHECK (id = 1),
    started          INTEGER NOT NULL DEFAULT 0,   -- 0/1 演练是否已开始
    threshold        REAL,                          -- 错误率阈值
    now_minute       INTEGER NOT NULL DEFAULT -1,  -- 最新已结算分钟，-1 表示尚未结算
    alert_state      TEXT NOT NULL DEFAULT 'OK',   -- 当前告警状态 OK/ALERT
    silence_start    INTEGER,                       -- 静默起点（含），NULL 表示未预设
    silence_end      INTEGER,                       -- 静默终点（不含）
    silence_active   INTEGER NOT NULL DEFAULT 0,   -- 1 = 待生效/生效中，0 = 已结束或未预设
    silence_released INTEGER NOT NULL DEFAULT 0    -- 1 = 被提前解除（区别于自然到期）
);

CREATE TABLE IF NOT EXISTS metrics (
    minute     INTEGER PRIMARY KEY,
    requests   INTEGER NOT NULL,
    failures   INTEGER NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS judgments (
    minute      INTEGER PRIMARY KEY,
    status5     TEXT NOT NULL,   -- ok / missing / no_requests
    req5        INTEGER,
    fail5       INTEGER,
    rate5       REAL,
    status30    TEXT NOT NULL,
    req30       INTEGER,
    fail30      INTEGER,
    rate30      REAL,
    decision    TEXT NOT NULL,   -- OK / ALERT / INSUFFICIENT
    alert_state TEXT NOT NULL,   -- 该分钟结算后的告警状态
    silenced    INTEGER NOT NULL DEFAULT 0  -- 1 = 处于静默期，状态变化不通知
);

CREATE TABLE IF NOT EXISTS notifications (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    minute     INTEGER NOT NULL,  -- 状态变化被确认的演练分钟
    old_state  TEXT NOT NULL,
    new_state  TEXT NOT NULL,
    cause      TEXT NOT NULL,     -- settle / correction / threshold /
                                   -- silence_end / silence_release
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS judgment_changes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    minute          INTEGER NOT NULL,
    old_decision    TEXT NOT NULL,
    new_decision    TEXT NOT NULL,
    old_alert_state TEXT NOT NULL,
    new_alert_state TEXT NOT NULL,
    cause           TEXT NOT NULL,  -- correction / threshold
    detail          TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def connect(db_path):
    conn = sqlite3.connect(db_path, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(db_path):
    parent = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(parent, exist_ok=True)
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.execute(
            "INSERT OR IGNORE INTO state (id, started, threshold, now_minute, alert_state)"
            " VALUES (1, 0, NULL, -1, 'OK')"
        )
    finally:
        conn.close()


# 旧库升级：CREATE TABLE IF NOT EXISTS 不会给已有表补列，这里按需 ALTER。
_MIGRATIONS = {
    "state": {
        "silence_start": "INTEGER",
        "silence_end": "INTEGER",
        "silence_active": "INTEGER NOT NULL DEFAULT 0",
        "silence_released": "INTEGER NOT NULL DEFAULT 0",
    },
    "judgments": {"silenced": "INTEGER NOT NULL DEFAULT 0"},
}


def _migrate(conn):
    for table, columns in _MIGRATIONS.items():
        existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, decl in columns.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


@contextmanager
def transaction(conn):
    """写操作事务：BEGIN IMMEDIATE 保证同一时刻只有一个写事务，
    操作内的数据、判断、通知、状态要么全部生效，要么全部回滚。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
