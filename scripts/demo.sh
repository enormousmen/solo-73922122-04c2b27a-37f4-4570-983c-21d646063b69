#!/usr/bin/env bash
# 端到端演示：对运行中的服务灌入拓扑与整表，跑"查到接入口"和"中途停下"两个场景。
# 用法: bash scripts/demo.sh [BASE_URL]   （默认 http://localhost:8000）
set -euo pipefail

BASE="${1:-http://localhost:8000}"
pp() { python3 -m json.tool --no-ensure-ascii; }

echo "== 0. 健康检查 =="
curl -fsS "$BASE/healthz" | pp

echo
echo "== 1. 登记端口接线（生效时刻 08:00） =="
# agg-sw Gi1/0/1 接交换机 acc-sw-1；acc-sw-1 Gi1/0/5 接终端
curl -fsS -X POST "$BASE/api/links" -H 'Content-Type: application/json' -d '{
  "switch": "agg-sw", "port": "Gi1/0/1", "link_type": "switch",
  "neighbor_switch": "acc-sw-1", "neighbor_port": "Gi0/1",
  "effective_from": "2026-11-29T08:00:00+08:00"}' | pp
curl -fsS -X POST "$BASE/api/links" -H 'Content-Type: application/json' -d '{
  "switch": "acc-sw-1", "port": "Gi1/0/5", "link_type": "terminal",
  "effective_from": "2026-11-29T08:00:00+08:00"}' | pp
# agg-sw Gi1/0/2 接 acc-sw-2（场景二用）
curl -fsS -X POST "$BASE/api/links" -H 'Content-Type: application/json' -d '{
  "switch": "agg-sw", "port": "Gi1/0/2", "link_type": "switch",
  "neighbor_switch": "acc-sw-2", "neighbor_port": "Gi0/1",
  "effective_from": "2026-11-29T08:00:00+08:00"}' | pp

echo
echo "== 2. 补报 MAC 整表（采集/到期时刻） =="
curl -fsS -X POST "$BASE/api/mac-tables" -H 'Content-Type: application/json' -d '{
  "switch": "agg-sw",
  "collected_at": "2026-11-29T09:50:00+08:00",
  "expires_at":   "2026-11-29T10:50:00+08:00",
  "entries": [
    {"mac": "00:11:22:33:44:55", "vlan": 10, "port": "Gi1/0/1"},
    {"mac": "aa:bb:cc:dd:ee:ff", "vlan": 20, "port": "Gi1/0/2"}
  ]}' | pp
curl -fsS -X POST "$BASE/api/mac-tables" -H 'Content-Type: application/json' -d '{
  "switch": "acc-sw-1",
  "collected_at": "2026-11-29T09:52:00+08:00",
  "expires_at":   "2026-11-29T10:52:00+08:00",
  "entries": [
    {"mac": "00:11:22:33:44:55", "vlan": 10, "port": "Gi1/0/5"}
  ]}' | pp
# acc-sw-2 的整表 09:30 已到期（场景二：证据断在这里）
curl -fsS -X POST "$BASE/api/mac-tables" -H 'Content-Type: application/json' -d '{
  "switch": "acc-sw-2",
  "collected_at": "2026-11-29T08:30:00+08:00",
  "expires_at":   "2026-11-29T09:30:00+08:00",
  "entries": [
    {"mac": "aa:bb:cc:dd:ee:ff", "vlan": 20, "port": "Gi1/0/2"}
  ]}' | pp

echo
echo "== 3. 场景一：查到接入口（agg-sw -> acc-sw-1 -> Gi1/0/5） =="
curl -fsS -X POST "$BASE/api/locate" -H 'Content-Type: application/json' -d '{
  "mac": "00:11:22:33:44:55", "vlan": 10,
  "fault_time": "2026-11-29T10:00:00+08:00"}' | pp

echo
echo "== 4. 场景二：中途停下（acc-sw-2 整表已到期） =="
curl -fsS -X POST "$BASE/api/locate" -H 'Content-Type: application/json' -d '{
  "mac": "aa:bb:cc:dd:ee:ff", "vlan": 20,
  "fault_time": "2026-11-29T10:00:00+08:00"}' | pp
