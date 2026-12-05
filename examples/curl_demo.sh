#!/usr/bin/env bash
# 裂缝复盘接口 · 可试跑 curl 序列（不依赖 jq；可用 python3 -m json.tool 美化）
# 用法： bash examples/curl_demo.sh [BASE_URL]
set -euo pipefail

BASE_URL="${1:-${BASE_URL:-http://127.0.0.1:8000}}"
SEG_A="G108-K12-K18"
SEG_B="G205-K03-K09"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

pp() {
  if command -v python3 >/dev/null 2>&1; then
    python3 -m json.tool --no-ensure-ascii 2>/dev/null || cat
  else
    cat
  fi
}

echo "==> 0. 健康检查: $BASE_URL/health"
curl -fsS "$BASE_URL/health" | pp

echo; echo "==> 1. 清空旧演示数据（便于重复试跑）"
curl -fsS -X POST "$BASE_URL/api/admin/reset" | pp

echo; echo "==> 2. 导入样例批次 examples/sample_photos.json"
curl -fsS -X POST "$BASE_URL/api/import" \
  -H 'Content-Type: application/json; charset=utf-8' \
  --data-binary @"$HERE/sample_photos.json" | pp

echo; echo "==> 3. 基线统计（路段 $SEG_A）"
curl -fsS --get "$BASE_URL/api/review/statistics" \
  --data-urlencode "segment=$SEG_A" | pp

echo; echo "==> 4. 成批更正 4 张照片（P005/P006/P008/P010）"
curl -fsS -X POST "$BASE_URL/api/labels/correct" \
  -H 'Content-Type: application/json; charset=utf-8' \
  -d '{
    "note": "curl 试跑：复检成批更正",
    "items": [
      {"photo_code": "P005", "label": "无裂缝"},
      {"photo_code": "P006", "label": "有裂缝"},
      {"photo_code": "P008", "label": "有裂缝"},
      {"photo_code": "P010", "label": "无裂缝"}
    ]
  }' | pp

echo; echo "==> 5. 更正后中间统计（新模型对现行标签应为 0 误判）"
curl -fsS --get "$BASE_URL/api/review/statistics" \
  --data-urlencode "segment=$SEG_A" | pp

echo; echo "==> 6. 撤回 P008 的更正（恢复初审）"
curl -fsS -X POST "$BASE_URL/api/labels/withdraw" \
  -H 'Content-Type: application/json; charset=utf-8' \
  -d '{"photo_codes": ["P008"], "note": "curl 试跑：撤回"}' | pp

echo; echo "==> 7. 最终统计：两种顺序的分步差值与归因"
curl -fsS --get "$BASE_URL/api/review/statistics" \
  --data-urlencode "segment=$SEG_A" | pp

echo; echo "==> 8. 另一路段 $SEG_B 与路段清单"
curl -fsS --get "$BASE_URL/api/review/statistics" \
  --data-urlencode "segment=$SEG_B" | pp
curl -fsS "$BASE_URL/api/segments" | pp

echo; echo "==> 9. 点位明细（仅纳入点）与 P008 改标历史"
curl -fsS --get "$BASE_URL/api/review/points" \
  --data-urlencode "segment=$SEG_A" \
  --data-urlencode "eligible_only=true" | pp
curl -fsS --get "$BASE_URL/api/labels/edits" \
  --data-urlencode "photo_code=P008" | pp

echo; echo "==> 10. 失败示范：批次里含不存在的照片号 -> 400，整批回滚"
set +e
curl -sS -X POST "$BASE_URL/api/labels/correct" \
  -H 'Content-Type: application/json; charset=utf-8' \
  -d '{"items":[{"photo_code":"P001","label":"无裂缝"},{"photo_code":"P-NOPE","label":"有裂缝"}]}' \
  -w '\nHTTP_STATUS=%{http_code}\n'
set -e

echo; echo "==> 11. 交班积压队列：按路段 $SEG_A 查待复核点"
echo "    （按本轮起始 data_version 从早到晚、同版按点位号；本序列终态 8 个点全部 v1，"
echo "     A3 因 P005 已更正为无裂缝而出队；想看跨版本排序见 review_queue_demo.sh）"
curl -fsS --get "$BASE_URL/api/review/queue" \
  --data-urlencode "segment=$SEG_A" | pp

echo; echo "完成。也可以打开交互式文档： $BASE_URL/docs"
