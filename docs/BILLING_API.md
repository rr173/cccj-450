# 合印结算服务 — 调用说明

几个社团合用网版、少付几次开版费。本模块在既有印刷 HTTP 服务内增加合印场次
关账、归属更正、缴款退款与往来查询。全部金额以**整数分**计，允许为零；只记柜台
已经办理的收款和可以办理的退款，不对接任何外部支付系统。

* 纯标准库实现，状态全部落在同一个 SQLite 文件，重启即可继续办理。
* 所有写操作在一个 `BEGIN IMMEDIATE` 事务内完整生效，并带 `request_id` 幂等。
* 服务入口与既有印刷服务相同：

  ```bash
  python3 -m screenprint.server --db shop.sqlite3 --port 8080
  ```

* 不起端口的端到端演示：

  ```bash
  python3 -m screenprint.billing_demo
  ./scripts/run_billing_demo.sh
  ```

## 1. 概念与记账规则

| 概念 | 含义 |
| --- | --- |
| 社团 `club` | 付费主体，须先登记；编号 1–40 位字母/数字/`_`/`-`。 |
| 合印场次 `billing-session` | 班组交班提交的一批实刷与本场费率；`open` 为草稿，`closed` 后签出账单。 |
| 网版键 `screen_key` | `v{version_id}#s{screen_index}`：核准版编号 + 该版中网版位置，由既有报印记录确定。 |
| 账单快照 `bill snapshot` | 关账签出第 1 版；每次归属更正再签一版。**全部版本永久保留**。 |
| 回执 `receipt` | 柜台已办理的收款（`PAY-xxxxxx`）与退款（`REF-xxxxxx`），含被拒绝的退款。 |

### 1.1 场次与扫描号

* 班组提交本场**已经成功报印**的扫描号及每次实刷的付费社团；扫描号只能进一个
  场次（全局唯一），尚未交付的印张也可结算。
* 场次关账后，后续停单、改版或交付**不改变已发生的实刷**与已签账单。
* 每种网版班组只提交一次费率 `{setup_fee, unit_price}`，整数分、允许为零；费率
  必须恰好覆盖本场实刷用到的网版（缺网版或报了没用的网版都拒绝）。

### 1.2 开版费分摊（最大余数法）

同场同一网版的开版费只收一次，按各社团在该网版上的实刷次数比例分摊：

1. 每社先取整分 `setup_fee × 本社刷数 ÷ 总刷数`（向下取整）；
2. 剩余的每一分，按余数从大到小逐个补给社团；
3. 余数相同按社团编号**字典序**靠前的先得。

各社团另付 `自己实刷次数 × 每刷单价`，逐网版合计成社团账单；逐网版合计再汇成
整场总额。分摊总额恒等于开版费。

### 1.3 归属更正

* 关账后可在一笔更正里给若干扫描改付费社团，**可以改给当时未入账的社团**。
* 更正沿用原场次的实刷与费率，只换归属，重新分摊受影响网版，连带改算同用者应收。
* 每笔更正都记录：改了哪些扫描（改前/改后社团、网版键）、受影响网版、各社团
  相对**更正前**的金额变化。
* 原账单（第 1 版及历史各版）继续可查，原金额与明细保留；以后仍可纠正同一扫描，
  按前一次已办妥的归属接着算，账单版本逐次 +1。

### 1.4 缴款、配账与退款

* 社团实收款扣除已退款后为净资金，**优先抵最早关账的欠费场次，结清一场再抵下一场**。
* 查账按**当前应收**显示各场已抵（`allocated`）与未付（`unpaid`）金额。
* 净资金超过全部当前应收的部分是**可退余额** `refundable_balance`；退款只能从
  可退余额办理，支持部分或全额，余额不足整笔拒绝并留 `rejected` 回执。
* 更正移走应收或让已结清场次重新欠费时，实际缴款与退款仍记在**原社团**名下。

## 2. 通用约定

* 请求/响应均为 JSON；错误形状 `{"error": {"code", "message", "details"}}`。
* 所有写请求必须携带 `request_id`（1–80 位字母数字及 `_.:-`）：
  * 同号同内容重送：查回**首次办理结果**（含被拒绝的业务结果，如超额退款）；
  * 同号换内容：`409 request_id_conflict`；
  * 缺少或格式非法：`400 request_id_required`。
* 并发更正、退款由单库写锁 + 服务内单锁按某个完整先后顺序生效，不会出现半笔写入。
* 时间戳为 UTC ISO-8601。

| 状态码 | 含义 |
| --- | --- |
| 200 / 201 | 成功（退款被余额拒绝也返回 200，见下） |
| 400 | 请求格式错误 / 缺 request_id |
| 404 | 社团、场次、账单版本、回执不存在 |
| 405 | 路径存在但方法不对 |
| 409 | 业务冲突（关账校验失败、重复入账、幂等冲突、余额以外的规则冲突） |

## 3. 接口

### 3.1 社团

#### `POST /clubs`

```json
{"code": "PHO", "name": "摄影社", "request_id": "club-pho"}
```

返回 201。重复登记返回 409 `club_exists`。

#### `GET /clubs` / `GET /clubs/{code}`

### 3.2 合印场次

#### `POST /billing-sessions`

```json
{
  "request_id": "shift-1",
  "note": "夜班合印",
  "entries": [
    {"scan_id": "SC-001", "club": "PHO"},
    {"scan_id": "SC-002", "club": "GO"}
  ],
  "rates": [
    {"version_id": 1, "screen_index": 0, "setup_fee": 100, "unit_price": 10},
    {"version_id": 1, "screen_index": 1, "setup_fee": 30, "unit_price": 7}
  ]
}
```

建场即做引用校验，任一问题整场拒绝（409 `session_rejected`，`details.problems`
逐条列出）：

| reason | 含义 |
| --- | --- |
| `unknown_scan` | 扫描号在报印记录中不存在 |
| `scan_already_settled` | 扫描号已进另一场次（含 `session_id`） |
| `unknown_club` | 付费社团未登记 |
| `unknown_screen` | 费率指向的核准版/网版位置不存在 |
| `rate_missing` | 本场用到的某网版没有费率 |
| `rate_unused` | 报了本场用不到的网版费率 |

成功返回 201 和 `open` 场次（含解析出的每条实刷网版键）。

#### `POST /billing-sessions/{id}/close`

```json
{"request_id": "close-1"}
```

关账前重新完整校验（与建场同一套规则），通过后：签出第 1 版逐网版 + 逐社团账单、
登记扫描号当前归属、场次置 `closed`，全部在一个事务内完成。返回：

```json
{
  "session_id": 1,
  "closed_at": "2026-12-06T04:52:50Z",
  "bill": {
    "bill_version": 1,
    "source": "close",
    "grand_total": 181,
    "screens": [
      {
        "screen_key": "v1#s0",
        "setup_fee": 100, "unit_price": 10, "total_presses": 3, "total": 130,
        "clubs": [
          {"club": "PHO", "presses": 2, "setup_share": 67,
           "press_charge": 20, "total": 87}
        ]
      }
    ],
    "clubs": [
      {"club": "PHO", "total": 104, "lines": [ {"screen_key": "v1#s0", "...": "..."} ]}
    ]
  },
  "session": {"...": "完整场次状态..."}
}
```

重复关账返回 409 `session_already_closed`；同号重放返回首次关账结果。

#### `GET /billing-sessions` / `GET /billing-sessions?status=open|closed`

#### `GET /billing-sessions/{id}`

`closed` 场次带 `current_bill`（最新版账单）与 `bill_versions`（历史版本号列表）。

### 3.3 账单与更正

#### `GET /billing-sessions/{id}/bill`

返回最新版账单；加 `?version=1` 取任意历史版本（原始账单即第 1 版）。版本不存在
返回 404；场次未关账返回 409 `session_not_closed`。

#### `POST /billing-sessions/{id}/correct`

```json
{
  "request_id": "fix-1",
  "changes": [{"scan_id": "SC-001", "club": "GO"}]
}
```

返回 200：

```json
{
  "correction_id": 1,
  "bill_version_from": 1,
  "bill_version_to": 2,
  "changed_scans": [
    {"scan_id": "SC-001", "from_club": "PHO", "to_club": "GO",
     "screen_key": "v1#s0"}
  ],
  "affected_screens": ["v1#s0"],
  "club_deltas": [
    {"club": "CAL", "before": 43, "after": 44, "delta": 1},
    {"club": "GO", "before": 34, "after": 77, "delta": 43},
    {"club": "PHO", "before": 104, "after": 60, "delta": -44}
  ],
  "new_bill": {"...": "第 2 版完整账单..."}
}
```

错误码：`session_not_closed`、`correction_rejected`（扫描不在本场/社团未登记）、
`correction_noop`（全部扫描都改给原社团）。

#### `GET /billing-sessions/{id}/corrections`

列出该场全部更正（含改动扫描、逐社团差额、受影响网版与原始请求明细）。

### 3.4 缴款、退款与往来查询

#### `POST /clubs/{code}/payments`

```json
{"request_id": "pay-1", "amount": 1000, "note": "现金"}
```

返回 201，带回执与办理后的社团往来账。`amount` 必须是正整数分。

#### `POST /clubs/{code}/refunds`

```json
{"request_id": "ref-1", "amount": 50}
```

* 可退余额足够：201，`accepted: true`；
* 余额不足：**200**，`accepted: false`，回执 `status: "rejected"`、
  `reject_code: "refund_balance_insufficient"`，并在 `error` 字段给出申请额与当前
  可退余额。拒绝同样占用 request_id，重放查回同一张拒绝回执。

#### `GET /clubs/{code}/account`

```json
{
  "club": "PHO",
  "total_paid": 104,
  "total_refunded": 0,
  "net_funds": 104,
  "current_receivable": 60,
  "allocated": 60,
  "total_unpaid": 0,
  "refundable_balance": 44,
  "sessions": [
    {"session_id": 1, "bill_version": 2, "current_due": 60,
     "allocated": 60, "unpaid": 0}
  ]
}
```

`sessions` 按关账先后排列，展示各场当前应收、已抵与未付。

#### `GET /clubs/{code}/receipts` / `GET /receipts` / `GET /receipts/{receipt_no}`

回执保留原社团、金额、种类（`payment`/`refund`）与办理结果（`accepted`/`rejected`）。

## 4. 端到端故事（自动测试）

`tests/test_billing_story.py` 是一条可执行故事，覆盖题目要求的演示场景：

1. 三纸六刷建场关账，签出原始账单；
2. 摄影社 PHO 按原始账单缴清；
3. 更正把 SC-001 从 PHO 改给围棋社 GO —— 原账单与缴款回执原样保留，
   受影响网版重新分摊、同用者书法社 CAL 连带 +1，PHO 已缴款变成可退余额、
   GO 承接欠费；
4. PHO 全额退款后再退被拒并留拒办回执；
5. 同一扫描再次更正（GO → CAL），按前一次归属接着算，三张账单快照全部保留。

纯分摊/配账规则的单元测试在 `tests/test_billing_rules.py`，HTTP 端到端与并发、
重启持久化测试在 `tests/test_billing_api.py`。

```bash
python3 -m unittest tests.test_billing_rules tests.test_billing_api \
                     tests.test_billing_story -v
```
