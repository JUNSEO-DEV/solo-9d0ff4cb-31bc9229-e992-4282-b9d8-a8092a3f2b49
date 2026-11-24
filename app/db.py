"""SQLite 连接与建表。"""
import sqlite3

from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_no     INTEGER PRIMARY KEY,
    boot_id    TEXT NOT NULL,
    pid        INTEGER NOT NULL,
    cgroup     TEXT NOT NULL,
    start_ms   INTEGER NOT NULL,
    end_ms     INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_match
    ON runs(boot_id, pid, cgroup, start_ms, end_ms);

CREATE TABLE IF NOT EXISTS events (
    event_no   INTEGER PRIMARY KEY,
    boot_id    TEXT NOT NULL,
    pid        INTEGER NOT NULL,
    cgroup     TEXT NOT NULL,
    time_ms    INTEGER NOT NULL,
    scope      TEXT NOT NULL CHECK (scope IN ('memcg', 'host')),
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS attributions (
    event_no    INTEGER PRIMARY KEY REFERENCES events(event_no) ON DELETE CASCADE,
    status      TEXT NOT NULL CHECK (status IN ('unique', 'pending')),
    run_no      INTEGER,
    match_count INTEGER NOT NULL,
    fingerprint TEXT,
    computed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS confirmations (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    event_no      INTEGER NOT NULL REFERENCES events(event_no) ON DELETE CASCADE,
    run_no        INTEGER NOT NULL,
    scope         TEXT NOT NULL,
    fingerprint   TEXT NOT NULL,
    state         TEXT NOT NULL CHECK (state IN ('active', 'revoked')),
    confirmed_at  TEXT NOT NULL,
    revoked_at    TEXT,
    revoke_reason TEXT
);
-- 同一事件至多一条有效确认（并发下也由数据库保证）。
CREATE UNIQUE INDEX IF NOT EXISTS uq_conf_active
    ON confirmations(event_no) WHERE state = 'active';
CREATE INDEX IF NOT EXISTS idx_conf_event ON confirmations(event_no, state);

-- 重启演练：每个事件至多一份快照（替换式保存，保留更新时间）。
CREATE TABLE IF NOT EXISTS drill_snapshots (
    event_no    INTEGER PRIMARY KEY REFERENCES events(event_no) ON DELETE CASCADE,
    snapshot    TEXT NOT NULL,          -- 快照原文（cgroup/pid/segment/charge/map 行）
    updated_at  TEXT NOT NULL
);

-- 演练中的 PID 状态：alive=0 表示已退出；restart_private 为重启成功后新计的私有页。
CREATE TABLE IF NOT EXISTS drill_pids (
    event_no        INTEGER NOT NULL REFERENCES events(event_no) ON DELETE CASCADE,
    pid             INTEGER NOT NULL,
    alive           INTEGER NOT NULL CHECK (alive IN (0, 1)),
    restart_group   TEXT NOT NULL,      -- 退出前所在组（重启尝试的目标组）
    restart_private INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (event_no, pid)
);

-- 演练操作日志（退出 / 重启成功 / 重启被拒 / 重置 / 载入快照）。
CREATE TABLE IF NOT EXISTS drill_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    event_no    INTEGER NOT NULL REFERENCES events(event_no) ON DELETE CASCADE,
    action      TEXT NOT NULL,
    detail      TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_drill_logs ON drill_logs(event_no, id);
"""


def connect(path):
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def get_db():
    if "db" not in g:
        g.db = connect(current_app.config["DATABASE"])
    return g.db


def close_db(exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_schema(conn):
    conn.executescript(SCHEMA)
