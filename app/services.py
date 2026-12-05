"""业务服务层：所有写操作都是单事务，失败回滚；点级快照增量维护。"""

from __future__ import annotations

import uuid
from typing import Any, Sequence

from .analytics import build_point_details, build_statistics, summarize_segments
from .labels import LABEL_ZH, LabelValueError, merge_point, normalize_label, zh


class ServiceError(Exception):
    def __init__(self, status_code: int, message: str, details: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.details = details


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _label_obj(code: str | None) -> dict[str, str] | None:
    if code is None:
        return None
    return {"code": code, "label": zh(code)}


def _bump_version(conn) -> int:
    conn.execute(
        "UPDATE app_meta SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT) "
        "WHERE key = 'data_version'"
    )
    row = conn.execute("SELECT value FROM app_meta WHERE key = 'data_version'").fetchone()
    return int(row["value"]) if row else 0


def _get_version(conn) -> int:
    row = conn.execute("SELECT value FROM app_meta WHERE key = 'data_version'").fetchone()
    return int(row["value"]) if row else 0


def _merge_column(conn, segment: str, point_id: str, column: str) -> str:
    # column 只允许来自下面的白名单，杜绝 SQL 拼接风险
    allowed = {"old_pred", "new_pred", "initial_label", "current_label"}
    if column not in allowed:  # pragma: no cover - 防御
        raise ValueError(f"非法归并列 {column}")
    rows = conn.execute(
        f"SELECT {column} AS v FROM photos WHERE segment = ? AND point_id = ?",
        (segment, point_id),
    ).fetchall()
    return merge_point(r["v"] for r in rows)


def _upsert_point_all(conn, segment: str, point_id: str) -> dict[str, Any]:
    """导入后重算一个点的全部四个归并项并写入 point_summary。"""
    count_row = conn.execute(
        "SELECT COUNT(*) AS c FROM photos WHERE segment = ? AND point_id = ?",
        (segment, point_id),
    ).fetchone()
    photo_count = int(count_row["c"])
    old_m = _merge_column(conn, segment, point_id, "old_pred")
    new_m = _merge_column(conn, segment, point_id, "new_pred")
    init_m = _merge_column(conn, segment, point_id, "initial_label")
    curr_m = _merge_column(conn, segment, point_id, "current_label")
    conn.execute(
        """
        INSERT INTO point_summary
            (segment, point_id, photo_count, old_merged, new_merged,
             initial_merged, current_merged, rev)
        VALUES (?, ?, ?, ?, ?, ?, ?, 1)
        ON CONFLICT(segment, point_id) DO UPDATE SET
            photo_count    = excluded.photo_count,
            old_merged     = excluded.old_merged,
            new_merged     = excluded.new_merged,
            initial_merged = excluded.initial_merged,
            current_merged = excluded.current_merged,
            rev            = point_summary.rev + 1,
            updated_at     = datetime('now')
        """,
        (segment, point_id, photo_count, old_m, new_m, init_m, curr_m),
    )
    row = conn.execute(
        "SELECT rev FROM point_summary WHERE segment = ? AND point_id = ?",
        (segment, point_id),
    ).fetchone()
    return {
        "segment": segment,
        "point_id": point_id,
        "photo_count": photo_count,
        "old_prediction": _label_obj(old_m),
        "new_prediction": _label_obj(new_m),
        "initial_label": _label_obj(init_m),
        "current_label": _label_obj(curr_m),
        "rev": int(row["rev"]),
        "recomputed_series": ["old_prediction", "new_prediction",
                              "initial_label", "current_label"],
    }


def _recompute_current_only(conn, segment: str, point_id: str) -> dict[str, Any]:
    """改标后只重算受影响点的“现行标签”归并，不碰其它点、不碰其它三列。"""
    curr_m = _merge_column(conn, segment, point_id, "current_label")
    cur = conn.execute(
        """
        UPDATE point_summary
           SET current_merged = ?, rev = rev + 1, updated_at = datetime('now')
         WHERE segment = ? AND point_id = ?
        """,
        (curr_m, segment, point_id),
    )
    if cur.rowcount == 0:
        # 防御：理论上导入时已建快照
        return _upsert_point_all(conn, segment, point_id)
    row = conn.execute(
        "SELECT rev, photo_count FROM point_summary WHERE segment = ? AND point_id = ?",
        (segment, point_id),
    ).fetchone()
    return {
        "segment": segment,
        "point_id": point_id,
        "photo_count": int(row["photo_count"]),
        "current_label": _label_obj(curr_m),
        "rev": int(row["rev"]),
        "recomputed_series": ["current_label"],
    }


# ---------------------------------------------------------------------------
# 导入
# ---------------------------------------------------------------------------

def import_photos(conn, payload: dict[str, Any]) -> dict[str, Any]:
    batch_name = (str(payload.get("batch_name") or "导入批次")).strip() or "导入批次"
    raw_photos: Sequence[dict[str, Any]] = payload.get("photos") or []

    prepared: list[tuple[str, str, str, str, str, str, str]] = []
    seen_codes: set[str] = set()
    errors: list[dict[str, Any]] = []

    for i, p in enumerate(raw_photos):
        code = str(p.get("photo_code") or "").strip()
        segment = str(p.get("segment") or "").strip()
        point_id = str(p.get("point_id") or "").strip()
        location = {"index": i, "photo_code": code or None}
        if not code:
            errors.append({**location, "message": "photo_code（编号）不能为空"})
        if not segment:
            errors.append({**location, "message": "segment（路段）不能为空"})
        if not point_id:
            errors.append({**location, "message": "point_id（点位）不能为空"})
        try:
            old_pred = normalize_label(p.get("old_pred"), f"photos[{i}].old_pred")
            new_pred = normalize_label(p.get("new_pred"), f"photos[{i}].new_pred")
            initial_label = normalize_label(
                p.get("initial_label"), f"photos[{i}].initial_label"
            )
        except LabelValueError as e:
            errors.append({**location, "message": str(e)})
            continue
        if code and code in seen_codes:
            errors.append({**location, "message": f"批次内照片编号重复：{code}"})
        if code:
            seen_codes.add(code)
        if code and segment and point_id and not any(
            e.get("index") == i for e in errors
        ):
            prepared.append(
                (code, segment, point_id, old_pred, new_pred, initial_label, initial_label)
            )

    if errors:
        raise ServiceError(
            400, "导入数据校验失败：整批未写入，数据库保持照旧",
            details={"errors": errors},
        )
    if not prepared:  # pragma: no cover - Pydantic min_length 已挡
        raise ServiceError(400, "没有可导入的照片")

    codes = [p[0] for p in prepared]
    placeholders = ",".join("?" * len(codes))

    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = [
            r["photo_code"]
            for r in conn.execute(
                f"SELECT photo_code FROM photos WHERE photo_code IN ({placeholders})",
                codes,
            ).fetchall()
        ]
        if existing:
            raise ServiceError(
                409, "部分照片编号已存在：整批导入被拒绝，数据库保持照旧",
                details={"existing_photo_codes": sorted(existing)},
            )

        cur = conn.execute(
            "INSERT INTO batches(name, photo_count) VALUES (?, ?)",
            (batch_name, len(prepared)),
        )
        batch_id = int(cur.lastrowid)
        # prepared 元组顺序：(photo_code, segment, point_id,
        #                     old_pred, new_pred, initial_label, current_label)
        conn.executemany(
            """
            INSERT INTO photos
                (photo_code, batch_id, segment, point_id,
                 old_pred, new_pred, initial_label, current_label)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [(p[0], batch_id, p[1], p[2], p[3], p[4], p[5], p[6])
             for p in prepared],
        )

        affected_points = sorted({(p[1], p[2]) for p in prepared})
        recomputed = [
            _upsert_point_all(conn, segment, point_id)
            for segment, point_id in affected_points
        ]
        version = _bump_version(conn)
        conn.execute("COMMIT")
    except ServiceError:
        conn.execute("ROLLBACK")
        raise
    except Exception as e:  # noqa: BLE001 - 任何失败都回滚并对外报告
        conn.execute("ROLLBACK")
        raise ServiceError(500, f"导入失败，事务已回滚：{e}") from e

    return {
        "batch_id": batch_id,
        "batch_name": batch_name,
        "photos_inserted": len(prepared),
        "points_upserted": len(affected_points),
        "segments": sorted({s for s, _ in affected_points}),
        "affected_points": [
            {"segment": s, "point_id": pid} for s, pid in affected_points
        ],
        "point_summary": recomputed,
        "data_version": version,
    }


# ---------------------------------------------------------------------------
# 成批更正 / 撤回
# ---------------------------------------------------------------------------

def _prepare_label_items(items: Sequence[dict[str, Any]]) -> list[tuple[str, str]]:
    if not items:
        raise ServiceError(400, "更正条目不能为空")
    prepared: list[tuple[str, str]] = []
    seen: set[str] = set()
    errors: list[dict[str, Any]] = []
    for i, it in enumerate(items):
        code = str(it.get("photo_code") or "").strip()
        try:
            label = normalize_label(it.get("label"), f"items[{i}].label")
        except LabelValueError as e:
            errors.append({"index": i, "photo_code": code or None, "message": str(e)})
            continue
        if not code:
            errors.append({"index": i, "message": "photo_code 不能为空"})
            continue
        if code in seen:
            errors.append({"index": i, "photo_code": code,
                           "message": "同一批更正中照片编号重复"})
            continue
        seen.add(code)
        prepared.append((code, label))
    if errors:
        raise ServiceError(
            400, "更正请求校验失败：整批未生效，标签与统计保持照旧",
            details={"errors": errors},
        )
    return prepared


def _apply_label_batch(conn, *, action: str, entries: Sequence[tuple[str, str | None]],
                       note: str | None) -> dict[str, Any]:
    """entries: [(photo_code, new_label or None)]；withdraw 时 new_label=None。"""
    codes = [c for c, _ in entries]
    placeholders = ",".join("?" * len(codes))
    edit_batch_id = ("EB-" if action == "correct" else "WB-") + uuid.uuid4().hex[:16]

    conn.execute("BEGIN IMMEDIATE")
    try:
        rows = conn.execute(
            f"""SELECT photo_code, segment, point_id, current_label, initial_label
                  FROM photos WHERE photo_code IN ({placeholders})""",
            codes,
        ).fetchall()
        found = {r["photo_code"]: r for r in rows}
        missing = [c for c in codes if c not in found]
        if missing:
            raise ServiceError(
                400,
                f"部分照片编号不存在，整批{('更正' if action == 'correct' else '撤回')}未生效："
                "标签与统计保持照旧",
                details={"missing_photo_codes": missing},
            )

        conn.execute(
            "INSERT INTO label_edit_batches(edit_batch_id, action, note, item_count) "
            "VALUES (?, ?, ?, ?)",
            (edit_batch_id, action, note, len(entries)),
        )

        changes: list[dict[str, Any]] = []
        affected: dict[tuple[str, str], None] = {}
        for code, new_label in entries:
            r = found[code]
            before = r["current_label"]
            if action == "correct":
                after = new_label  # 已归一化的三值之一
            else:
                # 撤回 = 撤销该照片上的更正，现行标签恢复为导入时的初审标签
                after = r["initial_label"]
            conn.execute(
                "UPDATE photos SET current_label = ? WHERE photo_code = ?",
                (after, code),
            )
            conn.execute(
                """INSERT INTO label_edits
                       (edit_batch_id, photo_code, action, new_label,
                        label_before, label_after)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (edit_batch_id, code, action,
                 new_label if action == "correct" else None, before, after),
            )
            changes.append({
                "photo_code": code,
                "before": _label_obj(before),
                "after": _label_obj(after),
                "changed": before != after,
            })
            affected[(r["segment"], r["point_id"])] = None

        recomputed = [
            _recompute_current_only(conn, segment, point_id)
            for segment, point_id in sorted(affected)
        ]
        version = _bump_version(conn)
        conn.execute("COMMIT")
    except ServiceError:
        conn.execute("ROLLBACK")
        raise
    except Exception as e:  # noqa: BLE001
        conn.execute("ROLLBACK")
        raise ServiceError(
            500, f"批次{action}失败，事务已回滚，标签与统计保持照旧：{e}"
        ) from e

    return {
        "edit_batch_id": edit_batch_id,
        "action": action,
        "note": note,
        "applied": len(entries),
        "changed_count": sum(1 for c in changes if c["changed"]),
        "changes": changes,
        "recomputed_points": recomputed,
        "affected_point_count": len(recomputed),
        "data_version": version,
    }


def correct_labels(conn, items: Sequence[dict[str, Any]], note: str | None = None) -> dict[str, Any]:
    prepared = _prepare_label_items(items)
    return _apply_label_batch(
        conn, action="correct",
        entries=[(code, label) for code, label in prepared], note=note,
    )


def withdraw_labels(conn, photo_codes: Sequence[str], note: str | None = None) -> dict[str, Any]:
    codes: list[str] = []
    seen: set[str] = set()
    errors: list[dict[str, Any]] = []
    for i, raw in enumerate(photo_codes or []):
        code = str(raw or "").strip()
        if not code:
            errors.append({"index": i, "message": "photo_code 不能为空"})
        elif code in seen:
            errors.append({"index": i, "photo_code": code,
                           "message": "同一批撤回中照片编号重复"})
        else:
            seen.add(code)
            codes.append(code)
    if errors:
        raise ServiceError(
            400, "撤回请求校验失败：整批未生效，标签与统计保持照旧",
            details={"errors": errors},
        )
    if not codes:
        raise ServiceError(400, "photo_codes 不能为空")
    return _apply_label_batch(
        conn, action="withdraw", entries=[(c, None) for c in codes], note=note
    )


# ---------------------------------------------------------------------------
# 查询（只读 point_summary 快照，不扫 photos 明细）
# ---------------------------------------------------------------------------

def _read_point_rows(conn, segment: str | None):
    conn.execute("BEGIN")
    try:
        if segment:
            rows = conn.execute(
                """SELECT segment, point_id, photo_count,
                          old_merged, new_merged, initial_merged, current_merged,
                          rev, updated_at
                     FROM point_summary WHERE segment = ?
                    ORDER BY point_id""",
                (segment,),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT segment, point_id, photo_count,
                          old_merged, new_merged, initial_merged, current_merged,
                          rev, updated_at
                     FROM point_summary
                    ORDER BY segment, point_id"""
            ).fetchall()
        version = _get_version(conn)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return rows, version


def get_statistics(conn, segment: str | None = None) -> dict[str, Any]:
    rows, version = _read_point_rows(conn, segment)
    if segment and not rows:
        raise ServiceError(404, f"路段 {segment!r} 没有已提交的点位数据")
    result = build_statistics([dict(r) for r in rows], segment=segment,
                              data_version=version)
    if segment is None:
        result["segment_breakdown"] = summarize_segments([dict(r) for r in rows])
    else:
        result["segment_breakdown"] = None
    return result


def get_points(conn, segment: str | None = None,
               eligible_only: bool = False) -> dict[str, Any]:
    rows, version = _read_point_rows(conn, segment)
    details = build_point_details([dict(r) for r in rows], segment=segment)
    if eligible_only:
        details = [d for d in details if d["eligible"]]
    return {"segment": segment, "data_version": version,
            "count": len(details), "points": details}


def list_segments(conn) -> dict[str, Any]:
    rows, version = _read_point_rows(conn, None)
    return {"data_version": version, "segments": summarize_segments(
        [dict(r) for r in rows])}


def get_meta(conn) -> dict[str, Any]:
    conn.execute("BEGIN")
    try:
        counts = conn.execute(
            """SELECT
                 (SELECT COUNT(*) FROM photos)            AS photo_count,
                 (SELECT COUNT(*) FROM batches)          AS batch_count,
                 (SELECT COUNT(*) FROM point_summary)    AS point_count,
                 (SELECT COUNT(DISTINCT segment) FROM point_summary) AS segment_count,
                 (SELECT COUNT(*) FROM label_edit_batches) AS edit_batch_count,
                 (SELECT COUNT(*) FROM label_edits)      AS edit_count"""
        ).fetchone()
        version = _get_version(conn)
        batches = [dict(r) for r in conn.execute(
            "SELECT id, name, photo_count, created_at FROM batches ORDER BY id"
        ).fetchall()]
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {
        "data_version": version,
        "photo_count": counts["photo_count"],
        "batch_count": counts["batch_count"],
        "point_count": counts["point_count"],
        "segment_count": counts["segment_count"],
        "edit_batch_count": counts["edit_batch_count"],
        "edit_count": counts["edit_count"],
        "label_values": {code: LABEL_ZH[code] for code in
                         ("crack", "no_crack", "missing", "unknown")},
        "batches": batches,
    }


def list_edits(conn, photo_code: str | None, limit: int) -> dict[str, Any]:
    conn.execute("BEGIN")
    try:
        if photo_code:
            rows = conn.execute(
                """SELECT e.id, e.edit_batch_id, e.photo_code, e.action,
                          e.new_label, e.label_before, e.label_after,
                          e.created_at, b.note
                     FROM label_edits e
                     JOIN label_edit_batches b ON b.edit_batch_id = e.edit_batch_id
                    WHERE e.photo_code = ?
                    ORDER BY e.id DESC LIMIT ?""",
                (photo_code, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT e.id, e.edit_batch_id, e.photo_code, e.action,
                          e.new_label, e.label_before, e.label_after,
                          e.created_at, b.note
                     FROM label_edits e
                     JOIN label_edit_batches b ON b.edit_batch_id = e.edit_batch_id
                    ORDER BY e.id DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    edits = []
    for r in rows:
        d = dict(r)
        d["new_label_zh"] = zh(d["new_label"]) if d["new_label"] else None
        d["label_before_zh"] = zh(d["label_before"])
        d["label_after_zh"] = zh(d["label_after"])
        edits.append(d)
    return {"photo_code": photo_code, "count": len(edits), "edits": edits}


def reset_all(conn) -> dict[str, Any]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        for table in ("label_edits", "label_edit_batches",
                      "point_summary", "photos", "batches"):
            conn.execute(f"DELETE FROM {table}")
        conn.execute(
            "UPDATE app_meta SET value = '0' WHERE key = 'data_version'"
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {"reset": True, "data_version": 0}
