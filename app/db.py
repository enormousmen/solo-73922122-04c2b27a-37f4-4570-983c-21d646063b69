"""SQLite 持久层：保存两类历史——端口接线登记史、交换机 MAC 整表采集史。"""
from __future__ import annotations

import sqlite3
import threading
import time
from types import SimpleNamespace

SCHEMA = """
CREATE TABLE IF NOT EXISTS port_links (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    switch          TEXT NOT NULL,           -- 本端交换机
    port            TEXT NOT NULL,           -- 本端端口
    link_type       TEXT NOT NULL CHECK (link_type IN ('terminal','switch')),
    neighbor_switch TEXT,                    -- link_type=switch 时的对端交换机
    neighbor_port   TEXT,                    -- 对端端口（可空）
    effective_from  REAL NOT NULL,           -- 接线生效时刻（epoch 秒）
    created_at      REAL NOT NULL            -- 登记入库时刻
);
CREATE INDEX IF NOT EXISTS idx_links_sw_port_eff
    ON port_links (switch, port, effective_from);

CREATE TABLE IF NOT EXISTS mac_tables (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    switch       TEXT NOT NULL,
    collected_at REAL NOT NULL,              -- 采集时刻
    expires_at   REAL NOT NULL,              -- 到期时刻
    created_at   REAL NOT NULL               -- 补报入库时刻
);
CREATE INDEX IF NOT EXISTS idx_tables_sw_col
    ON mac_tables (switch, collected_at);

CREATE TABLE IF NOT EXISTS mac_entries (
    table_id INTEGER NOT NULL REFERENCES mac_tables(id) ON DELETE CASCADE,
    mac      TEXT NOT NULL,                  -- 规范化小写冒号形式
    vlan     INTEGER NOT NULL,
    port     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_entries_table_mac
    ON mac_entries (table_id, mac, vlan);
"""


class Database:
    """单连接 + 锁的轻量封装；定位查询全是短事务，足够值班场景使用。"""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        if path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
        with self._lock, self._conn:
            self._conn.executescript(SCHEMA)

    def close(self):
        with self._lock:
            self._conn.close()

    # ---------- 写入 ----------

    def add_link(self, switch, port, link_type, neighbor_switch,
                 neighbor_port, effective_from) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO port_links"
                " (switch, port, link_type, neighbor_switch, neighbor_port,"
                "  effective_from, created_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (switch, port, link_type, neighbor_switch, neighbor_port,
                 effective_from, time.time()),
            )
            return cur.lastrowid

    def add_mac_table(self, switch, collected_at, expires_at, entries) -> int:
        """entries: [(mac, vlan, port), ...]，整表与表项同一事务提交。"""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO mac_tables (switch, collected_at, expires_at,"
                " created_at) VALUES (?,?,?,?)",
                (switch, collected_at, expires_at, time.time()),
            )
            table_id = cur.lastrowid
            self._conn.executemany(
                "INSERT INTO mac_entries (table_id, mac, vlan, port)"
                " VALUES (?,?,?,?)",
                [(table_id, mac, vlan, port) for mac, vlan, port in entries],
            )
            return table_id

    # ---------- 定位快照 ----------

    def snapshot(self):
        """取当前已提交记录的水位（两类表各自的最大行 id）。

        一次定位自始至终只认这份快照：定位进行中即使有补报整表 / 登记接线
        提交，也不会被本次定位读到，避免新旧历史混用造成的误报。补录记录
        的采集 / 生效时刻哪怕早于故障时刻，也只对快照之后才开始的查询生效。
        两条 MAX 在同一把锁内取，保证水位之间不会夹入写事务。
        """
        with self._lock:
            max_link = self._conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM port_links"
            ).fetchone()[0]
            max_table = self._conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM mac_tables"
            ).fetchone()[0]
        return SimpleNamespace(max_link_id=max_link, max_table_id=max_table)

    # ---------- 定位用读取 ----------

    def latest_mac_table(self, switch, fault_ts, snap=None):
        """截至故障时刻最后采到的整表（采集时刻相同取后入库的）。

        传入 snap 时只看快照水位以内、定位开始时已提交的整表。
        """
        with self._lock:
            if snap is not None:
                return self._conn.execute(
                    "SELECT * FROM mac_tables"
                    " WHERE switch=? AND collected_at<=? AND id<=?"
                    " ORDER BY collected_at DESC, id DESC LIMIT 1",
                    (switch, fault_ts, snap.max_table_id),
                ).fetchone()
            return self._conn.execute(
                "SELECT * FROM mac_tables"
                " WHERE switch=? AND collected_at<=?"
                " ORDER BY collected_at DESC, id DESC LIMIT 1",
                (switch, fault_ts),
            ).fetchone()

    def find_entry(self, table_id, mac, vlan):
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM mac_entries"
                " WHERE table_id=? AND mac=? AND vlan=?",
                (table_id, mac, vlan),
            ).fetchone()

    def has_recabling(self, switch, port, collected_at, fault_ts,
                      snap=None) -> bool:
        """命中端口在 (采表时刻, 故障时刻] 区间内是否存在任何改接登记。

        传入 snap 时只统计快照水位以内、定位开始时已提交的登记。
        """
        with self._lock:
            if snap is not None:
                row = self._conn.execute(
                    "SELECT 1 FROM port_links"
                    " WHERE switch=? AND port=?"
                    "   AND effective_from>? AND effective_from<=? AND id<=?"
                    " LIMIT 1",
                    (switch, port, collected_at, fault_ts,
                     snap.max_link_id),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT 1 FROM port_links"
                    " WHERE switch=? AND port=?"
                    "   AND effective_from>? AND effective_from<=?"
                    " LIMIT 1",
                    (switch, port, collected_at, fault_ts),
                ).fetchone()
            return row is not None

    def link_at(self, switch, port, ts, snap=None):
        """某端口在指定时刻生效的接线登记（生效时刻相同取后登记的）。

        传入 snap 时只取快照水位以内、定位开始时已提交的登记。
        """
        with self._lock:
            if snap is not None:
                return self._conn.execute(
                    "SELECT * FROM port_links"
                    " WHERE switch=? AND port=? AND effective_from<=? AND id<=?"
                    " ORDER BY effective_from DESC, id DESC LIMIT 1",
                    (switch, port, ts, snap.max_link_id),
                ).fetchone()
            return self._conn.execute(
                "SELECT * FROM port_links"
                " WHERE switch=? AND port=? AND effective_from<=?"
                " ORDER BY effective_from DESC, id DESC LIMIT 1",
                (switch, port, ts),
            ).fetchone()

    # ---------- 审计用读取 ----------

    def list_links(self, switch=None, port=None):
        sql = "SELECT * FROM port_links"
        cond, args = [], []
        if switch:
            cond.append("switch=?")
            args.append(switch)
        if port:
            cond.append("port=?")
            args.append(port)
        if cond:
            sql += " WHERE " + " AND ".join(cond)
        sql += " ORDER BY switch, port, effective_from, id"
        with self._lock:
            return self._conn.execute(sql, args).fetchall()

    def list_tables(self, switch=None):
        sql = ("SELECT t.*, (SELECT COUNT(*) FROM mac_entries e"
               " WHERE e.table_id=t.id) AS entry_count FROM mac_tables t")
        args = []
        if switch:
            sql += " WHERE t.switch=?"
            args.append(switch)
        sql += " ORDER BY t.switch, t.collected_at, t.id"
        with self._lock:
            return self._conn.execute(sql, args).fetchall()

    def get_table(self, table_id):
        with self._lock:
            tbl = self._conn.execute(
                "SELECT * FROM mac_tables WHERE id=?", (table_id,)
            ).fetchone()
            if tbl is None:
                return None, []
            entries = self._conn.execute(
                "SELECT mac, vlan, port FROM mac_entries"
                " WHERE table_id=? ORDER BY mac, vlan",
                (table_id,),
            ).fetchall()
            return tbl, entries
