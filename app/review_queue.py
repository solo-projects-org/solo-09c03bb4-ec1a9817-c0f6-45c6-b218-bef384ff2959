"""交班积压队列：按路段查询“仍有待复核照片”的巡检点。

复核判定（严格对应需求）
------------------------
一张照片算“已复核”，当且仅当它在 ``label_edits`` 流水里**最近一次改标记录**
同时满足：

1. ``action = 'correct'``（最近一次必须是“更正”；初审没有改标记录不算，
   ``withdraw`` 撤回也不算——撤回后最近一条是 withdraw，照片重新待核）；
2. 该次更正后的标签 ``label_after`` 是 ``crack`` / ``no_crack``
   （更正成“缺报 missing”不算复核）。

标签没变的更正同样是一条 correct 记录，只要更正后是有/无裂缝即算复核。

轮次（round）规则
------------------
- 一个点只要还有任意照片待核，就沿用本轮的 ``round_start_version``
  （本轮开始等待时已提交的 ``data_version``）；期间待核照片集合变化
  （某张被复核掉、或新导入/撤回带来新的待核照片）都不改变起始版号，
  点不会因此排到队尾。
- 该点所有照片都复核后，名单行删除；之后再出现待核照片（撤回、
  更正为缺报、或向该点导入新照片）才以当时的 data_version 重新起算。
- 名单维护与标签写入在同一个 ``BEGIN IMMEDIATE`` 事务内完成，
  整批失败回滚时名单与版本都不动。

旧库兼容
--------
功能首次在旧库上启动时，按已有 ``label_edits`` 判定每张照片状态，
为仍待核的点以“功能启用时的 data_version”建名单；``app_meta`` 里的
一次性标记保证重启不重新起算、不重置。

查询口径
--------
队列查询在单个只读事务里读 ``review_queue`` / ``review_queue_photos``
与 ``app_meta``（另读 ``point_summary`` 仅用于判断路段是否存在），
**不扫 ``photos`` 明细与 ``label_edits`` 流水**——判定与维护都在写事务里完成。
"""

from __future__ import annotations

import sqlite3
from typing import Any, Sequence

from .labels import DETERMINATE

BACKFILL_META_KEY = "review_queue_backfilled"


def current_version(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT value FROM app_meta WHERE key = 'data_version'"
    ).fetchone()
    return int(row["value"]) if row else 0


def pending_photo_codes(conn: sqlite3.Connection,
                        segment: str, point_id: str) -> list[str]:
    """按改标流水判定一个点当前仍待复核的照片编号（按编号排序）。

    仅在写事务的名单维护 / 旧库回填中调用；查询接口不调用本函数。
    """
    rows = conn.execute(
        """
        SELECT p.photo_code AS photo_code,
               le.action     AS latest_action,
               le.label_after AS latest_label_after
          FROM photos p
          LEFT JOIN (
                SELECT e.photo_code, e.action, e.label_after
                  FROM label_edits e
                  JOIN (
                        SELECT photo_code, MAX(id) AS max_id
                          FROM label_edits
                         GROUP BY photo_code
                      ) m ON m.max_id = e.id
               ) le ON le.photo_code = p.photo_code
         WHERE p.segment = ? AND p.point_id = ?
         ORDER BY p.photo_code
        """,
        (segment, point_id),
    ).fetchall()
    pending: list[str] = []
    for r in rows:
        reviewed = (
            r["latest_action"] == "correct"
            and r["latest_label_after"] in DETERMINATE
        )
        if not reviewed:
            pending.append(str(r["photo_code"]))
    return pending


def reconcile_point(conn: sqlite3.Connection, segment: str, point_id: str,
                    version: int) -> dict[str, Any]:
    """按当前已写入状态重建单个点的名单行，返回该点最新队列状态。

    已存在的活跃名单行保留 ``round_start_version``（粘性）；
    点已全部复核则删除名单行与照片明细；首次进入名单时用 ``version``
    （触发本轮回流的已提交 data_version）起算。
    """
    pending = pending_photo_codes(conn, segment, point_id)
    existing = conn.execute(
        "SELECT round_start_version FROM review_queue "
        "WHERE segment = ? AND point_id = ?",
        (segment, point_id),
    ).fetchone()

    if pending:
        if existing is not None:
            start_version = int(existing["round_start_version"])
            conn.execute(
                """
                UPDATE review_queue
                   SET pending_count = ?, updated_at = datetime('now')
                 WHERE segment = ? AND point_id = ?
                """,
                (len(pending), segment, point_id),
            )
        else:
            start_version = int(version)
            conn.execute(
                """
                INSERT INTO review_queue
                    (segment, point_id, round_start_version, pending_count)
                VALUES (?, ?, ?, ?)
                """,
                (segment, point_id, start_version, len(pending)),
            )

        conn.execute(
            "DELETE FROM review_queue_photos WHERE segment = ? AND point_id = ?",
            (segment, point_id),
        )
        conn.executemany(
            "INSERT INTO review_queue_photos (segment, point_id, photo_code) "
            "VALUES (?, ?, ?)",
            [(segment, point_id, code) for code in pending],
        )
        in_queue = True
    else:
        conn.execute(
            "DELETE FROM review_queue_photos WHERE segment = ? AND point_id = ?",
            (segment, point_id),
        )
        conn.execute(
            "DELETE FROM review_queue WHERE segment = ? AND point_id = ?",
            (segment, point_id),
        )
        start_version = None
        in_queue = False

    return {
        "segment": segment,
        "point_id": point_id,
        "in_queue": in_queue,
        "round_start_version": start_version,
        "pending_photo_count": len(pending),
        "pending_photo_codes": pending,
    }


def reconcile_points(conn: sqlite3.Connection,
                    keys: Sequence[tuple[str, str]],
                    version: int) -> list[dict[str, Any]]:
    """批量重建多个点的名单（keys 会去重并按路段、点位排序）。"""
    unique_keys = sorted(set(keys))
    return [reconcile_point(conn, segment, point_id, version)
            for segment, point_id in unique_keys]


def ensure_legacy_backfill(conn: sqlite3.Connection) -> dict[str, Any]:
    """旧库一次性回填：按已有改标记录判定，待核点以当前版本起算。

    用 ``app_meta`` 标记保证只执行一次；重启后表与起始版号都已持久化，
    本函数直接返回，绝不重新起算。
    """
    marker = conn.execute(
        "SELECT value FROM app_meta WHERE key = ?", (BACKFILL_META_KEY,)
    ).fetchone()
    if marker is not None:
        return {"backfilled": False, "reason": "already_backfilled"}

    version = current_version(conn)
    keys = [
        (r["segment"], r["point_id"])
        for r in conn.execute(
            "SELECT DISTINCT segment, point_id FROM photos "
            "ORDER BY segment, point_id"
        ).fetchall()
    ]
    conn.execute("BEGIN IMMEDIATE")
    try:
        states = [
            reconcile_point(conn, segment, point_id, version)
            for segment, point_id in keys
        ]
        conn.execute(
            "INSERT INTO app_meta(key, value) VALUES (?, '1') "
            "ON CONFLICT(key) DO UPDATE SET value = '1'",
            (BACKFILL_META_KEY,),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    queued = [s for s in states if s["in_queue"]]
    return {
        "backfilled": True,
        "enabled_data_version": version,
        "points_considered": len(states),
        "points_queued": len(queued),
        "queue_points": queued,
    }


def read_queue_snapshot(
    conn: sqlite3.Connection, segment: str | None
) -> tuple[int, bool, list[dict[str, Any]]]:
    """在一个只读事务中读取同一份已提交名单快照。

    返回 ``(data_version, segment_exists, items)``；
    排序固定为 ``round_start_version 升序 -> point_id 升序 -> segment 升序``
    （按路段查询时最后一个 tiebreak 不影响结果，仅保证全路段查询确定）。
    """
    conn.execute("BEGIN")
    try:
        version = current_version(conn)
        segment_exists = True
        if segment:
            segment_exists = conn.execute(
                "SELECT 1 FROM point_summary WHERE segment = ? LIMIT 1",
                (segment,),
            ).fetchone() is not None

        if segment:
            qrows = conn.execute(
                """
                SELECT segment, point_id, round_start_version,
                       pending_count, updated_at
                  FROM review_queue
                 WHERE segment = ?
                 ORDER BY round_start_version ASC, point_id ASC, segment ASC
                """,
                (segment,),
            ).fetchall()
        else:
            qrows = conn.execute(
                """
                SELECT segment, point_id, round_start_version,
                       pending_count, updated_at
                  FROM review_queue
                 ORDER BY round_start_version ASC, point_id ASC, segment ASC
                """
            ).fetchall()

        child_rows = conn.execute(
            """
            SELECT segment, point_id, photo_code
              FROM review_queue_photos
             ORDER BY segment, point_id, photo_code
            """
        ).fetchall()
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    codes_by_point: dict[tuple[str, str], list[str]] = {}
    for r in child_rows:
        codes_by_point.setdefault((r["segment"], r["point_id"]), []).append(
            r["photo_code"]
        )

    items: list[dict[str, Any]] = []
    for r in qrows:
        codes = codes_by_point.get((r["segment"], r["point_id"]), [])
        items.append({
            "segment": r["segment"],
            "point_id": r["point_id"],
            "round_start_version": int(r["round_start_version"]),
            "pending_photo_count": int(r["pending_count"]),
            "pending_photo_codes": codes,
            "updated_at": r["updated_at"],
        })
    return version, segment_exists, items
