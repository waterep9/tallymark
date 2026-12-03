# 架构说明

本文补充 README 未展开的部分：数据模型、状态机、三条核心时序，以及失败模式与容量边界。

## 1. 分层与依赖

```
api (FastAPI)  ──►  metering / quota / billing / reconcile / catalog / jobs
                              │
                              ├──► pricing（纯函数，无 IO）
                              └──► db / util
audit / security / metrics  ──► db / util
```

约束：

- `pricing.py` 不 import 任何其他业务模块，所有金额计算可脱离数据库测试；
- 领域模块不 import `api`，可被 CLI、worker、测试直接调用；
- 只有 `db.py` 直连 SQLite，业务模块不持有连接生命周期。

## 2. 数据模型

| 表 | 关键字段 | 说明 |
| --- | --- | --- |
| `accounts` | `id`, `status`, `currency` | 账户；`suspended/closed` 拒绝写入 |
| `meters` | `name`, `aggregation` | 计量项；`sum` 用 `quantity`，`count` 每条事件计 1 |
| `price_books` | `version`, `effective_from`, `status` | 不可变价目表版本；`draft → active → archived` |
| `price_rules` | `model`, `included_qty`, `min_commit_micro`, `tiers` | 每个价目表 × 计量项一条 |
| `usage_events` | `event_id` UNIQUE, `quantity`, `billed_qty`, `window_start`, `late`, `frozen_period` | 原始事实，只追加 |
| `usage_windows` | PK(account, meter, window_start), `quantity`, `state` | 聚合结果；`open → closed → frozen` |
| `quota_policies` | PK(account, meter), `period`, `limit_qty`, `enforcement` | 日/月 × 硬限/软限 |
| `quota_breaches` | UNIQUE(account, meter, period_key) | 每个周期每个计量项一条告警 |
| `invoices` | PK `INV-<period>-<account>`, UNIQUE(account, period), `usage_checksum` | 账单头；幂等键即业务键 |
| `invoice_lines` | `quantity`, `amount_micro`, `pricing_snapshot` | 行项目 + 定价快照 |
| `settlement_runs` | `status`, `stats`, `idempotency_key` | `running → completed / blocked / failed` |
| `jobs` | `kind`, `dedupe_key` UNIQUE, `attempts`, `lease_until`, `status` | 任务；`pending → running → done / dead` |
| `audit_log` | `prev_hash`, `hash` | 哈希链 |
| `api_tokens` | `digest`, `scopes`, `revoked_at` | 只存摘要 |

时间统一存 `YYYY-MM-DDTHH:MM:SSZ`。因为格式定长且为 UTC，字符串比较等价于时间比较，窗口边界、账期范围、租约过期都能直接走索引。

## 3. 状态机

**窗口**

```
open ──(关闭任务：窗口结束 + 宽限期已过)──► closed ──(结算)──► frozen
  ▲                                          │                │
  └──── 新事件（窗口仍未关闭）────────────────┘                │
                 迟到事件（未冻结）→ 重算并保留 closed 状态 ◄────┘（不允许回写）
```

**账单**

```
issued ──(void)──► void ──(重新结算)──► 新 issued（同一 id）
```

`void` 时若该账期已无其他 `issued` 账单，则把 `frozen` 窗口退回 `closed`，允许重算。

**任务**

```
pending ──claim──► running ──complete──► done
   ▲                  │
   └──(退避重排)──────┴──(超过 max_attempts 或不可重试)──► dead ──retry──► pending
```

## 4. 核心时序

### 4.1 事件写入

```
POST /events
  │
  ├─ 校验字段（整数数量、RFC3339、properties ≤16KiB、时钟偏移 ≤10min）
  ├─ BEGIN IMMEDIATE（进程级写锁）
  │    ├─ 账户存在且 active？
  │    ├─ 计量项存在？
  │    ├─ event_id 已存在 → 返回原记录（duplicate=true）
  │    ├─ 配额判定：周期内已用 + 本次 ≤ 限额？
  │    │     └─ 硬限超限 → 记录 breach → 回滚 → 429
  │    ├─ 计算窗口：floor(occurred_at, 1h)
  │    │     ├─ 窗口 frozen → 改记到当前窗口，标记 frozen_period
  │    │     ├─ 窗口 closed → 标记 late_after_close，重算
  │    │     └─ 已过宽限但无窗口行 → 标记 grace_expired
  │    ├─ upsert usage_windows（quantity/billed_qty/event_count）
  │    └─ insert usage_events
  └─ COMMIT
```

所有分支在同一事务内，失败即整体回滚——不存在「扣了配额但事件没落库」。

### 4.2 结算

```
POST /settlements {period}
  │
  ├─ 插入 settlement_run(status=running)  → 独立提交，保证失败可观测
  ├─ BEGIN IMMEDIATE
  │    ├─ 选择价目表：active 且 effective_from < 账期结束时刻，取最新
  │    ├─ 账期内 state='open' 的窗口数 > 0 → PeriodBlocked（除非 allow_open）
  │    ├─ 按 (account, meter) 汇总窗口
  │    ├─ 逐账户定价：included → 阶梯/整量/固定费 → 最低消费
  │    ├─ 计算 usage_checksum
  │    │     ├─ 已有 issued 且 checksum 相同 → 复用
  │    │     ├─ 已有 issued 且 checksum 不同 → Conflict（要求先作废）
  │    │     └─ 已有 void → 删除后重开
  │    ├─ 写 invoices + invoice_lines（含快照）
  │    ├─ 冻结账期内 closed 窗口
  │    └─ 更新 run=completed + 审计
  └─ 异常：独立事务写 run=blocked/failed 后抛出
```

### 4.3 对账

```
reconcile(period)
  events   = SUM(billed_qty) GROUP BY (account, meter) WHERE window_start ∈ period
  windows  = SUM(quantity)   GROUP BY (account, meter) WHERE window_start ∈ period
  invoiced = SUM(line.quantity) GROUP BY (account, meter) WHERE invoice.period = period

  逐对比较：events vs windows（必须相等）、invoiced vs windows（已开票时必须相等）
  附加检查：账单总额 = 行项目之和 / 冻结窗口未被改写 / 已开票账期无开放窗口 / 窗口用量为正
  跨期补记：frozen_period = period 的事件单独列出，不参与差异判定
```

事件表用 `billed_qty` 而不是 `quantity` 做比对，是因为 `count` 型计量项的原始数量与计费数量不同。

## 5. 失败模式与应对

| 失败 | 表现 | 应对 |
| --- | --- | --- |
| 客户端重复上报 | 同一 `event_id` 多次到达 | 唯一键吸收，返回 `duplicate=true`，计数不重复 |
| 事件迟到（未开票） | 窗口已 `closed` 仍收到数据 | 重算聚合，`recomputed_at` 置位，结算时读到新值 |
| 事件迟到（已开票） | 窗口 `frozen` | 补记到当期窗口，`frozen_period` 记录来源，历史不变 |
| 并发超配额 | 20 线程抢 100 配额 | 写事务串行化 + 事务内判定，恰好 100 通过 |
| 结算时数据仍在流入 | 存在 `open` 窗口 | `period_blocked`（409），run 记录阻断原因 |
| 结算重跑 | 同一账期再次结算 | checksum 相同则复用，不同则拒绝 |
| worker 崩溃 | 任务停在 `running` | 租约过期后被其他 worker 回收，`attempts` 已计数防无限重试 |
| 任务持续失败 | 超过 `max_attempts` | 转 `dead`，保留 `last_error`，支持手动重放 |
| 价目表缺失计量项 | 有量无价 | 跳过该计量项，`stats.unpriced_meters` 显式暴露，不静默丢量 |
| 令牌泄露 | 库文件被读 | 只存 `sha256(id:secret)`，无法还原明文；可即时吊销 |
| 审计被篡改 | 改一行 detail | 哈希链断裂，`/audit/verify` 定位到具体条目 |

## 6. 性能与容量

实测（Windows 单进程，8 并发，见 README）：单条写入 306 rps / p50 25 ms，批量 100 条/请求 7330 事件/s，查询类 480–890 rps。

关键结论：

- 单条写入的 25 ms 大部分是「BEGIN IMMEDIATE + COMMIT」，不是业务计算。批量接口把 N 次提交压缩成 1 次，吞吐提升 24 倍；
- 读路径走 WAL 快照不阻塞写；`overview` 这类扇出查询用单条聚合 SQL，避免 N+1；
- SQLite 单写者是设计选择：它让配额判定、幂等、窗口聚合都能在一个事务里完成，代价是写入吞吐上限。要突破，需把写路径换成 PostgreSQL 并把窗口聚合搬到流处理。

## 7. 若要上生产

1. 存储换 PostgreSQL：`usage_windows` 改用 `INSERT ... ON CONFLICT DO UPDATE SET quantity = usage_windows.quantity + EXCLUDED.quantity`，与现有实现等价；`invoices` 的 `UNIQUE(account, period)` 直接作为幂等键。
2. 事件表按月分区，窗口表按账期归档；对账走只读副本。
3. 价目表与配额加二级缓存，读路径不落库。
4. 结算移入离线作业（Airflow / Temporal），API 只负责触发与查询。
5. 审计链定期把尾部 hash 锚定到外部存储或对象锁，防止整链重写。
