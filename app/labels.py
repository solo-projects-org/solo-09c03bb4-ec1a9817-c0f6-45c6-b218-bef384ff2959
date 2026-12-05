"""裂缝巡检复盘：领域常量、取值归一化与按点归并规则。

取值（预测与标签共用同一套三值枚举）：
- crack    有裂缝
- no_crack 无裂缝
- missing  缺报（模型未报 / 标签缺失）

按点归并（同一巡检点的多张照片只计一次）：
- 任一张报/标为 crack        -> crack（有）
- 张张都是 no_crack          -> no_crack（无）
- 其余（含 missing 混合）     -> unknown（未知）
"""

from __future__ import annotations

from typing import Iterable

CRACK = "crack"
NO_CRACK = "no_crack"
MISSING = "missing"
UNKNOWN = "unknown"

# 参与交叉计算的“四项均非未知”只可能是这两个确定值
DETERMINATE = (CRACK, NO_CRACK)

LABEL_ZH = {
    CRACK: "有裂缝",
    NO_CRACK: "无裂缝",
    MISSING: "缺报",
    UNKNOWN: "未知",
}

# 允许在导入 / 改标请求里直接写中文或常见英文别名，统一落成规范码
_NORMALIZE_MAP = {
    # 有裂缝
    "有裂缝": CRACK,
    "有": CRACK,
    "裂缝": CRACK,
    "crack": CRACK,
    "cracks": CRACK,
    "yes": CRACK,
    "y": CRACK,
    "1": CRACK,
    "true": CRACK,
    # 无裂缝
    "无裂缝": NO_CRACK,
    "无": NO_CRACK,
    "没裂缝": NO_CRACK,
    "no_crack": NO_CRACK,
    "no-crack": NO_CRACK,
    "nocrack": NO_CRACK,
    "no crack": NO_CRACK,
    "no": NO_CRACK,
    "n": NO_CRACK,
    "0": NO_CRACK,
    "false": NO_CRACK,
    # 缺报
    "缺报": MISSING,
    "未报": MISSING,
    "漏报": MISSING,
    "缺失": MISSING,
    "missing": MISSING,
    "miss": MISSING,
    "absent": MISSING,
    "na": MISSING,
    "n/a": MISSING,
    "none": MISSING,
    "null": MISSING,
}

VALID_VALUES = (CRACK, NO_CRACK, MISSING)


class LabelValueError(ValueError):
    """提交的预测/标签取值不在允许枚举内。"""


def normalize_label(value: object, field: str = "label") -> str:
    """把中文/英文/别名归一化为 crack|no_crack|missing。"""
    if value is None:
        raise LabelValueError(f"{field} 不能为空；允许：有裂缝 / 无裂缝 / 缺报")
    if not isinstance(value, str):
        value = str(value)
    key = value.strip().lower()
    if key in _NORMALIZE_MAP:
        return _NORMALIZE_MAP[key]
    # 中文原值可能未做 lower 影响（中文无大小写），再按原样查一次
    raw = value.strip()
    if raw in _NORMALIZE_MAP:
        return _NORMALIZE_MAP[raw]
    allowed = "、".join(LABEL_ZH[v] for v in VALID_VALUES)
    raise LabelValueError(
        f"{field} 的取值 {value!r} 无效；只允许 {allowed}（或英文 "
        f"crack / no_crack / missing）"
    )


def merge_point(values: Iterable[str]) -> str:
    """同一巡检点下多张照片的单系列归并，返回 crack/no_crack/unknown。"""
    vals = list(values)
    if CRACK in vals:
        # 有一张报有裂缝就算有（即使其它照片是缺报）
        return CRACK
    if vals and all(v == NO_CRACK for v in vals):
        # 张张报无才算无
        return NO_CRACK
    # 没有裂缝、但存在缺报/混合，或整组为空：其余算未知
    return UNKNOWN


def zh(code: str) -> str:
    return LABEL_ZH.get(code, code)
