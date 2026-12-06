# 烘干架双柜周转后端 — 启动与调用说明

丝网印房两个工位（**甲柜 A**、**乙柜 B**）共用一批有编号的烘干架。本目录的
`rackflow/` 是与既有印刷续印服务（`screenprint/`）并列交付的周转后端：

* 纯 Python 3.11 标准库（`http.server` + `sqlite3` + `hmac`），**无第三方依赖**；
* 每个柜一个独立 HTTP 服务、一个独立 SQLite 库、一套持久记录，**可分别停机/重启**；
* 柜间走服务接口（`/internal/*`，共享密钥头），跨柜归还同时发放**随架交接凭据**
  （HMAC 令牌），原柜停机时指定柜仍可凭凭据收架；
* 所有写请求带客户端 `request_id`，重复请求查回初次结果；同一请求号换内容返回 409；
* 柜间消息持久化在 outbox，可迟到、乱序、重送；重启不丢消息、不重复加可借架、
  不撤销后来的有效借用。

自动化演示与测试：

```bash
cd /workspace
python3 -m rackflow.demo                      # 双真实进程故事 + 竞争演示
python3 -m unittest discover -s tests -v      # 全部 87 个测试（含 36 个架周转测试）
```

---

## 1. 领域模型与状态

### 1.1 架在本柜的四种查询状态

柜员用架号在**本柜**查询，`GET /racks/{code}` 返回的 `status` 必为下列之一：

| code | 中文 | 含义 | 可否借出 |
| --- | --- | --- | --- |
| `available` | 可借 | 架物理在本柜且验收合格 | 可以 |
| `on_loan` | 在借 | 本柜开出的借单尚未办结 | 不可以（原柜不得再借） |
| `receive_pending` | 接收待检 | 刚在本柜收架，验收结果为 `pending` | 不可以，复检 `passed` 后才可借 |
| `transferred_out` | 已转出 | 异地归还已在接收柜办结并结算回本柜 | **永远不可以**（即使对柜已再次借出） |

架号是全局身份；开张名册（roster）给定每个架的**唯一起始归属**
（`home_cabinet`，A 或 B，登记后不变）。每个柜的库只播种起始归属为本柜的架；
跨柜来架在接收柜首次收架时自动建档，其 `home_cabinet` 记为凭据借出柜。

### 1.2 借单与跨柜约定

* `loans`：借单，在**借出柜**权威保存。字段含借用人 `borrower`、借出柜
  `lender_cabinet`、有效归还柜 `return_cabinet`、状态
  `active / closed_local / closed_cross`。
* `agreements`：跨柜归还约定。借出柜是原始记录，接收柜有镜像（联网时推送；
  推送丢失时可由交接凭据或取消消息在接收柜自动补建）。生命周期：

```
active ──申请改回──▶ change_pending ──指定柜确认放弃接收权──▶ cancelled
   │                                            （旧凭据作废，架回原柜）
   └──指定柜先收架──▶ received ──结算回借出柜──▶ settled
                       （改回申请随即明确失败）
```

### 1.3 交接凭据（随架携带）

跨柜借用成功时返回 `credential`，形如 `base64url(claims).hmac_sha256`，
claims 含 `agr`（约定号）、`cid`（凭据号）、`loan`（借单号）、`rack`、
`lender`、`receiver`、`borrower`、`gen`、`iat`、`nonce`。

* 两柜用同一 `--secret`（或 `RACKFLOW_SECRET`）即可**离线验签**，无需查原柜；
* 凭据本身不可撤销，但接收柜用本地约定状态做业务吊销：改回先办妥后约定为
  `cancelled`，旧凭据收架一律 `409 credential_revoked`；
* 每次借用产生新凭据；旧借单与旧凭据始终可查。

### 1.4 收架验收

`POST .../receive` 时登记 `inspection`：

* `passed`（验收合格）→ 架直接进入收架柜 `available` 可借库存；
* `pending`（接收待检）→ 架留在该柜 `receive_pending`，不能借出；
  之后 `POST /racks/{code}/reinspect` 登记复检，`passed` 后转为 `available`。

---

## 2. 启动

### 2.1 准备开张名册

`rack_roster.json`（两柜共用同一份文件，各进程只播种归属本柜的架）：

```json
{
  "racks": [
    {"code": "R-01", "home_cabinet": "A"},
    {"code": "R-02", "home_cabinet": "A"},
    {"code": "R-03", "home_cabinet": "B"}
  ]
}
```

### 2.2 两个终端启动两个柜（推荐）

```bash
cd /workspace

# 终端 1 —— 甲柜 A（8101）
python3 -m rackflow.server \
  --cabinet A --db data/jia.sqlite3 --host 127.0.0.1 --port 8101 \
  --secret shop-floor-secret \
  --peer B=http://127.0.0.1:8102 \
  --seed rack_roster.json

# 终端 2 —— 乙柜 B（8102）
python3 -m rackflow.server \
  --cabinet B --db data/yi.sqlite3 --host 127.0.0.1 --port 8102 \
  --secret shop-floor-secret \
  --peer A=http://127.0.0.1:8101 \
  --seed rack_roster.json
```

也可以用脚本一次性拉起（Ctrl-C 同时停止）：

```bash
./scripts/start_rack_cabinets.sh
# 可用环境变量覆盖：RACK_PORT_A / RACK_PORT_B / RACK_SECRET / RACK_DATA_DIR
```

参数说明：

| 参数 | 说明 |
| --- | --- |
| `--cabinet {A,B}` | 本柜编号（甲/乙），必填 |
| `--db PATH` | 本柜 SQLite 路径；**两柜必须不同文件** |
| `--host/--port` | 监听地址，默认 `127.0.0.1:8101` |
| `--secret` | 柜间 HMAC/内部接口共享密钥；缺省取 `RACKFLOW_SECRET`，再缺省用内置开发密钥（仅限演示） |
| `--peer CAB=URL` | 对柜地址，可重复；A 只配 B，B 只配 A |
| `--seed FILE` | 开张名册；启动时幂等播种本柜架 |
| `--relay-interval SEC` | 后台重发 outbox 的间隔，默认 2 秒；`0` 关闭（测试用手动 `/admin/relay`） |
| `--init-only` | 只建库/导入 seed 后退出 |
| `--verbose` | 调试日志 |

数据库可反复重开；状态全部在 SQLite（WAL），重启后借单、收架、幂等记录、
outbox 未发消息都在。

### 2.3 一键演示与测试

```bash
python3 -m rackflow.demo                 # 双真实子进程故事 + 竞争演示
./scripts/run_rack_demo.sh              # 同上的脚本包装

python3 -m unittest tests.test_rack_model tests.test_rack_turnover \
    tests.test_rack_http tests.test_rack_story -v
python3 -m unittest discover -s tests      # 印刷业务 51 + 架周转 36 = 87 个测试
```

---

## 3. 通用约定

* 请求/响应均为 JSON（`Content-Type: application/json; charset=utf-8`）。
* 失败形状与既有印刷服务一致：

  ```json
  {"error": {"code": "credential_revoked",
              "message": "跨柜归还约定已取消……",
              "details": {"agreement_no": "AGR-A-0001"}}}
  ```

* 所有 clerk 写接口必须带 `request_id`（1–80 位字母数字及 `_.:-`）。
  同一柜库内：
  * 相同 `request_id` + 相同请求体 → 返回**第一次办理的响应**（含同一单号/凭据），
    不产生第二笔业务；
  * 相同 `request_id` + 不同请求体 → `409 request_id_conflict`；
  * 即使换了 `request_id`，同一业务对象（同一借单/同一凭据）的重复收架也会
    查回初次收架记录（响应 `duplicate: true`），不会重复加可借架。
* 所有写操作在单个 `BEGIN IMMEDIATE` 事务内受理；HTTP 层每柜一把可重入锁，
  并发请求按完整事务顺序生效。
* 时间戳为 UTC ISO-8601（毫秒）。
* 状态码：`200/201` 成功；`400` 格式/校验；`401` 凭据或柜间密钥失败；
  `404` 资源不存在；`405` 方法不允许；`409` 业务冲突；`413` 请求体过大；
  `500` 内部错误（不留半笔写入）。
* `/internal/*` 柜间接口需要请求头 `X-Rackflow-Secret: <与启动参数相同的密钥>`。

---

## 4. Clerk 接口

下面示例以甲柜 `8101`、乙柜 `8102` 为例。

### 4.1 健康与开张登记

```bash
curl -s http://127.0.0.1:8101/health
# {"status":"ok","cabinet":"A","cabinet_name":"甲柜"}

# 运行期补登开张架（也可用 --seed；幂等）
curl -s -X POST http://127.0.0.1:8101/admin/racks \
  -H 'Content-Type: application/json' \
  -d '{"racks":[{"code":"R-01","home_cabinet":"A"},
                {"code":"R-02","home_cabinet":"A"}]}'
```

在 A 上登记 `home_cabinet:"B"` 的架会被 `400 home_cabinet_mismatch` 拒绝；
同架号重复登记且归属一致是 no-op；归属冲突返回 `409 rack_home_conflict`。

### 4.2 查询架状态

```bash
# 本柜全部架，可按状态过滤
curl -s 'http://127.0.0.1:8101/racks?status=available'
curl -s http://127.0.0.1:8101/racks/R-01
```

`GET /racks/{code}` 返回架视图以及该柜库内的 `loans`、`agreements`、
`receipts`、`inspections`、最近 `events`。未知架返回 `404 rack_not_found`；
若该架有在途跨柜约定，`details.incoming_agreement` 会给出约定号。

### 4.3 借用登记

```bash
curl -s -X POST http://127.0.0.1:8101/loans \
  -H 'Content-Type: application/json' \
  -d '{
    "request_id": "BORROW-20261206-001",
    "rack": "R-01",
    "borrower": "甲工位·王同学",
    "return_cabinet": "B",
    "note": "印房两台烘干架轮换"
  }'
```

* `return_cabinet` 必填，`A` 或 `B`；等于本柜即**本柜借、本柜还**，
  不产生约定/凭据，也不需要对柜在线。
* 跨柜时返回 `201`，其中 `cross` 含 `agreement`、`credential`（交接凭据）、
  `credential_id`、`receiver_cabinet` 和 `sync`（本次请求内已尝试推送约定后的
  outbox 状态：`sent` / `queued`）。
* 架非 `available`（在借/待检/已转出）一律 `409 rack_not_borrowable`，
  `details.status` 给出当前状态。借出后原柜该架变为 `on_loan`，不能再借。

查询借单：

```bash
curl -s http://127.0.0.1:8101/loans
curl -s 'http://127.0.0.1:8101/loans?rack=R-01'
curl -s http://127.0.0.1:8101/loans/LOAN-A-0001
# 详情含 agreement 与该单的 changebacks（改回申请及最新状态）
```

### 4.4 办理/补送跨柜归还约定（可选显式步骤）

借用时已自动建立约定并入队推送；若当时对柜不可达，联网后可显式补办/重发：

```bash
curl -s -X POST http://127.0.0.1:8101/loans/LOAN-A-0001/cross-arrange \
  -H 'Content-Type: application/json' -d '{"request_id":"ARRANGE-1"}'
```

同一请求号幂等；约定已取消 → `409 arrangement_cancelled`；指定柜已收架 →
`409 already_received`。

### 4.5 收架与验收（本柜还 / 跨柜凭据还）

**本柜借、本柜还**（用本柜借单号，无需对柜）：

```bash
curl -s -X POST http://127.0.0.1:8101/racks/R-01/receive \
  -H 'Content-Type: application/json' \
  -d '{"request_id":"RECV-A-1","loan_no":"LOAN-A-0001",
       "inspection":"passed","inspector":"王检"}'
```

**异地归还**：学生把架和凭据送到乙柜，乙柜用凭据收架（甲柜可停机）：

```bash
curl -s -X POST http://127.0.0.1:8102/racks/R-01/receive \
  -H 'Content-Type: application/json' \
  -d '{
    "request_id":"RECV-B-1",
    "credential":"<4.3 返回的 cross.credential>",
    "inspection":"pending",
    "inspector":"乙柜·赵验收"
  }'
```

也可用统一入口 `POST /receives`（架号放 body）。`loan_no` 与 `credential`
二选一。成功返回 `receipt`、收架后的 `rack`、跨柜时的 `agreement` 与
`settlement_sync`；跨柜收架会在乙柜 outbox 写入给甲柜的 `settlement` 消息。

验收结果规则：

* `inspection:"passed"` → `rack.status = available`，立刻可借；
* `inspection:"pending"` → `rack.status = receive_pending`，再借返回
  `409 rack_not_borrowable`；

复检：

```bash
curl -s -X POST http://127.0.0.1:8102/racks/R-01/reinspect \
  -H 'Content-Type: application/json' \
  -d '{"request_id":"REINSPECT-B-1","result":"passed","inspector":"钱复检"}'
```

只有 `receive_pending` 的架可复检，否则 `409 not_pending_inspection`。

### 4.6 改回原柜（取消跨柜安排）

借出人决定改回原柜归还时，在**借出柜**提交申请：

```bash
curl -s -X POST http://127.0.0.1:8101/changebacks \
  -H 'Content-Type: application/json' \
  -d '{"request_id":"CB-REQ-1","loan_no":"LOAN-A-0001",
       "reason":"学生决定回甲柜归还"}'
```

返回 `201`，`changeback.status` 为：

* `pending`（待处理）：取消消息已入甲柜 outbox 并尝试送达乙柜；在乙柜确认
  放弃本次接收权前，甲柜对该借单的本柜收架返回 `409 cross_return_pending`；
* `completed`（已办结）：乙柜确认未收架并已把约定置 `cancelled`、旧凭据吊销；
  甲柜把借单有效归还柜改回 `A`，此后可在甲柜用 `loan_no` 正常收架；
* `failed`（明确失败）：乙柜已先收架（或甲柜已收到结算），申请记录
  `detail.decision = already_received`；跨柜归还照常成立。

查询最新状态：

```bash
curl -s http://127.0.0.1:8101/changebacks/CB-A-0001
curl -s 'http://127.0.0.1:8101/changebacks?loan_no=LOAN-A-0001'
```

联通恢复后，待处理申请由 outbox 自动重试（后台线程默认 2 秒），或手动
`POST /admin/relay` 立即办结/失败；重启后队列继续发送。

### 4.7 记录查询与运维

```bash
curl -s http://127.0.0.1:8102/receipts
curl -s http://127.0.0.1:8102/receipts/RCV-B-0001
curl -s http://127.0.0.1:8101/agreements
curl -s http://127.0.0.1:8101/agreements/AGR-A-0001
curl -s 'http://127.0.0.1:8101/events?rack=R-01&limit=50'

curl -s -X POST http://127.0.0.1:8101/admin/relay   # 立即重发本柜 outbox
curl -s http://127.0.0.1:8101/admin/outbox          # 消息队列与失败原因
```

---

## 5. 柜间协议（服务接口 / 交接凭据二选一可叠加）

内部接口均为 `POST` JSON，带 `X-Rackflow-Secret`；每条消息带全局唯一
`message_id`，接收柜用 `internal_inbox` 去重，重送返回首次响应。

| 路径 | 方向 | 作用 |
| --- | --- | --- |
| `/internal/agreements/push` | 借出柜 → 指定柜 | 联网办理约定时推送约定+凭据声明；重复/迟到推送遇到 `cancelled/received/settled` 终态只回当前状态，**不让状态倒退** |
| `/internal/changebacks/decision` | 借出柜 → 指定柜 | 请求指定柜放弃接收权；返回 `decision: waived`（约定置 `cancelled`）或 `already_received`（约定已是 `received`） |
| `/internal/settlements` | 接收柜 → 借出柜 | 异地收架后回传 `receipt_no/inspection/时间`；借出柜置约定 `settled`、借单 `closed_cross`、架 `transferred_out`，并把仍 pending 的改回申请置 `failed` |
| `GET /internal/ping` | 任意 | 带密钥的连通性检查 |

调用方式由 `rackflow/transport.py` 的 `Transport.call(target, method, path, payload, headers)`
抽象：生产用 `HttpTransport`（真实 HTTP）；测试/演示用 `InProcessTransport` +
`FaultyTransport`（可脚本化丢包/断线/短路/记录全部调用）。

### 5.1 收架与改回竞争的裁决

两个操作最终都在**指定柜 B** 上对同一条约定做一次串行事务（HTTP 层每柜锁 +
SQLite `BEGIN IMMEDIATE`）。按完整受理顺序：

| 先在 B 提交的操作 | 结果 | 后到操作 |
| --- | --- | --- |
| 收架（有效凭据） | 约定 `active→received`，架入 B 库存；结算入 B outbox | 改回取消到达 → B 回 `already_received`；A 的改回 `failed`；结算后 A 架 `transferred_out` |
| 改回取消 | 约定 `active→cancelled`，旧凭据吊销；A 改回 `completed`，归还柜改回 A | 旧凭据收架 → `409 credential_revoked`；架回 A 按本柜借单收架 |

消息迟到/乱序/重送都被状态机和去重表吸收：例如取消消息早于约定推送到达时，
B 直接把约定补建为 `cancelled`；结算重复投递幂等；迟到的约定推送不能复活
已取消/已收架的约定。

### 5.2 故障与一致性保证

* **原柜断线**：约定已办妥（推送成功或凭据可验签）后，B 凭凭据即可收架，
  不调用 A；结算留在 B outbox，A 恢复后自动/手动送达。
* **原柜记录最终一致**：结算到达后 A 可查到归还柜、验收结果、收架号与时间；
  A 的架状态永久为 `transferred_out`，任何迟到回执/重启/重放都不会把它改回
  `available`，也不会重复关闭借单或重复加架。
* **接收柜已再次借出**：旧凭据/旧收架重放只返回首次收架记录，不触碰架当前的
  `on_loan` 状态和新借单；新借用产生新借单号与（跨柜时）新凭据。
* **重启**：所有状态、幂等指纹、inbox、outbox 都在 SQLite；重启后后台 relay
  继续发送未确认消息；`message_id` 与 `request_id` 保证至少一次重放下效果一次。
* **本柜借本柜还**：整条链路不经过任何柜间调用，对柜停机无影响（有测试覆盖）。

---

## 6. 推荐的完整手工走查（对应自动化故事一）

```bash
# 0) 启动 A:8101 与 B:8102（见第 2 节），名册含 R-01(home A)

# 1) A 处借用 R-01，归还柜 B —— 保存返回的 cross.credential 与 loan.loan_no
CRED=$(curl -s -X POST localhost:8101/loans -H 'Content-Type: application/json' \
  -d '{"request_id":"walk-1","rack":"R-01","borrower":"王同学","return_cabinet":"B"}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["cross"]["credential"])')

# 2) 模拟甲柜断线：停掉 8101 进程（Ctrl-C 或 kill）

# 3) B 凭凭据异地收架（合格）
curl -s -X POST localhost:8102/racks/R-01/receive -H 'Content-Type: application/json' \
  -d "{\"request_id\":\"walk-2\",\"credential\":\"$CRED\",\"inspection\":\"passed\"}"

# 4) B 把 R-01 再次借给下一位（本柜还 B）
curl -s -X POST localhost:8102/loans -H 'Content-Type: application/json' \
  -d '{"request_id":"walk-3","rack":"R-01","borrower":"周同学","return_cabinet":"B"}'

# 5) 用同一数据库重启 A（同第 2 节命令），然后让 B 重发结算
curl -s -X POST localhost:8102/admin/relay

# 6) 核验：A 显示已转出+归还柜 B+验收；A 再借 R-01 被 409；B 显示在借新单
curl -s localhost:8101/racks/R-01
curl -s -X POST localhost:8101/loans -H 'Content-Type: application/json' \
  -d '{"request_id":"walk-4","rack":"R-01","borrower":"x","return_cabinet":"A"}'
curl -s localhost:8102/racks/R-01
```

竞争场景（收架 vs 改回的两种顺序）由
`tests/test_rack_story.py::StoryTwoReceiveVersusChangeBackRace` 与
`tests/test_rack_turnover.py::ChangeBackRaceTests` 确定性演示；
`python3 -m rackflow.demo` 第二幕会打印同样的两种顺序。

---

## 7. 自动化测试

| 文件 | 覆盖 |
| --- | --- |
| `tests/test_rack_model.py` | 凭据签发/验签/篡改/错密钥/错柜错架、规范化指纹 |
| `tests/test_rack_turnover.py` | 名册唯一归属、四态查询、本柜借还、待检/复检、请求号幂等与换内容冲突、跨柜全周期、凭据独立可用、重复收架不覆盖新借用、**收架先赢/改回先赢两种竞争**、待处理申请恢复后办结、取消重送幂等、迟到推送不回退终态、结算重放、重启持久化与队列续发、跨部署密钥隔离 |
| `tests/test_rack_http.py` | 真实双 HTTP 服务的 JSON 错误形状、405/坏 JSON、内部密钥鉴权、真实 HTTP 跨柜自动 relay、重启保状态、**三线程并发收架/取消竞争必有唯一赢家** |
| `tests/test_rack_story.py`（2 个） | 两条可执行故事并打印时间线：①真实双 HTTP 服务停启甲柜下的断线异地收架+复检+再出借+原柜收敛；②竞争两种受理顺序与重送去重。真实 OS 双进程版本见 `python3 -m rackflow.demo` 第一幕 |
| `tests/rack_harness.py` | `RackCluster`（进程内双节点 + 故障总线）与 `HttpRackPair`（真实双服务、可停/重启单柜） |

运行：

```bash
python3 -m unittest discover -s tests -v          # 全部 87 个测试（51 印刷 + 36 架周转）
python3 -m unittest tests.test_rack_story -v       # 只看两条故事（带时间线输出）
python3 -m rackflow.demo                           # 真实双子进程 + 竞争演示
```

既有印刷业务的 51 个测试（`test_domain / test_api / test_correction_story /
test_errors`）不受影响，与架周转 36 个测试同套发现、全部通过（合计 87）。

## 8. 代码结构

```
rackflow/
  __init__.py   包说明
  errors.py     RackError / TransportUnavailable
  model.py      状态词汇、校验、幂等指纹、HMAC 交接凭据
  storage.py    SQLite schema、连接、事务、序号
  node.py       CabinetNode：全部业务规则、幂等、outbox relay、柜间协议
  transport.py  Transport 抽象：HttpTransport / InProcessTransport / FaultyTransport
  server.py     http.server 路由、JSON 错误、后台 relay、CLI（python -m rackflow.server）
  demo.py       端到端演示（双真实子进程 + 竞争总线）
scripts/
  start_rack_cabinets.sh   一键启动甲乙两柜
  run_rack_demo.sh         运行 demo
tests/
  rack_harness.py          双柜测试夹具
  test_rack_model.py / test_rack_turnover.py /
  test_rack_http.py / test_rack_story.py
docs/RACK_API.md           本文档
```
