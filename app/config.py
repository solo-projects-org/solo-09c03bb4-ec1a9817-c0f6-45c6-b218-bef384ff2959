"""运行配置：数据库路径可用环境变量 DB_PATH 覆盖（Docker 中挂到 /data）。"""

from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DB_PATH = os.environ.get("DB_PATH", str(PROJECT_ROOT / "data" / "review.db"))

API_TITLE = "裂缝巡检复盘接口"
API_VERSION = "1.0.0"
