#!/usr/bin/env bash
# 端到端演示：活字排印调度。
# 用法：BASE=http://localhost:8000 bash scripts/demo.sh
set -euo pipefail
BASE="${BASE:-http://localhost:8000}"
j() { python3 -m json.tool --no-ensure-ascii 2>/dev/null || cat; }

echo "== 0. 清场 =="
curl -sS -X POST "$BASE/admin/reset" | j; echo

echo "== 1. 登记活字（甲×3 乙×1），登记两页（都需「甲甲」，争字） =="
curl -sS -X POST "$BASE/sorts" -H 'Content-Type: application/json' \
  -d '{"sorts":{"甲":3,"乙":1}}' | j; echo
curl -sS -X POST "$BASE/pages" -H 'Content-Type: application/json' \
  -d '{"page_id":"p1","body":"甲 甲\n"}' | j; echo          # 空白不占字，需甲×2
curl -sS -X POST "$BASE/pages" -H 'Content-Type: application/json' \
  -d '{"page_id":"p2","body":"甲甲乙"}' | j; echo           # 需甲×2 乙×1

echo "== 2. 现在可排的页 =="
curl -sS "$BASE/pages/lockable" | j; echo

echo "== 3. p1 锁版（一次领齐，开第 1 印次） =="
curl -sS -X POST "$BASE/pages/p1/lock" | j; echo

echo "== 4. p2 再锁：甲只剩 1 枚，缺字 409，不超领 =="
curl -sS -i -X POST "$BASE/pages/p2/lock" | head -1
curl -sS -X POST "$BASE/pages/p2/lock" | j; echo

echo "== 5. p1 报印成（默认策略：此时拆版归字） =="
curl -sS -X POST "$BASE/pages/p1/printed" -H 'Content-Type: application/json' \
  -d '{"run_no":1}' | j; echo

echo "== 6. 归字后 p2 活字齐了，可排并锁版 =="
curl -sS "$BASE/pages/lockable" | j; echo
curl -sS -X POST "$BASE/pages/p2/lock" | j; echo

echo "== 7. p1 抽检退样；版已拆，重印需重新领字 =="
curl -sS -X POST "$BASE/pages/p1/inspection" -H 'Content-Type: application/json' \
  -d '{"run_no":1,"ok":false,"reason":"墨色不匀"}' | j; echo
curl -sS "$BASE/reprints" | j; echo

echo "== 8. 活字被 p2 占着，p1 请印重印 -> 缺字等待 409 =="
curl -sS -i -X POST "$BASE/pages/p1/reprint" | head -1
curl -sS -X POST "$BASE/pages/p1/reprint" | j; echo

echo "== 9. p2 印成、抽检通过并归字 =="
curl -sS -X POST "$BASE/pages/p2/printed" -H 'Content-Type: application/json' \
  -d '{"run_no":1}' | j
curl -sS -X POST "$BASE/pages/p2/inspection" -H 'Content-Type: application/json' \
  -d '{"run_no":1,"ok":true}' | j; echo

echo "== 10. p1 重新领字重印，另开第 2 印次；旧印次迟报被拒收 =="
curl -sS -X POST "$BASE/pages/p1/reprint" | j; echo
curl -sS -i -X POST "$BASE/pages/p1/printed" -H 'Content-Type: application/json' \
  -d '{"run_no":1}' | head -1                                       # 旧回报 409
curl -sS -X POST "$BASE/pages/p1/printed" -H 'Content-Type: application/json' \
  -d '{"run_no":2}' | j                                             # 当前印次照办
echo
echo "== 11. 总览与流水 =="
curl -sS "$BASE/status" | j
curl -sS "$BASE/events?limit=20" | j
