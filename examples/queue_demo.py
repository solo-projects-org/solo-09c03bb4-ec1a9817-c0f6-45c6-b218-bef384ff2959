#!/usr/bin/env python3
"""待复核积压顺序 · 可试跑演示（仅用 Python 标准库，自带断言）。

构造一条路段 G999-K001-K010，用两轮导入 + 更正 + 撤回制造不同的
“本轮起始版号”，逐步核对 GET /api/review/queue 的排序与名单口径：

  reset(v0)
  -> 导入第一批 Q01..Q04            data_version=1  四点同版 1，按点位号排
  -> 更正一批（v2）：
       QB-Q01-1 同值更正“有裂缝”  -> 标签没变也算复核 -> Q01 全部复核出队
       QB-Q03-1 改为“无裂缝”       -> 该照片复核，Q03 只剩 QB-Q03-2，起始版仍 1
       QB-Q04-1 改为“缺报”         -> 更正结果不确定，Q04 仍待核，起始版仍 1
  -> 导入第二批 Q05                 data_version=3  Q05 起始版 3
  -> 撤回 QB-Q01-1                  data_version=4  最近改标变 withdraw，
                                     Q01 重新待核且全部复核过 -> 以 v4 重新起算，排到队尾
  -> 含不存在编号的失败批次          400 整批回滚，版本/名单不动

最终顺序：Q02(v1) < Q03(v1) < Q04(v1) < Q05(v3) < Q01(v4)。

用法：
    python3 examples/queue_demo.py
    python3 examples/queue_demo.py --base-url http://localhost:8000
    docker compose run --rm --profile demo queue-seed   # 见 docker-compose 说明
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SEG = "G999-K001-K010"
HERE = Path(__file__).resolve().parent
BATCH1 = json.loads((HERE / "backlog_batch1.json").read_text(encoding="utf-8"))
BATCH2 = json.loads((HERE / "backlog_batch2.json").read_text(encoding="utf-8"))

failures: list[str] = []
checks = 0


def check(name: str, actual, expected=None) -> None:
    global checks
    checks += 1
    ok = actual == expected if expected is not None else bool(actual)
    if ok:
        print(f"  [PASS] {name}: {actual if expected is None else ''}")
    else:
        msg = f"  [FAIL] {name}: actual={actual!r}"
        if expected is not None:
            msg += f" expected={expected!r}"
        print(msg)
        failures.append(name)


class Client:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")

    def request(self, method: str, path: str, body=None):
        url = self.base + path
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {"raw": raw}
            return e.code, payload

    def wait_health(self, tries: int = 40) -> bool:
        for _ in range(tries):
            try:
                status, body = self.request("GET", "/health")
                if status == 200 and body.get("status") == "ok":
                    print(f"[health] 服务就绪：{body}")
                    return True
            except Exception:
                pass
            time.sleep(1)
        return False


def queue_summary(q: dict) -> list[tuple[str, int, list[str]]]:
    return [(p["point_id"], p["round_start_version"],
             list(p["pending_photo_codes"])) for p in q["points"]]


def print_queue(title: str, q: dict) -> None:
    print(f"\n===== {title} | segment={q.get('segment') or 'ALL'} "
          f"| data_version={q.get('data_version')} =====")
    if not q["points"]:
        print("  （名单为空：该路段当前没有待复核点）")
    for p in q["points"]:
        codes = ", ".join(p["pending_photo_codes"])
        print(f"  点位 {p['point_id']:>4}  起始版号 v{p['round_start_version']:<2} "
              f"待核 {p['pending_photo_count']} 张：{codes}")


def main() -> int:
    parser = argparse.ArgumentParser(description="待复核积压顺序试跑演示")
    parser.add_argument("--base-url", default=os.environ.get(
        "API_BASE_URL", "http://127.0.0.1:8000"))
    args = parser.parse_args()

    api = Client(args.base_url)
    print(f"目标服务：{args.base_url}")
    if not api.wait_health():
        print("ERROR: 服务未就绪，请先启动：uvicorn app.main:app --port 8000 "
              "或 docker compose up --build")
        return 2

    status, body = api.request("POST", "/api/admin/reset")
    print(f"[reset] {status} {body}")
    if status != 200:
        return 2

    # ---- 第一批导入：四点同版 v1 ---------------------------------------
    status, imp1 = api.request("POST", "/api/import", BATCH1)
    print(f"\n[import batch1] HTTP {status} version={imp1.get('data_version')} "
          f"points={imp1.get('points_upserted')}")
    if status != 200:
        print(json.dumps(imp1, ensure_ascii=False, indent=2))
        return 2
    check("第一批导入后 data_version=1", imp1["data_version"], 1)

    status, q1 = api.request(
        "GET", f"/api/review/queue?segment={urllib.parse.quote(SEG)}")
    assert status == 200, (status, q1)
    print_queue("第一批导入后（Q01-Q04 同为 v1，按点位号排）", q1)
    check("初始名单顺序", queue_summary(q1), [
        ("Q01", 1, ["QB-Q01-1"]),
        ("Q02", 1, ["QB-Q02-1"]),
        ("Q03", 1, ["QB-Q03-1", "QB-Q03-2"]),
        ("Q04", 1, ["QB-Q04-1"]),
    ])
    check("队列查询不扫 photos/流水",
          set(q1["read_tables"]) & {"photos", "label_edits"}, set())
    check("队列读表包含名单表",
          {"review_queue", "review_queue_photos", "app_meta"} <= set(q1["read_tables"]))

    # ---- 成批更正：同值更正算复核 / 改确定值复核 / 改缺报不算 -------------
    correct_body = {
        "note": "队列演示：同值更正 Q01、复核 Q03 一张、Q04 改缺报",
        "items": [
            {"photo_code": "QB-Q01-1", "label": "有裂缝"},   # 与初审相同：仍算复核
            {"photo_code": "QB-Q03-1", "label": "无裂缝"},  # 有->无：该照片复核
            {"photo_code": "QB-Q04-1", "label": "缺报"},     # 更正为缺报：不算复核
        ],
    }
    status, corr = api.request("POST", "/api/labels/correct", correct_body)
    print(f"\n[correct batch A] HTTP {status} version={corr.get('data_version')} "
          f"applied={corr.get('applied')} changed={corr.get('changed_count')}")
    if status != 200:
        print(json.dumps(corr, ensure_ascii=False, indent=2))
        return 2
    check("更正批次应用 3 条", corr["applied"], 3)
    check("实际标签变化 2 条（Q01 同值不变）", corr["changed_count"], 2)
    check("写响应携带名单状态",
          sorted((p["point_id"], p["in_queue"]) for p in corr["review_queue"]["points"]),
          [("Q01", False), ("Q03", True), ("Q04", True)])

    status, q2 = api.request(
        "GET", f"/api/review/queue?segment={urllib.parse.quote(SEG)}")
    print_queue("更正后（Q01 出队；Q03 只剩 1 张但起始版仍 v1；Q04 仍待核）", q2)
    check("更正后名单顺序与起始版号", queue_summary(q2), [
        ("Q02", 1, ["QB-Q02-1"]),
        ("Q03", 1, ["QB-Q03-2"]),
        ("Q04", 1, ["QB-Q04-1"]),
    ])
    check("当前 data_version=2", q2["data_version"], 2)

    # ---- 第二批导入：新点 Q05 以 v3 起算 --------------------------------
    status, imp2 = api.request("POST", "/api/import", BATCH2)
    print(f"\n[import batch2] HTTP {status} version={imp2.get('data_version')}")
    if status != 200:
        print(json.dumps(imp2, ensure_ascii=False, indent=2))
        return 2
    check("第二批导入后 data_version=3", imp2["data_version"], 3)

    status, q3 = api.request(
        "GET", f"/api/review/queue?segment={urllib.parse.quote(SEG)}")
    print_queue("第二批导入后（新增 Q05，起始版 v3）", q3)
    check("新增 Q05 排在 v1 组之后", queue_summary(q3), [
        ("Q02", 1, ["QB-Q02-1"]),
        ("Q03", 1, ["QB-Q03-2"]),
        ("Q04", 1, ["QB-Q04-1"]),
        ("Q05", 3, ["QB-Q05-1"]),
    ])

    # ---- 撤回 Q01：最近改标变 withdraw -> Q01 新一轮 v4 排到队尾 ---------
    status, wd = api.request("POST", "/api/labels/withdraw",
                             {"photo_codes": ["QB-Q01-1"],
                              "note": "队列演示：撤回 Q01 的同值更正"})
    print(f"\n[withdraw QB-Q01-1] HTTP {status} version={wd.get('data_version')}")
    if status != 200:
        print(json.dumps(wd, ensure_ascii=False, indent=2))
        return 2
    check("撤回后 data_version=4", wd["data_version"], 4)
    check("撤回变化恢复初审(有裂缝)",
          wd["changes"][0]["after"]["code"], "crack")

    status, q4 = api.request(
        "GET", f"/api/review/queue?segment={urllib.parse.quote(SEG)}")
    print_queue("撤回后（Q01 全部复核过又出现待核 -> 以 v4 重新起算，排最后）", q4)
    expected_final = [
        ("Q02", 1, ["QB-Q02-1"]),
        ("Q03", 1, ["QB-Q03-2"]),
        ("Q04", 1, ["QB-Q04-1"]),
        ("Q05", 3, ["QB-Q05-1"]),
        ("Q01", 4, ["QB-Q01-1"]),
    ]
    check("最终积压顺序（核心断言）", queue_summary(q4), expected_final)
    check("队列总点数", q4["total_points"], 5)
    check("队列总待核照片数", q4["total_pending_photos"], 5)

    # ---- 失败批次：含不存在编号 -> 400，名单与版本不动 -------------------
    status, bad = api.request("POST", "/api/labels/correct", {
        "items": [
            {"photo_code": "QB-Q02-1", "label": "无裂缝"},
            {"photo_code": "QB-GHOST", "label": "有裂缝"},
        ]})
    print(f"\n[failed batch] HTTP {status} details={bad.get('details')}")
    check("含幽灵编号 -> 400", status, 400)
    check("错误明细给出缺失编号",
          bad.get("details", {}).get("missing_photo_codes"), ["QB-GHOST"])

    status, meta = api.request("GET", "/api/meta")
    check("失败后 data_version 仍为 4", meta["data_version"], 4)
    status, q5 = api.request(
        "GET", f"/api/review/queue?segment={urllib.parse.quote(SEG)}")
    check("失败后名单顺序不变", queue_summary(q5), expected_final)
    status, edits_q02 = api.request(
        "GET", "/api/labels/edits?photo_code=QB-Q02-1")
    check("失败批次未给 QB-Q02-1 留改标记录", edits_q02["count"], 0)

    # ---- 不带 segment：返回全部路段（本演示 reset 后只有这一段） ---------
    status, allq = api.request("GET", "/api/review/queue")
    check("全路段队列 200", status, 200)
    check("全路段队列只含演示路段 5 点",
          sorted((p["segment"], p["point_id"]) for p in allq["points"]),
          sorted((SEG, pid) for pid in ("Q01", "Q02", "Q03", "Q04", "Q05")))

    # ---- 未知路段 -> 404；存在但无待核 -> 200 空名单 ---------------------
    status, missing_seg = api.request(
        "GET", "/api/review/queue?segment=NO-SUCH-ROAD")
    check("未知路段 -> 404", status, 404)

    print(f"\n========================================")
    print(f"队列演示断言：{checks - len(failures)}/{checks} 通过")
    if failures:
        print("失败项：")
        for f in failures:
            print(" -", f)
        return 1
    print("积压顺序演示全部断言通过 ✅")
    print("\n可直接复看的请求：")
    print(f"  curl -s '{args.base_url}/api/review/queue?segment={SEG}' "
          f"| python3 -m json.tool --no-ensure-ascii")
    return 0


if __name__ == "__main__":
    sys.exit(main())
