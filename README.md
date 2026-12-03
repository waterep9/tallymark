# Tallymark · 用量计量与计费结算平台

> 面向 SaaS / API 网关 / 云资源的用量计费底座：把「事件 → 用量 → 配额 → 账单 → 对账」整条链路做成可运行、可审计、可复算的系统。

计费系统真正的难点不在算乘法，而在四件事：

1. **事件会重复、会迟到、会乱序**——同一笔用量可能被上报 3 次，也可能在账期关账 2 天后才到；
2. **配额不能超卖**——并发写入下，硬限必须严格，不能靠「先查再写」；
3. **账单一旦发出就不可改写**——修数据只能靠作废重开，否则对账永远对不上；
4. **必须能自证算对了**——事件、窗口聚合、账单行三方要能互相校验。

Tallymark 用一个可单机运行的 Python 服务把这些问题完整实现出来，并给出可复现的故障演练与压测数据。

---

## 能力总览

| 能力 | 实现要点 |
| --- | --- |
| 用量上报 | 单条 / 批量（≤500，单事务提交、逐条结果、允许部分成功） |
| 幂等 | `event_id` 唯一键，重复上报返回原记录并置 `duplicate=true` |
| 窗口聚合 | 小时窗口，`sum` / `count` 两种计量语义，`billed_qty` 与原始 `quantity` 分离 |
| 迟到处理 | 宽限期内回补重算；已开票账期**补记到当期窗口**，历史窗口不可变 |
| 配额 | 日/月周期、硬限拦截（429）、软限告警（去重），写事务内判定，不超卖 |
| 定价 | 阶梯累进 `graduated`、整量 `volume`、固定费+超量 `flat`；免费额度、最低消费；金额用整数微单位 |
| 结算 | 账期门禁（存在开放窗口则阻断）、幂等重跑、按价目表版本快照、窗口冻结 |
| 账单 | 不可变；作废后解冻窗口再重开；每条行项目带完整定价快照可供复算 |
| 对账 | 事件 → 窗口 → 账单三方比对 + 4 项一致性检查（总额、冻结窗口、开放窗口、空窗口） |
| 任务 | 租约 + 心跳 + 指数退避 + 死信 + 去重键；worker 自维护关窗节拍 |
| 可观测 | Prometheus `/metrics`、结构化任务状态、结算 run 统计 |
| 安全 | 令牌摘要存储、5 个作用域、令牌桶限流、请求体大小限制、审计哈希链 |
| 控制台 | 无框架单页：概览 / 写入 / 用量与配额 / 计费 / 对账 / 任务与审计 |

---

## 架构

```
                    ┌──────────────────────────────────────────┐
                    │  浏览器控制台（原生 JS，零构建）           │
                    └───────────────────┬──────────────────────┘
                                        │ HTTP + Bearer Token
┌───────────────────────────────────────▼───────────────────────────────────────┐
│  接入层  api.py                                                                │
│  路由 / 作用域鉴权 / 令牌桶限流 / 请求体限流 / 错误码映射 / Prometheus 指标     │
└───────┬───────────────────┬────────────────────┬───────────────────┬──────────┘
        │                   │                    │                   │
┌───────▼──────┐  ┌─────────▼────────┐  ┌────────▼────────┐  ┌───────▼────────┐
│ metering.py  │  │  quota.py        │  │ billing.py      │  │ reconcile.py   │
│ 事件写入     │  │ 日/月配额        │  │ 账期门禁        │  │ 三方对账       │
│ 窗口聚合     │  │ 硬限/软限        │  │ 定价 + 快照     │  │ 一致性检查     │
│ 迟到路由     │  │ 越限告警         │  │ 冻结 + 作废     │  │                │
└───────┬──────┘  └─────────┬────────┘  └────────┬────────┘  └───────┬────────┘
        │                   │                    │                   │
        │            ┌──────▼────────────────────▼───────┐           │
        └────────────►  pricing.py（纯函数）             ◄───────────┘
                     │  阶梯 / 整量 / 固定费 / 微单位     │
                     └──────────────┬────────────────────┘
                                    │
┌───────────────────────────────────▼───────────────────────────────────────────┐
│  基础设施：db.py（线程内连接复用 + 写锁 + BEGIN IMMEDIATE）、jobs.py（租约/退避）│
│            security.py、audit.py（哈希链）、metrics.py、catalog.py             │
│  存储：SQLite（WAL）——同一套 schema 可平移到 PostgreSQL                         │
└───────────────────────────────────────────────────────────────────────────────┘
```

**数据流**

```
usage_events ──聚合──► usage_windows ──结算──► invoices + invoice_lines
     │                      │                          │
     └──────── 对账：三方按 (账户, 计量项, 账期) 比对 ───┘
```

**模块依赖是单向的**：`pricing` 不依赖任何 IO，`metering/quota/billing/reconcile` 只依赖 `db` 与 `pricing`，`api` 只做编排。定价逻辑因此可以用 24 个纯函数用例穷举覆盖，不需要起服务。

---

## 关键设计取舍

**1. 金额用整数微单位（1 元 = 1_000_000 micro），不用 float/Decimal。**
浮点在累加十万条用量后会出现分位漂移；Decimal 需要序列化约定。整数 micro 让「单价 × 数量」变成精确整数乘法，数据库里也是 INTEGER，顺带获得索引友好性。

**2. 窗口按事件时间归属，账单按窗口归属。**
账单不直接 SUM 事件时间，而是 SUM 窗口。因为迟到事件可能被补记到后续窗口——按事件时间会漏、按窗口不会。这也让「跨期补记」有明确落点：事件 `occurred_at` 保留原值，`window_start` 指向实际计费窗口，并记录 `frozen_period`。

**3. 已开票账期绝不回写。**
迟到事件落在 `frozen` 窗口时，不改历史聚合，而是计入接收时刻所在窗口。代价是「11 月的用量出现在 12 月账单」，收益是账单可复现、对账永远闭合。这是取舍，不是缺陷。

**4. 结算前要求账期内无 `open` 窗口。**
开着窗口就出账，等于给「数据还在流进来」和「账单已发出」之间制造竞态。需要提前出账时显式传 `allow_open=true`，并接受重跑会因用量摘要变化而报冲突。

**5. 账单幂等键是 (账户, 账期)，不是随机 ID。**
重跑时比较用量摘要（`meter:qty` 的 sha256）：一致就复用，不一致就拒绝。这让「重复调用结算接口」变成安全操作，同时守住「已发出的账单不可静默改写」。

**6. 配额判定放在写事务内，而不是业务层先查后写。**
`BEGIN IMMEDIATE` + 进程级写锁把「读用量 → 判限额 → 写事件」变成临界区。20 并发抢 100 配额，恰好 10 个成功、总用量恰好 100——单元测试里有这个用例。

**7. SQLite 但按「可替换」的方式使用。**
没有用 ORM 的动态特性，SQL 都是显式列名；时间统一存 RFC3339 字符串（可直接比较大小）；只有 `ON CONFLICT` 与窗口聚合用了方言特性，平移到 PostgreSQL 的成本可控。单机 300 rps 写入不是运行时天花板，而是 SQLite 单写者的合理水位。

**8. 定价快照随行项目落库。**
`invoice_lines.pricing_snapshot` 存当时的模型、阶梯、免费额度、最低消费、每档用量与金额。价目表后续改版不影响历史账单复算，客服也能解释「这一分钱是怎么来的」。

**9. 审计只记状态变更，不记每条事件。**
每条用量事件都进哈希链会让写入吞吐掉一个数量级，且价值有限——事件的完整性由 `event_id` 唯一键与对账保证。审计链覆盖账户、计量项、价目表、配额、结算、作废、令牌这些「改变规则或钱」的动作。

**10. 任务去重键表达「同一件事」，不是「同一次执行」。**
`dedupe_key` 在 pending/running 时丢弃重复入队；任务完成或死信后再次入队会重置同一行。这样「按账期结算」「关闭到期窗口」都可以被安全地重复触发。

---

## 快速开始

### 本地运行

```bash
python -m venv .venv
.venv/Scripts/python.exe -m pip install -e ".[dev]"      # Linux/macOS: .venv/bin/python

.venv/Scripts/python.exe -m tallymark.cli --db data/tally.db seed
.venv/Scripts/python.exe -m tallymark.cli --db data/tally.db close-windows
.venv/Scripts/python.exe -m tallymark.cli --db data/tally.db settle --period 2026-11
.venv/Scripts/python.exe -m tallymark.cli --db data/tally.db serve --port 8080
```

打开 <http://127.0.0.1:8080>，把 `data/demo.token` 的内容粘进右上角令牌框。也可以用深链直接进某个面板：

```
http://127.0.0.1:8080/?token=<TOKEN>&period=2026-11#panel/billing
```

### Docker

```bash
docker compose up -d --build
docker compose exec tallymark python -m tallymark.cli seed
```

数据落在 `./data`（容器内 `/data`），`TALLYMARK_*` 环境变量见 `config.py`。

### 演示数据说明了什么

`seed` 会创建 3 个账户、4 个计量项（`api_calls` 按次累加、`storage_gb_hour`、`egress_gb`、`support_seat` 按事件计次）、2 个价目表版本（11 月 / 12 月），并回填上个月与本月至今约 1500 条事件。

回填的历史事件都会被标记为 `late`——它们确实是在窗口关闭后才写入的，这正是「历史补录」的真实语义。演示库里可以直接看到迟到路径、窗口重算与跨期补记。

---

## 界面

| 概览 | 用量与配额 |
| --- | --- |
| ![概览](docs/screenshots/overview.png) | ![用量](docs/screenshots/usage.png) |

| 计费结算 | 对账 |
| --- | --- |
| ![计费](docs/screenshots/billing.png) | ![对账](docs/screenshots/reconcile.png) |

---

## API

所有接口前缀 `/api/v1`，鉴权用 `Authorization: Bearer <token>` 或 `X-API-Key`。令牌形如 `tk_<id>.<secret>`，库里只存 `sha256(id:secret)`。

| 方法 | 路径 | 说明 | 作用域 |
| --- | --- | --- | --- |
| GET | `/healthz` | 健康检查 | 无 |
| GET | `/api/v1/overview` | 平台总览（含审计链状态、任务统计） | `usage:read` |
| GET/POST | `/api/v1/accounts` | 账户列表 / 创建 | `usage:read` / `admin` |
| POST | `/api/v1/accounts/{id}/status` | 启用、暂停、关闭 | `admin` |
| GET/POST | `/api/v1/meters` | 计量项 | `usage:read` / `admin` |
| POST | `/api/v1/events` | 单条用量上报（幂等） | `events:write` |
| POST | `/api/v1/events/batch` | 批量上报，逐条结果 | `events:write` |
| GET | `/api/v1/events/recent` | 最近事件 | `usage:read` |
| GET | `/api/v1/usage/series` | 按窗口的用量序列 | `usage:read` |
| GET | `/api/v1/usage/summary` | 账期内按计量项汇总 | `usage:read` |
| GET | `/api/v1/quota` | 配额水位 | `usage:read` |
| PUT | `/api/v1/quota/{account}/{meter}` | 配置配额 | `admin` |
| GET | `/api/v1/quota/breaches` | 越限告警 | `usage:read` |
| GET/POST | `/api/v1/pricebooks` | 价目表版本 | `billing:read` / `billing:write` |
| POST | `/api/v1/pricebooks/{v}/activate` \| `/archive` | 激活 / 归档 | `billing:write` |
| POST | `/api/v1/pricebooks/{v}/quote` | 定价试算（不落库） | `billing:read` |
| POST | `/api/v1/settlements` | 结算账期（`allow_open` 可提前出账） | `billing:write` |
| GET | `/api/v1/settlements` | 结算 run 列表 | `billing:read` |
| GET | `/api/v1/invoices` \| `/invoices/{id}` | 账单列表 / 明细（含定价快照） | `billing:read` |
| POST | `/api/v1/invoices/{id}/void` | 作废账单（必要时解冻窗口） | `billing:write` |
| GET | `/api/v1/reconcile` | 三方对账 | `billing:read` |
| GET | `/api/v1/jobs` | 任务列表与统计 | `admin` |
| POST | `/api/v1/jobs/{id}/retry` | 重放死信 | `admin` |
| POST | `/api/v1/jobs/close-windows` \| `/jobs/reconcile` | 手动入队 | `admin` |
| GET | `/api/v1/audit` \| `/audit/verify` | 审计尾部 / 全链校验 | `admin` |
| POST | `/api/v1/tokens` | 签发令牌 | `admin` |
| GET | `/metrics` | Prometheus 指标 | 无 |

上报示例：

```bash
curl -X POST http://127.0.0.1:8080/api/v1/events \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"event_id":"evt-001","account_id":"acme","meter":"api_calls","quantity":1200,"occurred_at":"2026-11-15T10:05:00Z"}'
```

错误统一返回 `{"error": "...", "message": "...", "detail": {...}}`。硬限超限返回 429 并带 `Retry-After`；账期门禁返回 409 `period_blocked`。

---

## 测试与验证

```bash
.venv/Scripts/python.exe -m pytest tests      # 142 passed
.venv/Scripts/python.exe -m pyflakes src tests scripts
```

- **142 个单元/集成用例**：定价 24 项（含边界档位、最低消费、校验），计量 25 项（幂等、迟到、冻结补记、批量部分成功），配额 10 项（含 20 并发抢 100 配额不超卖），结算 18 项，对账 7 项，任务 16 项，HTTP 27 项，审计 5 项，令牌与限流 10 项。
- **`scripts/scenarios.py` 34 项 HTTP 演练全通过**：幂等重复、硬限 429 且不落库、批量部分成功、关窗、结算门禁 409、幂等重跑复用、冻结窗口补记、作废重开、三方对账、权限 403、审计链、定价试算、输入防护。

### 压测（Windows 单进程，8 并发）

| 场景 | 请求 | RPS | p50 | p95 | p99 |
| --- | --- | --- | --- | --- | --- |
| 单条事件摄入 | 2400 | 306.3 | 25.3 ms | 31.1 ms | 35.0 ms |
| 批量摄入（100 条/请求） | 120 | 73.3（≈7330 事件/s） | 50.1 ms | 77.5 ms | 92.3 ms |
| 用量序列查询 | 600 | 553.7 | 14.7 ms | 18.7 ms | 20.8 ms |
| 定价试算 | 1200 | 893.6 | 8.7 ms | 11.7 ms | 19.6 ms |
| 总览聚合 | 600 | 484.9 | 15.7 ms | 22.8 ms | 27.7 ms |

写入路径的瓶颈是 SQLite 单写者 + 进程级写锁（这是正确性换来的），不是业务逻辑：批量 100 条/请求时吞吐提升约 24 倍，说明单条 25 ms 主要耗在事务提交而非计算。

---

## 已知边界

- **单机 SQLite**：适合单区域、百万级事件/月的量。再往上要把窗口聚合换成列式存储、把结算搬进离线作业，schema 已按可迁移方式设计。
- **时区**：全部 UTC，账期固定为自然月。多时区账期需要引入账户级时区字段。
- **币种**：单账户单币种，不做汇率换算与多币种账单。
- **负用量**：不接受。冲正走「作废账单 + 重开」，避免负事件绕过配额。
- **税务/折扣/优惠券**：未实现。行项目结构已预留（`subtotal` 与 `total` 分离）。
- **多副本**：任务靠租约互斥，但 SQLite 单文件不适合多机共享；生产应替换为 PostgreSQL + 对象存储。

---

## 目录结构

```
src/tallymark/
  api.py          HTTP 路由、鉴权、错误映射、静态资源
  metering.py     事件写入、幂等、窗口聚合、迟到路由、关窗
  quota.py        配额判定、越限告警、水位查询
  pricing.py      定价引擎（纯函数，整数微单位）
  billing.py      账期结算、账单、作废、run 记录
  reconcile.py    事件/窗口/账单三方对账与一致性检查
  catalog.py      账户、计量项、价目表、总览
  jobs.py         任务队列（租约/心跳/退避/死信）与 worker
  security.py     令牌签发校验、作用域、令牌桶
  audit.py        审计哈希链
  metrics.py      Prometheus 文本渲染
  db.py           SQLite 连接复用、写事务、schema
  cli.py          seed / serve / settle / reconcile / worker
  static/         单页控制台
tests/            142 个用例
scripts/          scenarios.py（34 项演练）、bench.py（压测）
docs/             架构说明与截图
```

更细的表结构、状态机与时序说明见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

## License

MIT
