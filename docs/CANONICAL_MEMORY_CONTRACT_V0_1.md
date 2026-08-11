# EMH Canonical Memory Contract v0.1

> **GOAL-EMH-1（含架构修正轮）** 的正式数据契约：定义 Engineering Memory Hub 中「一条工程记忆到底是什么，它如何拥有时间、状态、来源、作用域、因果关系、替代关系和生命周期」。
>
> 本契约是所有后续阶段（Event Journal → SQLite Canonical Core → Read Model Builder → Real Project Ingestion → Cross-project Promotion → FTS/Vector/Graph → MCP）共同遵守的数据契约。这是正式架构地基，不按 MVP 缩减。
>
> 架构修正轮（GOAL-EMH-1 Architecture Correction）在 ChatGPT 架构评审（WARN / ARCHITECTURE_REVIEW_REQUIRED）后修正 v0.1 地基语义，不推倒既有设计：**freshness CURRENT→FRESH、Supersession 唯一事实源=Relation、Deterministic Digest（RFC 8785 JCS）、as_of 语义、Authority scoped partial order、dispute_refs 删除、ULID 非语义规则、Snapshot 单 canonical revision、Canonical Revision Source 契约**。
>
> Final Hardening（GOAL-EMH-1 Final Hardening）关闭最终架构复核的 4 个窄缺口：**H1 Digest Preimage Contract（entity_digest 不进入自身 preimage）、H2 Supersession 彻底 Relation-only（Memory/Decision 删除 supersedes/superseded_by 字段）、H3 claim_domain 显式必填且 source_type 仅作 ingestion hint、H4 Aggregate Digest framing 精确定义（len4 大端 + UTF-8 byte lexical 排序 + 固定测试向量）、H5 canonical_revision 语法校验与不可变来源解析分离**。
>
> 落盘 Schema：`schema/v0.1/`（JSON Schema draft 2020-12）
> 校验器：`tests/schema/validate_schema_v0_1.py`

---

## 1. Architecture role

EMH 分为两个分权层：

| 层 | 角色 | 载体 |
|---|---|---|
| Operational Truth | Repository / Git / Receipt / Test / Runtime State 的机器可验证事实 | 源仓库、CI、运行时 |
| Engineering Memory（Canonical Core） | 历史 / 因果 / 解释性事实 | `schema/v0.1/` 定义的实体 |

Canonical Core 是**唯一权威的工程记忆事实层**，它：
- 以 append-only 方式记录历史 / 因果 / 解释性事实；
- 通过 Snapshot 回答「当时读的到底是哪一版」；
- 通过 Read Model 投影到 ChatGPT-facing 的 GitHub Read Model；
- 未来通过 Event Journal 作为写入通道、SQLite 作为存储实现，但两者都不得改变本契约的实体语义。

## 2. Operational Truth vs Memory Truth

- Repository / Git / Receipt / Test / Runtime State = **operational truth**，权威高于任何 Memory。
- Engineering Memory = **historical / causal / explanatory truth**，永远低于 operational evidence。
- Memory **不得覆盖**更高权威的 operational evidence。当冲突时，必须显式表达 `CONFLICT / STALE / NEEDS_REVERIFY / DISPUTED`，**不得静默覆盖**。

冲突表达机制（架构修正轮更新）：
1. 旧 Memory 标记 `freshness_status=STALE` 或 `status=DISPUTED`；
2. 争议关系通过 **Relation `CONTRADICTS`** 显式表达，证据通过 `provenance_refs` 表达——**裁决逻辑不得依赖任何自由字符串**（`dispute_refs` 已从 schema 删除）；
3. 写入新 Memory/Decision 并声明 supersede / contradicts 关系；
4. 若两个权威来源冲突且无法裁决，允许 `DISPUTED` + `HUMAN_RULING_REQUIRED`，读取端必须返回该状态而不是挑选一边。

## 3. Room semantics

Room 是一级隔离边界。

- 默认检索空间 = `GLOBAL + ACTIVE Room` 的 Detail。
- `CLOSED Room`：Catalog 可发现、Summary 可读、Detail 排除默认检索（Closed ≠ Invisible，Closed Detail ≠ 默认当前上下文）。
- `ARCHIVED Room`：只可追溯，不再参与任何当前检索。
- `CLOSED ≠ ARCHIVED`：CLOSED 意味着「工作结束、结论冻结但仍可发现」；ARCHIVED 意味着「已从活动目录移除、仅保留追溯能力」。
- 允许临时 readonly mount 的表达字段（`summary_readable` / `catalog_discoverable`），但本 Goal 不实现 mount runtime。

Room 类型：`GLOBAL / PROJECT / TOPIC / ARCHIVE / SYSTEM`；状态：`ALWAYS / ACTIVE / CLOSED / ARCHIVED`。

## 4. Entity definitions

Canonical Entity 共 8 个（见 `schema/v0.1/`）：

| Entity | 文件 | 一句话语义 |
|---|---|---|
| Room | room.schema.json | 隔离边界与检索作用域 |
| Memory | memory.schema.json | 单条历史/因果/解释性事实 |
| Decision | decision.schema.json | 正式裁定/决定及其生命周期 |
| Incident | incident.schema.json | 一级事件实体（不是 Memory type） |
| Provenance | provenance.schema.json | 来源与权威等级 |
| Relation | relation.schema.json | 统一的关系边（因果/替代/派生） |
| Snapshot | snapshot.schema.json | 某一时刻的全量状态定格 |
| Promotion Candidate | promotion.schema.json | 项目经验向 GLOBAL 推广的候选与评审记录 |

### 4.1 Memory：status 与 freshness_status 双轴裁定

**裁定：拆开，双轴正交。**

- `status` = **生命周期位置**，由结构化操作决定：`ACTIVE / SUPERSEDED / DISPUTED / ARCHIVED`。
- `freshness_status` = **事实新鲜度**，由时间流逝与验证活动决定：`FRESH / STALE / UNKNOWN / NEEDS_REVERIFY`。

**架构修正轮裁定（BLOCK 1）：`CURRENT` 枚举已删除，不得再使用。**

`CURRENT` 的歧义在于它同时暗示「内容新鲜」与「可以作为当前答案」。这两个概念必须拆开：
- `FRESH` 只回答「内容最近被验证且仍视为准确」；
- 是否可作为当前答案由 **current-answer eligibility** 联合判断（见第 22 章），**不得由 freshness_status 单独决定**。

允许合法组合：`status=SUPERSEDED + freshness=FRESH`（被替代但作为历史真相仍准确）、`status=ARCHIVED + freshness=FRESH`（已归档但内容仍被验证为准确历史事实）、`status=ACTIVE + freshness=STALE`（仍生效但待重验）。

修正后的 invariant：
- **“ARCHIVED entity MUST NOT be eligible for current-answer selection.”**（原「archived entity 不得 current」）
- **“STALE memory MUST NOT automatically qualify as current-answer authority.”**（原「stale 不得作为 current answer authority」）

### 4.2 Decision：DEPRECATED vs SUPERSEDED

- `DEPRECATED`：官方不再推荐用于新用途，但**未被正式替代**（无 incoming `SUPERSEDES` Relation），可能仍技术上有效（effective_to 为未来或 null）。
- `SUPERSEDED`：**已被正式替代**（存在 incoming `SUPERSEDES` Relation），不再有效，只作为历史保留。

区别的本质：DEPRECATED 是关于「推荐度」的裁定，SUPERSEDED 是关于「效力」的裁定。两者都不进入 current，但历史语义不同。

### 4.3 Incident

Incident 是正式一级实体。`root_cause` 允许 `null`：没有证据时**不得强制填充**，读取端应返回 `EVIDENCE_GAP`。Incident 通过 `triggered_decisions` / relation `TRIGGERED_BY` 与 Decision 连接。

### 4.4 Provenance authority_level（scoped partial order，非全局总序）

**架构修正轮裁定（BLOCK 5）：不得保留「7 级全局统一排行榜」语义。**

`authority_level` 是语义标签而非 1-5 分数，枚举：
`OPERATIONAL_PRIMARY / OPERATIONAL_SECONDARY / AUTHORITATIVE_RULING / DOCUMENTED_MEMORY / AGENT_INTERPRETATION / EXTERNAL_REFERENCE / SYNTHETIC`。

证据优先级由四元组联合决定：
```
authority_level + authority_scope + claim_domain + verification_status
```

`claim_domain`（声明域）：`RUNTIME / POLICY / SOURCE / INTERPRETATION`。**authority 比较只在同一 claim domain 内构成 partial order**；跨 domain 的可比性由 domain 匹配规则决定（见第 7 章）。`SYNTHETIC` 是绝对下限：任何 `SYNTHETIC` 来源都不能支撑 operational 权威声明（不变量 12），且永不升级。

## 5. Temporal semantics

**禁止把「文件修改时间」当作「事实发生时间」。**

### 5.1 Structural Temporal Invariant（结构时间不变量）

不依赖当前时间、不依赖查询时点：

| 规则 | 适用范围 |
|---|---|
| `observed_at ≤ created_at` | Memory（先发生、后记录；修正场景走 append-only） |
| `decided_at ≤ effective_from` | Decision（先决定、后生效） |
| `valid_from ≤ valid_to` | Memory / Relation |
| `effective_from ≤ effective_to` | Decision |
| `started_at ≤ resolved_at`（字段存在时） | Incident |
| `last_verified_at ≤ stale_since` | Memory（stale 标记语义） |

### 5.2 Temporal Eligibility（as_of 判定）

**架构修正轮裁定（BLOCK 4）：Temporal Eligibility 是 query/read-model evaluation context，不是实体生命周期字段。**

- `as_of` / `evaluation_time`：查询时点，属于 evaluation context（读模型求值参数），**不是 Canonical Entity 字段**；任何实体 schema 都不得出现 `anchor_time` / `as_of` / `evaluation_time` 业务字段。
- `evaluate(entity, as_of)` 判定实体在某个查询时点是否有效，例如：
  ```
  effective_from <= as_of < effective_to（effective_to=null 时开放区间）
  ```
- `anchor_time` 只存在于 **test harness（world fixture）**，作为 validator 的固定 as_of，禁止把「现在」硬编码进 schema validity；validator 必须能用固定 as_of 测试，避免依赖机器当前时间。
- 支持历史问题：「站在 2026-06-10，当时有效规则是什么？」→ 以 as_of=2026-06-10 求值，而不是读当前状态。

### 5.3 时间字段语义表

| 字段 | 语义 | 类型 |
|---|---|---|
| `created_at` | 记录创建时间（append-only，不可改） | datetime |
| `observed_at` | 事实被观察到的时间（事件真实发生时间） | date/datetime |
| `valid_from` | 事实有效性区间起点 | date/datetime/null |
| `valid_to` | 事实有效性区间终点（null=当前仍有效） | date/datetime/null |
| `decided_at` | 决定作出的时间 | date/datetime/null |
| `effective_from` | Decision 生效起点 | date/datetime/null |
| `effective_to` | Decision 生效终点（null=仍生效） | date/datetime/null |
| `last_verified_at` | 最近验证时间（stale 判定的输入） | date/datetime/null |
| `stale_since` | 进入 STALE 的时间点 | date/datetime/null |
| `source_timestamp` | 来源事件自身时间（如 commit 时间） | date/datetime/null |
| `captured_at` | 来源被捕获进 Memory Hub 的时间 | datetime |

### 5.4 ULID timestamp 硬规则（SECONDARY 7）

```
ULID timestamp is identifier generation time only.

MUST NOT be interpreted as:
  observed_at / valid_from / effective_from / decided_at / started_at /
  detected_at / source_timestamp / domain event order
```

- 禁止通过 `ORDER BY entity_id` 推导工程事实发生顺序。
- 历史排序必须使用正式 temporal fields（`observed_at` / `valid_from` / `effective_from` / `decided_at` / `started_at` / `source_timestamp` 等）。
- 同一 ULID 池内，ID 字典序 ≠ 业务时间序是常态（validator 有显式反例证明）。

## 6. Lifecycle semantics

### Room

```
ACTIVE → CLOSED → ARCHIVED
ACTIVE → ARCHIVED（跳过 CLOSED，不允许回退）
ALWAYS 不可变
```

### Memory（双轴；STALE 不进入 status 迁移表）

```
status 轴：
ACTIVE → SUPERSEDED → ARCHIVED
ACTIVE → DISPUTED → ACTIVE | SUPERSEDED
ACTIVE → ARCHIVED
freshness 轴：
FRESH → STALE → FRESH（重新验证）
FRESH → NEEDS_REVERIFY → FRESH | STALE
UNKNOWN → FRESH（首次验证）
```

### Decision

```
PROPOSED → ACCEPTED → ACTIVE → DEPRECATED → SUPERSEDED
PROPOSED → REJECTED
ACTIVE → SUPERSEDED
ACTIVE/SUPERSEDED → REVOKED
```

### Incident

```
OPEN → MITIGATED → RESOLVED → CLOSED
OPEN → RESOLVED → CLOSED
```

### Promotion

```
CANDIDATE → UNDER_REVIEW → APPROVED → PROMOTED
CANDIDATE → UNDER_REVIEW → REJECTED
PROMOTED → REVOKED
```

## 7. Authority hierarchy（scoped partial order）

**架构修正轮裁定（BLOCK 5）：Authority 是 scoped partial order，不是所有 source_type 都存在一个全局可比较总序。**

**Final Hardening（H3）— claim_domain 与 source_type 解耦**：

- `claim_domain` 在 canonical provenance 上**显式必填**（schema required）；归一化后的 canonical evidence 必须拥有明确 claim_domain（A4）；
- `source_type → claim_domain` 最多只是 **ingestion-time default hint**（ingestion 归一化时允许按默认表补显式值）；
- **`source_type` MUST NOT determine canonical claim_domain**：显式 `claim_domain` 永远优先，source_type 不能覆盖它（A5）；
- 相同 `source_type` 可以合法支撑不同 `claim_domain`（如 USER_RULING 可支撑 POLICY 也可转述 RUNTIME fact；GIT_FILE 可为源码也可为政策文档）（A6）；
- **evaluation-time authority resolution 禁止从 source_type 静默推导 claim_domain**——缺失 domain 的 provenance 视为数据错误，不参与裁决；
- **canonical conflict resolution 只使用归一化后的显式 claim_domain**。

比较算法（同 claim domain 内）：

1. **claim domain 匹配**：先确定 query 的 claim domain（RUNTIME / POLICY / SOURCE / INTERPRETATION）；只在该 domain 内有权威排序的 source 才参与比较；domain 不匹配的来源不参与（作为次要证据）。
2. **authority_level 比较**（同 domain 内）：
   - RUNTIME domain：`POWERSHELL_FACT / TEST_RESULT / RUNTIME_RECEIPT`（OPERATIONAL_PRIMARY / OPERATIONAL_SECONDARY）对 operational/runtime claim 权威；
   - POLICY domain：`USER_RULING`（AUTHORITATIVE_RULING）对 policy / intent / decision claim 权威；
   - SOURCE domain：`GIT_FILE / GIT_COMMIT`（OPERATIONAL_PRIMARY）对 source/code-state claim 权威；
   - INTERPRETATION domain：`AGENT_REPORT` 通常属于 interpretation/secondary evidence。
3. **decision status**：同 domain 内，ACTIVE Decision 的裁定 > 一般 Memory 陈述；DEPRECATED/SUPERSEDED Decision 不再有当前效力。
4. **room scope comparison**：同 domain 同 level 时，GLOBAL 事实覆盖 ROOM 事实（两者冲突时）；ROOM 特定事实不违反 GLOBAL 时两者共存。
5. **provenance verification**：`verification_status=VERIFIED` > `UNVERIFIED` > `FAILED`；PARTIAL 按证据覆盖范围评估。
6. **snapshot boundary**：冲突裁决必须声明在哪个 Snapshot 边界内进行；跨快照不直接比较「新旧」。
7. **recency comparison**：仅在前 6 维无法区分时使用，且结果必须标注为 recency-based。

**明确禁止：`latest wins`。** 旧 Git commit operational fact 可能比新 Agent summary 权威更高（维度 2 优先于维度 7）。

**不可裁决形态**（后两种不能 latest-wins，必须显式返回）：`DISPUTED` / `HUMAN_RULING_REQUIRED` / `EVIDENCE_GAP` / `NEEDS_REVERIFY`。

## 8. Conflict resolution

**架构修正轮扩展的裁决矩阵**（至少覆盖 8 类）：

| 冲突场景 | 裁决路径 | 结果表达 |
|---|---|---|
| Git fact vs Memory summary | SOURCE domain：OPERATIONAL_PRIMARY 胜 | 胜者入 current；败者标记 STALE / SUPERSEDED |
| User ruling vs Agent report | POLICY domain：AUTHORITATIVE_RULING 胜 | 同上 |
| User ruling vs failing runtime test | 不同 domain（POLICY vs RUNTIME）：**H3 硬化：POLICY / USER_RULING 不得覆盖已验证 runtime FAIL**——RUNTIME domain 的 FAIL 是 operational truth，policy 声明域不得改写它；各自 domain 内裁决 | 败者保留 NEEDS_REVERIFY / FAILED |
| Active Decision vs stale Memory | POLICY/RUNTIME 同域：ACTIVE Decision 胜 | Memory 保持 STALE 记录 |
| ACTIVE Room vs CLOSED Room | 检索边界排除 CLOSED Detail；若显式比较，ACTIVE 为当前作用域 | CLOSED 结论冻结，不得污染当前 |
| verified receipt vs inferred report | 同 domain：VERIFIED 胜（维度 5） | 同上 |
| **two operational primary sources disagree** | 同 domain 同 level 仍冲突（维度 7 不可用） | **DISPUTED + HUMAN_RULING_REQUIRED**，读取端必须返回争议状态，不得静默挑选 |
| **two authoritative rulings disagree** | 同 domain 同 level 仍冲突 | **DISPUTED + HUMAN_RULING_REQUIRED**；必要时 NEEDS_REVERIFY |

## 9. Supersession

**Final Hardening（H2）：Canonical Relation `SUPERSEDES` 是 supersession 的唯一正式事实源（single canonical truth），且只允许通过 Relation 表达。**

- **SUPERSEDES 方向：new → old**（新实体 supersede 旧实体）。
- 反向 `SUPERSEDED_BY` 只允许查询 / Read Model 派生，禁止作为 canonical 写入。
- **Memory / Decision schema 已删除 `supersedes` / `superseded_by` 字段**（Final Hardening 轮 H2）：
  - canonical entity 不持久化任何 independently authoritative supersession shortcut（S1）；
  - `additionalProperties: false` 使任何残留字段成为未知属性，schema 层拒绝——orphan supersession shortcut 无法进入 Canonical Core（S5）；
  - 跨类型与同类型 supersession 一律 Relation-only（S2 / S3）。
- **legacy supersession 迁移**（GOAL 0 / legacy fixture）：legacy shortcut → ingestion normalization → Relation SUPERSEDES → canonical entity 不保留第二份 supersession truth（S4）。GOAL 0 fixture 本身不得修改。
- **validator 一致性检查**（S6 / S7）：
  - 同一对实体间存在方向相反的 `SUPERSEDES` Relations（A SUPERSEDES B 与 B SUPERSEDES A 同时存在）→ 拒绝矛盾声明（S6）；
  - `status=SUPERSEDED` / `decision_status=SUPERSEDED` 的实体必须存在 incoming `SUPERSEDES` Relation（谁替代了它）（S7）；不得凭自由文本或空引用补因果。
- `SUPERSEDES` 不得 self-reference（不变量 1）。
- **明确：SUPERSEDED ≠ STALE。** superseded 有明确的替代者（incoming Relation）；stale 没有替代者或替代者未知。
- superseded 实体保留全部历史字段，`status` 迁移到 `SUPERSEDED`，`freshness_status` 通常仍可 `FRESH`（它现在是历史真相）。
- Read Model 可投影 `superseded_by: {entity_type, entity_id}`，但属于 **projection derived field**，不是 canonical 写入字段。
- Decision 的 supersession 还应满足：新 Decision `effective_from` 通常等于旧 Decision `effective_to`（时间连续），validator 记录该期望但不强制。

## 10. Staleness

- `STALE` 的判定输入：`last_verified_at` 过久 / 已知环境或版本变化 / operational evidence 反例。
- 标记为 STALE 的 Memory 仍保留（append-only），但**不得自动成为 current-answer authority**（见第 22 章规则 5）。
- `NEEDS_REVERIFY`：不确定是否过期，需要重新验证；读取端应提示而不是直接引用。
- stale 与 superseded 的边界：superseded 有明确的替代者；stale 没有替代者或替代者未知（`stale_since` 可指向 operational 事件，如 GOAL 0 的 MEM-ALPHA-004 → `event://ci/2026-02-01/runtime-upgrade-to-3.12`）。

---

## 11. Provenance

- 每个可被引用的来源必须注册为 `Provenance` 实体（`PROV-ULID`）。
- Memory `provenance_refs`、Decision `evidence_refs`、Incident `evidence_refs`、Relation `provenance_refs`、Promotion `provenance_refs` 一律引用 `PROV-*`，**必须可解析**（不变量 10）。
- **`content_hash`（= `source_content_hash`）= SHA-256(exact source bytes)**：用于 Git 文件、原始 receipt、原始 document 等外部原始来源的字节级摘要；null 表示未计算。与 `entity_digest`（JCS canonicalized JSON）语义不同（见第 21 章）。
- `claim_domain`：声明域（RUNTIME/POLICY/SOURCE/INTERPRETATION），可选，缺失时按 `source_type` 默认推导；authority 比较在同一 claim domain 内构成 partial order（第 7 章）。
- `source_timestamp`（来源事件时间）与 `captured_at`（捕获时间）分离：一个 6 月的 commit 可以在 7 月被捕获记录。
- `SYNTHETIC_FIXTURE` 来源的 `authority_level` 必须为 `SYNTHETIC`（不变量 12）；synthetic fixture provenance 不得升级为 operational authority。

## 12. Relation semantics

- 因果关系必须有显式 relation；没有关系证据时读取端允许返回 `EVIDENCE_GAP`，**禁止文本脑补**。
- Canonical relation_type（11 种）：`SUPERSEDES / DERIVED_FROM / TRIGGERED_BY / MOTIVATED_BY / CONTRADICTS / VALIDATES / INVALIDATES / RELATES_TO / PROMOTED_FROM / AFFECTS / RESOLVES`。
- **Canonical Direction（架构修正轮再次确认）**：

| relation_type | 方向 | 语义 |
|---|---|---|
| `SUPERSEDES` | new → old | 新实体替代旧实体（跨实体 supersession 唯一正式事实源） |
| `DERIVED_FROM` | derived → source | 派生自 |
| `TRIGGERED_BY` | effect/decision → trigger/incident | 被触发 |
| `MOTIVATED_BY` | decision → evidence/reason | 被动机/证据驱动 |
| `VALIDATES` | validator/evidence → target | 验证 |
| `INVALIDATES` | evidence/decision → target | 使无效 |
| `PROMOTED_FROM` | global/promoted → source project entity | 推广来源 |
| `AFFECTS` | cause/source → affected target | 影响 |
| `RESOLVES` | resolution/decision/action → incident | 解决 |
| `CONTRADICTS` | 对称语义 canonical 单边 | 矛盾 |
| `RELATES_TO` | 对称语义 canonical 单边 | 关联 |

- **单边 vs 双向裁定**：
  - 方向性关系只保存 canonical 单边 `from → to`；反向（`SUPERSEDED_BY`、`TRIGGERS`、`MOTIVATES`、`VALIDATED_BY`、`INVALIDATED_BY`、`AFFECTED_BY`、`RESOLVED_BY`）由读取端派生，**禁止重复写入**避免冲突。
  - 对称关系（`CONTRADICTS`、`RELATES_TO`）只保存一条 canonical，语义上双向成立；若后续一侧被撤销，通过 `status=INVALIDATED` + `valid_to` 表达，不新增反向边。
- 关系有生命周期：`status: ACTIVE / SUSPENDED / INVALIDATED` + `valid_from / valid_to`。
- 冗余表达协调（Final Hardening H2 后）：**实体内嵌 supersession 字段（`supersedes`/`superseded_by`）已从 schema 删除**，supersession 唯一正式事实源是 `SUPERSEDES` Relation；不存在「两种投影」协调问题，任何残留内嵌字段被 `additionalProperties: false` 拒绝。validator 只检查 Relation 本身的一致性：方向相反的矛盾 `SUPERSEDES` 对（A→B 与 B→A）必须拒绝（S6），自引用必须拒绝（S13）。

## 13. Snapshot semantics

**架构修正轮裁定（SECONDARY 8 + OPEN QUESTION D）：一个 Snapshot 必须绑定一个 canonical_revision，不得把多个 canonical revision 的正式实体混装成一个 Snapshot；本 v0.1 不提供跨 revision「逃逸通道」。**

- Snapshot 定格某一时刻的全量状态：`room_states`（每 Room 的当前 Memory/Decision 集合）+ `source_revisions`（operational truth 修订）+ `included_*_ids`。
- 回答「ChatGPT 当时到底读的是哪一版工程记忆」：任何回答必须能追溯到具体 Snapshot。
- `canonical_revision` 标识 Canonical Core 版本；snapshot 引用的实体必须属于该 revision（不变量 6）；历史外部来源通过 `source_revisions` / `provenance_refs` / `parent_snapshot_id` 表达。
- Snapshot 必须是**真正冻结视图**。
- `provenance_digest` 为全部 provenance 的聚合 SHA-256（算法见第 21.3 节；null 允许）。

## 14. Promotion semantics

- 项目经验**不得自动进入 GLOBAL**。
- Promotion 生命周期：`CANDIDATE → UNDER_REVIEW → APPROVED → PROMOTED`（或 `REJECTED`；`PROMOTED → REVOKED`）。
- `APPROVED / PROMOTED` 必须有 review 证据：`reviewed_by` + `reviewed_at` + `review_refs` 非空（不变量 7）。
- 目标为 GLOBAL 且 `PROMOTED` 时，必须提供 `cross_project_evidence` 且覆盖 ≥2 个不同来源 Room（不变量 11）——单项目 memory 不能自动升为全局事实。
- `PROMOTED` 必须给出 `promoted_entity_id`（推广后生成的目标实体）。

## 15. EVIDENCE_GAP rule

当以下情况之一发生时，读取端**必须**返回 `EVIDENCE_GAP`（而不是编造）：
- Incident `root_cause` 为 null 且被问及根因；
- Memory/Decision 引用的 provenance 无法解析；
- 关系没有显式 relation 支撑（如「A 影响了 B」但无 `AFFECTS` 关系记录）；
- 两个权威来源冲突且处于 DISPUTED 且无人为裁定（此时返回 `DISPUTED / HUMAN_RULING_REQUIRED`，属于 EVIDENCE_GAP 的争议形态）；
- 证据要求高于可解析 provenance 的 authority requirement（claim domain 无匹配权威来源）。

EVIDENCE_GAP 是合法输出形态，不是错误；它的存在证明系统没有用文本脑补填充因果。

## 16. Read Model projection rules

Canonical → GitHub Read Model 的投影边界（详见 [GOAL0_TO_CANONICAL_V0_1_MAPPING.md](GOAL0_TO_CANONICAL_V0_1_MAPPING.md)）：

- **进入 public/private Read Model**：Room（含 status/边界）、Memory（claim/summary/status/freshness/valid 区间/legacy_ids）、Decision（decision/rationale/status/effective 区间/legacy_ids）、Snapshot 元信息（id/schema/revision）。
- **只留 Canonical Core、不进 Read Model**：完整 provenance 内部字段（source_locator、content_hash 全量）、extensions 内容、promotion 内部评审细节。
- **需要 summary**：CLOSED Room 的 Memory 只投影 `summary`，Detail 不投影。
- **需要 lineage index**：supersession 链（**由 Relation 派生**，含跨类型）、decision lineage、cross-room relation 摘要进入 `lineage-index.md`；投影出的 `superseded_by` 必须标注为 derived field。
- **不得进入 ChatGPT-facing projection**：`sensitivity_class=CONFIDENTIAL/RESTRICTED` 的任何内容、secret-bearing provenance、本地绝对路径、raw chat、credentials。
- **golden rule**：canonical 中存在 ≠ 自动发布到 GitHub；投影必须显式白名单。

## 17. Future Event Journal compatibility

- Event Journal 是未来写入通道，但实体模型不变：每个 entity 的 `created_at` 即事件时间；状态变化 = 新事件（supersession/lifecycle transition/valid_to 收尾）。
- 本契约的 append-only 原则 = Event Journal 的 append 语义；supersession 在 Event Journal 中表达为 **`Superseded` 事件（携带 Relation 引用）**，不依赖实体字段。
- 本 Goal 不实现 Event Journal（明确禁止），但契约保证未来实现不需要改动实体语义。

## 18. Future SQLite compatibility

- 每个实体 = 一张表（room/memory/decision/incident/provenance/relation/snapshot/promotion）；实体 ID 即 SQLite 主键（`TEXT PRIMARY KEY`），不依赖自增。
- ULID 天然可排序 → SQLite 索引友好（**仅用于索引/分页，不用于时间语义**）；`valid_from/valid_to` 支撑时间区间查询；`status + freshness_status` 两列支撑状态过滤。
- 本 Goal 不实现 SQLite（明确禁止），但 ID/字段/枚举设计已按 SQLite 友好约束。

## 19. Versioning / migration policy

- Schema v0.1 是正式第一版，不假设不变；允许 `0.1 → 0.2 → 1.0`。
- **架构修正轮说明**：本轮的 freshness 枚举替换（CURRENT→FRESH）、dispute_refs 删除、supersedes/superseded_by 收紧为同类型、canonical_revision 格式收紧，属于 v0.1 在正式评审（WARN / ARCHITECTURE_REVIEW_REQUIRED）后的**地基修正**，不进入 0.2；0.1 的最终形态以本修正轮结束后的 schema 为准。迁移路径：CURRENT→FRESH 直接改名；dispute_refs 内容迁往 Relation CONTRADICTS + provenance_refs；跨类型 superseded_by 迁往 Relation SUPERSEDES。
- **Final Hardening 说明（H2）**：`supersedes` / `superseded_by` 字段已从 Memory / Decision schema **彻底删除**（不再有同类型 shortcut），supersession 只允许 Relation `SUPERSEDES`；GOAL 0 / legacy 数据的 supersession 迁移路径：legacy shortcut → ingestion normalization → Relation SUPERSEDES → canonical entity 不保留第二份 supersession truth（GOAL 0 fixture 本身不修改）。
- **backward-compatible change**：新增可选字段、扩展枚举值（不改变既有语义）、放宽 pattern。旧数据无需迁移。
- **breaking change**：删除/重命名字段、改变字段语义、收紧枚举。必须：保留旧 schema 文件、提供 migration path、新 Snapshot 声明新 schema_version。
- **migration-required change**：需要在迁移脚本中改写数据（如字段拆分）——属于 breaking 的子集，必须提供显式映射文档。
- Snapshot 声明 `schema_version`，因此任意历史快照都可以按其声明版本解释。

## 20. Non-goals

本契约 v0.1 **不**定义/不实现：
- SQLite 数据库、Event Journal 实现；
- TencentDB Agent Memory、Mem0、Hindsight、Graphiti、Cognee；
- Vector DB、embedding、MCP、Obsidian、Web UI、API server；
- 真实项目导入（quant / AI-GATE / Metro）、自动 agent ingestion、自动 promotion、自动 scoring；
- 修改源项目仓库、修改 GitHub Read Model 的 GOAL 0 历史测试事实、再生成 Canary；
- 架构修正轮新增禁止：git init canonical core、新建 canonical GitHub repo、移动/重构 D:\Engineering-Memory 目录结构；
- `world.schema.json` 本轮不创建（world 是 test harness，不是 Canonical Domain Entity；只有未来正式成为 Event Journal import/export bundle 时再评估）。

以上均为后续 Goal 的候选，不改变本契约的实体语义。

---

## 21. Digest Contract（架构修正轮 BLOCK 3）

**裁定：Snapshot 与 Canonical Entity 的 hash 语义现在定死。**

### 21.1 source_content_hash（外部原始来源）

```
source_content_hash = SHA-256(exact source bytes)
```

用于 Git 文件、原始 receipt、原始 document 等。字段：Provenance `content_hash`（64 位小写 hex；null=未计算）。**不得把「漂亮打印后的文件字节」当作该 hash 的输入。**

### 21.2 entity_digest 与 digest preimage（Final Hardening H1）

**H1 Digest Preimage Contract**：canonical entity 自身携带 `entity_digest` 字段，若直接对完整实体计算 digest 会产生 `digest = hash(entity including digest)` 自引用。正式定义：

```
digest_preimage(entity) = canonical entity, excluding the entity_digest field itself
entity_digest = SHA-256( JCS( digest_preimage(entity) ) )
```

正式规则：

1. **`entity_digest` 本身绝不进入自己的 digest preimage**；
2. **Canonical Entity Digest 只覆盖 canonical persisted fields**（含 extensions；不含 Read Model 派生字段）；
3. **Read Model 派生字段不得进入 Canonical Entity Digest**；
4. provenance 的 `source_content_hash` 仍是 `SHA-256(exact source bytes)`，**不得混同**；
5. 未来 entity schema 出现其它 integrity-only / derived 字段时，必须显式声明它们是否属于 preimage，**不得默认猜测**。

JCS 采用 **RFC 8785 JSON Canonicalization Scheme**：
- UTF-8 编码；
- canonical JSON normalization（对象键按 UTF-16 code units 排序、无空白、最短字符串转义、ECMAScript number 序列化）；
- 不直接 hash「漂亮打印后的文件字节」——**字段顺序变化不改变 entity_digest，内容变化必然改变 entity_digest**。

Python 环境没有现成 JCS 库时：契约仍正式采用 RFC 8785；validator 实现**受控测试级 canonicalization**（键排序 + `ensure_ascii=False` + 紧凑分隔符），并显式声明这是测试级实现，不改变正式契约。真正运行层 JCS 实现留待 GOAL-EMH-2 决定（不为固定向量自研 RFC 8785 引擎）。

### 21.3 Snapshot aggregate digest（确定性 framing，Final Hardening H4）

```
1. entities 按 canonical entity_id 的 UTF-8 byte lexical order 排序（entity_id 是唯一稳定排序键；entity type 不参与排序）
2. 对每个 entity 计算 canonical entity_digest（21.2）
3. framing(entity) = len4(type_bytes) || type_bytes || len4(id_bytes) || id_bytes || digest32
4. aggregate_digest = SHA-256( frame1 || frame2 || ... || frameN )
```

framing 字段定义（固定，跨实现无歧义，**不提供「等价方案」替代**）：

| 字段 | 定义 |
|---|---|
| `len4` | unsigned 32-bit **big-endian** integer（4 字节；Python `struct.pack(">I", n)`） |
| `type` | UTF-8 编码的 entity type 字节（`MEMORY` / `DECISION` / …，大写 ASCII） |
| `id` | UTF-8 编码的 canonical entity_id 字节 |
| `digest32` | **raw** SHA-256 32-byte digest（非 hex 字符串） |

禁止：无长度界定的简单字符串拼接；用 hex 字符串代替 raw digest32；entity type 参与排序。

**要求：两台机器 / 两种实现，只要遵守本 Contract，对同一 Canonical 内容必须得到完全相同 digest（G5）。** 字段 `provenance_digest` 即 aggregate digest 的应用实例（null=未计算）。

### 21.4 validator 测试矩阵（H1 扩展 D5-D9；H4 扩展 G1-G5）

| 测试 | 断言 |
|---|---|
| D1 / G1 key-order invariance | JSON key 顺序不同 → entity_digest 相同 |
| D2 content sensitivity | 实体内容变化 → entity_digest 不同 |
| D3 / G2 aggregate order invariance | aggregate digest 对 entity input 顺序不敏感 |
| D4 / G3 aggregate content sensitivity | 实体内容变化 → aggregate digest 不同 |
| **D5** | 无 `entity_digest` 字段的实体可计算 canonical digest（preimage = 完整实体） |
| **D6** | 写入正确 entity_digest → integrity verification PASS |
| **D7** | 写入错误 entity_digest → integrity verification FAIL |
| **D8** | 修改业务 canonical field → digest 必须变化 |
| **D9** | 只修改 stored entity_digest → recomputed preimage digest 不变，且 integrity verification FAIL |
| **G4** | 精确 framing bytes（21.3）→ expected aggregate digest 固定（21.5 向量） |
| **G5** | 不同实现只要遵守 Contract → 相同 digest（21.5 向量作为 implementation-independent oracle） |

### 21.5 Fixed Test Vectors（Final Hardening H4，implementation-independent）

以下向量基于 `tests/schema/fixtures/valid/world-asof.json` 的稳定实体，任何实现独立复现后必须得到相同 digest（G4 / G5）。

**VECTOR-1（entity digest）**：实体 = `MEM-5NMGJYX32CGYYNQDC4JAETZSNY`（无 `entity_digest` 字段；canonical persisted fields 如下）：

```json
{
  "memory_id": "MEM-5NMGJYX32CGYYNQDC4JAETZSNY",
  "room_id": "ROOM-7G4D9ATMRD04MNNQGP4C67AED1",
  "memory_type": "FACT",
  "claim": "as_of 测试主体：规则 R 于 2026-06-15 至 2026-07-31 有效（站在这区间内的 as_of 才 eligible）",
  "topics": ["as-of", "temporal-eligibility"],
  "status": "ACTIVE",
  "freshness_status": "FRESH",
  "confidence": "HIGH",
  "authority_scope": "GLOBAL",
  "valid_from": "2026-06-15",
  "valid_to": "2026-07-31",
  "observed_at": "2026-06-15",
  "created_at": "2026-01-01T09:00:00+08:00",
  "last_verified_at": "2026-07-30",
  "provenance_refs": ["PROV-01KZMGEVZZSBMXYCKNC02G09HN"],
  "promotion_state": "LOCAL",
  "sensitivity_class": "PUBLIC",
  "schema_version": "0.1"
}
```

```
expected entity_digest = cc8285448603ab34438d1eac196bd9d4e6f5ed5ff95195c1419ee9351d368e5a
```

**VECTOR-2（aggregate digest）**：实体集 = { MEM-5NMGJYX32CGYYNQDC4JAETZSNY（如上）, DEC-01KZMGFFHG8FZQ9KZPMTVDR28M（见 world-asof.json） }。排序键为 UTF-8 byte lexical order of entity_id（`DEC-01KZMGFFHG8FZQ9KZPMTVDR28M` < `MEM-5NMGJYX32CGYYNQDC4JAETZSNY`）：

```
expected aggregate_digest = 6d5e4056bc7a798c0474371535606ba9e2842bd14ee984b4e91d0f250da0a276
```

输入顺序反转（DEC 在前 / MEM 在前）必须得到相同 aggregate digest（G2 / G4）。

## 22. Current Answer Eligibility（架构修正轮 BLOCK 1）

**正式逻辑模型**：

```
eligible_for_current_answer(entity, as_of, query_scope):
1. entity.room ∈ query_scope
2. room.status 不为 CLOSED/ARCHIVED detail（除非显式 mounted）
3. entity.status 不为 ARCHIVED / SUPERSEDED
4. DISPUTED 默认不直接裁决为 current（返回争议状态）
5. freshness_status == FRESH（或按政策允许 UNKNOWN + verified high-authority evidence）
6. as_of 落在 valid/effective interval（5.2 节）
7. provenance 可解析且满足 query claim domain 的 authority requirement（第 7 章）
8. 无更高权威有效 contradictory entity
9. 若存在 unresolved authoritative conflict：return HUMAN_RULING_REQUIRED
```

**要点**：
- current-answer 资格由 Room scope / lifecycle status / freshness / temporal interval / authority scope / provenance verification / conflict state / as_of 联合决定；
- **不得由 freshness_status 单独决定**；
- `SUPERSEDED + FRESH`、`ARCHIVED + FRESH` 合法存在，但规则 3 使它们**不得进入 current-answer selection**；
- `STALE + ACTIVE` 不自动成为 current-answer authority（规则 5）。

## 23. Canonical Revision Source（架构修正轮新增）

**契约硬规则**：

```
canonical_revision MUST resolve to an auditable immutable revision source.
```

允许的落地方式（未来实现）：
- canonical-core Git commit SHA（40 位 hex）；
- append-only journal checkpoint digest；
- 等价不可变 revision identifier（`rev-<name>-<version>` 仅用于未接 Git/Journal 的过渡期，且必须能解析到具体不可变产物）。

**不得允许**：`canonical_revision = 人工随便填写的字符串`。

**H5 语义澄清（Final Hardening）**：

```yaml
canonical_revision:
  syntax_validation: IMPLEMENTED        # REV1 pattern 格式校验（schema + validator）
  immutable_source_resolution: NOT_IMPLEMENTED  # 解析到不可变、可审计事实源（GOAL-EMH-2 前置工程任务）
```

**不得把「revision syntax accepted」描述为「immutable source verified」。** schema / validator 只能验证 revision identifier 的格式（`rev-*` / 40 位 hex / `git:<sha>` / `journal:<digest>`），不能证明该 revision 真正解析到不可变、可审计的事实源。

**本轮禁止**：git init、创建 canonical-core repo、创建 canonical GitHub repo、实现 journal checkpoint。

本轮状态：D:\Engineering-Memory 本身不是 Git repo，**本轮不 git init、不创建 GitHub canonical repo、不搬目录、不重构目录结构**；只定义契约与 invariant。

**GOAL-EMH-2 启动前置条件**：在 GOAL-EMH-2 启动前，必须单独完成 Canonical Revision Source 的工程落地裁决（如 git init canonical core 或 journal checkpoint 方案）。

## 24. legacy_id policy（OPEN QUESTION B 收口）

- legacy ID：**opaque、non-empty、bounded length（≤128）、not canonical ID**；
- 只用于迁移兼容（`legacy_ids` / `legacy_refs`）；
- **禁止从 legacy 字符串推导语义**（不解析 `MEM-`、`user-ruling://` 等字符串的内容含义）；
- 不继续精雕 legacy 格式（schema pattern 已放宽到 `^[A-Za-z0-9_.:/#-]{1,128}$`）。
