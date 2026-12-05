# 裂缝巡检复盘接口（FastAPI + SQLite + Docker Compose）

质检员要回答的问题：**裂缝误判数的变化，有多少来自“换模型”，有多少来自“改标”？**
本服务把一批照片的编号、路段、点位、新旧两版预测和初审标签导入 SQLite，
按巡检点归并后，在同一份“四项均非未知”的点集上交叉计算
`2 版预测 × 2 套标签 = 4 个误判数`，并给出**先换模型**与**先改标**两种顺序下
每一步的差值与平均归因。同一巡检点拍了多张照片，只计一次。

---

## 1. 统计口径（严格对应需求）

### 1.1 取值与按点归并

每张照片的 `old_pred` / `new_pred` / `initial_label` 以及改标后的 `current_label`
取值为三选一（接口同时接受中文与英文码）：

| 含义 | 规范码 | 可接受写法 |
|---|---|---|
| 有裂缝 | `crack` | `有裂缝` / `有` / `crack` / `yes` / `1` |
| 无裂缝 | `no_crack` | `无裂缝` / `无` / `no_crack` / `no` / `0` |
| 缺报 | `missing` | `缺报` / `未报` / `missing` / `n/a` |

四个系列（旧预测、新预测、初审标签、现行标签）**各自**按 `(路段, 点位)` 归并：

- 任一张照片为 `crack` → 点归并为 **有裂缝**（有一张报有就算有）；
- 所有照片均为 `no_crack` → 点归并为 **无裂缝**（张张报无才算无）；
- 其余情况（含 `缺报` 混合、全缺报）→ **未知 `unknown`**。

### 1.2 纳入集合与误判矩阵

按路段查询时，只保留**四项归并结果都不是未知**（即都是 `crack/no_crack`）的点；
四个交叉单元格共用这同一份纳入点集，因此路径差值严格首尾相接。

- 误判数 = 预测与标签判定不一致的点数（`crack ↔ no_crack`）。
- 响应同时给出混淆拆分：`false_crack`（标签无、预测有＝误报裂缝）与
  `missed_crack`（标签有、预测无＝漏判裂缝）。

四个角点：

| 记号 | 交叉 | 含义 |
|---|---|---|
| `E00` | `old_vs_initial` | 旧模型 × 初审标签（原始基线） |
| `E10` | `new_vs_initial` | 新模型 × 初审标签 |
| `E01` | `old_vs_current` | 旧模型 × 现行标签 |
| `E11` | `new_vs_current` | 新模型 × 现行标签（最终状态） |

### 1.3 两种顺序的分步差值

- **先换模型**：`E00 → E10`（换模型，差值 `E10-E00`）→ `E11`（改标，差值 `E11-E10`）
- **先改标**：`E00 → E01`（改标，差值 `E01-E00`）→ `E11`（换模型，差值 `E11-E01`）

两条路径的步差之和都等于总变化 `E11 - E00`。由于交互效应存在，两种顺序的
单步归因可能不同；响应额外给出对两种顺序取平均的归因（Shapley 式）：

```
换模型平均效应 = ((E10-E00) + (E11-E01)) / 2
改标平均效应   = ((E01-E00) + (E11-E10)) / 2
两者之和恒等于 E11 - E00
```

### 1.4 数据一致性与增量维护

- `photos` 存照片明细；`point_summary` 存每个点四个系列的归并快照（含 `rev`）。
- **统计查询只读 `point_summary` + `app_meta`，不重扫照片明细**
  （响应里 `computed_from="point_summary"`、`read_tables` 可核对）。
- 导入在一个事务内写明细并重建涉及点的快照；
  成批更正/撤回在**单个 `BEGIN IMMEDIATE` 事务**内完成校验、更新、审计与快照重算，
  任一步失败整体回滚——**标签和统计都照旧**，`data_version` 不推进。
- 改标只重算批次涉及的 `(路段, 点位)` 的 `current_merged`（`rev+1`），
  未涉及点位的快照与 `rev` 不变（E2E 有专门断言）。
- 每次统计请求在一个只读事务中读取快照与版本号，保证一次查询看到同一份已提交数据。

> 撤回语义：`POST /api/labels/withdraw` 表示**撤回更正**，把这些照片的现行标签
> 恢复为导入时的初审标签（审计表保留 `correct/withdraw` 历史）。
> 若要把某张照片直接置为“缺报”，用 `POST /api/labels/correct` 传 `"label":"缺报"`。

### 1.5 交班待复核队列（积压最久优先）

养护员交班时先处理**本轮等待最久**的待复核巡检点，新增
`GET /api/review/queue?segment=...`，返回每个仍有待核照片的点：
点位 `point_id`、**本轮起始版号** `round_start_version`、
**仍待复核的照片编号** `pending_photo_codes`。

**一张照片何时算“已复核”**（按 `label_edits` 中该照片 `id` 最大的最近一条改标记录判定）：

- 最近一次改标动作必须是 `correct`（更正）；
- 且该次更正后的标签 `label_after` 是 `crack`（有裂缝）或 `no_crack`（无裂缝）。

因此：

- **标签没变的更正也算**（例如初审就是“有裂缝”，复检又提交一次“有裂缝”，
  仍留下 correct 记录且结果确定 → 复核完成）；
- **初审不算**：导入只写 `photos`，不产生改标记录；
- **撤回不算**：`withdraw` 后最近一条是撤回记录，照片重新待核；
- **更正为“缺报”不算**：更正结果必须落到有/无裂缝。

**轮次（round）与起始版号的粘性**：

- 一个点只要**还有任意一张照片待核**，就一直沿用本轮的 `round_start_version`
  （本轮开始等待时已提交的全局 `data_version`）；期间待核照片集合变化
  （某张被复核掉、向同一点导入新照片、或某张被撤回重新待核）都**不改变起始版号**，
  该点不会因为待核照片换了而排到队尾；
- 该点**全部照片都复核**后，名单行删除；此后再出现待核照片
  （撤回、更正为缺报、或向该点导入新照片）才以**当时的 `data_version` 重新起算**；
- 排序固定为 `round_start_version ASC`（越早开始等待越靠前），
  同版本按 `point_id ASC`（文本点位号；演示数据用零填充编号保证字典序即数字序）。

**事务与旧库**：

- 名单是两张物化表 `review_queue`（点级轮次/起始版号/待核数）与
  `review_queue_photos`（待核照片编号），在导入/更正/撤回的**同一个写事务**内
  按整批提交后的状态重建涉及点；整批校验失败或事务回滚时名单与 `data_version` 都不动。
- 服务启动（lifespan）时对旧库做**一次性回填**：按已有 `label_edits` 判定，
  仍待核的点以**功能启用时的 `data_version`** 起算，并写
  `app_meta.review_queue_backfilled=1`；标记与名单都持久化在 SQLite，
  **重启不重置、不重新起算**。
- 队列查询在单个只读事务里只读本功能名单表 + `app_meta`
  （另读 `point_summary` 仅用于区分“路段不存在 → 404”与“路段存在但已全部复核 → 空名单”），
  **不扫 `photos` 明细与 `label_edits` 流水**（响应 `read_tables` 可核对）。
- `POST /api/admin/reset` 清库时一并清空两张名单表。

---

## 2. 用 Docker Compose 启动（推荐）

```bash
# 在仓库根目录 /workspace
docker compose up --build -d          # 构建并后台启动 api（端口 8000，SQLite 卷 review-data）
docker compose ps                      # 健康检查通过后 api 为 healthy
curl -s http://localhost:8000/health   # {"status":"ok",...}
```

然后任选一种方式试跑（请求文件见 `examples/`）：

```bash
# 方式 A：curl 序列（会导入样例、更正 4 张、撤回 1 张、打印全部统计，含失败示范）
bash examples/curl_demo.sh http://localhost:8000

# 方式 B：零依赖 Python 演示客户端（标准库，内含 41 条口径断言）
python3 examples/demo.py --base-url http://localhost:8000

# 方式 C：在 Compose 里跑一次性 demo-seed 容器（自动等 api 健康）
docker compose run --rm demo-seed
# 或：docker compose --profile demo up --build

# 方式 D：浏览器打开交互式文档
#   http://localhost:8000/docs
# 或用 VS Code / JetBrains 打开 examples/requests.http 逐段发送

# 方式 E：待复核积压顺序专题（专用数据 + 跨版本排序，纯 curl 序列）
bash examples/review_queue_demo.sh http://localhost:8000
# 跑完最后一次队列查询可见：Q02(v1) < Q03(v1) < Q04(v1) < Q05(v3) < Q01(v4)

# 方式 F：零依赖 Python 队列演示客户端（24 条断言，覆盖复核口径/粘性/重起算/失败不动名单）
python3 examples/queue_demo.py --base-url http://localhost:8000

# 方式 G：在 Compose 里跑一次性 queue-seed 容器（自动等 api 健康；会先 reset）
docker compose run --rm queue-seed
```

停止与清理：

```bash
docker compose down              # 停服务，保留数据卷
docker compose down -v           # 同时删除 SQLite 数据卷（恢复全新）
```

---

## 3. 本地直接运行（不用 Docker）

要求 Python 3.11+（代码用 `from __future__ import annotations`，3.10+ 即可）：

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export DB_PATH=./data/review.db   # 可不设，默认就是仓库 data/review.db
uvicorn app.main:app --host 0.0.0.0 --port 8000
# 另一个终端：
python3 examples/demo.py
```

---

## 4. API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 健康检查 |
| GET | `/` | 服务信息与端点清单 |
| GET | `/docs` | FastAPI 交互式文档（Swagger UI） |
| GET | `/api/meta` | 数据集规模、`data_version`、批次清单 |
| GET | `/api/segments` | 路段清单（照片/点数、纳入/排除、四格误判数、总差值） |
| POST | `/api/import` | 导入一批照片（整批校验、整批事务；编号重复→409） |
| POST | `/api/labels/correct` | 按照片号成批更正现行标签（两种 body 形式） |
| POST | `/api/labels/withdraw` | 按照片号成批撤回更正（恢复初审） |
| GET | `/api/labels/edits?photo_code=&limit=` | 改标审计历史 |
| GET | `/api/review/statistics?segment=...` | **核心复盘统计**；省略 `segment` 返回全部路段+分段明细 |
| GET | `/api/review/points?segment=...&eligible_only=false` | 点位级归并/纳入/交叉误判明细 |
| GET | `/api/review/queue?segment=...` | **交班待复核队列**：按本轮起始版号从早到晚、同版按点位号返回点位/起始版号/待核照片编号；省略 `segment` 返回全部路段 |
| POST | `/api/admin/reset` | 清空数据（含待复核名单；仅演示/自测重复跑用） |

### 4.1 导入

```bash
curl -X POST http://localhost:8000/api/import \
  -H 'Content-Type: application/json; charset=utf-8' \
  --data-binary @examples/sample_photos.json
```

请求体：

```json
{
  "batch_name": "裂缝复盘样例批次",
  "photos": [
    {"photo_code": "P001", "segment": "G108-K12-K18", "point_id": "A1",
     "old_pred": "有裂缝", "new_pred": "有裂缝", "initial_label": "有裂缝"}
  ]
}
```

### 4.2 成批更正（两种形式）

```bash
# 逐照片指定标签（标签可用中文）
curl -X POST http://localhost:8000/api/labels/correct \
  -H 'Content-Type: application/json; charset=utf-8' \
  -d '{"note":"复检更正","items":[
        {"photo_code":"P005","label":"无裂缝"},
        {"photo_code":"P006","label":"有裂缝"}]}'

# 一批照片统一改成同一标签（英文码亦可）
curl -X POST http://localhost:8000/api/labels/correct \
  -H 'Content-Type: application/json' \
  -d '{"photo_codes":["P001","P002"],"label":"no_crack"}'
```

响应含 `edit_batch_id`、每条 `before/after`、`recomputed_points`（只含被涉及点）
与推进后的 `data_version`。

### 4.3 撤回

```bash
curl -X POST http://localhost:8000/api/labels/withdraw \
  -H 'Content-Type: application/json' \
  -d '{"photo_codes":["P008"],"note":"撤回该照片的更正"}'
```

### 4.4 查询复盘统计

```bash
curl --get 'http://localhost:8000/api/review/statistics' \
  --data-urlencode 'segment=G108-K12-K18' | python3 -m json.tool
```

关键字段：`point_counts{total,included,excluded}`、`exclusion_breakdown`、
`error_matrix`（四个单元格的 `misjudged/false_crack/missed_crack/confusion/accuracy`）、
`decomposition.order_model_first`、`decomposition.order_label_first`、
`decomposition.attribution`。

### 4.5 查询交班待复核队列

```bash
curl --get 'http://localhost:8000/api/review/queue' \
  --data-urlencode 'segment=G999-K001-K010' | python3 -m json.tool --no-ensure-ascii
```

响应（顺序即交班处理优先级）：

```json
{
  "segment": "G999-K001-K010",
  "data_version": 4,
  "computed_from": "review_queue",
  "read_tables": ["review_queue", "review_queue_photos", "point_summary", "app_meta"],
  "sort": [
    {"field": "round_start_version", "direction": "asc"},
    {"field": "point_id", "direction": "asc"}
  ],
  "total_points": 5,
  "total_pending_photos": 5,
  "points": [
    {"segment": "G999-K001-K010", "point_id": "Q02",
     "round_start_version": 1, "pending_photo_count": 1,
     "pending_photo_codes": ["QB-Q02-1"], "updated_at": "2026-12-05 01:00:00"},
    {"segment": "G999-K001-K010", "point_id": "Q01",
     "round_start_version": 4, "pending_photo_count": 1,
     "pending_photo_codes": ["QB-Q01-1"], "updated_at": "2026-12-05 01:02:00"}
  ]
}
```

专题试跑数据见 `examples/backlog_batch1.json` / `backlog_batch2.json`，
完整请求序列见 `examples/review_queue_demo.sh` 与 `examples/requests.http`
第 21–27 段；带断言的等价客户端是 `examples/queue_demo.py`（24 条断言）。
错误约定与其它查询一致：路段在 `point_summary` 中不存在 → `404`；
路段存在但所有点都已复核 → `200` 且 `points: []`。

失败约定：编号不存在/取值非法/批次内重复 → `400`（`details` 给出问题编号或逐条错误）；
照片编号已存在 → `409`；路段无数据 → `404`；请求体形状错误 → FastAPI `422`。
所有写失败都不改变已提交数据。

---

## 5. 样例数据给出的复盘结论（可直接复现）

`examples/sample_photos.json`：21 张照片、12 个点、2 个路段。
主路段 `G108-K12-K18` 有 9 个点，其中 **7 个四项均确定、纳入计算，2 个排除**
（A7 含 `无裂缝+缺报` 混合→四项全未知；A8 旧/新预测为缺报→未知；
A9 虽有一张缺报，但另一张报有裂缝，按规则归并有裂缝并纳入）。

演示动作：把 P005（A3）更正为无裂缝、P006（A4）更正为有裂缝、
P010（A6）更正为无裂缝、P008（A5）临时更正为有裂缝后又撤回。

主路段最终数字（与 `python3 examples/demo.py` 断言一致）：

| 交叉 | 误判数 |
|---|---|
| 旧模型 × 初审 `E00` | 2 |
| 新模型 × 初审 `E10` | 4 |
| 旧模型 × 现行 `E01` | 1 |
| 新模型 × 现行 `E11` | 1 |

总变化 `E11-E00 = -1`（误判净减少 1）：

- **先换模型**：2 →（换模型，**+2**）→ 4 →（改标，**-3**）→ 1
- **先改标**：2 →（改标，**-1**）→ 1 →（换模型，**0**）→ 1
- 平均归因：**换模型 `+1`**（在初审标签下 +2、在现行标签下 0），
  **改标 `-2`**（在旧模型下 -1、在新模型下 -3）。

另一路段 `G205-K03-K09`（3 点，纳入 2、排除 1）：四格为 `[0,1,0,1]`，
总变化 `+1`，说明按路段过滤是必要的、两段结论不同。

---

## 6. 目录结构

```
/workspace
├── app/
│   ├── main.py          # FastAPI 路由、异常处理、CORS、lifespan 建表+旧库名单回填
│   ├── config.py        # DB_PATH 等配置（环境变量）
│   ├── db.py            # SQLite 连接、 schema（含 review_queue 两张名单表）、依赖
│   ├── labels.py        # 三值枚举、中英文归一化、按点归并规则
│   ├── analytics.py     # 纳入集合、2×2 误判矩阵、两种顺序分解（纯函数）
│   ├── review_queue.py  # 待复核判定、轮次起始版号状态机、旧库回填、名单快照读取
│   ├── services.py      # 导入/更正/撤回事务、点快照与名单增量维护、只读查询
│   └── schemas.py       # Pydantic 请求模型
├── examples/
│   ├── sample_photos.json      # 可导入样例批次（21 照片/12 点/2 路段）
│   ├── backlog_batch1.json     # 积压顺序专题第一批（Q01-Q04，v1 同版）
│   ├── backlog_batch2.json     # 积压顺序专题第二批（Q05，v3 起算）
│   ├── demo.py                 # 零依赖试跑+41 条断言（主机或 demo-seed 容器）
│   ├── queue_demo.py           # 积压队列专题试跑+24 条断言（主机或 queue-seed 容器）
│   ├── curl_demo.sh            # 可试跑 curl 序列（含失败示范与队列查询）
│   ├── review_queue_demo.sh    # 积压顺序专题 curl 序列（分阶段打印排序）
│   └── requests.http          # REST Client 逐请求文件（含队列专题 21-27 段）
├── tests/
│   ├── unit_check.py      # 归并/归一化/分解口径单元测试（11 项）
│   ├── queue_check.py      # 队列判定/轮次粘性/原子性/旧库回填重启（16 项）
│   └── e2e_check.py        # 拉起真实 uvicorn+SQLite 的端到端校验（41 项 + 两个 demo 断言）
├── Dockerfile
├── docker-compose.yml     # api + demo-seed + queue-seed（后两者 profile=demo）
├── requirements.txt
├── .dockerignore
└── README.md
```

---

## 7. 自测记录（本次交付前实际执行）

在交付沙箱（Debian 12 / Python 3.11.2，系统无 pip/ensurepip、无 Docker、无 root；
已从 PyPI 官方引导 pip wheel 并按 `requirements.txt` 把
`fastapi==0.115.6 / uvicorn[standard]==0.34.0 / pydantic==2.14.4`
装入 `/tmp/pydeps` 供真实服务测试）中实际执行：

1. `python3 -m py_compile app/*.py examples/*.py tests/*.py` —— 全部通过；
   `bash -n examples/curl_demo.sh examples/review_queue_demo.sh` —— 通过；
   三个示例 JSON 均经 `json.load` 解析通过；`docker-compose.yml` 经 PyYAML 解析，
   含 `api / demo-seed / queue-seed` 三个服务与 `review-data` 卷，结构正确。
2. `python3 tests/unit_check.py` —— **11/11 通过**（既有口径无回归）。
3. `python3 tests/queue_check.py`（新增，纯标准库直连真实 SQLite 事务）——
   **16/16 通过**，覆盖：
   - 全新导入四点全部待核、起始版号=导入后 `data_version=1`、排序与照片编号；
   - 同值更正算复核（`changed_count=0` 仍出队）；更正为缺报不算、再改确定值才出队；
   - 撤回使最近改标变 `withdraw`，点在全部复核后以**新版本**重新起算；
   - 待核照片被复核掉/向同点导入新照片，起始版号保持粘性；
   - 跨版本排序 `v1 组按点位号 → v3 重开点 → v4 新点`；
   - 含幽灵编号/非法标签的失败批次 → 400、版本不推进、名单与流水不变；
   - `reset` 清空两张名单表；写响应携带 `review_queue` 状态；
   - **旧库回填**：构造删除名单表与标记、保留样例改标流水的旧库
     （`data_version=4`），回填后待核点全部以启用版本 4 起算、已全复核点不入名单；
     关闭连接重开（模拟重启）后标记生效、起始版号不重置，重启后新写入仍保持老起点。
4. `python3 tests/e2e_check.py` —— 脚本自动在临时端口拉起真实
   `uvicorn app.main:app` + 临时 SQLite，结果 **退出码 0**：
   - `examples/demo.py` 标准流程 **41/41 断言通过**（既有统计/原子性/增量口径无回归）；
   - 对抗校验 **41 项全部通过**（原 31 项 + 新增 10 项队列 HTTP 校验）：
     demo 终态 A 段队列恰为 `A1,A2,A4,A5,A6,A7,A8,A9` 八点、全部 `round_start_version=1`、
     待核照片编号逐点正确（A3 因 P005 已复核出队，A 段共 14 张待核）；
     B 段 `B1/B2/B3` 正确（含缺报初审 Q004 仍待核）；全路段 11 点、排序确定；
     响应 `read_tables` 不含 `photos/label_edits`；未知路段 404；
     `/openapi.json` 含 `/api/review/queue`；
   - 末尾自动运行 `examples/queue_demo.py` —— **24/24 断言通过**。
5. 另起三个常驻 uvicorn 做人工 HTTP 核对（均已停止）：
   - 端口 8011 + 临时库：`python3 examples/queue_demo.py` → **24/24**；
     `bash examples/review_queue_demo.sh` → **退出码 0**，各阶段排序与最终
     `Q02(v1) < Q03(v1) < Q04(v1) < Q05(v3) < Q01(v4)` 完全一致，
     失败批次 `HTTP_STATUS=400` 后名单/版本不变，未知路段 `404`；
   - 端口 8013 + 临时库：改后的 `bash examples/curl_demo.sh` → **退出码 0**，
     新增第 11 段队列查询返回 A 段 8 点 / 14 张待核、`data_version=3`；
   - 端口 8012 + **模拟旧库**（样例数据 + 4 更正 + 1 撤回，`data_version=3`，
     已删除名单表与回填标记）：服务 lifespan 自动建表并回填，HTTP 查到 11 个待核点
     **全部以启用版本 3 起算**，`app_meta` 标记 `review_queue_backfilled=1`；
     重启进程后起点仍为 3；重启后再做一笔更正（P001→无裂缝，版本 4），
     A1 因 P002 仍待核而**保持 `round_start_version=3`**、待核列表收缩为 `[P002]`。

### 未完成 / 环境限制（如实说明）

- **本沙箱没有 Docker 引擎与 docker CLI（无 `docker`/`podman`、无 `/var/run/docker.sock`、
  无 root），因此 `Dockerfile` 镜像构建与 `docker compose up` / `queue-seed` 容器
  未在本机实际执行**；Compose 文件已做 YAML 与结构校验，新示例文件会被
  `COPY app ./app`、`COPY examples ./examples` 一并打进镜像，依赖版本按同一套锁定
  版本在 Python 3.11 实际安装并跑通（镜像基于 `python:3.12-slim`，所用依赖均有
  cp312 wheel）。在有 Docker 的环境按第 2 节启动后，可执行
  `docker compose run --rm queue-seed` 复现队列断言。
- 接口为无鉴权的本地复盘工具，未做认证/多用户/权限；`/api/admin/reset` 仅供演示。
- 导入只提供 JSON 批量接口（样例即 JSON）；未实现 CSV/Excel 直接上传。
- 未做高并发压测；SQLite + 单 uvicorn 进程面向单人/小团队交班复盘场景，
  写事务用 `BEGIN IMMEDIATE` + `busy_timeout` 保证批次原子性；
  队列名单为写事务内维护的物化状态，查询只读名单表。
- 未创建 git commit（按约定仅在用户要求时提交）；所有交付文件目前在工作区未提交状态
  （仓库索引中基线文件仍显示为暂存删除、新文件为未跟踪，属本环境归档快照的既有状态）。
