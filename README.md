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
| POST | `/api/admin/reset` | 清空数据（仅演示/自测重复跑用） |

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
│   ├── main.py        # FastAPI 路由、异常处理、CORS、lifespan 建表
│   ├── config.py      # DB_PATH 等配置（环境变量）
│   ├── db.py          # SQLite 连接、 schema、依赖
│   ├── labels.py      # 三值枚举、中英文归一化、按点归并规则
│   ├── analytics.py   # 纳入集合、2×2 误判矩阵、两种顺序分解（纯函数）
│   ├── services.py    # 导入/更正/撤回事务、点快照增量维护、只读查询
│   └── schemas.py      # Pydantic 请求模型
├── examples/
│   ├── sample_photos.json  # 可导入样例批次（21 照片/12 点/2 路段）
│   ├── demo.py             # 零依赖试跑+41 条断言（主机或 demo-seed 容器）
│   ├── curl_demo.sh        # 可试跑 curl 序列（含失败示范）
│   └── requests.http      # REST Client 逐请求文件
├── tests/
│   ├── unit_check.py      # 归并/归一化/分解口径单元测试（11 项）
│   └── e2e_check.py        # 拉起真实 uvicorn+SQLite 的端到端校验（31 项）
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── .dockerignore
└── README.md
```

---

## 7. 自测记录（交付前实际执行）

在交付沙箱（Debian 12 / Python 3.11，无系统 pip，已用独立引导的 pip 把
`fastapi==0.115.6 / uvicorn[standard]==0.34.0 / pydantic==2.14.4`
装入临时目录用于测试）中实际执行：

1. `python3 -m py_compile app/*.py examples/demo.py tests/*.py` —— 通过。
2. `python3 tests/unit_check.py` —— **11/11 通过**：
   归并规则全部分支、中英文归一化与非法值、样例 A 段完整矩阵与两种顺序差值、
   中间状态、未知点排除、200 组随机数据的恒等关系与朴素计数比对。
3. `python3 tests/e2e_check.py` —— 脚本自动在临时端口拉起真实
   `uvicorn app.main:app` + 临时 SQLite，先跑 `examples/demo.py`
   （**41/41 断言通过**），再做 **31 项**原子性/校验/增量/OpenAPI 校验，全部通过：
   - 不存在编号/非法标签/批内重复/撤回含幽灵编号 → 400 且 `data_version` 不推进、
     统计仍为最终口径、不留审计记录；
   - 重复导入 → 409 且照片数仍为 21；空批次 → 422；未知路段 → 404；
   - 单点更正响应只含 A3；未涉及点 A1 的 `rev` 不变、A3 的 `rev+1`；
   - `/openapi.json` 含全部核心路径，`/docs` 可访问；全路段汇总为 12 点/纳入 9。
4. 另起常驻 uvicorn（端口 8000）执行 `bash examples/curl_demo.sh` ——
   **退出码 0**，十段请求输出与预期数字一致，失败示范正确返回
   `400 {"missing_photo_codes":["P-NOPE"]}`；
   并用系统 Python（无第三方包路径）运行 `examples/demo.py` —— **41/41 通过**。
5. 用锁定的 `requirements.txt` 独立 `pip install --target` 解析成功并可导入；
   `docker-compose.yml` 经 PyYAML 解析，服务/端口/卷/健康检查结构正确。

### 未完成 / 环境限制（如实说明）

- **本沙箱没有 Docker 引擎与 docker CLI（无 `/var/run/docker.sock`、无 root），
  因此 `Dockerfile` 镜像构建与 `docker compose up` 未在本机实际执行**；
  Compose 文件已做 YAML 与结构校验，依赖版本已按同一套锁定版本在 Python 3.11
  实际安装并跑通（镜像基于 `python:3.12-slim`，所用依赖均有 cp312 wheel）。
  在有 Docker 的环境按第 2 节即可启动；若构建环境无外网，需先准备 PyPI 镜像/离线 wheel。
- 接口为无鉴权的本地复盘工具，未做认证/多用户/权限；`/api/admin/reset` 仅供演示。
- 导入只提供 JSON 批量接口（样例即 JSON）；未实现 CSV/Excel 直接上传。
- 未做高并发压测；SQLite + 单 uvicorn 进程面向单人/小团队复盘场景，
  写事务用 `BEGIN IMMEDIATE` + `busy_timeout` 保证批次原子性。
- 未创建 git commit（按约定仅在用户要求时提交）；所有交付文件目前在工作区未提交状态。
