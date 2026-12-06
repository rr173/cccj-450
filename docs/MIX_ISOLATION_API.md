# 混放纸隔离与召回 — 调用说明

纸厂通知某个来料批次可能有涂层缺陷。同款空白纸拆包后混放进同一料箱、
两箱之间按张调拨，具体拿的是哪个批号通常没有记录。本模块在现有丝网印刷
HTTP 服务内增加**混放纸的批号推理、冻结隔离与召回**：

* 每组混放记录固定使用**两个起初为空的料箱**（箱号 `1` / `2`），同组纸
  规格相同；不同组不互调，同一供应批号可以出现在多组。
* 库管登记入料（带批号）、箱间调拨（只知道数量）和取纸（从指定箱取一张
  登记成新印纸，填写现有印刷业务的纸号和作品）。
* 所有操作以实际受理顺序为准，调拨/取纸不能超过当时箱内张数；试点每组
  累计接收最多 **40 张**、最多 **3 个来料批次**。
* 取纸后可凭纸背批码补录某张纸的来料批号，已交付的也能补录。
* 质检员冻结/解冻供应批号，效力适用于各组；仍有任一可能来源处于冻结的
  印张在现有交付入口被拦下，全部可能来源都排除冻结批次后照原印刷规则
  办理。
* 明确没有混放记录的旧印张仍按原业务使用，无需补历史批号。

纯标准库实现，无第三方依赖；所有写操作在单个 `BEGIN IMMEDIATE` 事务内
受理，重启后用同一套流转记录重新推理，判定不变。

## 1. 判定模型

一次“完整解释”是给每次调拨/取纸分配具体批号，使得：

1. 每次移动不超过当时箱内各批号的张数；
2. 与全部已确认批码相容。

服务对每组记录跑一次精确前向 DP（两个箱 × 至多 3 个批号、至多 40 张，
状态空间很小），枚举所有可达的箱内批号计数状态，并在每个取纸事件上
记录该纸在**至少一种完整解释**中出现过的批号集合：

* `GET /mix-sheets/{sheet}` 的 `possible_lots` 只有能出现在至少一种完整
  解释中的批号；
* 一张纸的批码确认会强制该纸的取纸来源，可能使**另一张纸**排除某个
  来源（例如箱内只有一张 B-02，一张纸确认拿走 B-02 后，其余纸都不可能
  再来自 B-02）；
* 新确认与既有记录合起来无解时，返回 409 `confirmation_infeasible`，
  拒收该确认并保留原来的判定（不写入任何确认）。

## 2. 启动

与现有印刷服务同一个进程、同一个库：

```bash
cd /workspace
python3 -m screenprint.server --db shop.sqlite3 --port 8080
# 不起端口的端到端演示：
python3 -m screenprint.mix_demo
```

## 3. 接口

错误形状、状态码与既有服务一致：
`{"error": {"code", "message", "details"?}}`。

### 3.1 混放组

#### `POST /mix-groups`

```json
{"code": "G1", "spec": "250g 白卡"}
```

* `code` 唯一；`spec` 可选，记录同组纸规格。
* 返回 201 和组详情：两个箱 `total` 均为 0，附试点上限
  `limits: {"max_sheets": 40, "max_lots": 3}`。
* 重号返回 409 `mix_group_exists`。

#### `GET /mix-groups` / `GET /mix-groups/{code}`

组详情包含：

| 字段 | 含义 |
| --- | --- |
| `received_total` / `lot_codes` | 累计入料张数与本组出现过的批号 |
| `bins[].total` | 两个箱当前总张数（与批号解释无关，确定性计算） |
| `bins[].possible_compositions` | 该箱当前批号构成的全部可能（DP 终局状态） |
| `moves` | 按受理顺序的全部流转事件 |
| `sheets` | 本组取出的印纸：可能批号、确认批号、冻结交集、是否已交付 |
| `feasible` | 现有确认集合是否仍有解（正常受理路径恒为 true） |

### 3.2 箱间流转

#### `POST /mix-groups/{code}/intakes` — 入料（唯一带批号的事件）

```json
{"lot_code": "B-01", "bin": 1, "quantity": 10}
```

* `bin` 只能是 `1` 或 `2`；`quantity` ≥ 1。
* 累计接收超过 40 张 → 409 `group_capacity_exceeded`；
* 新批号使本组批号超过 3 个 → 409 `group_lot_limit_exceeded`。

#### `POST /mix-groups/{code}/transfers` — 两箱间调拨

```json
{"from_bin": 1, "to_bin": 2, "quantity": 3}
```

* 调拨只知道数量与方向，不记批号；同箱调拨返回 400。
* 超过当时来源箱张数 → 409 `insufficient_bin_sheets`（箱内总数确定性
  校验，具体批号构成由 DP 保证总有解释）。

#### `POST /mix-groups/{code}/withdrawals` — 取一张登记成新印纸

```json
{"bin": 1, "sheet": "C-01", "work": "CARD", "cells": 2}
```

* **同一事务**完成箱内扣数、`sheets` 新印纸登记（纸号全局唯一、固定
  作品与格数，与 `POST /works/{code}/sheets` 登记的纸完全同质）和混放
  关联；任一步失败整笔回滚。
* 空箱取纸 → 409 `insufficient_bin_sheets`；作品不存在 → 404；
  纸号重复 → 409 `sheet_exists`。

### 3.3 批码确认与来源查询

#### `POST /mix-confirmations` — 补录纸背批码（已交付也可补录）

```json
{"sheet": "C-01", "lot_code": "B-02"}
```

* 该纸必须来自某次混放取纸，否则 409 `no_mix_record`（无混放记录的旧
  印张不补历史批号）；纸号不存在 → 404。
* 新确认与既有流转/确认合起来无解 → 409 `confirmation_infeasible`，
  `details.conflicts` 给出冲突原因（`lot_not_possible` /
  `unknown_sheet_or_lot`），原判定保留。
* 同一纸重复确认同一批号幂等返回；改确认成另一批号返回 409
  `confirmation_infeasible`。
* 成功返回该纸的来源视图（同 `GET /mix-sheets/{sheet}`）。

#### `GET /mix-sheets/{sheet}` — 按纸号查仍可能的批号

```json
{
  "sheet": "C-01",
  "work": "CARD",
  "mix_record": true,
  "mix_group": "G1",
  "possible_lots": ["B-02"],
  "confirmed_lot": "B-02",
  "frozen_possible_lots": [],
  "delivery_blocked": false,
  "delivered": true
}
```

* `possible_lots` 只含至少一种完整解释中出现的批号，已排序。
* `mix_record: false` 表示无混放记录的旧印张，`possible_lots` 为空、
  `delivery_blocked` 恒为 false。

### 3.4 批次冻结与召回

#### `POST /lots/{lot_code}/freeze` / `POST /lots/{lot_code}/unfreeze`

* 冻结适用于各组；允许先于入料登记冻结（例如先收到通知再收货）。
* 重复冻结 → 409 `lot_already_frozen`；解冻未冻结批号 → 409
  `lot_not_frozen`。
* 每次冻/解都在 `mix_lot_events` 留痕，`GET /lots/{lot_code}` 可查
  事件序列；`GET /lots` 列全部登记过的批号。

#### 现有交付入口 `POST /jobs/{id}/deliver` 的冻结闸门

交付校验在“续印单有效、纸在单上、未释放未交付”之后、落墨达标校验之前
增加混放闸门：

* 该纸有混放记录且 `possible_lots` 与当前冻结批号有交集 → 409
  `delivery_quarantined`，`details` 给出 `frozen_possible_lots` 与
  `possible_lots`；
* 无混放记录，或所有可能来源都已排除冻结批号 → 继续按原印刷规则
  （落墨逐格等于目标）办理。

#### `GET /recalls` — 当前需追回的已交付印张

```json
{
  "frozen_lots": ["B-01"],
  "recalls": [
    {
      "sheet": "C-02",
      "mix_group": "G1",
      "possible_lots": ["B-01"],
      "frozen_lots": ["B-01"],
      "last_delivery": {
        "job_id": 2, "version_id": 1, "version_seq": 1,
        "delivered_at": "2026-12-06T07:59:58Z"
      }
    }
  ]
}
```

* 只列**已交付**且可能来源与冻结批号有交集的印张，以及各自涉及的冻结
  批号；未交付的暂缓纸不在名单里（它们在交付入口被拦）。
* 名单随确认/冻解实时变化；交付事实始终保留，召回不回滚任何印刷记录。
* 解冻后名单自动清空对应条目。

## 4. 端到端时序示例

对应可执行故事 `tests/test_mix_story.py` 与演示 `screenprint/mix_demo.py`：

1. 建组 `G1`，B-01、B-02 各入箱 1 一张；取纸登记 C-01、C-02，两张起初
   都可能来自任一批号。
2. 两张纸领单报印；**C-01 在冻结通知前交付**，C-02 印完待交。
3. 冻结 B-01：C-01 进入 `GET /recalls`（交付事实保留）；C-02 交付被
   409 `delivery_quarantined` 暂缓。
4. 补录 C-01 = B-02：C-01 移出召回；C-02 因箱内仅一张 B-02 被锁定为
   B-01，继续暂缓；把 C-02 也确认成 B-02 会 409 拒收且原判定保留。
5. 解冻 B-01：C-02 照原规则交付，召回名单清空。

## 5. 错误码一览

| code | 触发场景 |
| --- | --- |
| `mix_group_exists` | 混放组编号重复 |
| `group_capacity_exceeded` | 累计入料超过 40 张 |
| `group_lot_limit_exceeded` | 本组批号超过 3 个 |
| `insufficient_bin_sheets` | 调拨/取纸超过当时箱内张数 |
| `sheet_exists` | 取纸登记的纸号已存在（整笔回滚，不扣数） |
| `no_mix_record` | 对无混放记录的纸补录混放批码 |
| `confirmation_infeasible` | 新确认与既有记录合起来无解，或更改已确认批号 |
| `lot_already_frozen` / `lot_not_frozen` | 重复冻解 |
| `delivery_quarantined` | 交付时仍有冻结中的可能来源批次 |
