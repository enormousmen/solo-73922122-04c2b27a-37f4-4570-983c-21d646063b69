"""FastAPI 入口：端口接线登记、MAC 整表补报、逐跳定位。"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request

from .db import Database
from .schemas import LinkIn, LocateIn, MacTableIn
from .trace import locate
from .util import fmt_time, parse_time


def create_app(db_path: str | None = None) -> FastAPI:
    path = db_path or os.environ.get("DB_PATH", "./locator.db")
    db = Database(path)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        db.close()

    app = FastAPI(
        title="接入口定位 API",
        version="1.0.0",
        description=(
            "终端掉线后，从汇聚交换机按 VLAN+MAC+故障时刻逐跳追到接入口。"
            "每跳只认截至故障时刻最后采集的 MAC 整表；整表到期、表项缺失、"
            "命中端口在采表后有改接、链路成环或证据断开时，返回已走路径和"
            "首个需复查的交换机。"
        ),
        lifespan=lifespan,
    )
    app.state.db = db
    app.state.default_start = os.environ.get("DEFAULT_START_SWITCH", "agg-sw")
    # 演示用：每跳之间停顿若干秒，制造可重复的读写交错窗口；0/未设置表示关闭
    app.state.hop_delay = float(os.environ.get("LOCATE_HOP_DELAY", "0"))

    # ---------- 健康检查 ----------

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    # ---------- 端口接线登记（历史一） ----------

    @app.post("/api/links", status_code=201)
    def create_link(body: LinkIn):
        eff = parse_time(body.effective_from)
        link_id = db.add_link(
            body.switch, body.port, body.link_type,
            body.neighbor_switch, body.neighbor_port, eff,
        )
        return {
            "id": link_id,
            "switch": body.switch,
            "port": body.port,
            "link_type": body.link_type,
            "neighbor_switch": body.neighbor_switch,
            "neighbor_port": body.neighbor_port,
            "effective_from": fmt_time(eff),
        }

    @app.get("/api/links")
    def list_links(switch: str | None = None, port: str | None = None):
        rows = db.list_links(switch=switch, port=port)
        return [
            {
                "id": r["id"],
                "switch": r["switch"],
                "port": r["port"],
                "link_type": r["link_type"],
                "neighbor_switch": r["neighbor_switch"],
                "neighbor_port": r["neighbor_port"],
                "effective_from": fmt_time(r["effective_from"]),
            }
            for r in rows
        ]

    # ---------- MAC 整表补报（历史二） ----------

    @app.post("/api/mac-tables", status_code=201)
    def create_mac_table(body: MacTableIn):
        collected = parse_time(body.collected_at)
        expires = parse_time(body.expires_at)
        entries = [(e.mac, e.vlan, e.port) for e in body.entries]
        table_id = db.add_mac_table(body.switch, collected, expires, entries)
        return {
            "id": table_id,
            "switch": body.switch,
            "collected_at": fmt_time(collected),
            "expires_at": fmt_time(expires),
            "entries": len(entries),
        }

    @app.get("/api/mac-tables")
    def list_mac_tables(switch: str | None = None):
        rows = db.list_tables(switch=switch)
        return [
            {
                "id": r["id"],
                "switch": r["switch"],
                "collected_at": fmt_time(r["collected_at"]),
                "expires_at": fmt_time(r["expires_at"]),
                "entry_count": r["entry_count"],
            }
            for r in rows
        ]

    @app.get("/api/mac-tables/{table_id}")
    def get_mac_table(table_id: int):
        tbl, entries = db.get_table(table_id)
        if tbl is None:
            raise HTTPException(status_code=404, detail="整表不存在")
        return {
            "id": tbl["id"],
            "switch": tbl["switch"],
            "collected_at": fmt_time(tbl["collected_at"]),
            "expires_at": fmt_time(tbl["expires_at"]),
            "entries": [dict(e) for e in entries],
        }

    # ---------- 定位 ----------

    @app.post("/api/locate")
    def locate_ep(body: LocateIn, request: Request):
        fault_ts = parse_time(body.fault_time)
        start = body.start_switch or request.app.state.default_start
        result = locate(db, start, body.mac, body.vlan, fault_ts,
                        hop_delay=request.app.state.hop_delay)
        return {
            "query": {
                "mac": body.mac,
                "vlan": body.vlan,
                "fault_time": fmt_time(fault_ts),
                "start_switch": start,
            },
            **result,
        }

    return app


app = create_app()
