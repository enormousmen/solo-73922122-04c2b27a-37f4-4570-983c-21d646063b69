"""定位进行中发生补报 / 登记时的快照一致性回归测试。

背景：一次 /api/locate 是多跳循环，每一跳都即时读库。若定位查到一半时
有人提交新的 MAC 整表或接线登记，旧代码会把"定位开始后的新历史"和
"开始前的旧历史"混着用，产生两类误报：

  A. 旧整表 + 新接线 -> 在窗口内误判端口改接（port_recabled）；
  B. 新补报的整表 / 登记把定位引到开始时没有证据的交换机上，
     在后续交换机误报缺项（mac_not_found / no_mac_table）。

约定：每次定位以首次读取历史时已提交的记录为准（快照水位）；定位结束前
提交的补报必须成功，但不影响本次定位，只供之后新发起的定位按原规则使用。
"""
from __future__ import annotations

import time

from app.db import Database
from app.trace import locate
from app.util import parse_time

FAULT = "2026-11-29T10:00:00+08:00"
MAC1 = "00:11:22:33:44:55"
BASE = "2026-11-29T08:00:00+08:00"
T = lambda s: parse_time(f"2026-11-29T{s}+08:00")  # noqa: E731


class InterleavingDB:
    """在指定方法被调用到指定次数时，先执行注入写入再放行原方法。"""

    def __init__(self, db: Database, trigger: str, fire_on: int, action):
        self._db = db
        self._trigger = trigger
        self._fire_on = fire_on
        self._action = action
        self._calls = 0
        self.fired = False

    def __getattr__(self, name):
        attr = getattr(self._db, name)
        if name != self._trigger or not callable(attr):
            return attr

        def wrapped(*args, **kwargs):
            self._calls += 1
            if self._calls == self._fire_on and not self.fired:
                self._action(self._db)
                self.fired = True
            return attr(*args, **kwargs)

        return wrapped


def _seed_two_hop(db: Database):
    """agg-sw -> acc-sw-1 -> 终端，两跳都有 10:00 仍有效的整表。"""
    db.add_link("agg-sw", "Gi1/0/1", "switch", "acc-sw-1", "Gi0/1", T("08:00"))
    db.add_link("acc-sw-1", "Gi1/0/5", "terminal", None, None, T("08:00"))
    db.add_mac_table("agg-sw", T("09:50"), T("10:50"),
                     [(MAC1, 10, "Gi1/0/1")])
    db.add_mac_table("acc-sw-1", T("09:52"), T("10:52"),
                     [(MAC1, 10, "Gi1/0/5")])


def _inject_newer_table_and_recable(db: Database):
    """定位期间补报：acc-sw-1 新整表指向新端口 + 该端口的改接登记。

    新整表采集时刻 09:55（晚于旧表 09:52），新登记 09:57 生效，落在
    (09:55, 10:00] 窗口内。若新旧混用：选新表 -> 命中 Gi1/0/9 -> 误报改接。
    """
    db.add_mac_table("acc-sw-1", T("09:55"), T("10:55"),
                     [(MAC1, 10, "Gi1/0/9")])
    db.add_link("acc-sw-1", "Gi1/0/9", "terminal", None, None, T("09:57"))


# ---------- 误报 A：旧整表 + 新接线，误报端口改接 ----------

def test_interleaving_a_no_false_port_recabled():
    db = Database(":memory:")
    _seed_two_hop(db)
    # 第 2 跳首次读取整表时注入补报（模拟定位查到一半，对端交换机数据刚提交）
    proxy = InterleavingDB(db, "latest_mac_table", 2,
                           _inject_newer_table_and_recable)

    res = locate(proxy, "agg-sw", MAC1, 10, parse_time(FAULT))

    assert proxy.fired, "交错写入应当确实发生在定位过程中"
    # 本次定位只认开始时的快照：用旧整表，正常定位成功，不得误报 port_recabled
    assert res["status"] == "located", res
    assert res["location"] == {"switch": "acc-sw-1", "port": "Gi1/0/5"}
    assert [h["table_id"] for h in res["path"]] == [1, 2]

    # 补报已成功提交，审计可见
    assert len(db.list_tables(switch="acc-sw-1")) == 2
    assert len(db.list_links(switch="acc-sw-1", port="Gi1/0/9")) == 1

    # 定位结束后再发起的新查询按原规则使用新历史：新表指向 Gi1/0/9，
    # 而 09:57 有改接登记 -> 按既有规则停在该机（这是规则本身的正确结论）
    res2 = locate(db, "agg-sw", MAC1, 10, parse_time(FAULT))
    assert res2["status"] == "stopped"
    assert res2["review"]["switch"] == "acc-sw-1"
    assert res2["review"]["reason"] == "port_recabled"


# ---------- 误报 B：新整表 / 新登记把追查引到开始时无证据的交换机 ----------

def _seed_split_path(db: Database):
    """agg-sw 旧整表指向 Gi1/0/1（acc-sw-1，有完整证据）。"""
    db.add_link("agg-sw", "Gi1/0/1", "switch", "acc-sw-1", "Gi0/1", T("08:00"))
    db.add_link("acc-sw-1", "Gi1/0/5", "terminal", None, None, T("08:00"))
    db.add_mac_table("agg-sw", T("09:50"), T("10:50"),
                     [(MAC1, 10, "Gi1/0/1")])
    db.add_mac_table("acc-sw-1", T("09:52"), T("10:52"),
                     [(MAC1, 10, "Gi1/0/5")])


def _inject_redirect_to_unproven_switch(db: Database):
    """定位期间补报：agg-sw 新整表把 MAC 指向 Gi1/0/2，并补登记去 acc-sw-2。

    acc-sw-2 在定位开始时没有任何整表（或整表里没有该 MAC）。若新旧混用：
    第 1 跳选新表走到 acc-sw-2 -> 在后续交换机误报缺项。
    """
    # 接线生效时刻 09:45，早于新整表采集 09:55，不会触发改接窗口；
    # 但该登记在定位开始时尚未提交，进行中的定位不得据此转向。
    db.add_link("agg-sw", "Gi1/0/2", "switch", "acc-sw-2", "Gi0/1",
                T("09:45"))
    db.add_mac_table("agg-sw", T("09:55"), T("10:55"),
                     [(MAC1, 10, "Gi1/0/2")])


def test_interleaving_b1_no_false_missing_table():
    db = Database(":memory:")
    _seed_split_path(db)  # acc-sw-2 没有任何整表
    # 第 1 跳选表前注入：旧代码会在第 1 跳读到新表/新登记，转向 acc-sw-2
    proxy = InterleavingDB(db, "latest_mac_table", 1,
                           _inject_redirect_to_unproven_switch)

    res = locate(proxy, "agg-sw", MAC1, 10, parse_time(FAULT))

    assert proxy.fired
    # 快照内 agg-sw 只有旧整表（#1）指向 acc-sw-1，证据完整，应定位成功
    assert res["status"] == "located", res
    assert res["location"] == {"switch": "acc-sw-1", "port": "Gi1/0/5"}
    assert res["path"][0]["table_id"] == 1

    # 补报提交后的新查询按原规则走新表 -> acc-sw-2 无整表 -> no_mac_table
    res2 = locate(db, "agg-sw", MAC1, 10, parse_time(FAULT))
    assert res2["status"] == "stopped"
    assert res2["review"]["switch"] == "acc-sw-2"
    assert res2["review"]["reason"] == "no_mac_table"


def test_interleaving_b2_no_false_mac_not_found():
    db = Database(":memory:")
    _seed_split_path(db)
    # acc-sw-2 有整表但不含该 MAC/VLAN（另一种"后续交换机缺项"）
    db.add_mac_table("acc-sw-2", T("09:53"), T("10:53"),
                     [("aa:bb:cc:dd:ee:ff", 10, "Gi1/0/2")])
    proxy = InterleavingDB(db, "latest_mac_table", 1,
                           _inject_redirect_to_unproven_switch)

    res = locate(proxy, "agg-sw", MAC1, 10, parse_time(FAULT))

    assert proxy.fired
    assert res["status"] == "located", res
    assert res["location"] == {"switch": "acc-sw-1", "port": "Gi1/0/5"}

    # 提交后的新查询：新表引到 acc-sw-2，该机整表缺该 MAC -> mac_not_found
    res2 = locate(db, "agg-sw", MAC1, 10, parse_time(FAULT))
    assert res2["status"] == "stopped"
    assert res2["review"]["switch"] == "acc-sw-2"
    assert res2["review"]["reason"] == "mac_not_found"


# ---------- 补录时刻早于故障也不影响进行中的定位 ----------

def test_backdated_records_ignored_by_inflight_locate():
    db = Database(":memory:")
    _seed_two_hop(db)

    def inject_backdated(db):
        # 采集时刻 / 生效时刻都早于故障，甚至早于旧整表——但提交发生在定位中
        db.add_mac_table("acc-sw-1", T("09:40"), T("10:40"),
                         [(MAC1, 10, "Gi1/0/9")])
        db.add_link("acc-sw-1", "Gi1/0/5", "switch", "acc-sw-9", None,
                    T("09:45"))

    proxy = InterleavingDB(db, "latest_mac_table", 2, inject_backdated)
    res = locate(proxy, "agg-sw", MAC1, 10, parse_time(FAULT))
    assert proxy.fired
    # 旧快照下原结论不变：定位成功
    assert res["status"] == "located", res
    assert res["location"] == {"switch": "acc-sw-1", "port": "Gi1/0/5"}


# ---------- HTTP 层：写入在定位响应前返回 201，且不改变本次定位结论 ----------

def _free_port() -> int:
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_http_interleaving_writes_commit_but_snapshot_holds(tmp_path):
    """真实 uvicorn + 真实 HTTP：定位期间写入成功提交，但本次结论不变。"""
    import threading

    import httpx
    import uvicorn

    from app.main import create_app

    db_file = tmp_path / "integ.db"
    app = create_app(str(db_file))
    app.state.hop_delay = 0.4  # 两跳定位约 0.8s，给中途写入留出确定窗口
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        # 等服务就绪
        for _ in range(50):
            try:
                if httpx.get(f"{base}/healthz", timeout=1).status_code == 200:
                    break
            except httpx.TransportError:
                time.sleep(0.05)

        with httpx.Client(base_url=base, timeout=10) as cli:
            assert cli.post("/api/links", json={
                "switch": "agg-sw", "port": "Gi1/0/1", "link_type": "switch",
                "neighbor_switch": "acc-sw-1",
                "effective_from": BASE}).status_code == 201
            assert cli.post("/api/links", json={
                "switch": "acc-sw-1", "port": "Gi1/0/5",
                "link_type": "terminal",
                "effective_from": BASE}).status_code == 201
            assert cli.post("/api/mac-tables", json={
                "switch": "agg-sw",
                "collected_at": "2026-11-29T09:50:00+08:00",
                "expires_at": "2026-11-29T10:50:00+08:00",
                "entries": [{"mac": MAC1, "vlan": 10,
                             "port": "Gi1/0/1"}]}).status_code == 201
            assert cli.post("/api/mac-tables", json={
                "switch": "acc-sw-1",
                "collected_at": "2026-11-29T09:52:00+08:00",
                "expires_at": "2026-11-29T10:52:00+08:00",
                "entries": [{"mac": MAC1, "vlan": 10,
                             "port": "Gi1/0/5"}]}).status_code == 201

            locate_body = {"mac": MAC1, "vlan": 10, "fault_time": FAULT}
            holder = {}

            def run_locate():
                holder["resp"] = cli.post("/api/locate", json=locate_body)

            t = threading.Thread(target=run_locate)
            t.start()
            time.sleep(0.45)  # 定位已过第 1 跳、尚未读 acc-sw-1

            # 两类补报都在定位响应前完成提交并返回 201
            assert cli.post("/api/mac-tables", json={
                "switch": "acc-sw-1",
                "collected_at": "2026-11-29T09:55:00+08:00",
                "expires_at": "2026-11-29T10:55:00+08:00",
                "entries": [{"mac": MAC1, "vlan": 10,
                             "port": "Gi1/0/9"}]}).status_code == 201
            assert cli.post("/api/links", json={
                "switch": "acc-sw-1", "port": "Gi1/0/9",
                "link_type": "terminal",
                "effective_from": "2026-11-29T09:57:00+08:00",
                }).status_code == 201
            t.join()

            body = holder["resp"].json()
            assert holder["resp"].status_code == 200
            # 进行中的定位仍按开始时的历史得出结论
            assert body["status"] == "located"
            assert body["location"] == {
                "switch": "acc-sw-1", "port": "Gi1/0/5"}

            # 之后的新定位才看得到补报，并按原规则因改接窗口停下
            again = cli.post("/api/locate", json=locate_body).json()
            assert again["status"] == "stopped"
            assert again["review"]["reason"] == "port_recabled"
    finally:
        server.should_exit = True
        thread.join(timeout=5)
