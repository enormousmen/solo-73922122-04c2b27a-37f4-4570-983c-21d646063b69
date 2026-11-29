"""关键定位场景测试。

拓扑（除单独说明外）：
    agg-sw  Gi1/0/1  <-->  acc-sw-1 Gi0/1
    acc-sw-1 Gi1/0/5 --->  终端（接入口）
    acc-sw-1 Gi1/0/9 --->  终端（无关端口，用于"其他端口改接不影响"用例）

故障时刻固定为 2026-11-29T10:00:00+08:00。
"""
import pytest
from fastapi.testclient import TestClient

from app.main import create_app

FAULT = "2026-11-29T10:00:00+08:00"
MAC1 = "00:11:22:33:44:55"
BASE = "2026-11-29T08:00:00+08:00"


@pytest.fixture()
def client():
    app = create_app(":memory:")
    with TestClient(app) as c:
        yield c


# ---------- 造数辅助 ----------

def add_link(c, switch, port, link_type, eff=BASE, neighbor=None, neighbor_port=None):
    body = {"switch": switch, "port": port, "link_type": link_type,
            "effective_from": eff}
    if neighbor is not None:
        body["neighbor_switch"] = neighbor
    if neighbor_port is not None:
        body["neighbor_port"] = neighbor_port
    r = c.post("/api/links", json=body)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def add_table(c, switch, collected, expires, entries):
    r = c.post("/api/mac-tables", json={
        "switch": switch, "collected_at": collected, "expires_at": expires,
        "entries": [{"mac": m, "vlan": v, "port": p} for m, v, p in entries],
    })
    assert r.status_code == 201, r.text
    return r.json()["id"]


def locate(c, mac=MAC1, vlan=10, fault=FAULT, start=None):
    body = {"mac": mac, "vlan": vlan, "fault_time": fault}
    if start:
        body["start_switch"] = start
    r = c.post("/api/locate", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def seed_two_hop(c):
    """标准两跳拓扑：agg-sw -> acc-sw-1 -> 终端。"""
    add_link(c, "agg-sw", "Gi1/0/1", "switch", neighbor="acc-sw-1",
             neighbor_port="Gi0/1")
    add_link(c, "acc-sw-1", "Gi1/0/5", "terminal")
    t1 = add_table(c, "agg-sw", "2026-11-29T09:50:00+08:00",
                   "2026-11-29T10:50:00+08:00", [(MAC1, 10, "Gi1/0/1")])
    t2 = add_table(c, "acc-sw-1", "2026-11-29T09:52:00+08:00",
                   "2026-11-29T10:52:00+08:00", [(MAC1, 10, "Gi1/0/5")])
    return t1, t2


# ---------- 场景测试 ----------

def test_located_two_hops(client):
    """查到接入口：agg-sw -> acc-sw-1 -> Gi1/0/5 终端。"""
    t1, t2 = seed_two_hop(client)
    res = locate(client)
    assert res["status"] == "located"
    assert res["location"] == {"switch": "acc-sw-1", "port": "Gi1/0/5"}
    assert res["review"] is None
    assert [h["switch"] for h in res["path"]] == ["agg-sw", "acc-sw-1"]
    assert res["path"][0]["table_id"] == t1
    assert res["path"][0]["next_switch"] == "acc-sw-1"
    assert res["path"][1]["table_id"] == t2
    assert res["path"][1]["link_type"] == "terminal"
    # 查询回显：MAC 规范化、默认起始交换机
    assert res["query"]["mac"] == MAC1
    assert res["query"]["start_switch"] == "agg-sw"


def test_stop_table_expired(client):
    """整表到期：acc-sw-1 最后一份整表在故障时刻前已到期，停在该机。"""
    add_link(client, "agg-sw", "Gi1/0/1", "switch", neighbor="acc-sw-1")
    add_link(client, "acc-sw-1", "Gi1/0/5", "terminal")
    add_table(client, "agg-sw", "2026-11-29T09:50:00+08:00",
              "2026-11-29T10:50:00+08:00", [(MAC1, 10, "Gi1/0/1")])
    add_table(client, "acc-sw-1", "2026-11-29T08:30:00+08:00",
              "2026-11-29T09:30:00+08:00", [(MAC1, 10, "Gi1/0/5")])
    res = locate(client)
    assert res["status"] == "stopped"
    assert res["location"] is None
    assert res["review"]["switch"] == "acc-sw-1"
    assert res["review"]["reason"] == "mac_table_expired"
    assert len(res["path"]) == 2
    assert res["path"][-1]["stopped_here"] is True


def test_stop_recabled_even_if_restored(client):
    """采表后端口改接过又接回原处：记录仍不可用，停在该机。"""
    t1, t2 = seed_two_hop(client)
    # 09:55 改接去别处，09:57 又接回终端（与原接线一致）——均在采表 09:52 之后
    add_link(client, "acc-sw-1", "Gi1/0/5", "switch",
             eff="2026-11-29T09:55:00+08:00", neighbor="acc-sw-9")
    add_link(client, "acc-sw-1", "Gi1/0/5", "terminal",
             eff="2026-11-29T09:57:00+08:00")
    res = locate(client)
    assert res["status"] == "stopped"
    assert res["review"]["switch"] == "acc-sw-1"
    assert res["review"]["reason"] == "port_recabled"
    assert res["path"][-1]["out_port"] == "Gi1/0/5"
    assert res["path"][-1]["stopped_here"] is True


def test_other_port_recabled_not_affected(client):
    """同一台交换机上其他端口在窗口内改接，不影响本跳定位。"""
    seed_two_hop(client)
    add_link(client, "acc-sw-1", "Gi1/0/9", "terminal")
    add_link(client, "acc-sw-1", "Gi1/0/9", "switch",
             eff="2026-11-29T09:55:00+08:00", neighbor="acc-sw-9")
    res = locate(client)
    assert res["status"] == "located"
    assert res["location"] == {"switch": "acc-sw-1", "port": "Gi1/0/5"}


def test_recable_before_collection_ok(client):
    """改接发生在采表时刻之前（含恰在采表时刻），不影响该表可信度。"""
    seed_two_hop(client)
    add_link(client, "acc-sw-1", "Gi1/0/5", "terminal",
             eff="2026-11-29T09:52:00+08:00")  # 恰在采表时刻，不算"采表后"
    res = locate(client)
    assert res["status"] == "located"


def test_stop_loop(client):
    """agg-sw <-> acc-sw-1 互指形成环路：报环路和首个需复查交换机。"""
    add_link(client, "agg-sw", "Gi1/0/1", "switch", neighbor="acc-sw-1")
    add_link(client, "acc-sw-1", "Gi1/0/5", "switch", neighbor="agg-sw")
    add_table(client, "agg-sw", "2026-11-29T09:50:00+08:00",
              "2026-11-29T10:50:00+08:00", [(MAC1, 10, "Gi1/0/1")])
    add_table(client, "acc-sw-1", "2026-11-29T09:52:00+08:00",
              "2026-11-29T10:52:00+08:00", [(MAC1, 10, "Gi1/0/5")])
    res = locate(client)
    assert res["status"] == "stopped"
    assert res["review"]["reason"] == "loop_detected"
    assert res["review"]["switch"] == "agg-sw"
    assert "agg-sw" in res["review"]["detail"]
    assert [h["switch"] for h in res["path"]] == ["agg-sw", "acc-sw-1"]


def test_stop_mac_not_found(client):
    """整表未到期但缺该 MAC/VLAN 表项：停在该机。"""
    add_link(client, "agg-sw", "Gi1/0/1", "switch", neighbor="acc-sw-1")
    add_table(client, "agg-sw", "2026-11-29T09:50:00+08:00",
              "2026-11-29T10:50:00+08:00", [(MAC1, 10, "Gi1/0/1")])
    add_table(client, "acc-sw-1", "2026-11-29T09:52:00+08:00",
              "2026-11-29T10:52:00+08:00", [("aa:bb:cc:dd:ee:ff", 10, "Gi1/0/8")])
    res = locate(client)
    assert res["status"] == "stopped"
    assert res["review"]["switch"] == "acc-sw-1"
    assert res["review"]["reason"] == "mac_not_found"


def test_stop_no_mac_table(client):
    """下一台交换机在故障时刻前没有任何整表：证据断开。"""
    add_link(client, "agg-sw", "Gi1/0/1", "switch", neighbor="acc-sw-1")
    add_table(client, "agg-sw", "2026-11-29T09:50:00+08:00",
              "2026-11-29T10:50:00+08:00", [(MAC1, 10, "Gi1/0/1")])
    res = locate(client)
    assert res["status"] == "stopped"
    assert res["review"]["switch"] == "acc-sw-1"
    assert res["review"]["reason"] == "no_mac_table"


def test_stop_no_cabling_record(client):
    """MAC 表项指向的端口没有任何接线登记：无法判断去向。"""
    add_table(client, "agg-sw", "2026-11-29T09:50:00+08:00",
              "2026-11-29T10:50:00+08:00", [(MAC1, 10, "Gi1/0/1")])
    res = locate(client)
    assert res["status"] == "stopped"
    assert res["review"]["switch"] == "agg-sw"
    assert res["review"]["reason"] == "no_cabling_record"


def test_latest_table_wins(client):
    """只认截至故障时刻最后采到的整表，即使旧表里也有该 MAC。"""
    add_link(client, "agg-sw", "Gi1/0/1", "switch", neighbor="acc-sw-1")
    add_link(client, "acc-sw-1", "Gi1/0/5", "terminal")
    add_table(client, "agg-sw", "2026-11-29T09:40:00+08:00",
              "2026-11-29T10:40:00+08:00", [(MAC1, 10, "Gi1/0/9")])  # 旧表，指向错口
    t_new = add_table(client, "agg-sw", "2026-11-29T09:50:00+08:00",
                      "2026-11-29T10:50:00+08:00", [(MAC1, 10, "Gi1/0/1")])
    add_table(client, "acc-sw-1", "2026-11-29T09:52:00+08:00",
              "2026-11-29T10:52:00+08:00", [(MAC1, 10, "Gi1/0/5")])
    res = locate(client)
    assert res["status"] == "located"
    assert res["path"][0]["table_id"] == t_new


def test_future_table_ignored(client):
    """故障时刻之后才采集的整表不参与定位。"""
    add_link(client, "agg-sw", "Gi1/0/1", "switch", neighbor="acc-sw-1")
    add_link(client, "acc-sw-1", "Gi1/0/5", "terminal")
    t_valid = add_table(client, "agg-sw", "2026-11-29T09:50:00+08:00",
                        "2026-11-29T10:50:00+08:00", [(MAC1, 10, "Gi1/0/1")])
    add_table(client, "agg-sw", "2026-11-29T10:05:00+08:00",
              "2026-11-29T11:05:00+08:00", [(MAC1, 10, "Gi1/0/9")])  # 故障后补采
    add_table(client, "acc-sw-1", "2026-11-29T09:52:00+08:00",
              "2026-11-29T10:52:00+08:00", [(MAC1, 10, "Gi1/0/5")])
    res = locate(client)
    assert res["status"] == "located"
    assert res["path"][0]["table_id"] == t_valid


def test_vlan_mismatch_not_found(client):
    """同一 MAC 不同 VLAN 视为不同表项。"""
    seed_two_hop(client)
    res = locate(client, vlan=20)
    assert res["status"] == "stopped"
    assert res["review"]["reason"] == "mac_not_found"
    assert res["review"]["switch"] == "agg-sw"


def test_three_hops_located(client):
    """三跳链路：agg -> acc-1 -> acc-2 -> 终端。"""
    add_link(client, "agg-sw", "Gi1/0/1", "switch", neighbor="acc-sw-1")
    add_link(client, "acc-sw-1", "Gi1/0/9", "switch", neighbor="acc-sw-2")
    add_link(client, "acc-sw-2", "Gi1/0/2", "terminal")
    add_table(client, "agg-sw", "2026-11-29T09:50:00+08:00",
              "2026-11-29T10:50:00+08:00", [(MAC1, 10, "Gi1/0/1")])
    add_table(client, "acc-sw-1", "2026-11-29T09:51:00+08:00",
              "2026-11-29T10:51:00+08:00", [(MAC1, 10, "Gi1/0/9")])
    add_table(client, "acc-sw-2", "2026-11-29T09:52:00+08:00",
              "2026-11-29T10:52:00+08:00", [(MAC1, 10, "Gi1/0/2")])
    res = locate(client)
    assert res["status"] == "located"
    assert res["location"] == {"switch": "acc-sw-2", "port": "Gi1/0/2"}
    assert [h["switch"] for h in res["path"]] == ["agg-sw", "acc-sw-1", "acc-sw-2"]


# ---------- 输入校验 ----------

def test_mac_formats_normalized(client):
    """各种 MAC 写法规范化为同一形式后都能定位。"""
    seed_two_hop(client)
    for mac in ["00-11-22-33-44-55", "0011.2233.4455", "001122334455",
                "00:11:22:33:44:55"]:
        res = locate(client, mac=mac)
        assert res["status"] == "located", mac
        assert res["query"]["mac"] == MAC1


def test_invalid_mac_422(client):
    r = client.post("/api/locate", json={
        "mac": "not-a-mac", "vlan": 10, "fault_time": FAULT})
    assert r.status_code == 422


def test_terminal_link_with_neighbor_422(client):
    r = client.post("/api/links", json={
        "switch": "agg-sw", "port": "Gi1/0/1", "link_type": "terminal",
        "neighbor_switch": "acc-sw-1", "effective_from": BASE})
    assert r.status_code == 422


def test_switch_link_without_neighbor_422(client):
    r = client.post("/api/links", json={
        "switch": "agg-sw", "port": "Gi1/0/1", "link_type": "switch",
        "effective_from": BASE})
    assert r.status_code == 422


def test_expires_before_collected_422(client):
    r = client.post("/api/mac-tables", json={
        "switch": "agg-sw", "collected_at": "2026-11-29T09:50:00+08:00",
        "expires_at": "2026-11-29T09:40:00+08:00", "entries": []})
    assert r.status_code == 422


def test_audit_endpoints(client):
    """审计查询：接线历史与整表列表。"""
    seed_two_hop(client)
    links = client.get("/api/links", params={"switch": "acc-sw-1"}).json()
    assert len(links) == 1 and links[0]["port"] == "Gi1/0/5"
    tables = client.get("/api/mac-tables", params={"switch": "agg-sw"}).json()
    assert len(tables) == 1 and tables[0]["entry_count"] == 1
    detail = client.get(f"/api/mac-tables/{tables[0]['id']}").json()
    assert detail["entries"] == [
        {"mac": MAC1, "vlan": 10, "port": "Gi1/0/1"}]
    assert client.get("/api/mac-tables/999").status_code == 404
