#!/usr/bin/env bash
# 可重复演示：定位进行中发生补报 / 登记时的交错读写，验证两种误报均已修复。
#
# 背景：一次 /api/locate 是多跳循环。若定位查到一半时有人提交新的 MAC 整表
# 或接线登记，旧版本会把"定位开始后的新历史"与"开始前的旧历史"混用：
#   场景 A  —— 旧整表 + 新接线，在命中交换机上误报 port_recabled；
#   场景 B1 —— 新整表/新登记把追查引向开始时没有整表的交换机，误报 no_mac_table；
#   场景 B2 —— 同上，但对端整表里没有该 MAC，误报 mac_not_found。
# 修复后：每次定位以首次读取历史时已提交的记录为准（快照水位），进行中的
# 补报照常提交成功（201），但不影响本次定位；定位结束后的新查询才按原规则
# 使用补录数据。
#
# 用法：
#   bash scripts/demo-interleaving.sh                 # 自带本地服务（临时库，跑完即停）
#   BASE=http://localhost:8000 bash scripts/demo-interleaving.sh --remote
#     # 对已运行的服务（如 docker compose up）演示；该模式要求服务设置了
#     # LOCATE_HOP_DELAY=0.4（见 docker-compose.yml 中的说明），并使用独立
#     # 交换机命名空间，可对 append-only 数据卷重复执行、结论稳定。
set -euo pipefail

FAULT="2026-11-29T10:00:00+08:00"
HOP_DELAY="0.4"
PORT="${PORT:-8128}"
REMOTE=0
[ "${1:-}" = "--remote" ] && REMOTE=1
BASE="${BASE:-http://localhost:${PORT}}"

TMPDIR="$(mktemp -d)"
SERVER_PID=""
cleanup() { [ -n "$SERVER_PID" ] && kill "$SERVER_PID" 2>/dev/null || true; rm -rf "$TMPDIR"; }
trap cleanup EXIT

if [ "$REMOTE" -eq 0 ]; then
  echo "== 启动本地演示服务（每跳停顿 ${HOP_DELAY}s 制造交错窗口，临时库） =="
  # 日志重定向到文件，避免服务进程继承脚本管道导致外层 tail 挂住
  DB_PATH="$TMPDIR/demo.db" LOCATE_HOP_DELAY="$HOP_DELAY" \
    python3 -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" \
    --log-level warning >"$TMPDIR/server.log" 2>&1 &
  SERVER_PID=$!
  for _ in $(seq 1 50); do
    curl -fsS "$BASE/healthz" >/dev/null 2>&1 && break
    sleep 0.1
  done
  if ! curl -fsS "$BASE/healthz" >/dev/null 2>&1; then
    echo "本地服务启动失败，服务日志：" >&2; cat "$TMPDIR/server.log" >&2; exit 1
  fi
else
  echo "== 使用远端服务 $BASE（请确认其 LOCATE_HOP_DELAY=${HOP_DELAY}） =="
fi
curl -fsS "$BASE/healthz" | python3 -m json.tool

post() { curl -fsS --max-time 15 -X POST "$BASE$1" -H 'Content-Type: application/json' -d "$2"; }
assert_eq() { # desc actual expected
  if [ "$2" = "$3" ]; then echo "  [PASS] $1 = $2"; else
    echo "  [FAIL] $1：期望 $3，实际 $2"; exit 1; fi
}
summary() { python3 -c '
import json,sys
d=json.load(open(sys.argv[1]))
print(d["status"],
      (d["location"]["switch"]+" "+d["location"]["port"]) if d["location"]
      else (d["review"]["switch"]+"/"+d["review"]["reason"]),
      [h["table_id"] for h in d["path"]])' "$1"; }

# 后台发起定位，睡 $1 秒（让定位停在指定跳之前），再执行补报，最后收结果。
interleave() { # out_file sleep_before_writes; 后续参数为补报 payload 文件
  local out=$1 wait_s=$2; shift 2
  ( curl -fsS --max-time 15 -X POST "$BASE/api/locate" \
      -H 'Content-Type: application/json' -d "$LOCATE_BODY" > "$out" ) &
  local lp=$!
  sleep "$wait_s"
  for p in "$@"; do post "${p%%::*}" "$(cat "${p#*::}")" >/dev/null; echo "  补报已提交: ${p%%::*}"; done
  wait "$lp"
}

echo
echo "== 场景 A：查到一半补报新整表 + 新接线（旧代码会误报 port_recabled） =="
# 拓扑：aggA Gi1/0/1 -> accA1；accA1 Gi1/0/5 -> 终端。定位中给 accA1 补一份
# 09:55 采集、指向 Gi1/0/9 的新整表，并登记 Gi1/0/9 在 09:57 生效（落在改接窗口）。
post /api/links '{"switch":"aggA","port":"Gi1/0/1","link_type":"switch","neighbor_switch":"accA1","effective_from":"2026-11-29T08:00:00+08:00"}' >/dev/null
post /api/links '{"switch":"accA1","port":"Gi1/0/5","link_type":"terminal","effective_from":"2026-11-29T08:00:00+08:00"}' >/dev/null
post /api/mac-tables '{"switch":"aggA","collected_at":"2026-11-29T09:50:00+08:00","expires_at":"2026-11-29T10:50:00+08:00","entries":[{"mac":"00:11:22:33:44:01","vlan":10,"port":"Gi1/0/1"}]}' >/dev/null
post /api/mac-tables '{"switch":"accA1","collected_at":"2026-11-29T09:52:00+08:00","expires_at":"2026-11-29T10:52:00+08:00","entries":[{"mac":"00:11:22:33:44:01","vlan":10,"port":"Gi1/0/5"}]}' >/dev/null
cat > "$TMPDIR/a_table.json" <<'JSON'
{"switch":"accA1","collected_at":"2026-11-29T09:55:00+08:00","expires_at":"2026-11-29T10:55:00+08:00","entries":[{"mac":"00:11:22:33:44:01","vlan":10,"port":"Gi1/0/9"}]}
JSON
cat > "$TMPDIR/a_link.json" <<'JSON'
{"switch":"accA1","port":"Gi1/0/9","link_type":"terminal","effective_from":"2026-11-29T09:57:00+08:00"}
JSON
LOCATE_BODY='{"mac":"00:11:22:33:44:01","vlan":10,"fault_time":"'"$FAULT"'","start_switch":"aggA"}'
interleave "$TMPDIR/a.json" 0.6 \
  "/api/mac-tables::$TMPDIR/a_table.json" "/api/links::$TMPDIR/a_link.json"
echo -n "  进行中的定位: "; summary "$TMPDIR/a.json"
assert_eq "A 进行中定位状态" "$(python3 -c 'import json;print(json.load(open("'$TMPDIR'/a.json"))["status"])')" "located"
assert_eq "A 进行中定位入口" "$(python3 -c 'import json;d=json.load(open("'$TMPDIR'/a.json"));print(d["location"]["switch"],d["location"]["port"])')" "accA1 Gi1/0/5"
post /api/locate "$LOCATE_BODY" > "$TMPDIR/a2.json"
echo -n "  结束后的新查询: "; summary "$TMPDIR/a2.json"
assert_eq "A 新查询原因" "$(python3 -c 'import json;print(json.load(open("'$TMPDIR'/a2.json"))["review"]["reason"])')" "port_recabled"

echo
echo "== 场景 B1：定位开始后才补出的整表/接线把追查引向无整表的交换机 =="
# aggB1 快照内只有指向 accB11 的旧整表（证据完整）；定位中补登记 Gi1/0/2 ->
# accB12（09:45 生效，早于新整表采集，不触发改接窗口）并补 09:55 新整表。
post /api/links '{"switch":"aggB1","port":"Gi1/0/1","link_type":"switch","neighbor_switch":"accB11","effective_from":"2026-11-29T08:00:00+08:00"}' >/dev/null
post /api/links '{"switch":"accB11","port":"Gi1/0/5","link_type":"terminal","effective_from":"2026-11-29T08:00:00+08:00"}' >/dev/null
post /api/mac-tables '{"switch":"aggB1","collected_at":"2026-11-29T09:50:00+08:00","expires_at":"2026-11-29T10:50:00+08:00","entries":[{"mac":"00:11:22:33:44:02","vlan":10,"port":"Gi1/0/1"}]}' >/dev/null
post /api/mac-tables '{"switch":"accB11","collected_at":"2026-11-29T09:52:00+08:00","expires_at":"2026-11-29T10:52:00+08:00","entries":[{"mac":"00:11:22:33:44:02","vlan":10,"port":"Gi1/0/5"}]}' >/dev/null
cat > "$TMPDIR/b1_link.json" <<'JSON'
{"switch":"aggB1","port":"Gi1/0/2","link_type":"switch","neighbor_switch":"accB12","effective_from":"2026-11-29T09:45:00+08:00"}
JSON
cat > "$TMPDIR/b1_table.json" <<'JSON'
{"switch":"aggB1","collected_at":"2026-11-29T09:55:00+08:00","expires_at":"2026-11-29T10:55:00+08:00","entries":[{"mac":"00:11:22:33:44:02","vlan":10,"port":"Gi1/0/2"}]}
JSON
LOCATE_BODY='{"mac":"00:11:22:33:44:02","vlan":10,"fault_time":"'"$FAULT"'","start_switch":"aggB1"}'
interleave "$TMPDIR/b1.json" 0.2 \
  "/api/links::$TMPDIR/b1_link.json" "/api/mac-tables::$TMPDIR/b1_table.json"
echo -n "  进行中的定位: "; summary "$TMPDIR/b1.json"
assert_eq "B1 进行中定位状态" "$(python3 -c 'import json;print(json.load(open("'$TMPDIR'/b1.json"))["status"])')" "located"
assert_eq "B1 进行中定位入口" "$(python3 -c 'import json;d=json.load(open("'$TMPDIR'/b1.json"));print(d["location"]["switch"],d["location"]["port"])')" "accB11 Gi1/0/5"
post /api/locate "$LOCATE_BODY" > "$TMPDIR/b12.json"
echo -n "  结束后的新查询: "; summary "$TMPDIR/b12.json"
assert_eq "B1 新查询原因" "$(python3 -c 'import json;print(json.load(open("'$TMPDIR'/b12.json"))["review"]["reason"])')" "no_mac_table"

echo
echo "== 场景 B2：同上，但对端 accB22 有整表、只是没有该 MAC 表项 =="
post /api/links '{"switch":"aggB2","port":"Gi1/0/1","link_type":"switch","neighbor_switch":"accB21","effective_from":"2026-11-29T08:00:00+08:00"}' >/dev/null
post /api/links '{"switch":"accB21","port":"Gi1/0/5","link_type":"terminal","effective_from":"2026-11-29T08:00:00+08:00"}' >/dev/null
post /api/mac-tables '{"switch":"aggB2","collected_at":"2026-11-29T09:50:00+08:00","expires_at":"2026-11-29T10:50:00+08:00","entries":[{"mac":"00:11:22:33:44:03","vlan":10,"port":"Gi1/0/1"}]}' >/dev/null
post /api/mac-tables '{"switch":"accB21","collected_at":"2026-11-29T09:52:00+08:00","expires_at":"2026-11-29T10:52:00+08:00","entries":[{"mac":"00:11:22:33:44:03","vlan":10,"port":"Gi1/0/5"}]}' >/dev/null
# accB22 的整表不含目标 MAC（另一种"后续交换机缺项"）
post /api/mac-tables '{"switch":"accB22","collected_at":"2026-11-29T09:53:00+08:00","expires_at":"2026-11-29T10:53:00+08:00","entries":[{"mac":"aa:bb:cc:dd:ee:ff","vlan":10,"port":"Gi1/0/2"}]}' >/dev/null
cat > "$TMPDIR/b2_link.json" <<'JSON'
{"switch":"aggB2","port":"Gi1/0/2","link_type":"switch","neighbor_switch":"accB22","effective_from":"2026-11-29T09:45:00+08:00"}
JSON
cat > "$TMPDIR/b2_table.json" <<'JSON'
{"switch":"aggB2","collected_at":"2026-11-29T09:55:00+08:00","expires_at":"2026-11-29T10:55:00+08:00","entries":[{"mac":"00:11:22:33:44:03","vlan":10,"port":"Gi1/0/2"}]}
JSON
LOCATE_BODY='{"mac":"00:11:22:33:44:03","vlan":10,"fault_time":"'"$FAULT"'","start_switch":"aggB2"}'
interleave "$TMPDIR/b2.json" 0.2 \
  "/api/links::$TMPDIR/b2_link.json" "/api/mac-tables::$TMPDIR/b2_table.json"
echo -n "  进行中的定位: "; summary "$TMPDIR/b2.json"
assert_eq "B2 进行中定位状态" "$(python3 -c 'import json;print(json.load(open("'$TMPDIR'/b2.json"))["status"])')" "located"
assert_eq "B2 进行中定位入口" "$(python3 -c 'import json;d=json.load(open("'$TMPDIR'/b2.json"));print(d["location"]["switch"],d["location"]["port"])')" "accB21 Gi1/0/5"
post /api/locate "$LOCATE_BODY" > "$TMPDIR/b22.json"
echo -n "  结束后的新查询: "; summary "$TMPDIR/b22.json"
assert_eq "B2 新查询原因" "$(python3 -c 'import json;print(json.load(open("'$TMPDIR'/b22.json"))["review"]["reason"])')" "mac_not_found"

echo
echo "全部断言通过：进行中的定位只认开始时快照，补报成功提交且只影响之后的新查询。"
