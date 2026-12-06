# 丝网印房续印服务

Python 3.11 + SQLite 的 HTTP 后端，用于在图案核准版本更替时判断哪些已部分印刷的
纸还能续印、给每张纸生成合法的续印计划，并保证交付纸面与某一份核准图案完全一致。

* 纯标准库，无第三方依赖
* 只建模格号、颜色编号、网版顺序与落墨历史，**不处理图片**
* 所有写操作单事务受理；同一扫描号不会重复实印

仓库同时交付**烘干架双柜周转后端** `rackflow/`（甲柜/乙柜两个独立服务与库、
跨柜交接凭据、收架复检、改回竞争裁决、断线重放与自动化故事测试），
启动与调用说明见 [docs/RACK_API.md](docs/RACK_API.md)，一键演示：

```bash
python3 -m rackflow.demo
./scripts/start_rack_cabinets.sh   # 两个柜各起一个 HTTP 服务（8101/8102）
```

印刷服务内还内置**合印结算** `screenprint/billing*.py`（社团合摊网版、场次关账
出原始账单、关账后归属更正、缴款/退款回执与社团往来查账、request_id 幂等），
接口说明见 [docs/BILLING_API.md](docs/BILLING_API.md)，一键演示：

```bash
python3 -m screenprint.billing_demo
./scripts/run_billing_demo.sh
```

印刷服务内还内置**混放纸隔离与召回** `screenprint/mixflow.py` +
`screenprint/isolation.py`（两料箱混放流转、按完整解释推理可能批号、纸背批码
补录收窄判定、供应批号冻结拦截交付、已交付印张召回名单），接口说明见
[docs/MIX_ISOLATION_API.md](docs/MIX_ISOLATION_API.md)，一键演示：

```bash
python3 -m screenprint.mix_demo
```

## 快速开始

```bash
cd /workspace
python3 -m screenprint.server --db shop.sqlite3 --port 8080
```

```bash
curl -s -X POST localhost:8080/works \
     -H 'Content-Type: application/json' -d '{"code":"CARD","title":"贺卡"}'

curl -s -X POST localhost:8080/works/CARD/versions \
     -H 'Content-Type: application/json' -d '{
       "cells": 4,
       "screens": [
         {"color": 100, "cells": [0,1,2,3]},
         {"color": 200, "cells": [0,1]},
         {"color": 500, "cells": [0,1,2,3]}
       ]}'

curl -s -X POST localhost:8080/versions/1/approve
curl -s -X POST localhost:8080/works/CARD/sheets \
     -H 'Content-Type: application/json' -d '{"code":"C-01","work":"CARD","cells":4}'
curl -s -X POST localhost:8080/versions/1/jobs \
     -H 'Content-Type: application/json' -d '{"sheets":["C-01"]}'
```

完整接口、错误码与业务规则见 [docs/API.md](docs/API.md)。

## 测试

```bash
cd /workspace
python3 -m unittest discover -s tests -v
```

共 200 个测试：印刷续印 51 个 + 烘干架周转 36 个 + 合印结算 61 个
（`test_billing_rules` 24、`test_billing_api` 36、`test_billing_story` 1）
+ 混放纸隔离与召回 52 个（`test_mixflow_rules` 16、`test_mix_api` 35、
`test_mix_story` 1）。
只跑混放纸故事：

```bash
python3 -m tests.test_mix_story -v     # 冻结前已交付 + 暂缓交付 + 补录收窄的可执行故事
python3 -m screenprint.mix_demo        # 不起端口的端到端演示
```

| 文件 | 覆盖 |
| --- | --- |
| `tests/test_domain.py` | 目标印迹、跳过同色重复网版、整道印、不可打印网版延后、与穷举结果对照（4000 组随机）、24 道网版性能、输入校验 |
| `tests/test_api.py` | 版本生命周期、领单整批原子性、空计划、交付条件、停单、收回、扫描号唯一 |
| `tests/test_correction_story.py` | 完整“收到更正”故事（见下）、新版不影响旧单、停单复用、并发领单只有一张赢、收回与报印按到达顺序 |
| `tests/test_errors.py` | JSON 错误形状、405/404、坏 JSON、持久化与重启后扫描号仍唯一 |
| `tests/test_rack_model.py` | 交接凭据 HMAC 签发/验签/篡改/错密钥/错柜错架、请求指纹规范化 |
| `tests/test_rack_turnover.py` | 双柜进程内故障总线：四态查询、本柜借还、待检复检、request_id 幂等与换内容冲突、断线异地收架全周期、重复收架不覆盖新借用、**收架与改回竞争两种顺序**、待处理申请恢复后办结/失败、消息重送/迟到/乱序、outbox 重启续发 |
| `tests/test_rack_http.py` | 真实双 HTTP 服务（6 个）：错误形状、柜间密钥鉴权、自动 relay、单柜重启、改回 HTTP 自动办结与同号冲突、三线程并发竞争必有唯一赢家 |
| `tests/test_rack_story.py` | 两条带时间线的交付故事：甲柜停机后乙柜凭据收架→复检→再出借→甲柜恢复收敛且不回潮；收架 vs 改回竞争的两种结果 |
| `tests/test_billing_rules.py` | 开版费最大余数分摊（整除/余数/字典序/零费）、逐网版与逐社团合计、更正差额、FIFO 配账、请求校验与指纹 |
| `tests/test_billing_api.py` | 建场关账出账单、未知扫描/重复入账/费率不覆盖整场拒绝、归属更正与同用者连带改算、原账单保留、缴款 FIFO 抵缴、可退余额与退款拒绝、request_id 幂等/冲突、并发更正与并发退款的完整顺序、重启持久化 |
| `tests/test_billing_story.py` | 已缴款场次更正归属的完整故事：原账单与回执保留、欠费迁移到其他社团、可退余额退款与再次更正 |
| `tests/test_mixflow_rules.py` | 混放批号推理纯规则：入料/调拨/取纸传播、确认跨纸收窄、无解确认拒收、终局箱内构成、空组边界 |
| `tests/test_mix_api.py` | 组与流转、40 张/3 批号上限、取纸即登记、补录收窄与无解拒收、冻解跨组、交付闸门、召回、旧纸不受影响、重启持久化与并发受理 |
| `tests/test_mix_story.py` | 涂层缺陷完整故事：一张冻结前已交付进召回、另一张暂缓、补录批码收窄名单与释放交付 |
| `tests/rack_harness.py` | `RackCluster`（故障总线双节点）与 `HttpRackPair`（真实双服务、可停/重启单柜）夹具 |

## “收到更正后如何用保留的纸办完另一版”

`tests/test_correction_story.py::CorrectionStoryTests::test_correction_reuses_partially_printed_paper`
是一条可执行故事：

1. `CARD` 初版（100 → 200/300 分区 → 400 金）核准；三张纸领单。
2. C-01 四道全印完但未交付；C-02 印了前两道；C-03 还是空白。
3. 客户更正第二版：前三道不变，金色 400 换成 500。登记为 pending 后核准。
4. 收回初版：旧单停止，三张未交付纸全部释放，纸上已有的层保留。
5. 用 `GET /sheets/{code}/status?version_id=2` 逐张检查：
   * C-01 顶部已是 400，`not_usable`（不能混进批次）；
   * C-02 已有 100、200，给出只含第 3、4 道的计划；
   * C-03 空白，给出全部四道。
6. 把 C-02、C-03 一起领单；C-01 的混入会使整批 409，故事里也演示了这一点。
7. 按计划报印、交付；两张纸的 `stacks` 逐格等于第二版目标
   `[100, 200, 500]` / `[100, 300, 500]`，`deliveries` 指向第二版。
8. C-01 保留初版印迹、没有交付、纸张自由，可另作处理。

## 代码结构

```
screenprint/        印刷续印后端（既有业务，51 个测试）
  domain.py    纯规则：版本校验、目标印迹、精确续印规划
  storage.py   SQLite 表结构与单事务封装（含合印结算 9 张表）
  service.py   业务操作（作品/版本/纸张/续印单/报印/交付/停单/收回）
  billing.py   合印纯规则：请求校验、开版费最大余数分摊、账单、更正差额、FIFO 配账
  settlement.py 合印业务：社团/场次关账/归属更正/缴款退款/往来查询 + request_id 幂等
  billing_demo.py 合印端到端演示（临时库，不起端口）
  mixflow.py    混放批号纯推理：两箱流转 DP、确认强制来源、可能批号集合
  isolation.py  混放业务：组/入料/调拨/取纸/批码确认/冻解/召回 + 交付闸门
  mix_demo.py   混放隔离与召回端到端演示（临时库，不起端口）
  server.py    http.server 路由、JSON 传输、错误映射

rackflow/           烘干架双柜周转后端（本次补齐，36 个测试）
  model.py     四态状态词汇、校验、请求指纹、HMAC 交接凭据
  storage.py   每柜独立 SQLite schema（架/借单/约定/改回/收架/幂等/outbox）
  node.py      CabinetNode：借还、收架复检、改回竞争裁决、outbox 与柜间协议
  transport.py HttpTransport（真实柜间调用）/ InProcess + Faulty（测试故障总线）
  server.py    单柜 HTTP 服务与 CLI：python3 -m rackflow.server --cabinet A|B ...
  demo.py      端到端演示：双真实进程断线故事 + 竞争两种顺序

scripts/
  start_rack_cabinets.sh   一键启动甲柜:8101 / 乙柜:8102
  run_rack_demo.sh         运行 python3 -m rackflow.demo
  run_billing_demo.sh      运行 python3 -m screenprint.billing_demo

tests/              unittest 测试与 HTTP/双柜 harness（共 200 个）
docs/API.md         印刷续印服务调用说明
docs/RACK_API.md    烘干架周转：启动、接口、协议、竞争与可靠性说明
docs/BILLING_API.md 合印结算：场次关账、更正、缴款退款与往来查询说明
docs/MIX_ISOLATION_API.md 混放纸隔离与召回：料箱流转、批码确认、冻解与召回说明
```

## 合印结算要点（详见 [docs/BILLING_API.md](docs/BILLING_API.md)）

* 网版按核准版编号 + 版中网版位置识别，由既有报印记录确定；扫描号只能进一个
  场次，未交付印张也可结算，关账后停单/改版/交付不改已发生实刷。
* 同场同网版开版费只收一次，按各社实刷次数比例分摊：先取整分，余数从大到小补，
  余数相同按社团编号字典序；各社另付刷数 × 单价，逐网版合计。
* 关账即签逐网版 + 逐社团原始账单；未知扫描、重复入账、费率不覆盖时整场不关账。
* 关账后可一笔更正若干扫描的付费社团（可改给当时未入账社团），沿用原费率重新
  分摊、连带改算同用者；每笔可查改动扫描与各社金额变化，历史账单全部保留。
* 实收扣退款后按关账先后 FIFO 抵缴，超出当前应收为可退余额；退款超额拒绝并留
  回执；更正移走应收时缴款仍记在原社团。
* 所有写操作带 request_id 幂等（同号重放原结果、换内容 409），单事务完整生效，
  并发更正/退款按完整先后顺序受理，重启可继续办理。

## 烘干架周转后端要点（详见 [docs/RACK_API.md](docs/RACK_API.md)）

* 甲柜、乙柜各跑一个 `rackflow.server` 进程、各用一个 SQLite 文件，可分别停机；
  开张名册保证每件架只有一个起始归属。
* 柜员按架号在本柜查到 **可借 / 在借 / 接收待检 / 已转出** 四态；借用登记借用人与
  归还柜，借出后原柜不能再借。
* 联网办理跨柜约定并发放 HMAC 交接凭据；约定办妥后原柜停机，指定柜仍可凭凭据收架。
  本柜借本柜还完全不依赖对柜。
* 收架登记验收：合格进收架柜可借库存；待检留柜，复检合格后才可借；下次借用产生
  新凭据，旧借单永久可查。
* 改回申请在指定柜确认放弃接收权前为待处理、原柜不能接收；指定柜先收架则改回
  明确失败，改回先办妥则旧凭据在指定柜被拒。待处理申请在联通恢复后经 outbox
  自动办结或失败。
* 异地归还结算后原柜可查到归还柜与验收结果，架永久标记已转出，不会因迟到回执、
  重送或重启重新成为可借；接收柜再出借不受影响。
* `request_id`（同号换内容拒绝）、`message_id`（柜间去重）、单事务状态机和
  持久 outbox 共同吸收迟到、乱序、重送与重启；竞争结果由指定柜的完整受理顺序
  唯一决定，并有线程级并发测试与两条可执行故事验证。
