"""SQLite 连接、建表与事务助手。"""

import os
import sqlite3
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS state (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    started     INTEGER NOT NULL DEFAULT 0,   -- 0/1 演练是否已开始
    threshold   REAL,                          -- 错误率阈值
    now_minute  INTEGER NOT NULL DEFAULT -1,  -- 最新已结算分钟，-1 表示尚未结算
    alert_state TEXT NOT NULL DEFAULT 'OK'    -- 当前告警状态 OK/ALERT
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
    alert_state TEXT NOT NULL    -- 该分钟结算后的告警状态
);

CREATE TABLE IF NOT EXISTS notifications (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    minute     INTEGER NOT NULL,  -- 状态变化被确认的演练分钟
    old_state  TEXT NOT NULL,
    new_state  TEXT NOT NULL,
    cause      TEXT NOT NULL,     -- settle / correction / threshold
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
        conn.execute(
            "INSERT OR IGNORE INTO state (id, started, threshold, now_minute, alert_state)"
            " VALUES (1, 0, NULL, -1, 'OK')"
        )
    finally:
        conn.close()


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
