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
- **重复档案可合档**：同一会员登记了两个账户时，`POST /holders/merge`
  同时证明对两个账户的控制权并指定保留哪一个；详见文末
  [合并重复会员档案](#合并重复会员档案合档)。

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
| GET | `/holders` | 列出持有人（不含令牌；含 `status` 与当前有效账户） |
| GET | `/holders/{id}` | 查询单个档案；已合档的旧编号会解析到当前有效账户 |
| POST | `/holders/merge` | 合并两个重复档案（同时证明两个账户的控制权） |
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
| POST | `/tick` | 结算所有已到截止的提案与借展邀约、冻结逾期/召回借展链、释放到期未报案担保 |
| GET | `/clock` / POST `/clock` | 读取 / 设置本地时钟 |
| GET | `/health` | 健康检查与各状态提案、借展与担保积分计数 |

### 错误码

`INVALID_TOKEN` `MISSING_TOKEN` `HOLDER_MERGED` `HOLDER_ALREADY_MERGED`
`MERGE_TOKEN_MISMATCH` `MERGE_SAME_HOLDER` `CYCLE_TOO_SHORT` `DUPLICATE_HOLDER`
`DUPLICATE_ITEM` `PROPOSER_NOT_IN_CYCLE` `NOT_CURRENT_HOLDER`
`NOT_PARTICIPANT` `ALREADY_CONFIRMED` `ITEM_RESERVED` `PROPOSAL_CLOSED`
`NOT_CONFIRMED` `DEADLINE_IN_PAST` `COLLECTIBLE_EXISTS` 等。

`ITEM_RESERVED` 会附带 `reserved_by_proposal`、该提案状态及完整视图；
`PROPOSAL_CLOSED` 会附带内嵌的最终提案视图（含 `outcome`）。

## 测试覆盖

`tests/` 中 80 个测试。互换部分（20 个）重点覆盖需求中的边界：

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

巡回借展部分（17 个，`test_loans.py` + `test_loan_races.py`）覆盖：

- 根借出只移实物不移归属；借展链总览中的保管人、全部未履行责任与下一步交接；
- 多级转借的期限不晚于上段、成员不能二次成为借方、只能逐段向上归还；
- 同保管期多邀约、一次交接成功后其余邀约永久作废（回到原人也不复活）；
- 邀约到期失效、借段逾期冻结新借出但不自动归还、还物仍可进行；
- 召回冻结子链、停止待接受交接但不解除责任；还物请求的重复/作废/本人接收；
- 互换交割与借展并存：权利随所有权移交、旧还物请求失效、下游有效邀约保留、
  未借展藏品随交割转移；
- 服务重启后借展链继续处理；
- 多线程竞争：并行接受、接受 vs 召回、接受 vs 到期、接受 vs 交割、并行接收
  还物——每个场景后直接核对 SQLite 不变量（唯一保管人、每保管期一次交接、
  责任不提前消失、失效请求不复活）。

重复档案合档部分（22 个，`test_merge.py`）覆盖：

- 必须证明两个令牌、指定保留账户；停用账户令牌失效、不能再次参与合档；
- 藏品、保管、各段责任与期限归到保留账户，历史快照编号不重写；
- 保留账户作为被合并方链式合档，旧编号解析到最终有效账户；
- 含停用账户的未完成提案作废并释放物品；相关交接/还物请求作废，无关请求与占用
  不受影响、不重新计时；
- 合档造成同一账户的借展段由该账户结清并记为 `SAME_ACCOUNT_AFTER_MERGE`，
  只结一段不跨段；普通所有权变化仍记 `HANDOFF`；
- 并发合档同一档案只成功一次；合档与交割竞争后仍无「半合并」状态；
- 重启后停用令牌仍被拒、旧编号仍解析到有效账户；SQLite 中合档图为森林、
  无已停用档案持有藏品或参与未完成提案。

担保积分部分（21 个，`test_guarantee_points.py`）覆盖：

- 理事令牌独立、首位免令牌引导；发放必须正整数、编号幂等，改金额/收款人拒绝；
- 担保额缺省为零、旧库迁移按零处理；余额不足拒交接且邀约仍有效，足额后可接收；
- 冻结只在接收成功的同事务发生；各段担保独立，召回/逾期/下游还物不影响上游；
- 48 小时窗口：临界时刻报案规则、未报案由 sweep 全额退回、停机跨截止后首次查询即正确；
- 仅实际接收人可报案、金额 ≤ 担保额、每段一笔；还物后所有权再变不转移索赔权；
- 理事拒赔全退、部分核准（赔付接收人+余额退借方）、重复结案不重复付款；
- 同账户合档结清当场全退、无索赔窗口；合档折叠余额与在保担保、已成案索赔不失效、
  赔付与退还各入账一次；担保状态仅当事人与理事可见；
- 多线程竞争：并行接收只冻结一次、并行结案只付一次、报案与到点 sweep 不重复释放，
  并直接核对 SQLite 中账本与 escrow 的唯一约束不变量。

## 项目结构

```
app/
  clock.py    可控制时钟
  db.py       SQLite 模式、连接与 BEGIN IMMEDIATE 事务（含启动迁移）
  service.py  领域逻辑与全部规则（循环互换 + 巡回借展 + 合档 + 担保积分）
  main.py     FastAPI 路由与错误处理
demo.py        端到端演示（相交方案 + 跨方案释放）
demo_loans.py  巡回借展端到端演示（借出/转借/召回/逾期/还物/交割竞争）
demo_merge.py  合档端到端演示（双账户、同账户结清、链式合档）
demo_points.py 担保积分端到端演示（发放幂等、冻结、索赔、到期释放、合档结清）
tests/         测试（80 个）
```

---

# 巡回借展（touring loans）

在不改变藏品归属的前提下，让成员把一件藏品暂借、转借出去并逐段归还。
借展完全复用现有的成员身份（`X-Holder-Token`）、SQLite 存储与可控时钟；
**借展的任何环节都不修改 `collectibles.holder_id`（所有人）**，实际在谁手里
由借展链的最后一段生效借出推导。

## 核心概念

| 概念 | 含义 |
| --- | --- |
| 所有人（owner） | `collectibles.holder_id`，互换交割可以改变它；借展不改变它 |
| 实际保管人（custodian） | 借展中为最后一段生效借出的借方；未借展时就是所有人 |
| 借出（loan，根段） | 所有人保管时向指定成员发起，接受后形成第 0 段 |
| 转借（re-loan） | 借展中实际保管人向指定成员发起，接受后在链尾追加一段 |
| 邀约（offer） | 一次借出/转借请求，状态 `pending/accepted/expired/void` |
| 归还责任（obligation） | 每段未归还的生效借出都是一条独立责任，转借不解除上段责任 |
| 冻结（frozen） | 任一段被召回或逾期后，该段及其下游停止新借出与待接受交接，但还物不受影响 |

## 规则一览

1. **只有实际保管人能发起交接**，且必须指定接收成员；接收人**本人接受**
   才发生实物交接（不能代接受）。
2. 请求必须写明归还期限（`expires_at` 或 `ttl_seconds`）；转借期限
   **不得晚于上一段**的期限，否则 `422 DEADLINE_EXCEEDS_PARENT`。
3. 同一保管期可以同时邀约不同成员，但**只能有一次交接成功**；实物一旦交
   给别人，同保管期内其余待接受邀约立即 `void`（原因 `SUPERSEDED_BY_HANDOFF`），
   即使实物后来回到同一人手里也不能再用——接受时会重新校验保管期与保管人。
4. 成员不能在尚未归还的借展链中再次成为借方（`BORROWER_ALREADY_IN_CHAIN`）。
5. **期限到点**：未接受的邀约失效（`expired`）；已借出的实物不会自动归还，
   但该段变为逾期并冻结整链。
6. **召回**：每笔生效借出可由其出借方召回（根段的召回权随所有权走，归当前
   所有人）。召回把该段及下游的待接受邀约全部作废、停止新借出；责任不消失，
   还物照常进行。
7. **还物逐段结清**：实际保管人对**最近一笔生效借出**发起还物请求，只能交
   给该段的接收还物方（转借段=上段出借方；根段=当前所有人），对方本人接收
   后只结清这一段，随后可继续向上一段归还。
8. **互换交割与借展并存**：
   - 借展中的藏品被交割时只改所有人，不挪动实物、不结清/重订任何借出，
     也不影响仍有效的下游交接请求；
   - 根段的召回权与接收还物权随所有权移交给新所有人；已发给旧所有人但
     尚未接收的根段还物请求立即 `void`（原因 `OWNERSHIP_CHANGED`），所有权
     再转回来也不能使用；
   - 未在借展的藏品随交割交给新所有人，旧所有人发出的待接受邀约作废。
9. 重启后状态全部从 SQLite 恢复，未完成的借展继续处理。

## 借展 API

所有写接口都带 `X-Holder-Token`；时间字段接受 ISO-8601（如
`2026-11-26T11:00:00Z`）或 epoch 秒。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/loans/offers` | 发起借出/转借：`{item_id, to_holder_id, expires_at? 或 ttl_seconds?, guarantee_amount?}` |
| GET | `/loans/offers?item_id=&status=` | 列出邀约（含 `accepted/expired/void` 历史） |
| POST | `/loans/offers/{id}/accept` | **接收人本人**接受，完成实物交接并返回新借展段 |
| GET | `/collectibles/{id}/loans` | 借展链总览：所有人、实际保管人、每段未履行责任、`next_handoff` |
| GET | `/loans/{id}` | 单段借展详情（期限、逾期、召回、接收还物方、待处理邀约/还物请求） |
| POST | `/loans/{id}/recall` | 出借方召回该笔（根段限当前所有人） |
| POST | `/loans/{id}/return-requests` | 实际保管人就最近一段发起还物 |
| POST | `/loans/return-requests/{id}/accept` | **接收还物方本人**接收，逐段结清 |

`GET /collectibles/{id}` 也新增了 `owner`、`custodian`、`on_loan` 与 `loan`
摘要；原有 `holder` 字段含义不变，仍表示**所有人**，互换提案的校验逻辑不变。

### 借展链总览怎么读

`GET /collectibles/a1/loans` 的关键字段：

- `owner` / `custodian`：谁拥有、实物实际在谁手里；
- `obligations`：每一段**尚未履行**的归还责任（`borrower` 欠 `return_receiver`
  一件实物，`due_at` 为该段期限，`overdue/recalled/frozen` 标明状态）；
- `next_handoff`：下一步应把实物交给谁——始终是最近一段的还物接收方，并提示
  还物请求是否已发出、等待谁接收；
- `loans` / `offers` / `return_requests`：完整历史，含失效原因，可审计。

### 借展错误码

`NOT_CUSTODIAN` `NOT_OFFER_RECIPIENT` `OFFER_CLOSED` `OFFER_EXPIRED`
`OFFER_SUPERSEDED` `OFFER_ALREADY_PENDING` `BORROWER_ALREADY_IN_CHAIN`
`CANNOT_LEND_TO_SELF` `DEADLINE_EXCEEDS_PARENT` `LOAN_CHAIN_FROZEN`
`LOAN_ALREADY_RECALLED` `NOT_RECALL_AUTHORIZED` `NOT_LATEST_LOAN`
`NOT_RETURN_RECEIVER` `RETURN_REQUEST_CLOSED` `RETURN_REQUEST_ALREADY_PENDING`
`HANDOFF_ALREADY_COMPLETED` `LOAN_NOT_FOUND` `LOAN_OFFER_NOT_FOUND`
`RETURN_REQUEST_NOT_FOUND`。

## 借展的并发与线性化

借展的每个操作同样在 `BEGIN IMMEDIATE` 事务内执行，时钟在事务内部读取；
每个请求事务开始时先跑借展 sweep（邀约到期失效、召回/逾期子链冻结）。
此外数据库里有三条硬约束作为兜底，任何竞争下都不可能写出非法状态：

- `uq_loans_item_seq_open`：同一序号位置至多一段未归还借出；
- `uq_offer_accepted_per_custody`：同一保管期至多一次 accepted 交接；
- `uq_return_pending_per_loan`：同一段至多一个待接收还物请求。

因此交割、接受交接、召回、到期无论怎么竞争，操作结果与之后的查询都对应
同一个完整先后顺序：不会出现两人同时接到同一件实物、责任提前消失或已失效
请求复活。`tests/test_loan_races.py` 用真实多线程竞争覆盖这些场景，并在
每个场景后直接读取 SQLite 文件校验借展链不变量。

---

# 合并重复会员档案（合档）

收藏小组里同一位会员有时登记了两个账户，藏品与借展记录分散在两个编号下。
合档把两个重复档案合成一个有效账户，历史记录保留原编号，当前权利统一归到
保留账户。

## API 用法

```bash
# 同时出示两个账户的令牌，并指定保留哪一个
curl -X POST localhost:8000/holders/merge \
  -H 'content-type: application/json' \
  -d '{
        "keep_holder_id":  "H-<保留>",
        "keep_token":      "<保留账户的令牌>",
        "merge_holder_id": "H-<停用>",
        "merge_token":     "<停用账户的令牌>"
      }'

# 查询旧编号：会解析到当前仍有效的账户
curl localhost:8000/holders/H-<停用>

# 查看全部档案（含 status / current_account_id）
curl localhost:8000/holders
```

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/holders/merge` | 证明两个令牌、指定保留账户，合并档案 |
| GET | `/holders/{id}` | 单个档案 + `status`、`merged_into`、`current_account_id`、`resolution_chain` |
| GET | `/holders` | 全部档案，含 `status` 与当前有效账户 |

- `keep_token`/`merge_token` 必须分别属于对应编号，否则 `403 MERGE_TOKEN_MISMATCH`；
- 任何一个账户已因合档停用，返回 `409 HOLDER_ALREADY_MERGED`；
- 不能把一个账户合并到自己（`422 MERGE_SAME_HOLDER`）。
- 合档后 **停用账户的令牌不再能进行任何操作**，返回 `403 HOLDER_MERGED`
  （附带 `merged_into` 与 `current_account_id`）。
- 旧编号仍可查到：`GET /holders/{id}` 返回 `status=merged`、
  `merged_into` 与最终有效账户 `current_account_id`；多次合档时沿
  `resolution_chain` 找到最终仍有效的账户。
- 保留账户以后也可以作为被合并方继续合档：若把当前保留账户 A 合并到账户 B，
  则 A 与原先并入 A 的所有旧编号都会解析到 B（链式解析）。

## 合档语义

1. **不是实物移动，也不是换主交割**：只把 `collectibles.holder_id` 指向保留
   账户，不写 `transfers`、不新增/结转借展段、不重置期限、不撤销召回。
2. **当前权利归保留账户**：藏品所有权、实际保管、各段未尽借展责任的当前办理
   权（召回、发起还物、接收还物）都通过 `merged_into` 链解析到保留账户；历史
   借展段的 `lender_id`/`borrower_id` 快照不重写。
3. **历史与现在可区分**：借展段、邀约、还物请求、交割历史的视图同时给出
   *快照编号*（`lender`/`borrower`/`from_holder`/`to_holder`）与 *当前账户*
   （`lender_account_id`/`borrower_account_id`/`*_account`、`current_account_id`），
   历史参与人编号保持不变。
4. **未完成业务**：
   - 包含停用账户的**未完成互换提案立即作废**（`outcome.code = HOLDER_MERGED`），
     其占用的物品（含其他参与者的物品）在同一事务内释放，可立即复用；
   - 由停用账户发出、或发给它的**未接受交接请求**（借出/转借邀约）全部作废
     （`void_reason = HOLDER_MERGED`），其占用的物品不再待命；
   - 由停用账户发起或接收的**待处理还物请求**作废；
   - 若合档使某借出请求的接收人变成该借展链中已有的未归还借方，该请求也作废
     （`BORROWER_ALREADY_IN_CHAIN`）；
   - **其余仍有效的提案、请求与占用照常有效**，不因合档被取消或重新计时。
5. **链上不得再次借给已负担的账户**：合档后若两个档案的借展段属于同一条链，
   原两段都保留（都是独立未履行责任）；此后不得再把该链的实物借给已在该链上
   承担未尽责任的账户。
6. **同一账户结清某段**：若合档使某借展段的借方与还物接收方归为同一账户，
   轮到该段时可由该账户结清；此时记为 `return_kind = SAME_ACCOUNT_AFTER_MERGE`
   （还物请求 `completion_kind` 相同），表示「合档后同账户结清」而非实物交接。
   仍严格 **逐段结算、不能跨段**：只有最近一段可结清，结清后责任才推进到上一段。
   普通交割/所有权变化恰好让借方成为所有人时，仍按实物还物（`HANDOFF`）处理，
   只有由合档造成的同一账户才记 `SAME_ACCOUNT_AFTER_MERGE`。
7. **不可作为新业务参与人**：已停用编号不能再出现在新的循环方案、借出邀约
   接收人、确认或交割中（`HOLDER_MERGED`）。

## 线性化与持久化

合档与互换交割、借展交接、另一笔合档都在同一个 `BEGIN IMMEDIATE` 事务内完成，
SQLite 是唯一线性化点，结果等价于某个完整先后顺序：

- 不会出现「一边已停权、另一边仍按旧身份办理」——停用账户的令牌在事务外永远
  先撞上 `HOLDER_MERGED`，事务内对旧编号的写入都会重新解析身份；
- `holder_merges.merged_holder_id` 为 `UNIQUE`，同一档案并发被合并只会成功一次，
  另一笔要么看到它已停用、要么撞上唯一约束而整体回滚；
- 服务重启后，`holders.status`/`merged_into` 与 `holder_merges` 全部从 SQLite
  恢复，旧编号继续解析到最终有效账户。

`schema` 通过 `app/db.py` 的启动迁移 `ALTER TABLE` 兼容既有数据库：为 `holders`
增加 `status/merged_into/merged_at`，为 `loans` 增加 `return_kind`，为
`loan_return_requests` 增加 `completion_kind`。

## 可复跑的合档验证

```bash
# 服务端（另开终端）
.venv/bin/uvicorn app.main:app --port 8000
# 端到端演示：两个账户、两条借展段、未完成提案、并发竞争、链式合档
.venv/bin/python demo_merge.py http://127.0.0.1:8000
# 合档专项测试（含并发合档、合档 vs 交割、重启恢复、SQLite 不变量）
.venv/bin/python -m pytest tests/test_merge.py -q
```

---

# 担保积分（guarantee points）

借展物品归还后若发现损坏，接收人可以用**借方在接收邀约时冻结的担保积分**
结算赔偿。积分只在小组内部流通：**没有任何购买、支付或提现接口**，积分只能
由理事发放、因担保而冻结、在索赔结案或到期后回到会员账上。

## 角色与发放

- **理事（trustee）** 使用独立于会员令牌的 `X-Trustee-Token`。第一位理事
  免令牌引导（`POST /trustees`），之后新增理事必须出示已有理事令牌；理事
  令牌不能用于任何会员操作，会员令牌也不能充当理事令牌。
- 理事给会员发放**正整数**积分，每次发放带客户端生成的唯一**发放编号**
  `reference`：同一编号只生效一次；原样重放返回 `idempotent_replay=true`
  且余额不变；重用编号但更换收款人或金额一律 `409 GRANT_REFERENCE_CONFLICT`。
- 会员凭自己的会员令牌 `GET /points/me` 查询**可用积分**与**冻结积分**；
  理事可经 `GET /holders/{id}/points` 查任意会员。

## 担保的生命周期

1. **邀约约定担保额**：`POST /loans/offers` 新增非负整数 `guarantee_amount`，
   缺省为零；升级前的历史邀约与借段按零处理（启动迁移补列）。
2. **接收成功才冻结**：接收邀约的同一事务内，从**该段借方（接收人）**的可用
   积分中冻结约定金额并建立一笔担保（escrow）。可用积分不足时交接整体失败、
   返回 `409 INSUFFICIENT_POINTS`（附可用额与缺口），**邀约保持有效**，积分
   充足后可再接收；不会出现积分已动而交接未成的中间状态。
3. **各段独立**：每段借展/转借的担保互相独立。召回、逾期或下游还物都**不**
   解除上游担保；互换（循环交割）不结算任何借展积分。
4. **48 小时索赔期**：实物还物被接收成功的一刻起，**实际接收还物的人**有
   48 小时为该段提交**一笔**索赔（正整数金额、不超过担保额、必须说明损坏）。
   - 截止时刻及之后不能新报案；未报案的担保在截止后由确定性 sweep **全额
     退回借方**（即使服务停机跨过截止时间，下一次查询或动用积分也会在事务
     内先补做这次结算）。
   - 已报案的担保继续冻结，直到理事结案。
5. **理事结案**：可拒赔（担保全额退借方），或核准一个**不超过索赔额**的整数
   金额——核准部分赔付给该次还物的接收人，其余退给该段借方。重复结案返回
   `409 CLAIM_ALREADY_DECIDED`，钱只会动一次。
6. **同账户结清不进索赔期**：按既有合档规则完成的同账户结清
   （`SAME_ACCOUNT_AFTER_MERGE`）不是实物交接，担保在当场**全额退回**，
   不开放索赔窗口。
7. **还物后换主不转移索赔权**：索赔权固定给实际接收还物时记录的接收人；其后
   的互换交割只改所有权，不改变该段担保的当事人与索赔权。

## 合档时的积分规则

合档不重写任何历史编号，所有当前权利通过 `merged_into` 链解析到最终有效账户：

- 两账户的**可用积分**并入保留账户（账本按有效账户折叠计算）；
- 尚未结清的担保（冻结）随该段借方的有效账户继续存在，**期限不重置**；
- 索赔办理权归实际接收人合档后的有效账户，**已成案的索赔不因合档失效**；
- 若核准赔付与退还最终落到同一账户，赔付与退还仍各自只入账一次（账本上每笔
  escrow 的 freeze/payout/refund/release 各至多一行，由部分唯一索引兜底）。

## 担保积分 API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/trustees` | 建立理事（首个免令牌；其后需 `X-Trustee-Token`），令牌只返回一次 |
| GET | `/trustees` | 列出理事（不含令牌） |
| POST | `/points/grants` | 理事发放正整数积分；`reference` 幂等，改收款人/金额拒绝 |
| GET | `/points/me` | 会员查本人可用/冻结积分与在保担保清单 |
| GET | `/holders/{id}/points` | 理事查任意会员积分 |
| POST | `/loans/offers` | 发起邀约，新增可选 `guarantee_amount`（非负整数，缺省 0） |
| GET | `/loans/{id}/guarantee` | 该段担保状态/截止时间/当时当事人/当前办理方/结案金额 |
| POST | `/loans/{id}/claims` | 实际接收人在 48 小时内报案（正整数、≤担保额、附说明） |
| GET | `/claims` | 理事查看全部索赔（可按 `status` 过滤） |
| GET | `/claims/me` | 会员查归属于本人当前账户的索赔 |
| POST | `/claims/{id}/decision` | 理事 `approved`（核准额 ≤ 索赔额）或 `rejected` |

`GET /loans/{id}` 与邀约/借展链视图只暴露 `guarantee_amount` 数值；完整担保
状态（窗口、当事人、索赔、结案金额）走 `/loans/{id}/guarantee`，且**仅该段
借方、实际还物接收方与理事**可读，无关会员得到 `403 NOT_GUARANTEE_PARTY`。

### 担保积分错误码

`MISSING_TRUSTEE_TOKEN` `INVALID_TRUSTEE_TOKEN` `INVALID_POINT_AMOUNT`
`MISSING_GRANT_REFERENCE` `GRANT_REFERENCE_CONFLICT` `INVALID_GUARANTEE_AMOUNT`
`INSUFFICIENT_POINTS` `NO_GUARANTEE` `GUARANTEE_CLOSED` `NO_CLAIM_WINDOW`
`CLAIM_WINDOW_CLOSED` `NOT_CLAIM_AUTHORIZED` `CLAIM_ALREADY_FILED`
`CLAIM_EXCEEDS_GUARANTEE` `INVALID_CLAIM_AMOUNT` `MISSING_CLAIM_DESCRIPTION`
`CLAIM_NOT_FOUND` `CLAIM_ALREADY_DECIDED` `INVALID_CLAIM_DECISION`
`INVALID_APPROVED_AMOUNT` `APPROVAL_EXCEEDS_CLAIM` `NOT_GUARANTEE_PARTY`。

## 存储与线性化

新增四张表（见 `app/db.py`，旧库经启动迁移自动升级）：

| 表 | 作用 |
| --- | --- |
| `trustees` | 理事与独立令牌（首个为引导理事） |
| `point_ledger` | 只追加的积分账本：`grant/freeze/release/payout/refund` |
| `point_escrows` | 每段借展至多一笔担保：`frozen/released/resolved` |
| `loan_claims` | 每笔担保至多一条索赔及其结案结果 |

所有积分操作仍在 `BEGIN IMMEDIATE` 事务内、时钟在事务内部读取，sweep
（`_sweep_points`）在每个请求事务开头确定性地把到期未报案的担保退回。数据库
层面的硬约束保证任何竞争下都不会重复冻结、付款或返还：

- `uq_point_grant_ref`：发放编号全局唯一，一笔发放只入账一次；
- `uq_point_escrow_entry`：同一笔担保的 freeze/release/payout/refund 各至多一行；
- `point_escrows.loan_id UNIQUE`：一段借展至多一笔担保（配合借贷侧
  `uq_offer_accepted_per_custody`，交接与冻结同生共死）；
- `loan_claims.escrow_id UNIQUE`：一笔担保至多一条索赔。

## 可复跑的担保积分验证

```bash
# 服务端（另开终端）
.venv/bin/uvicorn app.main:app --port 8000
# 端到端演示：发放幂等、不足额拒交接、48 小时索赔、部分核准、到期自动退回、合档同账户结清
.venv/bin/python demo_points.py http://127.0.0.1:8000
# 专项测试（20 个，含多线程竞争与 SQLite 不变量核对）
.venv/bin/python -m pytest tests/test_guarantee_points.py -q
```
