# 接入口定位 API

终端掉线后，值班员从汇聚交换机出发，按 **VLAN + MAC + 故障时刻** 逐跳追到故障时
终端所接的接入端口。FastAPI + SQLite，Docker Compose 一键启动。

## 定位规则

1. 每一跳只认该交换机**截至故障时刻最后采到的 MAC 整表**；整表在故障时刻已到期、
   或表内没有该 MAC/VLAN 表项，就停在这台交换机。
2. 命中的端口若在 **(采表时刻, 故障时刻]** 区间内有任何改接登记，该表项不可信——
   **即使之后又接回原处**——同样停在这台交换机；其他端口的改接不影响本跳。
3. 端口去向取**故障时刻生效**的接线登记：`terminal` → 定位成功，报交换机与端口；
   `switch` → 沿交换机间链路走到下一台，重复上述过程。
4. 回到已访问过的交换机（环路）或证据断开时，返回**已走路径**和
   **首个需复查的交换机**及原因。

## 数据模型（SQLite 保存两类历史）

| 表 | 内容 |
|---|---|
| `port_links` | 端口接线登记史：端口接终端还是另一台交换机、对端、**生效时刻**（同一端口多次登记即改接历史） |
| `mac_tables` + `mac_entries` | 每台交换机补报的 MAC 整表史：**采集时刻、到期时刻** + 全部 (MAC, VLAN, 端口) 表项 |

## 启动

```bash
docker compose up --build        # 服务监听 http://localhost:8000
```

环境变量：`DB_PATH`（SQLite 路径，默认容器内 `/data/locator.db`，已挂卷持久化）、
`DEFAULT_START_SWITCH`（定位缺省起始汇聚交换机，默认 `agg-sw`）、
`LOCATE_HOP_DELAY`（演示用每跳停顿秒数，默认 `0` 关闭，详见下文）。

本地开发（不用 Docker）：

```bash
pip install -r requirements-dev.txt
uvicorn app.main:app --reload    # 交互文档 http://localhost:8000/docs
python -m pytest tests/ -v       # 场景测试
```

## API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/links` | 登记端口接线（终端/交换机 + 生效时刻），可多次登记构成历史 |
| GET | `/api/links?switch=&port=` | 接线登记史审计 |
| POST | `/api/mac-tables` | 补报一台交换机的 MAC 整表（采集/到期时刻 + 表项） |
| GET | `/api/mac-tables?switch=`、`/api/mac-tables/{id}` | 整表史审计 |
| POST | `/api/locate` | 按 VLAN+MAC+故障时刻逐跳定位 |
| GET | `/healthz` | 健康检查 |

时间一律 ISO 8601（建议带时区，如 `+08:00`；裸时间按 UTC 处理）。MAC 支持
`00:11:22:33:44:55`、`00-11-22-33-44-55`、`0011.2233.4455` 等写法，入库统一规范化。

## 示例一：查到接入口

灌数（拓扑：`agg-sw Gi1/0/1 <-> acc-sw-1`，`acc-sw-1 Gi1/0/5 -> 终端`）：

```bash
# 1) 登记接线（08:00 生效）
curl -X POST localhost:8000/api/links -H 'Content-Type: application/json' -d '{
  "switch": "agg-sw", "port": "Gi1/0/1", "link_type": "switch",
  "neighbor_switch": "acc-sw-1", "neighbor_port": "Gi0/1",
  "effective_from": "2026-11-29T08:00:00+08:00"}'
curl -X POST localhost:8000/api/links -H 'Content-Type: application/json' -d '{
  "switch": "acc-sw-1", "port": "Gi1/0/5", "link_type": "terminal",
  "effective_from": "2026-11-29T08:00:00+08:00"}'

# 2) 补报整表
curl -X POST localhost:8000/api/mac-tables -H 'Content-Type: application/json' -d '{
  "switch": "agg-sw",
  "collected_at": "2026-11-29T09:50:00+08:00",
  "expires_at":   "2026-11-29T10:50:00+08:00",
  "entries": [{"mac": "00:11:22:33:44:55", "vlan": 10, "port": "Gi1/0/1"}]}'
curl -X POST localhost:8000/api/mac-tables -H 'Content-Type: application/json' -d '{
  "switch": "acc-sw-1",
  "collected_at": "2026-11-29T09:52:00+08:00",
  "expires_at":   "2026-11-29T10:52:00+08:00",
  "entries": [{"mac": "00:11:22:33:44:55", "vlan": 10, "port": "Gi1/0/5"}]}'

# 3) 定位：10:00 掉线的终端
curl -X POST localhost:8000/api/locate -H 'Content-Type: application/json' -d '{
  "mac": "00:11:22:33:44:55", "vlan": 10,
  "fault_time": "2026-11-29T10:00:00+08:00"}'
```

响应（已定位，路径两跳）：

```json
{
  "query": {"mac": "00:11:22:33:44:55", "vlan": 10,
            "fault_time": "2026-11-29T02:00:00Z", "start_switch": "agg-sw"},
  "status": "located",
  "location": {"switch": "acc-sw-1", "port": "Gi1/0/5"},
  "path": [
    {"hop": 1, "switch": "agg-sw", "table_id": 1,
     "table_collected_at": "2026-11-29T01:50:00Z",
     "table_expires_at": "2026-11-29T02:50:00Z",
     "out_port": "Gi1/0/1", "link_type": "switch",
     "next_switch": "acc-sw-1", "next_port": "Gi0/1"},
    {"hop": 2, "switch": "acc-sw-1", "table_id": 2,
     "table_collected_at": "2026-11-29T01:52:00Z",
     "table_expires_at": "2026-11-29T02:52:00Z",
     "out_port": "Gi1/0/5", "link_type": "terminal"}
  ],
  "review": null
}
```

## 示例二：中途停下（整表到期）

`agg-sw` 的整表把 `aa:bb:cc:dd:ee:ff/20` 指向 `Gi1/0/2`（接 `acc-sw-2`），但
`acc-sw-2` 最后一份整表 09:30 就已到期，早于 10:00 的故障时刻：

```bash
curl -X POST localhost:8000/api/links -H 'Content-Type: application/json' -d '{
  "switch": "agg-sw", "port": "Gi1/0/2", "link_type": "switch",
  "neighbor_switch": "acc-sw-2", "effective_from": "2026-11-29T08:00:00+08:00"}'
curl -X POST localhost:8000/api/mac-tables -H 'Content-Type: application/json' -d '{
  "switch": "agg-sw",
  "collected_at": "2026-11-29T09:50:00+08:00",
  "expires_at":   "2026-11-29T10:50:00+08:00",
  "entries": [{"mac": "aa:bb:cc:dd:ee:ff", "vlan": 20, "port": "Gi1/0/2"}]}'
curl -X POST localhost:8000/api/mac-tables -H 'Content-Type: application/json' -d '{
  "switch": "acc-sw-2",
  "collected_at": "2026-11-29T08:30:00+08:00",
  "expires_at":   "2026-11-29T09:30:00+08:00",
  "entries": [{"mac": "aa:bb:cc:dd:ee:ff", "vlan": 20, "port": "Gi1/0/2"}]}'

curl -X POST localhost:8000/api/locate -H 'Content-Type: application/json' -d '{
  "mac": "aa:bb:cc:dd:ee:ff", "vlan": 20,
  "fault_time": "2026-11-29T10:00:00+08:00"}'
```

响应（停在 acc-sw-2，给出已走路径和需复查的交换机）：

```json
{
  "status": "stopped",
  "location": null,
  "path": [
    {"hop": 1, "switch": "agg-sw", "table_id": 3, "out_port": "Gi1/0/2",
     "link_type": "switch", "next_switch": "acc-sw-2", "next_port": null,
     "table_collected_at": "2026-11-29T01:50:00Z",
     "table_expires_at": "2026-11-29T02:50:00Z"},
    {"hop": 2, "switch": "acc-sw-2", "table_id": 4,
     "table_collected_at": "2026-11-29T00:30:00Z",
     "table_expires_at": "2026-11-29T01:30:00Z", "stopped_here": true}
  ],
  "review": {
    "switch": "acc-sw-2",
    "reason": "mac_table_expired",
    "detail": "acc-sw-2 最后一份整表（#4）采于 2026-11-29T00:30:00Z，2026-11-29T01:30:00Z 已到期，早于故障时刻，不可采信"
  }
}
```

一条命令跑完两个示例（服务已启动时）：

```bash
bash scripts/demo.sh
```

## 定位进行中的补报：快照一致性

一次 `/api/locate` 是多跳循环（选整表 → 核对改接 → 查生效接线 → 追查下一台）。
值班时整表补报和接线登记随时可能提交，若每一跳都即时读库，就会把"本次定位
开始后的新历史"和"开始前的旧历史"混用，产生两类误报：

1. **旧整表 + 新接线**：前一跳用的是旧表，后一跳读到中途补报的新整表/新登记，
   在命中端口上误报 `port_recabled`；
2. **后续交换机误报缺项**：中途补报的整表/登记把追查引向定位开始时还没有证据
   的交换机，进而在该机误报 `no_mac_table` 或 `mac_not_found`。

修复约定（实现见 `Database.snapshot()` 与 `trace.locate()`）：

- **每次定位以首次读取历史时已提交的记录为准**。定位开始时取一份快照水位
  （`port_links`、`mac_tables` 各自当时的最大行 id），本次定位的整表选择、
  改接核对、生效接线查询和后续交换机追查全部只读快照水位以内的记录。
- 定位进行中提交的整表补报 / 接线登记**照常返回成功（201）**，但不影响本次
  定位的结论——哪怕补录的采集时刻或生效时刻早于故障时刻。
- 补录数据只对**提交完成之后才开始读取历史的新查询**按原规则生效；再发起一次
  `/api/locate` 就会看到它们。
- 快照只基于自增行 id，不依赖系统时钟；不改表结构、不改变 API，现有 SQLite
  数据卷直接可用。

可重复的交错读写演示（自带本地服务与临时库，跑完即停；三个场景各用独立
交换机命名空间，`--remote` 模式对 append-only 数据卷重复执行结论也稳定）：

```bash
bash scripts/demo-interleaving.sh                 # 本地模式
# 或对 docker compose 启动的服务（先把 LOCATE_HOP_DELAY 临时设为 0.4）：
BASE=http://localhost:8000 bash scripts/demo-interleaving.sh --remote
```

脚本对每个场景都断言：进行中的定位按开始时的快照正常报接入口（9 项断言），
而定位结束后的新查询才按补录后的历史给出 `port_recabled` / `no_mac_table` /
`mac_not_found`。

> `LOCATE_HOP_DELAY`（默认 `0`，关闭）：每跳之间停顿若干秒，仅用于演示稳定
> 复现读写交错，生产保持 `0`。

## 停下原因（review.reason）

| reason | 含义 |
|---|---|
| `no_mac_table` | 该机在故障时刻前没有任何整表采集记录 |
| `mac_table_expired` | 最后一份整表在故障时刻已到期 |
| `mac_not_found` | 整表中没有该 MAC/VLAN 表项 |
| `port_recabled` | 命中端口在采表后至故障时刻有改接登记（含接回原处） |
| `no_cabling_record` | 命中端口在故障时刻前没有任何接线登记 |
| `loop_detected` | 沿交换机间链路回到已访问的交换机，成环 |
| `max_hops_exceeded` | 跳数超过安全上限（64），保险丝 |

## 设计说明与限制

- 两类历史只增不改（append-only），改接通过新登记体现，便于事后复核。
- 每次定位读取的是开始时的快照水位（行 id 上界），定位期间的新提交不影响
  本次定位、只影响之后的新查询，杜绝多跳之间新旧历史混用。
- 改接失效窗口为 (采表时刻, 故障时刻]：采表时刻本身的登记不算"采表后"。
- 每跳只查本机整表与本机端口登记，不校验对端交换机的反向登记（可作为后续增强）。
- SQLite 单文件足够值班查询量级；如多实例并发写入量大，可平滑替换为外部数据库
  （持久层集中在 `app/db.py`）。
