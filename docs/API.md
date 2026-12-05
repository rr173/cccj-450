# 丝网印房续印服务 — 调用说明

服务用 Python 3.11 标准库实现（`http.server` + `sqlite3`），没有第三方依赖。
只模拟印张格数、颜色编号和落墨历史，不处理任何图片。

## 1. 概念

| 概念 | 含义 |
| --- | --- |
| 作品 `work` | 一款图案。格号在同一款作品的所有版本中表示同一物理位置。 |
| 版本 `version` | 一款作品的一次核准。含固定格数 `cells` 和按顺序使用的 1–24 道网版。 |
| 网版 `screen` | `{index, color, cells}`：本次在该颜色下会落墨的格号集合。 |
| 纸张 `sheet` | 以纸张编号登记的白纸，固定属于一款作品和固定格数。 |
| 印迹 `stacks` | 每格从底到顶的颜色编号序列，表示这张纸的实际印刷历史。 |
| 续印单 `job` | 印工按某个已核准版本为一组纸领的工作单；每张纸有自己的计划与位置。 |
| 交付 `delivery` | 纸张实际印迹已达到该单目标后的签收；交付后不再续印。 |

一台纸的“实际印迹”就是 `stacks`：

```json
[[100, 200, 500], [100, 200, 500], [100, 300, 500], [100, 300, 500]]
```

目标版的目标印迹由网版顺序直接算出：每格依次追加该网版的颜色，得到从底到顶的
序列。纸张可用，当且仅当它的每一格都是目标序列的**前缀**，且选出的网版按目标
顺序印完后整张纸正好等于目标。

## 2. 启动

```bash
cd /workspace
python3 -m screenprint.server --db shop.sqlite3 --host 127.0.0.1 --port 8080
# 只建库：
python3 -m screenprint.server --db shop.sqlite3 --init-only
```

数据库可反复重开；状态全部落在 SQLite 中，服务重启后扫描号仍然唯一、印迹仍然保留。

## 3. 通用约定

* 请求与响应都是 JSON（`Content-Type: application/json; charset=utf-8`）。
* 失败响应的形状：

  ```json
  {"error": {"code": "not_usable", "message": "……", "details": {...}}}
  ```

* 所有写操作在一个 `BEGIN IMMEDIATE` 事务里完整受理；多个请求同时到达时，以
  完整受理顺序为准（SQLite 写锁 + 服务内单锁）。同一扫描号永远只兑现一次。
* 时间戳为 UTC ISO-8601。

### 状态码

| 状态 | 含义 |
| --- | --- |
| 200 / 201 | 成功 |
| 400 | 请求格式错误（字段缺失、类型错误、JSON 损坏） |
| 404 | 作品、纸张、版本、续印单不存在 |
| 405 | 路径存在但不支持该方法 |
| 409 | 业务规则冲突（版本未核准、整批拒绝、纸张被占用、重复扫描号等） |
| 500 | 未预期内部错误（不会留下半笔写入） |

## 4. 接口

### 4.1 作品与版本

#### `POST /works`

```json
{"code": "CARD", "title": "贺卡"}
```

* `code`：字母/数字/`_`/`-`，1–40 字符，唯一。
* 返回 201 和作品详情。

#### `GET /works/{code}`

返回作品的版本列表和纸张列表（`sheets[].busy` 表示是否被未结单占用）。

#### `POST /works/{code}/versions`

登记**待核准**（`pending`）的新版。此版本不能领续印单、报印或交付。

```json
{
  "cells": 4,
  "label": "客户更正",
  "screens": [
    {"color": 100, "cells": [0, 1, 2, 3]},
    {"color": 200, "cells": [0, 1]},
    {"color": 300, "cells": [2, 3]},
    {"color": 500, "cells": [0, 1, 2, 3]}
  ]
}
```

* `cells` 是固定格数；所有格号必须在 `0..cells-1`。
* `screens` 按使用顺序，最多 24 道；每道 `cells` 非空、无重复。
* 返回 201，`status: "pending"`。

#### `GET /versions/{id}`

#### `POST /versions/{id}/approve`

核准一个 `pending` 版本。核准版才能领单。已核准或已收回的版本再调用返回 409。

#### `POST /versions/{id}/retract`

收回一个已核准版本：

* 该版本未结的续印单全部停止（`status: "retracted"`）；
* 其未交付纸张释放（`released_sheet_ids`），可改按其他核准版领单；
* 已报实印的落墨保留在纸上；
* 已交付的纸保留原版本和实际印迹，不释放、不回滚；
* 收回后不能再按此版领单、报印或交付，该版也不能再核准。

### 4.2 纸张

#### `POST /works/{code}/sheets`

```json
{"code": "C-01", "work": "CARD", "cells": 4}
```

* 纸张编号全局唯一；一张纸只属于同一款作品。
* 纸张登记后是空白纸；之后实际落墨都由报印写入。

#### `GET /sheets/{code}`

返回 `stacks`（逐格从底到顶）、`history`（每道实印的完整记录：`job_id`、
`seq`、`screen_index`、`color`、`cells`、`scan_id`、时间）、`deliveries`
（交付记录、对应版本）和 `current_job`（当前未结单及位置）。

#### `GET /sheets/{code}/status?version_id={id}`

只读的续印可行性检查，不会占用纸张：

```json
{
  "sheet": "C-02",
  "version_id": 2,
  "version_seq": 2,
  "usable": true,
  "remaining_screens": 2,
  "plan": [
    {"index": 2, "color": 300, "cells": [2, 3]},
    {"index": 3, "color": 500, "cells": [0, 1, 2, 3]}
  ]
}
```

不可用时 `usable: false` 并给出 `reason`：

| reason | 含义 |
| --- | --- |
| `not_usable` | 实际颜色序列不是目标前缀（例如已印上更新的颜色） |
| `sheet_busy` | 正被某张未结单占用 |
| `wrong_work` | 这张纸属于另一款作品 |
| `cell_count_mismatch` | 纸张格数与目标版格数不同 |

若目标版未核准或已收回，直接返回 409 `version_not_ready`。

### 4.3 续印单

#### `POST /versions/{id}/jobs`

```json
{"sheets": ["C-02", "C-03"]}
```

为一个已核准版本批量领单。**整批原子**：任何一张纸不存在、属于别的作品、不能
接印（`not_usable`、`cell_count_mismatch`）或已被未结单占用（`sheet_busy`），整批
返回 409 `batch_rejected`，`details.problems` 列出每张问题纸及其原因，且不写入任何
东西。

成功返回 201：

```json
{
  "id": 2,
  "version_id": 2,
  "status": "open",
  "sheets": [
    {
      "sheet": "C-02",
      "plan": [
        {"index": 2, "color": 300, "cells": [2, 3]},
        {"index": 3, "color": 500, "cells": [0, 1, 2, 3]}
      ],
      "position": 0,
      "next_screen": {"index": 2, "color": 300, "cells": [2, 3]}
    }
  ]
}
```

计划规则：

* 只能按目标版的顺序选网版，每道最多一次；
* 可以跳过不需要的网版（包括颜色完全相同的重复网版：纸上已有的同色层可顶替）；
* 每道被选中的网版必须在这张纸所有落墨格上整道印一次；
* 已完全相同的纸返回空计划（`plan: []`，`remaining_screens: 0`），可直接交付；
* 无解时该纸不可用于此版。

规划是精确搜索（24 道网版上限下极小），不是贪心：某个当下不能印的网版可能必须
等别的网版推进共享格后再印，算法会找到任意一套合法计划。

#### `GET /jobs` / `GET /jobs?version_id={id}`

#### `GET /jobs/{id}`

#### `POST /jobs/{id}/print`

```json
{"sheet": "C-02", "seq": 2, "scan_id": "SCAN-0002"}
```

* `seq` 是该纸计划中的第几道（从 1 起），**必须等于当前位置 + 1**，保证按单顺序
  逐道报实印；`seq` 超出计划长度或不对应返回 409 `wrong_position` / `plan_finished`。
* `scan_id` 全局唯一；重复返回 409 `duplicate_scan`，不会二次落墨。
* 服务按计划中该步的全部落墨格在整张纸上写一层颜色，并推进位置。
* 续印单已停止/完成、版本已收回、该纸已释放或已交付时均拒绝（`job_closed` /
  `sheet_released` / `already_delivered`）。

#### `POST /jobs/{id}/deliver`

```json
{"sheet": "C-02"}
```

只有当该纸**实际印迹逐格等于目标版目标**时才成功（否则 409 `ink_incomplete`）。
交付后该纸离开续印单、可被检查但不再续印；当单上所有未释放纸都已交付，单自动
`completed`。

#### `POST /jobs/{id}/stop`

停止未结单尚未印刷的部分：

* 单变 `stopped`；
* 未交付纸全部释放（`released_sheet_ids`），可改按其他核准版领单；
* 已报实印的落墨保留在纸上；
* 同一单之后不能再报印或交付。

## 5. 关键业务规则一览

1. 等待核准（`pending`）或已收回的版本不能领单/报印/交付。
2. 单张纸的目标版最多 24 道网版（登记时校验，超过返回 409 `too_many_screens`）。
3. 一张纸同一时刻最多被一张未结单占用。
4. 每道网版只能整张纸整道印；不同格的落墨顺序只在同一格内有意义，但同一网版的
   全部落墨格必须同时应用。
5. 已印上的层不可擦除，所以纸张必须在每格上已是目标前缀。
6. 可核准新版而旧单继续办理；要拿走旧版的纸必须**收回**旧版或**停止**旧单。
7. 收回、报印、领单以完整受理顺序为准；同一扫描号不能重复实印。
8. 已交付纸保留原版本与实际印迹。

## 6. 收到更正后的典型流程

见 `tests/test_correction_story.py` 的完整可执行示例；概要是：

1. 旧版已核准，若干纸已部分印刷（有的已满版但未交付，有的印到一半，有的还是白纸）。
2. 客户更正：把新版登记为 `pending`，再 `approve`。
3. 旧版 `retract` → 旧单停止、未交付纸释放；已印的层留在纸上。
4. 对每张释放的纸 `GET /sheets/{code}/status?version_id=新版`：
   能接印的会给出跳过已完成网版后的剩余计划，不能接印的（例如最上面已经是旧版
   特有颜色）标 `not_usable`。
5. 只把 `usable: true` 的纸放进同一批 `POST /versions/{新版}/jobs` —— 整批不会
   因为混进不可用纸而失败（它们已被提前筛掉）。
6. 按计划 `print` / `deliver`，交付后纸面颜色序列与新版目标完全相同。

旧版已经全印好但尚未交付的纸通常无法接着印新版（最上面已是被替换的颜色）；让它
继续旧单交付（若旧版仍核准），或者报废。这正是要“保证交付的纸按同一份核准图案”
的取舍。
