# 无现金收藏品循环互换服务

一个用 **Python + FastAPI + SQLite** 实现的服务端，用于民间收藏小组之间的
无现金物品互换。只处理「由参与者主动提出、至少三位不同持有人」的**明确循环
方案**；没有自动撮合、估价或支付接口。

循环的语义是「**按列出顺序接收**」：参与者按顺序列出「自己交出的物品」，
列表中的第 `i` 位会收到第 `i+1` 位列出的物品（末位收到第一位的物品）。
每件物品只属于一位当前持有人；一次交割在一个事务内完成全部持有关系变更。

## 快速开始

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 启动服务（默认数据库 swap.db）
.venv/bin/uvicorn app.main:app --port 8000

# 另开终端跑端到端演示（会启动两个相交方案并展示跨方案释放）
.venv/bin/python demo.py http://127.0.0.1:8000
```

交互式 API 文档：<http://127.0.0.1:8000/docs>

运行测试：

```bash
.venv/bin/python -m pytest tests -q
```

## 身份与认证

- `POST /holders` 创建持有人，返回 `token`（只在创建时返回一次）。
- 之后所有写操作都要带请求头 `X-Holder-Token: <token>`。
- **不能替别人确认**：确认接口只接受「请求者本人 = 方案中的某位参与者」。

## 数据模型（SQLite）

| 表 | 作用 |
| --- | --- |
| `holders` | 持有人与令牌 |
| `collectibles` | 每件藏品的唯一编号 + 当前持有人 |
| `proposals` | 提案；状态 `open/settled/rejected/expired/invalidated`，含截止时间与结束原因 |
| `participants` | 提案内各「接收位置」对应的持有人与其交出的物品 |
| `confirmations` | 每位参与者的确认历史；`released_at` 标记解除，历史只追加不覆盖 |
| `reservations` | 确认对某件物品的**独占锁**（每件物品最多一行） |
| `transfers` | 每次交割实际发生的持有关系变更（追加式） |
| `events` | 提案的事件审计流，用于解释结果 |

## 关键规则与实现要点

1. **至少三人、互不相同**：`POST /proposals` 校验循环长度 ≥ 3、持有人与物品
   都不重复，且发起人本人必须在循环内。创建时即校验「列出的物品确由列出的
   持有人持有」。
2. **同一藏品可出现在多个未完成提案里**，但一经某位持有人确认，`reservations`
   表就把该物品独占锁给该提案；对另一个提案的确认会返回
   `409 ITEM_RESERVED`，并明确指出锁定它的提案。
3. **待确认期间归属不变**：物品仍显示在原持有人名下，但 `GET /collectibles/…`
   返回 `pending_confirmation` 且 `can_be_confirmed_for_other_proposal=false`，
   调用方一眼能看出它暂不能另行确认。
4. **确认时复核现实**：确认前重新核对方案中每件物品是否仍由列出的持有人持有；
   任一不符则提案以 `HOLDER_MISMATCH` 失效。
5. **全员确认才一次性交割**：最后一个确认在同一事务内完成全部持有关系变更，
   不允许只交割其中一件。`transfers` 与 `events` 都可审计。
6. **交割引起的失效立即生效**：交割后扫描所有未完成提案，凡有物品原持有人
   已不再成立的，立即置为 `invalidated`，并在**同一事务**内解除其全部确认，
   因此该提案内已被确认的其他物品可立刻用于别的方案（`transfers` 记录原因，
   `outcome.invalidated_by` 指向导致失效的提案）。
7. **拒绝 / 撤回**：交割前任一参与者可拒绝整个提案，或撤回**自己**的确认；
   两者都结束整个提案并解除该方案全部确认。已交割的提案不可逆转
   （返回 `409 PROPOSAL_CLOSED` 并附最终结果）。
8. **截止时间到点即失效**：每次读/写事务开始时先做一次 sweep，把已过截止的
   提案置为 `expired` 并解除全部确认；已过期的确认绝不会被当作有效确认使用。
9. **最终结果必须可解释**：所有提案视图都含 `outcome`（状态、原因码、原因
   文案、决定时间/人、导致失效的提案、最终持有人列表）与 `events` 审计流。
   竞争失败的请求也会收到 `409 PROPOSAL_CLOSED`，其中内嵌完整的最终提案视图，
   而不是只回一句「收到请求」。

## 并发与线性化

对状态有影响的每个操作（确认、交割、拒绝、撤回、以及任何可能观察到截止时间
的读）都在 SQLite 的 `BEGIN IMMEDIATE` 事务中执行（见 `app/db.py`
的 `serialized_tx`）。SQLite 因此成为整个服务的唯一线性化点：互相竞争的确认、
交割、拒绝与到期结算被逐条排序，不会出现同一物品被双重锁定或部分交割。

时钟读取发生在事务**内部**（`Clock.now()`），使「是否已到截止」的判断与事务
本身线性化。

## 可本地控制时钟

`Clock`（`app/clock.py`）支持三种模式，全程不直接调用 `time.time()` 做业务判断：

- `real`：墙钟；
- `fixed`：冻结在某个时刻，用 `advance` 显式推进；
- `offset`：墙钟 + 偏移。

通过 HTTP 控制：

```bash
curl -X POST localhost:8000/clock -H 'content-type: application/json' \
  -d '{"mode":"fixed","now":"2026-11-26T10:00:00Z"}'

curl -X POST localhost:8000/clock -H 'content-type: application/json' \
  -d '{"mode":"fixed","advance_seconds":301}'
```

生产部署可用环境变量 `SWAP_DISABLE_CLOCK_API=1` 关闭该接口；
`SWAP_CLOCK_MODE=fixed` + `SWAP_CLOCK_NOW=…` 可在启动时固定时钟。
错误路径上的 sweep 可能随事务回滚，但下一次任何请求都会重新推导同一结果
（sweep 是确定性的），因此对外表现始终一致。

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/holders` | 创建持有人，返回令牌 |
| GET | `/holders` | 列出持有人（不含令牌） |
| POST | `/collectibles` | 以当前持有人身份新建藏品（可指定唯一编号） |
| GET | `/collectibles` | 列出藏品：当前持有人 + 待确认锁定状态 |
| GET | `/collectibles/{id}` | 单件藏品详情 |
| GET | `/collectibles/{id}/history` | 交割历史与原因 |
| POST | `/proposals` | 提出循环方案（≥3 人），可设 `expires_at` 或 `ttl_seconds` |
| GET | `/proposals?status=` | 列出提案（任一状态） |
| GET | `/proposals/{id}` | 提案详情：循环、确认、最终结果、审计流 |
| POST | `/proposals/{id}/confirm` | 以参与者本人身份确认 |
| POST | `/proposals/{id}/withdraw` | 撤回**自己**的确认，结束整案 |
| POST | `/proposals/{id}/reject` | 拒绝，结束整案 |
| POST | `/tick` | 结算所有已到截止的提案 |
| GET | `/clock` / POST `/clock` | 读取 / 设置本地时钟 |
| GET | `/health` | 健康检查与各状态提案计数 |

### 错误码

`INVALID_TOKEN` `MISSING_TOKEN` `CYCLE_TOO_SHORT` `DUPLICATE_HOLDER`
`DUPLICATE_ITEM` `PROPOSER_NOT_IN_CYCLE` `NOT_CURRENT_HOLDER`
`NOT_PARTICIPANT` `ALREADY_CONFIRMED` `ITEM_RESERVED` `PROPOSAL_CLOSED`
`NOT_CONFIRMED` `DEADLINE_IN_PAST` `COLLECTIBLE_EXISTS` 等。

`ITEM_RESERVED` 会附带 `reserved_by_proposal`、该提案状态及完整视图；
`PROPOSAL_CLOSED` 会附带内嵌的最终提案视图（含 `outcome`）。

## 测试覆盖

`tests/` 中 20 个测试，重点覆盖需求中的边界：

- 三人循环一次性交割；少于三人 / 重复持有人被拒；
- 不能替别人确认；
- 同物品跨方案确认被 `ITEM_RESERVED` 拒绝；物品视图可见暂不可用；
- 拒绝 / 撤回解除全部确认，物品立即复用；
- 到期后读或写都不再把确认当作有效，物品被释放；
- **跨方案释放**：相交提案因交割失效时，其已确认物品在同一事务内释放并可立即
  复用；
- 并发确认相交提案（多线程真实竞争）不会双重锁定；
- 最终确认与拒绝竞争、截止时间与最终确认竞争：查询给出最终持有人与原因；
- 交割全有或全无（拒绝后 `transfers` 为空）。

## 项目结构

```
app/
  clock.py    可控制时钟
  db.py       SQLite 模式、连接与 BEGIN IMMEDIATE 事务
  service.py  领域逻辑与全部规则
  main.py     FastAPI 路由与错误处理
demo.py       端到端演示（相交方案 + 跨方案释放）
tests/        测试
```
