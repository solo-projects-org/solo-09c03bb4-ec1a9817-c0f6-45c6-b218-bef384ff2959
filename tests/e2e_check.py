#!/usr/bin/env python3
"""端到端自测：启动真实 uvicorn + SQLite，跑 examples/demo.py 并补做
失败原子性、重复导入、增量重算、快照版本、OpenAPI 等校验。

用法：
    PYTHONPATH=/tmp/pydeps python3 tests/e2e_check.py                 # 自动起服务
    python3 tests/e2e_check.py --base-url http://127.0.0.1:8000       # 复用已起服务
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SEG_A = "G108-K12-K18"

passed = 0
failed: list[str] = []
server_proc: subprocess.Popen | None = None
server_log = None


def check(name: str, cond: bool, detail: str = "") -> None:
    global passed
    if cond:
        passed += 1
        print(f"  [PASS] {name}")
    else:
        failed.append(f"{name} {detail}")
        print(f"  [FAIL] {name} {detail}")


class Http:
    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def call(self, method: str, path: str, body=None, raw=False):
        url = self.base + path
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                text = resp.read().decode("utf-8")
                return resp.status, (text if raw else (json.loads(text) if text else None))
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", "replace")
            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                payload = {"raw": text}
            return e.code, payload


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def wait_health(http: Http, timeout: int = 40) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            status, body = http.call("GET", "/health")
            if status == 200 and isinstance(body, dict) and body.get("status") == "ok":
                return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


def spawn_server(port: int) -> tuple[subprocess.Popen, object, str]:
    tmpdir = Path(tempfile.mkdtemp(prefix="crack-e2e-"))
    db_path = tmpdir / "review.db"
    log_path = tmpdir / "uvicorn.log"
    log = open(log_path, "wb")
    env = os.environ.copy()
    extra_pp = [str(ROOT)]
    if Path("/tmp/pydeps").exists():
        extra_pp.append("/tmp/pydeps")
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = ":".join(extra_pp + ([existing] if existing else []))
    env["DB_PATH"] = str(db_path)
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    return proc, log, str(log_path)


def run_demo(base_url: str) -> int:
    print("\n--- 运行 examples/demo.py（标准 happy-path + 口径断言）---")
    proc = subprocess.run(
        [sys.executable, str(ROOT / "examples" / "demo.py"),
         "--base-url", base_url],
        cwd=str(ROOT), env=os.environ.copy(),
    )
    return proc.returncode


def adversarial(http: Http) -> None:
    print("\n--- 失败原子性 / 校验 / 增量维护 ---")

    status, meta = http.call("GET", "/api/meta")
    check("meta 200", status == 200, str(status))
    version_after_demo = meta["data_version"]
    check("demo 后 data_version=3 (reset0+import+correct+withdraw)",
          version_after_demo == 3, f"got {version_after_demo}")
    check("样例 21 张照片", meta["photo_count"] == 21, str(meta["photo_count"]))
    check("样例 12 个点", meta["point_count"] == 12, str(meta["point_count"]))
    check("样例 2 个路段", meta["segment_count"] == 2, str(meta["segment_count"]))

    # 1) 更正批次含不存在编号 -> 400，版本不变，统计不变
    status, body = http.call("POST", "/api/labels/correct", {
        "items": [{"photo_code": "P001", "label": "无裂缝"},
                  {"photo_code": "P-NOPE", "label": "有裂缝"}]})
    check("不存在编号 -> 400", status == 400, f"status={status} body={body}")
    check("错误明细给出缺失编号",
          body.get("details", {}).get("missing_photo_codes") == ["P-NOPE"],
          str(body))
    status, meta2 = http.call("GET", "/api/meta")
    check("失败批次不推进 data_version",
          meta2["data_version"] == version_after_demo,
          f"{meta2['data_version']} != {version_after_demo}")
    status, stats_a = http.call(
        "GET", f"/api/review/statistics?segment={urllib.parse.quote(SEG_A)}")
    final_matrix = [stats_a["error_matrix"][k]["misjudged"] for k in
                    ("old_vs_initial", "new_vs_initial",
                     "old_vs_current", "new_vs_current")]
    check("失败后统计仍是最终口径 [2,4,1,1]", final_matrix == [2, 4, 1, 1],
          str(final_matrix))
    status, edits_p001 = http.call("GET", "/api/labels/edits?photo_code=P001")
    check("失败批次未留下 P001 改标记录", edits_p001["count"] == 0,
          str(edits_p001.get("count")))

    # 2) 非法标签 -> 400
    status, body = http.call("POST", "/api/labels/correct",
                             {"items": [{"photo_code": "P001", "label": "证据不足"}]})
    check("非法标签 -> 400", status == 400, f"status={status} body={body}")
    status, meta3 = http.call("GET", "/api/meta")
    check("非法标签不推进版本", meta3["data_version"] == version_after_demo)

    # 3) 批次内重复照片号 -> 400
    status, body = http.call("POST", "/api/labels/correct",
                             {"items": [{"photo_code": "P001", "label": "无裂缝"},
                                        {"photo_code": "P001", "label": "有裂缝"}]})
    check("批次内重复编号 -> 400", status == 400, f"status={status}")

    # 4) 撤回含不存在编号 -> 400
    status, body = http.call("POST", "/api/labels/withdraw",
                             {"photo_codes": ["P001", "P-GHOST"]})
    check("撤回含不存在编号 -> 400", status == 400, f"status={status}")
    status, meta4 = http.call("GET", "/api/meta")
    check("失败撤回不推进版本", meta4["data_version"] == version_after_demo)

    # 5) 重复导入同一批 -> 409，照片数不变
    sample = json.loads((ROOT / "examples" / "sample_photos.json").read_text("utf-8"))
    status, body = http.call("POST", "/api/import", sample)
    check("重复导入 -> 409", status == 409, f"status={status} body={body}")
    check("409 列出已存在编号",
          "P001" in body.get("details", {}).get("existing_photo_codes", []), str(body))
    status, meta5 = http.call("GET", "/api/meta")
    check("重复导入不增加照片", meta5["photo_count"] == 21, str(meta5["photo_count"]))
    check("重复导入不推进版本", meta5["data_version"] == version_after_demo)

    # 6) 空 photos -> 422
    status, body = http.call("POST", "/api/import", {"batch_name": "x", "photos": []})
    check("空批次 -> 422", status == 422, f"status={status}")

    # 7) 增量重算：只重算涉及点，其它点 rev 不变
    status, pts = http.call(
        "GET", f"/api/review/points?segment={urllib.parse.quote(SEG_A)}")
    by_id = {p["point_id"]: p for p in pts["points"]}
    rev_a1_before = by_id["A1"]["rev"]
    rev_a3_before = by_id["A3"]["rev"]
    status, resp = http.call("POST", "/api/labels/correct",
                             {"items": [{"photo_code": "P005", "label": "无裂缝"}]})
    check("单点同值更正 200", status == 200, f"status={status} body={resp}")
    check("响应只重算 A3 一个点",
          [p["point_id"] for p in resp.get("recomputed_points", [])] == ["A3"],
          str(resp.get("recomputed_points")))
    status, pts2 = http.call(
        "GET", f"/api/review/points?segment={urllib.parse.quote(SEG_A)}")
    by_id2 = {p["point_id"]: p for p in pts2["points"]}
    check("未涉及点 A1 的 rev 不变", by_id2["A1"]["rev"] == rev_a1_before,
          f"{by_id2['A1']['rev']} vs {rev_a1_before}")
    check("涉及点 A3 的 rev +1", by_id2["A3"]["rev"] == rev_a3_before + 1,
          f"{by_id2['A3']['rev']} vs {rev_a3_before + 1}")
    status, meta6 = http.call("GET", "/api/meta")
    check("成功更正推进版本 +1",
          meta6["data_version"] == version_after_demo + 1,
          f"{meta6['data_version']}")

    # 8) 不存在路段 -> 404
    status, body = http.call("GET", "/api/review/statistics?segment=NO-SUCH-ROAD")
    check("未知路段 -> 404", status == 404, f"status={status}")

    # 9) OpenAPI / docs
    status, spec = http.call("GET", "/openapi.json")
    paths = set(spec.get("paths", {}).keys()) if status == 200 else set()
    expected = {"/api/import", "/api/labels/correct", "/api/labels/withdraw",
                "/api/review/statistics", "/api/review/points", "/api/segments"}
    check("OpenAPI 包含全部核心路径", expected <= paths, f"missing={expected - paths}")
    status, _ = http.call("GET", "/docs", raw=True)
    check("/docs 可访问", status == 200, str(status))

    # 10) 全路段汇总含 segment_breakdown
    status, allstats = http.call("GET", "/api/review/statistics")
    check("全路段 total=12 点", allstats["point_counts"]["total"] == 12,
          str(allstats["point_counts"]))
    check("全路段纳入=9 (7+2)", allstats["point_counts"]["included"] == 9,
          str(allstats["point_counts"]))
    check("segment_breakdown 有 2 段",
          len(allstats.get("segment_breakdown") or []) == 2,
          str(allstats.get("segment_breakdown")))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args()

    proc = None
    log = None
    log_path = None
    if args.base_url:
        base = args.base_url.rstrip("/")
        http = Http(base)
        if not wait_health(http):
            print(f"服务未就绪：{base}")
            return 2
    else:
        port = args.port or free_port()
        base = f"http://127.0.0.1:{port}"
        proc, log, log_path = spawn_server(port)
        http = Http(base)
        if not wait_health(http):
            print("uvicorn 启动失败，日志尾部：")
            if log:
                log.close()
            if log_path:
                print(Path(log_path).read_text(errors="replace")[-4000:])
            if proc:
                proc.terminate()
            return 2
        print(f"--- 已启动临时服务 {base}（DB 与日志在临时目录）---")

    try:
        rc = run_demo(base)
        if rc != 0:
            print("\ndemo.py 断言失败，终止 E2E。")
            return 1
        adversarial(http)
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
            if log:
                log.close()

    print(f"\n========================================")
    print(f"E2E 校验：{passed} 通过，{len(failed)} 失败")
    if failed:
        for f in failed:
            print(" -", f)
        if log_path:
            print(f"服务日志：{log_path}")
        return 1
    print("端到端自测全部通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
