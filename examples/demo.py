#!/usr/bin/env python3
"""裂缝复盘接口 · 可试跑演示（仅用 Python 标准库）。

流程：
  1. 等待服务健康 -> 清空旧演示数据（--no-reset 可跳过）
  2. 导入 examples/sample_photos.json（21 张照片 / 12 点 / 2 路段）
  3. 查询路段 G108-K12-K18 的基线统计（旧模型 vs 初审）
  4. 成批更正 4 张照片的现行标签，查看中间状态
  5. 撤回 P008 的更正，得到最终状态
  6. 校验两种顺序的分步差值与归因数字（与人工归并结果一致）
  7. 查询另一路段、点位明细与改标历史

用法：
  python3 examples/demo.py                         # 本机 uvicorn (127.0.0.1:8000)
  python3 examples/demo.py --base-url http://localhost:8000
  docker compose --profile demo run --rm demo-seed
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

SEG_A = "G108-K12-K18"
SEG_B = "G205-K03-K09"
SAMPLE_PATH = Path(__file__).resolve().with_name("sample_photos.json")

failures: list[str] = []
checks = 0


def check(name: str, actual, expected=None) -> None:
    global checks
    checks += 1
    ok = actual == expected if expected is not None else bool(actual)
    mark = "PASS" if ok else "FAIL"
    if ok:
        print(f"  [{mark}] {name}: {actual if expected is None else ''}")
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
        for i in range(tries):
            try:
                status, body = self.request("GET", "/health")
                if status == 200 and body.get("status") == "ok":
                    print(f"[health] 服务就绪：{body}")
                    return True
            except Exception:
                pass
            time.sleep(1)
        return False


def matrix_row(stats: dict, key: str) -> tuple[int, int, int, int]:
    c = stats["error_matrix"][key]
    return c["misjudged"], c["false_crack"], c["missed_crack"], c["correct"]


def print_stats(title: str, stats: dict) -> None:
    pc = stats["point_counts"]
    print(f"\n===== {title} | segment={stats.get('segment') or 'ALL'} "
          f"| data_version={stats.get('data_version')} =====")
    print(f"  点数：总 {pc['total']} / 纳入 {pc['included']} / 排除 {pc['excluded']}")
    ub = stats["exclusion_breakdown"]["unknown_counts"]
    print(f"  未知计数：旧预测={ub['old_prediction']} 新预测={ub['new_prediction']} "
          f"初审={ub['initial_label']} 现行={ub['current_label']}")
    print("  交叉误判矩阵（误判数 / 误报裂缝 / 漏判裂缝 / 正确数）：")
    for key in ("old_vs_initial", "new_vs_initial",
                "old_vs_current", "new_vs_current"):
        m, fp, fn, ok = matrix_row(stats, key)
        print(f"    {key:20s} 误判={m:2d}  误报={fp}  漏判={fn}  正确={ok}")
    dec = stats["decomposition"]
    print(f"  基线 E00={dec['baseline']['misjudged']}  最终 E11={dec['final']['misjudged']}"
          f"  总差值 total_delta={dec['total_delta']:+d}")
    for order in ("order_model_first", "order_label_first"):
        print(f"  {order}:")
        for step in dec[order]:
            delta = step["delta"]
            driver = f" [{step.get('driver')}]" if step.get("driver") else ""
            print(f"    step{step['step']} {step['phase']:20s} "
                  f"误判={step['misjudged']:2d}  差值={delta:+d}{driver}  ({step['path']})")
    attr = dec["attribution"]
    print(f"  平均归因：换模型 model_effect_average={attr['model_effect_average']:+.1f}"
          f"（初审下 {attr['model_effect_with_initial_labels']:+d}，"
          f"现行下 {attr['model_effect_with_current_labels']:+d}）；"
          f"改标 label_effect_average={attr['label_effect_average']:+.1f}"
          f"（旧模型下 {attr['label_effect_with_old_model']:+d}，"
          f"新模型下 {attr['label_effect_with_new_model']:+d}）")


def main() -> int:
    parser = argparse.ArgumentParser(description="裂缝复盘接口试跑演示")
    parser.add_argument("--base-url", default=os.environ.get("API_BASE_URL",
                                                             "http://127.0.0.1:8000"))
    parser.add_argument("--no-reset", action="store_true", help="跳过 /api/admin/reset")
    args = parser.parse_args()

    api = Client(args.base_url)
    print(f"目标服务：{args.base_url}")
    if not api.wait_health():
        print("ERROR: 服务未就绪，请先启动：uvicorn app.main:app --port 8000 "
              "或 docker compose up --build")
        return 2

    if not args.no_reset:
        status, body = api.request("POST", "/api/admin/reset")
        print(f"[reset] {status} {body}")
        if status != 200:
            return 2

    sample = json.loads(SAMPLE_PATH.read_text(encoding="utf-8"))
    status, body = api.request("POST", "/api/import", sample)
    print(f"[import] HTTP {status}: inserted={body.get('photos_inserted')} "
          f"points={body.get('points_upserted')} segments={body.get('segments')} "
          f"data_version={body.get('data_version')}")
    if status != 200:
        print(json.dumps(body, ensure_ascii=False, indent=2))
        return 2

    # ---- 基线：现行标签 == 初审标签 -------------------------------------
    status, base = api.request(
        "GET", f"/api/review/statistics?segment={urllib.parse.quote(SEG_A)}")
    assert status == 200, (status, base)
    print_stats("基线（尚未改标）", base)
    check("A 总点数", base["point_counts"]["total"], 9)
    check("A 纳入点数", base["point_counts"]["included"], 7)
    check("A 排除点数", base["point_counts"]["excluded"], 2)
    check("基线 旧vs初审 误判", matrix_row(base, "old_vs_initial")[0], 2)
    check("基线 新vs初审 误判", matrix_row(base, "new_vs_initial")[0], 4)
    check("基线 旧vs现行 误判", matrix_row(base, "old_vs_current")[0], 2)
    check("基线 新vs现行 误判", matrix_row(base, "new_vs_current")[0], 4)
    check("查询不扫明细(来源表)", base.get("read_tables"),
          ["point_summary", "app_meta"])

    # ---- 成批更正（中文标签，验证归一化与整批事务） -----------------------
    correct_body = {
        "note": "演示：复检成批更正 A3/A4/A5/A6",
        "items": [
            {"photo_code": "P005", "label": "无裂缝"},  # A3 归并 有->无
            {"photo_code": "P006", "label": "有裂缝"},   # A4 归并 无->有
            {"photo_code": "P008", "label": "有裂缝"},  # A5 归并 无->有（稍后撤回）
            {"photo_code": "P010", "label": "无裂缝"},  # A6 归并 有->无
        ],
    }
    status, edited = api.request("POST", "/api/labels/correct", correct_body)
    print(f"\n[correct] HTTP {status}: batch={edited.get('edit_batch_id')} "
          f"applied={edited.get('applied')} changed={edited.get('changed_count')} "
          f"affected_points={[ (p['segment'], p['point_id']) for p in edited.get('recomputed_points', []) ]}")
    if status != 200:
        print(json.dumps(edited, ensure_ascii=False, indent=2))
        return 2
    check("更正批次应用条数", edited["applied"], 4)
    check("更正实际变化条数", edited["changed_count"], 4)
    check("只重算涉及的4个点",
          sorted((p["segment"], p["point_id"]) for p in edited["recomputed_points"]),
          sorted([(SEG_A, "A3"), (SEG_A, "A4"), (SEG_A, "A5"), (SEG_A, "A6")]))

    # ---- 中间状态：更正后、撤回前 ---------------------------------------
    status, mid = api.request(
        "GET", f"/api/review/statistics?segment={urllib.parse.quote(SEG_A)}")
    print_stats("成批更正后（P008 尚未撤回）", mid)
    check("中间 旧vs初审 不变", matrix_row(mid, "old_vs_initial")[0], 2)
    check("中间 新vs初审 不变", matrix_row(mid, "new_vs_initial")[0], 4)
    check("中间 旧vs现行", matrix_row(mid, "old_vs_current")[0], 2)
    check("中间 新vs现行", matrix_row(mid, "new_vs_current")[0], 0)
    check("中间 模型先顺序步差",
          [s["delta"] for s in mid["decomposition"]["order_model_first"]],
          [0, 2, -4])
    check("中间 改标先顺序步差",
          [s["delta"] for s in mid["decomposition"]["order_label_first"]],
          [0, 0, -2])

    # ---- 撤回 P008 的更正 ----------------------------------------------
    status, wd = api.request("POST", "/api/labels/withdraw",
                             {"photo_codes": ["P008"], "note": "演示：撤回 P008 更正，恢复初审"})
    print(f"\n[withdraw] HTTP {status}: batch={wd.get('edit_batch_id')} "
          f"applied={wd.get('applied')} recomputed="
          f"{[(p['segment'], p['point_id']) for p in wd.get('recomputed_points', [])]}")
    if status != 200:
        print(json.dumps(wd, ensure_ascii=False, indent=2))
        return 2
    check("撤回只重算 A5",
          [(p["segment"], p["point_id"]) for p in wd["recomputed_points"]],
          [(SEG_A, "A5")])
    p008_change = wd["changes"][0]
    check("P008 撤回后恢复初审(无裂缝)", p008_change["after"]["code"], "no_crack")

    # ---- 最终状态与归因 --------------------------------------------------
    status, final = api.request(
        "GET", f"/api/review/statistics?segment={urllib.parse.quote(SEG_A)}")
    print_stats("最终（更正 A3/A4/A6 + 撤回 P008）", final)
    check("最终 纳入点数仍为7", final["point_counts"]["included"], 7)
    check("最终 矩阵 旧vs初审", matrix_row(final, "old_vs_initial")[0], 2)
    check("最终 矩阵 新vs初审", matrix_row(final, "new_vs_initial")[0], 4)
    check("最终 矩阵 旧vs现行", matrix_row(final, "old_vs_current")[0], 1)
    check("最终 矩阵 新vs现行", matrix_row(final, "new_vs_current")[0], 1)
    dec = final["decomposition"]
    check("最终总差值", dec["total_delta"], -1)
    check("先换模型 每步差值",
          [s["delta"] for s in dec["order_model_first"]], [0, 2, -3])
    check("先改标 每步差值",
          [s["delta"] for s in dec["order_label_first"]], [0, -1, 0])
    attr = dec["attribution"]
    check("换模型平均归因", attr["model_effect_average"], 1.0)
    check("改标平均归因", attr["label_effect_average"], -2.0)

    # ---- 另一路段：过滤生效 ---------------------------------------------
    status, seg_b = api.request(
        "GET", f"/api/review/statistics?segment={urllib.parse.quote(SEG_B)}")
    print_stats("另一路段 G205-K03-K09", seg_b)
    check("B 总点数", seg_b["point_counts"]["total"], 3)
    check("B 纳入", seg_b["point_counts"]["included"], 2)
    check("B 排除", seg_b["point_counts"]["excluded"], 1)
    check("B 四格", [matrix_row(seg_b, k)[0] for k in
                      ("old_vs_initial", "new_vs_initial",
                       "old_vs_current", "new_vs_current")],
          [0, 1, 0, 1])
    check("B 总差值", seg_b["decomposition"]["total_delta"], 1)

    # ---- 路段清单 / 点位明细 / 改标历史 ---------------------------------
    status, segs = api.request("GET", "/api/segments")
    print(f"\n[segments] HTTP {status}")
    for s in segs["segments"]:
        print(f"  {s['segment']}: 照片={s['photo_count']} 点={s['point_count']} "
              f"纳入={s['included_points']} 排除={s['excluded_points']} "
              f"误判={s['error_counts']} 总差值={s['total_delta']:+d}")
    check("路段数", len(segs["segments"]), 2)

    status, pts = api.request(
        "GET", f"/api/review/points?segment={urllib.parse.quote(SEG_A)}")
    by_id = {p["point_id"]: p for p in pts["points"]}
    check("A7 被排除且四个系列未知",
          (by_id["A7"]["eligible"], sorted(by_id["A7"]["unknown_series"])),
          (False, ["current_label", "initial_label", "new_prediction",
                   "old_prediction"]))
    check("A8 因旧/新预测缺报被排除",
          sorted(by_id["A8"]["unknown_series"]),
          ["new_prediction", "old_prediction"])
    check("A9 含缺报照片但有一张报裂缝 -> 归并有裂缝且纳入",
          (by_id["A9"]["merged"]["old_prediction"]["code"],
           by_id["A9"]["eligible"]),
          ("crack", True))
    status, elig = api.request(
        "GET", f"/api/review/points?segment={urllib.parse.quote(SEG_A)}&eligible_only=true")
    check("eligible_only 返回7点", elig["count"], 7)

    status, edits = api.request("GET", "/api/labels/edits?photo_code=P008")
    actions = [(e["action"], e["label_before"], e["label_after"])
               for e in edits["edits"]]
    print(f"\n[edits P008] {actions}")
    check("P008 有更正+撤回两条历史", len(edits["edits"]), 2)
    check("P008 历史顺序为 撤回->更正(倒序)",
          [a[0] for a in actions], ["withdraw", "correct"])

    print(f"\n========================================")
    print(f"演示断言：{checks - len(failures)}/{checks} 通过")
    if failures:
        print("失败项：")
        for f in failures:
            print(" -", f)
        return 1
    print("全部试跑断言通过 ✅")
    print("最终完整统计 JSON 可访问：")
    print(f"  curl -s 'http://127.0.0.1:8000/api/review/statistics?segment={SEG_A}' | python3 -m json.tool")
    return 0


if __name__ == "__main__":
    sys.exit(main())
