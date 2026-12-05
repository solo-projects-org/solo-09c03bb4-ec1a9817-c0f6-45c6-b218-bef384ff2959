"""SQLite 连接与表结构。

设计要点：
- photos 保存照片明细（编号/路段/点位/两版预测/初审标签/现行标签）。
- point_summary 是“按点归并”后的已提交快照：导入时全量重算涉及点，
  改标时只重算被涉及的点；统计接口只读这张表，不重扫照片明细。
- 所有写操作在单个显式事务内完成，失败整体回滚，标签与统计保持照旧。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from .config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS app_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS batches (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    photo_count INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS photos (
    photo_code     TEXT PRIMARY KEY,                 -- 照片编号
    batch_id       INTEGER NOT NULL REFERENCES batches(id),
    segment        TEXT NOT NULL,                    -- 路段
    point_id       TEXT NOT NULL,                     -- 巡检点位
    old_pred       TEXT NOT NULL CHECK (old_pred IN ('crack','no_crack','missing')),
    new_pred       TEXT NOT NULL CHECK (new_pred IN ('crack','no_crack','missing')),
    initial_label  TEXT NOT NULL CHECK (initial_label IN ('crack','no_crack','missing')),
    current_label  TEXT NOT NULL CHECK (current_label IN ('crack','no_crack','missing')),
    created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_photos_segment_point
    ON photos(segment, point_id);

CREATE TABLE IF NOT EXISTS label_edit_batches (
    edit_batch_id TEXT PRIMARY KEY,
    action        TEXT NOT NULL CHECK (action IN ('correct','withdraw')),
    note          TEXT,
    item_count    INTEGER NOT NULL,
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS label_edits (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    edit_batch_id  TEXT NOT NULL REFERENCES label_edit_batches(edit_batch_id),
    photo_code     TEXT NOT NULL REFERENCES photos(photo_code),
    action         TEXT NOT NULL CHECK (action IN ('correct','withdraw')),
    new_label      TEXT CHECK (new_label IS NULL OR new_label IN ('crack','no_crack','missing')),
    label_before   TEXT NOT NULL,
    label_after    TEXT NOT NULL,
    created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_label_edits_photo ON label_edits(photo_code);
CREATE INDEX IF NOT EXISTS idx_label_edits_batch ON label_edits(edit_batch_id);

-- 点级归并快照：四项分别对应 旧预测/新预测/初审标签/现行标签
CREATE TABLE IF NOT EXISTS point_summary (
    segment         TEXT NOT NULL,
    point_id        TEXT NOT NULL,
    photo_count     INTEGER NOT NULL,
    old_merged      TEXT NOT NULL CHECK (old_merged IN ('crack','no_crack','unknown')),
    new_merged      TEXT NOT NULL CHECK (new_merged IN ('crack','no_crack','unknown')),
    initial_merged  TEXT NOT NULL CHECK (initial_merged IN ('crack','no_crack','unknown')),
    current_merged  TEXT NOT NULL CHECK (current_merged IN ('crack','no_crack','unknown')),
    rev             INTEGER NOT NULL DEFAULT 1,      -- 该点归并快照版本，每次重算 +1
    updated_at      TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (segment, point_id)
);

CREATE INDEX IF NOT EXISTS idx_point_summary_segment ON point_summary(segment);

-- 交班待复核名单（物化状态）：
-- 由导入 / 成批更正 / 撤回在“同一个写事务”内同步维护，失败回滚则名单不动。
-- review_queue 每个当前仍有照片待核的点一行，round_start_version 是
-- 本轮连续待核开始等待时的 data_version（粘性：点内只要还有待核照片就沿用；
-- 全部复核后再次出现待核才按当时版本重新起算）。
CREATE TABLE IF NOT EXISTS review_queue (
    segment             TEXT NOT NULL,
    point_id            TEXT NOT NULL,
    round_start_version INTEGER NOT NULL,
    pending_count       INTEGER NOT NULL DEFAULT 0,
    updated_at          TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (segment, point_id)
);

-- 仍待复核的照片编号（名单的照片级明细，查询直接读这张表，不扫 photos/流水）
CREATE TABLE IF NOT EXISTS review_queue_photos (
    segment    TEXT NOT NULL,
    point_id   TEXT NOT NULL,
    photo_code TEXT NOT NULL,
    PRIMARY KEY (segment, point_id, photo_code)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_review_queue_order
    ON review_queue(round_start_version, point_id, segment);
"""


def db_path() -> Path:
    p = Path(DB_PATH)
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def connect() -> sqlite3.Connection:
    # isolation_level=None：交给我们显式管理 BEGIN/COMMIT/ROLLBACK
    conn = sqlite3.connect(str(db_path()), isolation_level=None, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db(conn: sqlite3.Connection | None = None) -> None:
    own = conn is None
    conn = conn or connect()
    try:
        conn.executescript(SCHEMA)
        conn.execute(
            "INSERT INTO app_meta(key, value) VALUES('data_version','0') "
            "ON CONFLICT(key) DO NOTHING"
        )
    finally:
        if own:
            conn.close()


def get_db():
    """FastAPI 依赖：每请求一个连接。"""
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()
