# 丝网印房续印服务

Python 3.11 + SQLite 的 HTTP 后端，用于在图案核准版本更替时判断哪些已部分印刷的
纸还能续印、给每张纸生成合法的续印计划，并保证交付纸面与某一份核准图案完全一致。

* 纯标准库，无第三方依赖
* 只建模格号、颜色编号、网版顺序与落墨历史，**不处理图片**
* 所有写操作单事务受理；同一扫描号不会重复实印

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

共 51 个测试：

| 文件 | 覆盖 |
| --- | --- |
| `tests/test_domain.py` | 目标印迹、跳过同色重复网版、整道印、不可打印网版延后、与穷举结果对照（4000 组随机）、24 道网版性能、输入校验 |
| `tests/test_api.py` | 版本生命周期、领单整批原子性、空计划、交付条件、停单、收回、扫描号唯一 |
| `tests/test_correction_story.py` | 完整“收到更正”故事（见下）、新版不影响旧单、停单复用、并发领单只有一张赢、收回与报印按到达顺序 |
| `tests/test_errors.py` | JSON 错误形状、405/404、坏 JSON、持久化与重启后扫描号仍唯一 |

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
screenprint/
  domain.py    纯规则：版本校验、目标印迹、精确续印规划
  storage.py   SQLite 表结构与单事务封装
  service.py   业务操作（作品/版本/纸张/续印单/报印/交付/停单/收回）
  server.py    http.server 路由、JSON 传输、错误映射
tests/         unittest 测试与 HTTP harness
docs/API.md    调用说明
```
