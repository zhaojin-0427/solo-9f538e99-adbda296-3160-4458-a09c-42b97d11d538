"""SQLite 连接与建表。

锁版、印次全部落盘，进程重启后凭库内状态接着办。
每次请求开独立连接（check_same_thread=False），写事务一律
BEGIN IMMEDIATE，靠库级写锁串行化，杜绝两页并发超领活字。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS sorts (
    char      TEXT PRIMARY KEY,
    total     INTEGER NOT NULL CHECK (total >= 0),
    held      INTEGER NOT NULL DEFAULT 0 CHECK (held >= 0)
);

-- 页：同一字号；正文逐字统计，空白不占字（建页时就剥离）
CREATE TABLE IF NOT EXISTS pages (
    page_id       TEXT PRIMARY KEY,
    body          TEXT NOT NULL,
    status        TEXT NOT NULL,                 -- set/printed_out/inspection_in/approved/rejected
    reject_reason TEXT
);

CREATE TABLE IF NOT EXISTS page_sorts (
    page_id TEXT NOT NULL REFERENCES pages(page_id),
    char    TEXT NOT NULL,
    need    INTEGER NOT NULL CHECK (need > 0),
    PRIMARY KEY (page_id, char)
);

-- 锁版：一次领齐该页所需全部活字；拆版后行删除
CREATE TABLE IF NOT EXISTS lockups (
    page_id TEXT PRIMARY KEY REFERENCES pages(page_id),
    locked_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS lockup_sorts (
    page_id TEXT NOT NULL REFERENCES lockups(page_id),
    char    TEXT NOT NULL,
    qty     INTEGER NOT NULL CHECK (qty > 0),
    PRIMARY KEY (page_id, char)
);

-- 印次：重印另开印次，run_no 按页递增
CREATE TABLE IF NOT EXISTS runs (
    run_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    page_id    TEXT NOT NULL REFERENCES pages(page_id),
    run_no     INTEGER NOT NULL,
    status     TEXT NOT NULL,                    -- printing/printed/inspection_in/approved/rejected
    result     TEXT,                             -- ok / rejected
    reject_reason TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    printed_at TEXT,
    inspected_at TEXT,
    UNIQUE (page_id, run_no)
);

-- 流水审计：旧回报不动当前版、不重复归字，全靠这里可追溯
CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    at      TEXT NOT NULL DEFAULT (datetime('now')),
    kind    TEXT NOT NULL,
    page_id TEXT,
    run_id  INTEGER,
    detail  TEXT NOT NULL
);
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # isolation_level=None：打开 autocommit，事务边界完全由 service 层的
    # BEGIN IMMEDIATE / COMMIT 掌控，避免 sqlite3 隐式 BEGIN 与显式语句冲突
    conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=30,
                           isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()
