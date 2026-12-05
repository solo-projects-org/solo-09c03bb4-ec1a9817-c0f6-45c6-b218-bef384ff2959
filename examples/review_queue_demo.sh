#!/usr/bin/env bash
# 待复核积压顺序 · 可试跑 curl 序列（不依赖 jq；用 python3 压缩打印排序）
#
# 这条序列专门制造“不同起始版号”的待复核点，跑完最后一次 GET 即可看到：
#   Q02(v1) < Q03(v1) < Q04(v1) < Q05(v3) < Q01(v4)
# 养护员交班时应先处理最左边（等待轮次最早）的 Q02/Q03/Q04。
#
# 用法： bash examples/review_queue_demo.sh [BASE_URL]
# 前提： 服务已启动（docker compose up --build 或 uvicorn app.main:app --port 8000）
set -euo pipefail

BASE_URL="${1:-${BASE_URL:-http://127.0.0.1:8000}}"
SEG="G999-K001-K010"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

pp() {
  if command -v python3 >/dev/null 2>&1; then
    python3 -m json.tool --no-ensure-ascii 2>/dev/null || cat
  else
    cat
  fi
}

# 拉取演示路段队列并压缩成 “点位 起始版号 待核照片” 行，便于一眼核对顺序
show_queue() {
  local title="$1"
  echo "---- 队列快照：$title ----"
  curl -fsS --get "$BASE_URL/api/review/queue" \
    --data-urlencode "segment=$SEG" \
    | python3 -c '
import json, sys
q = json.load(sys.stdin)
print("  data_version=%s  total_points=%s  total_pending_photos=%s" % (
    q["data_version"], q["total_points"], q["total_pending_photos"]))
for p in q["points"]:
    print("    %4s  start_v%-2s  pending=%s" % (
        p["point_id"], p["round_start_version"], p["pending_photo_codes"]))
'
  echo
}

echo "==> 0. 健康检查: $BASE_URL/health"
curl -fsS "$BASE_URL/health" | pp
echo

echo "==> 1. 清空旧演示数据（名单一并清空，便于重复试跑）"
curl -fsS -X POST "$BASE_URL/api/admin/reset" | pp
echo

echo "==> 2. 导入第一批 backlog_batch1.json（Q01-Q04，提交后 data_version=1）"
curl -fsS -X POST "$BASE_URL/api/import" \
  -H 'Content-Type: application/json; charset=utf-8' \
  --data-binary @"$HERE/backlog_batch1.json" | pp
echo
show_queue "第一批导入：四点同为 v1，同版按点位号 Q01..Q04"

echo "==> 3. 成批更正（data_version=2）："
echo "     - QB-Q01-1 同值更正为“有裂缝”：标签没变也算复核 -> Q01 全部复核出队"
echo "     - QB-Q03-1 改为“无裂缝”：该照片复核，Q03 仅剩 QB-Q03-2，起始版仍 v1"
echo "     - QB-Q04-1 改为“缺报”：更正后不是有/无裂缝，不算复核，Q04 仍在 v1"
curl -fsS -X POST "$BASE_URL/api/labels/correct" \
  -H 'Content-Type: application/json; charset=utf-8' \
  -d '{
    "note": "队列试跑：同值更正 Q01 / 复核 Q03 一张 / Q04 更正为缺报",
    "items": [
      {"photo_code": "QB-Q01-1", "label": "有裂缝"},
      {"photo_code": "QB-Q03-1", "label": "无裂缝"},
      {"photo_code": "QB-Q04-1", "label": "缺报"}
    ]
  }' | pp
echo
show_queue "更正后：Q01 出队；Q02/Q03/Q04 仍从 v1 起算"

echo "==> 4. 导入第二批 backlog_batch2.json（新增 Q05，data_version=3）"
curl -fsS -X POST "$BASE_URL/api/import" \
  -H 'Content-Type: application/json; charset=utf-8' \
  --data-binary @"$HERE/backlog_batch2.json" | pp
echo
show_queue "第二批导入：Q05 以 v3 起算，排在 v1 组之后"

echo "==> 5. 撤回 QB-Q01-1 的更正（data_version=4）"
echo "     最近一次改标变为 withdraw（撤回不算复核）；Q01 此前已全部复核，"
echo "     故这是新一轮，起始版号记为 v4 —— 即使点位最老也排到队尾。"
curl -fsS -X POST "$BASE_URL/api/labels/withdraw" \
  -H 'Content-Type: application/json; charset=utf-8' \
  -d '{"photo_codes": ["QB-Q01-1"], "note": "队列试跑：撤回 Q01，触发重新起算"}' | pp
echo
show_queue "撤回后最终积压顺序（核心）：Q02(v1) < Q03(v1) < Q04(v1) < Q05(v3) < Q01(v4)"

echo "==> 6. 失败示范：批次含不存在的 QB-GHOST -> 400，整批回滚、名单不动"
set +e
curl -sS -X POST "$BASE_URL/api/labels/correct" \
  -H 'Content-Type: application/json; charset=utf-8' \
  -d '{"items":[
        {"photo_code": "QB-Q02-1", "label": "无裂缝"},
        {"photo_code": "QB-GHOST", "label": "有裂缝"}
      ]}' \
  -w '\nHTTP_STATUS=%{http_code}\n'
set -e
echo
show_queue "失败批次之后：顺序与版本保持上一步不变"

echo "==> 7. 最终名单完整 JSON（可核对 read_tables 不含 photos/label_edits）"
curl -fsS --get "$BASE_URL/api/review/queue" \
  --data-urlencode "segment=$SEG" | pp
echo

echo "==> 8. 不带 segment：全部路段名单（同样按起始版号、点位号排序）"
curl -fsS --get "$BASE_URL/api/review/queue" | pp
echo

echo "==> 9. 未知路段 -> 404 示范"
set +e
curl -sS --get "$BASE_URL/api/review/queue" \
  --data-urlencode "segment=NO-SUCH-ROAD" \
  -w '\nHTTP_STATUS=%{http_code}\n'
set -e
echo

echo "完成。预期处理优先级（从最久等待开始）：Q02 -> Q03 -> Q04 -> Q05 -> Q01。"
echo "也可运行带断言的等价客户端： python3 examples/queue_demo.py --base-url $BASE_URL"
