"""逐跳定位核心逻辑。

规则（与运维约定一一对应）：
1. 每一跳只认该交换机截至故障时刻最后采到的 MAC 整表；
   整表在故障时刻已到期、或表内没有该 MAC/VLAN 表项，就停在这台交换机。
2. 命中的端口若在 (采表时刻, 故障时刻] 内有任何改接登记，该表项不可信——
   即使之后又接回原处——同样停在这台交换机；其他端口的改接不影响本跳。
3. 端口接线取故障时刻生效的登记：terminal -> 定位成功；
   switch -> 沿交换机间链路走到下一台，继续。
4. 回到已访问过的交换机（环路）或证据断开时，返回已走路径和
   首个需复查的交换机及原因。

一致性：每次定位以**首次读取历史时已提交的记录**为准——开始时取一份快照
水位，整表选择、改接核对、生效接线查询和后续交换机的追查都只用快照内的
记录。定位进行中提交的整表补报 / 接线登记不影响本次定位（哪怕补录的采集
或生效时刻早于故障时刻），只供提交完成后才开始的新查询按原规则使用。
"""
from __future__ import annotations

import time

from .util import fmt_time

MAX_HOPS = 64  # 保险丝；正常情况下环路检测会先触发


def locate(db, start_switch: str, mac: str, vlan: int, fault_ts: float,
           hop_delay: float = 0.0) -> dict:
    # 首次读取历史前固定快照：本次定位全程不混入定位期间新提交的记录。
    snap = db.snapshot()
    path: list[dict] = []
    visited: list[str] = []
    current = start_switch

    while True:
        if hop_delay:  # 仅演示用：拉开各跳间隔，便于交错写入；默认关闭
            time.sleep(hop_delay)
        if current in visited:
            cycle = visited[visited.index(current):] + [current]
            return _stopped(
                path, current, "loop_detected",
                "沿交换机间链路回到已访问过的交换机，链路成环: "
                + " -> ".join(cycle),
            )
        if len(visited) >= MAX_HOPS:
            return _stopped(path, current, "max_hops_exceeded",
                            f"跳数超过安全上限 {MAX_HOPS}")
        visited.append(current)

        tbl = db.latest_mac_table(current, fault_ts, snap)
        if tbl is None:
            return _stopped(
                path, current, "no_mac_table",
                f"{current} 在故障时刻之前没有任何 MAC 整表采集记录",
            )

        hop = {
            "hop": len(path) + 1,
            "switch": current,
            "table_id": tbl["id"],
            "table_collected_at": fmt_time(tbl["collected_at"]),
            "table_expires_at": fmt_time(tbl["expires_at"]),
        }

        if tbl["expires_at"] <= fault_ts:
            hop["stopped_here"] = True
            path.append(hop)
            return _stopped(
                path, current, "mac_table_expired",
                f"{current} 最后一份整表（#{tbl['id']}）采于 "
                f"{hop['table_collected_at']}，{hop['table_expires_at']} 已到期，"
                "早于故障时刻，不可采信",
            )

        entry = db.find_entry(tbl["id"], mac, vlan)
        if entry is None:
            hop["stopped_here"] = True
            path.append(hop)
            return _stopped(
                path, current, "mac_not_found",
                f"{current} 最后一份整表（#{tbl['id']}）中没有 "
                f"MAC {mac} / VLAN {vlan} 的表项",
            )

        port = entry["port"]
        hop["out_port"] = port

        if db.has_recabling(current, port, tbl["collected_at"], fault_ts,
                            snap):
            hop["stopped_here"] = True
            path.append(hop)
            return _stopped(
                path, current, "port_recabled",
                f"{current} 端口 {port} 在采表（{hop['table_collected_at']}）之后、"
                "故障时刻之前有改接登记，该 MAC 表项不可信"
                "（即使之后接回原处也不能用）",
            )

        link = db.link_at(current, port, fault_ts, snap)
        if link is None:
            hop["stopped_here"] = True
            path.append(hop)
            return _stopped(
                path, current, "no_cabling_record",
                f"{current} 端口 {port} 在故障时刻之前没有任何接线登记，"
                "无法判断去向",
            )

        hop["link_type"] = link["link_type"]
        if link["link_type"] == "terminal":
            path.append(hop)
            return {
                "status": "located",
                "location": {"switch": current, "port": port},
                "path": path,
                "review": None,
            }

        hop["next_switch"] = link["neighbor_switch"]
        hop["next_port"] = link["neighbor_port"]
        path.append(hop)
        current = link["neighbor_switch"]


def _stopped(path, switch, reason, detail) -> dict:
    return {
        "status": "stopped",
        "location": None,
        "path": path,
        "review": {"switch": switch, "reason": reason, "detail": detail},
    }
