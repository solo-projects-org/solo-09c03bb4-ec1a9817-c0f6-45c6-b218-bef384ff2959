"""复盘统计：点级归并结果 -> 四项交叉误判矩阵 + 两种改标/换模顺序的差值分解。

口径（严格按需求）：
1. 同一巡检点多张照片只计一次，四个系列各自按 merge_point 归并。
2. 仅纳入“旧预测、新预测、初审标签、现行标签”四项归并结果均非未知
   （即都是 crack / no_crack）的点；四个交叉单元格共用这同一份纳入集合。
3. 误判数 = 预测与标签判定不一致的点数（crack <-> no_crack）。
   同时给出混淆拆分：false_crack（无裂缝被判有，虚警）与
   missed_crack（有裂缝被判无，漏判）。
4. 四个角点：
       E00 = 旧预测 vs 初审标签   （原始基线）
       E10 = 新预测 vs 初审标签   （先换模型）
       E01 = 旧预测 vs 现行标签   （先改标）
       E11 = 新预测 vs 现行标签   （最终状态）
   两种顺序的每步差值首尾相接，且两条路径总差值都等于 E11 - E00。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

from .labels import (
    CRACK,
    NO_CRACK,
    DETERMINATE,
    UNKNOWN,
    merge_point,
    zh,
)

MappingLike = Mapping[str, Any]

# point_summary 行中四个归并列 -> (展示名, 中文)
SERIES_COLUMNS = (
    ("old_merged", "old_prediction", "旧版预测"),
    ("new_merged", "new_prediction", "新版预测"),
    ("initial_merged", "initial_label", "初审标签"),
    ("current_merged", "current_label", "现行标签"),
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def point_is_eligible(row: MappingLike) -> bool:
    return all(row[col] in DETERMINATE for col, _, _ in SERIES_COLUMNS)


def unknown_series(row: MappingLike) -> list[dict[str, str]]:
    """返回该点哪些系列归并为未知。"""
    out = []
    for col, key, name in SERIES_COLUMNS:
        if row[col] == UNKNOWN or row[col] not in DETERMINATE:
            out.append({"key": key, "name": name, "merged": UNKNOWN})
    return out


def _confusion_cell(eligible: Sequence[MappingLike], pred_col: str, label_col: str) -> dict[str, Any]:
    cc = cn = nc = nn = 0  # pred/label 顺序：crack/no_crack
    for r in eligible:
        p, l = r[pred_col], r[label_col]
        if p == CRACK and l == CRACK:
            cc += 1
        elif p == CRACK and l == NO_CRACK:
            cn += 1
        elif p == NO_CRACK and l == CRACK:
            nc += 1
        else:  # p == NO_CRACK and l == NO_CRACK
            nn += 1
    total = len(eligible)
    misjudged = cn + nc
    correct = cc + nn
    return {
        "prediction_column": pred_col.replace("_merged", ""),
        "label_column": label_col.replace("_merged", ""),
        "included_points": total,
        "misjudged": misjudged,
        "correct": correct,
        "accuracy": round(correct / total, 6) if total else None,
        # 裂缝语境下的两类错误，便于质检员区分“误报裂缝”与“漏判裂缝”
        "false_crack": cn,   # 标签无裂缝、预测有裂缝（误判为有）
        "missed_crack": nc,  # 标签有裂缝、预测无裂缝（漏判）
        "confusion": {
            "pred_crack_label_crack": cc,
            "pred_crack_label_no_crack": cn,
            "pred_no_crack_label_crack": nc,
            "pred_no_crack_label_no_crack": nn,
        },
    }


def _step(step: int, phase: str, path: str, cell: str, errors: int, delta: int,
          driver: str | None = None) -> dict[str, Any]:
    d: dict[str, Any] = {
        "step": step,
        "phase": phase,
        "path": path,
        "cell": cell,
        "misjudged": errors,
        "delta": delta,
    }
    if driver is not None:
        d["driver"] = driver  # model / labels
    return d


def build_statistics(rows: Sequence[MappingLike], *, segment: str | None = None,
                     data_version: int | None = None) -> dict[str, Any]:
    """根据 point_summary 的点级行计算一个路段（或全部路段）的复盘统计。"""
    rows = list(rows)
    total_points = len(rows)

    eligible = [r for r in rows if point_is_eligible(r)]
    included = len(eligible)
    excluded = total_points - included

    # 排除原因按系列计数（同一点可同时多个系列未知）
    unknown_counts = {key: 0 for _, key, _ in SERIES_COLUMNS}
    excluded_points: list[dict[str, Any]] = []
    for r in rows:
        us = unknown_series(r)
        if us:
            for u in us:
                unknown_counts[u["key"]] += 1
            excluded_points.append({
                "segment": r["segment"],
                "point_id": r["point_id"],
                "photo_count": r["photo_count"],
                "unknown_series": [u["key"] for u in us],
                "unknown_series_names": [u["name"] for u in us],
                "merged": {
                    "old_prediction": {"code": r["old_merged"], "label": zh(r["old_merged"])},
                    "new_prediction": {"code": r["new_merged"], "label": zh(r["new_merged"])},
                    "initial_label": {"code": r["initial_merged"], "label": zh(r["initial_merged"])},
                    "current_label": {"code": r["current_merged"], "label": zh(r["current_merged"])},
                },
            })

    matrix = {
        "old_vs_initial": _confusion_cell(eligible, "old_merged", "initial_merged"),
        "new_vs_initial": _confusion_cell(eligible, "new_merged", "initial_merged"),
        "old_vs_current": _confusion_cell(eligible, "old_merged", "current_merged"),
        "new_vs_current": _confusion_cell(eligible, "new_merged", "current_merged"),
    }

    e00 = matrix["old_vs_initial"]["misjudged"]  # 旧模型 + 初审标签（基线）
    e10 = matrix["new_vs_initial"]["misjudged"]   # 新模型 + 初审标签
    e01 = matrix["old_vs_current"]["misjudged"]   # 旧模型 + 现行标签
    e11 = matrix["new_vs_current"]["misjudged"]    # 新模型 + 现行标签（最终）

    total_delta = e11 - e00

    order_model_first = [
        _step(0, "baseline", "旧版预测 + 初审标签", "old_vs_initial", e00, 0),
        _step(1, "switch_model_first", "新版预测 + 初审标签",
              "new_vs_initial", e10, e10 - e00, driver="model"),
        _step(2, "then_change_labels", "新版预测 + 现行标签",
              "new_vs_current", e11, e11 - e10, driver="labels"),
    ]
    order_label_first = [
        _step(0, "baseline", "旧版预测 + 初审标签", "old_vs_initial", e00, 0),
        _step(1, "change_labels_first", "旧版预测 + 现行标签",
              "old_vs_current", e01, e01 - e00, driver="labels"),
        _step(2, "then_switch_model", "新版预测 + 现行标签",
              "new_vs_current", e11, e11 - e01, driver="model"),
    ]

    model_on_initial = e10 - e00
    model_on_current = e11 - e01
    label_on_old = e01 - e00
    label_on_new = e11 - e10
    model_avg = (model_on_initial + model_on_current) / 2
    label_avg = (label_on_old + label_on_new) / 2

    # 恒等校验：两条路径的步差之和必须等于总差值；平均归因之和也必须等于总差值
    assert (order_model_first[1]["delta"] + order_model_first[2]["delta"]) == total_delta
    assert (order_label_first[1]["delta"] + order_label_first[2]["delta"]) == total_delta
    assert abs((model_avg + label_avg) - total_delta) < 1e-9

    return {
        "segment": segment,
        "data_version": data_version,
        "generated_at": _now_iso(),
        "computed_from": "point_summary",
        "read_tables": ["point_summary", "app_meta"],
        "merge_rule": "同一点多张照片：任一报有裂缝即“有裂缝”；张张报无裂缝才“无裂缝”；其余为未知",
        "eligible_rule": "旧预测/新预测/初审标签/现行标签四项归并均为有裂缝或无裂缝的点才纳入",
        "point_counts": {
            "total": total_points,
            "included": included,
            "excluded": excluded,
        },
        "exclusion_breakdown": {
            "unknown_counts": unknown_counts,
            "points": excluded_points,
        },
        "error_matrix": matrix,
        "decomposition": {
            "baseline": {"cell": "old_vs_initial", "misjudged": e00},
            "final": {"cell": "new_vs_current", "misjudged": e11},
            "total_delta": total_delta,
            "order_model_first": order_model_first,
            "order_label_first": order_label_first,
            "attribution": {
                "model_effect_with_initial_labels": model_on_initial,
                "model_effect_with_current_labels": model_on_current,
                "label_effect_with_old_model": label_on_old,
                "label_effect_with_new_model": label_on_new,
                "model_effect_average": model_avg,
                "label_effect_average": label_avg,
                "interpretation": (
                    "两种顺序给出路径相关的分步差值；model_effect_average / "
                    "label_effect_average 是对两种顺序取平均的归因（Shapley 式），"
                    "二者之和恒等于 total_delta"
                ),
            },
        },
    }


def build_point_details(rows: Sequence[MappingLike], *, segment: str | None = None) -> list[dict[str, Any]]:
    """点位级明细：每个点的四项归并、是否纳入及四个交叉是否误判。"""
    out: list[dict[str, Any]] = []
    for r in rows:
        eligible = point_is_eligible(r)
        item = {
            "segment": r["segment"],
            "point_id": r["point_id"],
            "photo_count": r["photo_count"],
            "rev": r["rev"] if "rev" in r.keys() else None,
            "updated_at": r["updated_at"] if "updated_at" in r.keys() else None,
            "eligible": eligible,
            "unknown_series": [u["key"] for u in unknown_series(r)],
            "merged": {},
            "cross_mismatch": {},
        }
        for col, key, name in SERIES_COLUMNS:
            item["merged"][key] = {"code": r[col], "label": zh(r[col])}
        if eligible:
            item["cross_mismatch"] = {
                "old_vs_initial": r["old_merged"] != r["initial_merged"],
                "new_vs_initial": r["new_merged"] != r["initial_merged"],
                "old_vs_current": r["old_merged"] != r["current_merged"],
                "new_vs_current": r["new_merged"] != r["current_merged"],
            }
        else:
            item["cross_mismatch"] = None
        out.append(item)
    return out


def summarize_segments(rows: Iterable[MappingLike]) -> list[dict[str, Any]]:
    """路段清单摘要。"""
    groups: dict[str, list[MappingLike]] = {}
    for r in rows:
        groups.setdefault(r["segment"], []).append(r)
    result = []
    for segment in sorted(groups):
        seg_rows = groups[segment]
        stats = build_statistics(seg_rows, segment=segment)
        result.append({
            "segment": segment,
            "point_count": stats["point_counts"]["total"],
            "included_points": stats["point_counts"]["included"],
            "excluded_points": stats["point_counts"]["excluded"],
            "photo_count": sum(int(r["photo_count"]) for r in seg_rows),
            "error_counts": {
                k: v["misjudged"] for k, v in stats["error_matrix"].items()
            },
            "total_delta": stats["decomposition"]["total_delta"],
        })
    return result


# 供测试直接验证归并函数（re-export）
__all__ = [
    "merge_point",
    "build_statistics",
    "build_point_details",
    "summarize_segments",
    "point_is_eligible",
]
