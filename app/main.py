"""裂缝巡检复盘 FastAPI 应用。

启动：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
或：
    docker compose up --build
"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from . import review_queue, services
from .config import API_TITLE, API_VERSION
from .db import connect, get_db, init_db
from .schemas import CorrectRequest, ImportRequest, WithdrawRequest


@asynccontextmanager
async def lifespan(app: FastAPI):
    conn = connect()
    try:
        init_db(conn)
        # 旧库升级：按已有改标记录一次性回填待复核名单，待核点以当前版本起算；
        # 标记持久化，重启不重置、不重新起算。
        review_queue.ensure_legacy_backfill(conn)
    finally:
        conn.close()
    yield


app = FastAPI(
    title=API_TITLE,
    version=API_VERSION,
    description=(
        "导入照片批次（编号/路段/点位/新旧两版预测/初审标签）到 SQLite；"
        "按点归并后，对“四项均非未知”的点交叉计算两版预测对两套标签的误判数，"
        "并给出先换模型 / 先改标两种顺序的分步差值。"
    ),
    lifespan=lifespan,
)

# 本地复盘工具，允许任意来源的页面/脚本调用
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(services.ServiceError)
async def service_error_handler(request, exc: services.ServiceError):
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.message, "status_code": exc.status_code,
                 "details": exc.details},
    )


@app.get("/", tags=["meta"])
def root():
    return {
        "service": API_TITLE,
        "version": API_VERSION,
        "docs": "/docs",
        "openapi": "/openapi.json",
        "endpoints": [
            "GET  /health",
            "GET  /api/meta",
            "GET  /api/segments",
            "POST /api/import",
            "POST /api/labels/correct",
            "POST /api/labels/withdraw",
            "GET  /api/labels/edits",
            "GET  /api/review/statistics?segment=...",
            "GET  /api/review/points?segment=...",
            "GET  /api/review/queue?segment=...",
            "POST /api/admin/reset",
        ],
    }


@app.get("/health", tags=["meta"])
def health():
    conn = connect()
    try:
        conn.execute("SELECT 1").fetchone()
    finally:
        conn.close()
    return {"status": "ok", "service": API_TITLE, "version": API_VERSION}


@app.get("/api/meta", tags=["data"])
def meta(conn=Depends(get_db)):
    """已提交数据集的规模与 data_version（每次成功写入 +1，失败不变）。"""
    return services.get_meta(conn)


@app.get("/api/segments", tags=["review"])
def segments(conn=Depends(get_db)):
    """路段清单：照片数、点数、纳入/排除点与四个误判数。"""
    return services.list_segments(conn)


@app.post("/api/import", tags=["data"])
def import_batch(req: ImportRequest, conn=Depends(get_db)):
    """导入一批照片。整批校验、整批事务：任何编号重复/取值非法都不写入。"""
    return services.import_photos(conn, req.model_dump())


@app.post("/api/labels/correct", tags=["labels"])
def correct_labels(req: CorrectRequest, conn=Depends(get_db)):
    """按照片号成批更正现行标签。

    两种请求形式任选其一：
    1. {"items":[{"photo_code":"P001","label":"有裂缝"}, ...], "note":"..."}
    2. {"photo_codes":["P001","P002"], "label":"无裂缝", "note":"..."}
    失败（编号不存在/取值非法/批次内重复）时整批回滚，标签与统计照旧。
    """
    if req.items:
        items = [{"photo_code": i.photo_code, "label": i.label} for i in req.items]
    elif req.photo_codes is not None and req.label is not None:
        items = [{"photo_code": code, "label": req.label} for code in req.photo_codes]
    else:
        raise services.ServiceError(
            400,
            "请求需要 items=[{photo_code,label}]，或同时提供 photo_codes 与 label",
        )
    return services.correct_labels(conn, items, note=req.note)


@app.post("/api/labels/withdraw", tags=["labels"])
def withdraw_labels(req: WithdrawRequest, conn=Depends(get_db)):
    """按照片号成批撤回更正：这些照片的现行标签恢复为导入时的初审标签。

    （若要直接把某张照片置为“缺报”，请使用 /api/labels/correct 传 label=缺报。）
    """
    return services.withdraw_labels(conn, req.photo_codes, note=req.note)


@app.get("/api/labels/edits", tags=["labels"])
def label_edits(
    photo_code: str | None = Query(default=None, description="只看某张照片"),
    limit: int = Query(default=100, ge=1, le=1000),
    conn=Depends(get_db),
):
    return services.list_edits(conn, photo_code, limit)


@app.get("/api/review/statistics", tags=["review"])
def statistics(
    segment: str | None = Query(
        default=None, description="路段编号；省略则统计全部路段（并返回分段明细）"
    ),
    conn=Depends(get_db),
):
    """按路段复盘：纳入/排除点数、2×2 误判矩阵、两种顺序的分步差值与归因。"""
    return services.get_statistics(conn, segment)


@app.get("/api/review/points", tags=["review"])
def points(
    segment: str | None = Query(default=None),
    eligible_only: bool = Query(default=False, description="只返回四项均非未知的点"),
    conn=Depends(get_db),
):
    """点位级归并明细与四个交叉是否误判，供质检员下钻核对。"""
    return services.get_points(conn, segment, eligible_only=eligible_only)


@app.get("/api/review/queue", tags=["review"])
def review_queue_list(
    segment: str | None = Query(
        default=None,
        description="路段编号（按路段查待复核点）；省略则返回全部路段，"
                    "仍按本轮起始版号从早到晚、同版按点位号排",
    ),
    conn=Depends(get_db),
):
    """交班积压队列：仍有待复核照片的点。

    排序：``round_start_version`` 升序（本轮开始等待的数据版本，越早越优先），
    同版本按 ``point_id`` 升序。每项返回点位、起始版号与仍待复核的照片编号。
    照片复核口径：最近一次改标是更正且更正后标签为有裂缝/无裂缝
    （同值更正也算；初审、撤回、更正为缺报不算）。
    """
    return services.get_review_queue(conn, segment)


@app.post("/api/admin/reset", tags=["admin"])
def reset(conn=Depends(get_db)):
    """清空全部已提交数据（仅用于本地演示/自测重复跑）。"""
    return services.reset_all(conn)
