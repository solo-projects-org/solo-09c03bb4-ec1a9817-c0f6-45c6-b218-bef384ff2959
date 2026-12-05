"""Pydantic 请求模型。标签取值在服务层做中英文归一化，故这里先按字符串接收。"""

from __future__ import annotations

from pydantic import BaseModel, Field


class PhotoIn(BaseModel):
    photo_code: str = Field(min_length=1, max_length=64, description="照片编号")
    segment: str = Field(min_length=1, max_length=128, description="路段")
    point_id: str = Field(min_length=1, max_length=128, description="巡检点位")
    old_pred: str = Field(min_length=1, max_length=32,
                          description="旧版预测：有裂缝/无裂缝/缺报（或 crack/no_crack/missing）")
    new_pred: str = Field(min_length=1, max_length=32, description="新版预测，取值同上")
    initial_label: str = Field(min_length=1, max_length=32, description="初审标签，取值同上")


class ImportRequest(BaseModel):
    batch_name: str = Field(default="导入批次", max_length=128)
    photos: list[PhotoIn] = Field(min_length=1)


class LabelItemIn(BaseModel):
    photo_code: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=32,
                       description="更正后的现行标签：有裂缝/无裂缝/缺报")


class CorrectRequest(BaseModel):
    # 方式一：逐照片指定标签
    items: list[LabelItemIn] | None = None
    # 方式二：对一批照片统一更正为同一标签
    photo_codes: list[str] | None = None
    label: str | None = None
    note: str | None = Field(default=None, max_length=500)


class WithdrawRequest(BaseModel):
    photo_codes: list[str] = Field(min_length=1, description="要撤回更正的照片编号")
    note: str | None = Field(default=None, max_length=500)
