# GOAL 0 → Canonical Schema v0.1 Mapping

> GOAL-EMH-1 的兼容性文档：说明 GOAL 0（实验 Schema `emh_schema=0.1`，非 Canonical）中的既有资产未来如何映射到正式 Canonical Schema v0.1。
>
> **原则：不删除、不改写 GOAL 0 fixture 与 GitHub Read Model 的 GOAL 0 历史测试事实。** 本映射只定义「未来迁移」的表达方式，迁移本身不在本 Goal 执行。
>
> 架构修正轮更新：本映射同步 v0.1 地基修正——`freshness_status` 枚举 `CURRENT` 已删除（改 `FRESH`）、`dispute_refs` 已从 schema 删除（迁移为 Relation `CONTRADICTS` + `provenance_refs`）、`supersedes/superseded_by` 收紧为同类型 shortcut（跨类型 supersession 唯一正式表达 = Relation `SUPERSEDES`）、Provenance 新增 `claim_domain`（authority 比较只在同 claim domain 内构成 partial order）、legacy id bounded（≤128）。
>
> Final Hardening 更新（H2/H3）：`supersedes/superseded_by` 已从 Memory / Decision schema **彻底删除**（不再有同类型 shortcut，supersession 一律 Relation `SUPERSEDES`，legacy shortcut → ingestion normalization → Relation）；`claim_domain` 在 Provenance 上**显式必填**（`source_type` 只是 ingestion-time 默认 hint，不得决定 canonical claim_domain）。

---

## 1. 总览

| GOAL 0 资产 | Canonical v0.1 目标 | 说明 |
|---|---|---|
| `GLOBAL` / `project:sandbox-alpha` / `project:sandbox-beta` | Room 实体（ROOM-ULID） | legacy room id 入 `legacy_ids` |
| `MEM-*` memory fixture（16 条） | Memory 实体（MEM-ULID） | legacy memory id 入 `legacy_ids` |
| `DECISION-*` decision fixture（3 条） | Decision 实体（DEC-ULID） | legacy decision id 入 `legacy_ids` |
| `TL-*` timeline fixture（5 条） | 部分并入 Decision/Memory，部分表达为 Relation | timeline step 本身就是 lineage 事件 |
| provenance refs（`user-ruling://` 等） | Provenance 实体（PROV-ULID） | legacy ref 入 `legacy_refs` |
| `EMH-SNAP-0001` | Snapshot 实体（SNAP-ULID） | 快照语义直接继承 |
| cross-room edge（EDGE-001） | Relation 实体（REL-ULID） | 显式 `MOTIVATED_BY` / `AFFECTS` |
| canary | **不映射为默认范式** | validation/testing memory，保留在测试资产层 |
| room-registry.json / manifest.json | Room + Snapshot 投影 | Read Model 投影契约 |

## 2. Room 映射

| GOAL 0（room-registry.json） | Canonical v0.1 |
|---|---|
| `room_id: "GLOBAL"` | `room_id: ROOM-<ULID>` + `legacy_ids: ["GLOBAL"]`，`room_type: GLOBAL`，`status: ALWAYS` |
| `room_id: "project:sandbox-alpha"` | `room_id: ROOM-<ULID>` + `legacy_ids: ["project:sandbox-alpha"]`，`room_type: PROJECT`，`status: ACTIVE` |
| `room_id: "project:sandbox-beta"` | `room_id: ROOM-<ULID>` + `legacy_ids: ["project:sandbox-beta"]`，`room_type: PROJECT`，`status: CLOSED` |
| `detail_in_default_search: true/false` | `default_detail_search: true/false`（CLOSED 必须 false） |
| `status: "ALWAYS"/"ACTIVE"/"CLOSED"` | 同名，外加 `ARCHIVED`（GOAL 0 无归档实例） |

字段差异：Canonical 新增 `room_type / title / description / created_at / sensitivity_class / authority_scope / schema_version`；GOAL 0 的 `note` 入 `description` 或 `extensions`。

## 3. Memory 映射

GOAL 0 memory fixture 字段 → Canonical：

| GOAL 0 | Canonical v0.1 | 说明 |
|---|---|---|
| `memory_id: "MEM-GLOBAL-001"` | `memory_id: MEM-<ULID>` + `legacy_ids: ["MEM-GLOBAL-001"]` | 迁移时生成新 ULID |
| `room_id: "GLOBAL"` | `room_id: ROOM-<ULID>` | 指向映射后的 Room |
| `memory_type: fact/policy/event/summary` | `memory_type: FACT/POLICY/EVENT/SUMMARY` | 大小写规范化；Canonical 新增 `LESSON/HYPOTHESIS` |
| `claim` | `claim` | 不变 |
| `status: active/deprecated/closed` | `status: ACTIVE/DEPRECATED→SUPERSEDED/DISPUTED/ARCHIVED` | GOAL 0 的 `deprecated`（MEM-ALPHA-007）映射为 `SUPERSEDED`（它有 `superseded_by`）；`closed`（MEM-BETA-*）映射为 `ARCHIVED`（Room CLOSED 内冻结结论） |
| `freshness_status: stale`（MEM-ALPHA-004） | `freshness_status: STALE` + `stale_since` | 语义直接继承 |
| `freshness_status: current`（其余） | `freshness_status: FRESH` | 架构修正轮裁定：枚举 `CURRENT` 已删除。`FRESH` 只描述内容新鲜度，不单独决定 current-answer 资格（见契约第 22 章） |
| `freshness_status: unknown / needs_reverify`（若存在） | `freshness_status: UNKNOWN / NEEDS_REVERIFY` | 同名枚举不变 |
| `confidence: high/low` | `confidence: HIGH/LOW` | 规范化；GOAL 0 无 medium 的 memory？有（MEM-ALPHA-009）→ `MEDIUM` |
| `authority_scope: global/room` | `authority_scope: GLOBAL/ROOM` | 不变 |
| `valid_from / valid_to` | 同名 | 不变 |
| `observed_at` | 同名 | 不变 |
| `created_at` | 同名 | 不变（append-only 起点） |
| `supersedes: []` / `superseded_by: [...]`（若存在） | **不映射到 entity 字段** → 一律归一化为 Relation `SUPERSEDES` | Final Hardening H2：`supersedes` / `superseded_by` 已从 Memory / Decision schema **删除**；ingestion normalization：legacy shortcut → Relation SUPERSEDES（new→old）→ canonical entity 不保留第二份 supersession truth（见契约第 9 章） |
| `superseded_by: ["DECISION-002"]`（MEM-ALPHA-007，跨类型） | Relation：`DEC-<ULID> --SUPERSEDES--> MEM-<ULID>` | 跨类型与同类型一律 Relation-only；反向 `superseded_by` 由读取端派生 |
| `superseding_ref`（MEM-ALPHA-004） | `stale_since` + provenance 引用 | 指向 operational 事件 |
| `provenance_refs: ["user-ruling://..."]` | `provenance_refs: [PROV-<ULID>]` | 每个 legacy ref 注册为 Provenance 实体，`legacy_refs` 保存原字符串 |
| `refs: ["DECISION-002"]`（MEM-ALPHA-002） | `related_entities: [DEC-<ULID>]` | 统一到 related_entities |
| `topics` | 同名 | 不变 |
| `schema_version: "0.1"` | `schema_version: "0.1"` | 值相同，语义从「实验」升级为「Canonical」 |
| —（无） | `summary / freshness_status(FRESH/STALE/UNKNOWN/NEEDS_REVERIFY) / promotion_state / sensitivity_class / extensions` | Canonical 新增字段，迁移时给默认值（FRESH / LOCAL / PUBLIC / null） |
| —（无） | `entity_digest` | Canonical 新增：`entity_digest = SHA-256(JCS(digest_preimage(entity)))`，preimage = 去除 `entity_digest` 自身后的全部 canonical persisted fields（Final Hardening H1，见契约第 21.2 节）；迁移时计算或置 null |
| `dispute_refs`（旧设计） | **已删除** | 架构修正轮裁定：争议=Relation `CONTRADICTS`，证据=`provenance_refs`，裁决逻辑不得依赖自由字符串；迁移路径：`dispute_refs` 内容迁往 Relation CONTRADICTS + provenance_refs |

## 4. Decision 映射

| GOAL 0 | Canonical v0.1 |
|---|---|
| `decision_id: "DECISION-001"` | `decision_id: DEC-<ULID>` + `legacy_ids: ["DECISION-001"]` |
| `state: active/superseded/closed` | `decision_status: ACTIVE/SUPERSEDED/ARCHIVED→SUPERSEDED+closed` | 
| `decision` | 同名 |
| `rationale` | 同名 |
| `evidence_refs: ["user-ruling://..."]` | `evidence_refs: [PROV-<ULID>]` |
| `supersedes: ["DECISION-001"]` | Relation：`DEC-2 --SUPERSEDES--> DEC-1` | Final Hardening H2：entity 字段已删除，supersession 一律 Relation-only（同类型同规则，无 shortcut） |
| `predecessor_ids` | 并入 Relation `SUPERSEDES` 语义（predecessor = 被替代者，new→old） |
| `effective_from / effective_to` | 同名 |
| `topic_id: "approval-policy"` | `topics` 概念下沉到关联 Memory；Decision 用 `title` 描述主题 |
| —（无） | `decided_at / authority / related_memories / related_incidents / alternatives_considered / trigger_refs` | Canonical 新增；迁移时 `decided_at` 由 `effective_from` 或 timeline 推断（标注为推断） |

GOAL 0 timeline 的 step（proposal/accepted/active/deprecated/superseded）映射为 Decision 生命周期事件；`TL-*` 事件本身可映射为 Relation/事件记录，但 **timeline.json 不是 Canonical 实体**——未来由 Event Journal 承担该角色（本 Goal 不实现）。

## 5. Incident 映射

GOAL 0 的 incident 只是 memory fixture 的 claim 内容（MEM-ALPHA-005：2026-05-20 发布阻塞）与 `event://incident/2026-05-20/publish-block` provenance。

| GOAL 0 | Canonical v0.1 |
|---|---|
| MEM-ALPHA-005 的 claim | Incident 实体（INC-ULID）：`status: RESOLVED`、`resolved_at: 2026-05-20`、severity 按影响评估（MAJOR，8 小时发布阻塞） |
| `event://incident/2026-05-20/publish-block` | Provenance 实体（source_type: AGENT_REPORT 或 CHAT_RECORD）+ legacy_refs |
| MEM-BETA-003「参考了 alpha incident」 | Relation：`MEM-BETA-003(MEMORY) --MOTIVATED_BY--> INC-<ULID>` |
| DECISION-002 的 evidence 包含 incident | Relation：`DEC-<ULID> --TRIGGERED_BY--> INC-<ULID>` |

## 6. Provenance 映射

| GOAL 0 ref 前缀 | Canonical source_type | authority_level | claim_domain（ingestion 默认 hint） |
|---|---|---|---|
| `user-ruling://` | `USER_RULING` | `AUTHORITATIVE_RULING` | `POLICY` |
| `git://` | `GIT_COMMIT` / `GIT_FILE` | `OPERATIONAL_PRIMARY` | `SOURCE` |
| `event://` | `AGENT_REPORT` / `RUNTIME_RECEIPT`（按内容裁定） | `AGENT_INTERPRETATION` / `OPERATIONAL_SECONDARY` | `INTERPRETATION` / `RUNTIME` |
| `test://` | `TEST_RESULT` | `OPERATIONAL_SECONDARY` | `RUNTIME` |
| —（fixture 自身） | `SYNTHETIC_FIXTURE` | `SYNTHETIC` | `INTERPRETATION` |

规则：**GOAL 0 fixture 整体是 synthetic**，因此迁移后的 fixture-derived 实体虽可引用 OPERATIONAL 语义的 legacy ref（它们是 fixture 内的人造字符串），但其 provenance 实体应标记为 `SYNTHETIC_FIXTURE`/`SYNTHETIC` 或 `verification_status: SYNTHETIC`，不得在迁移时把 synthetic fixture 升级为 operational authority（不变量 12）。

Final Hardening H3：`claim_domain` 在 canonical provenance 上**显式必填**。上表只是 **ingestion-time default hint**（ingestion 归一化时允许按表补显式值）；`source_type` 不得决定 canonical claim_domain，显式 `claim_domain` 永远优先，evaluation-time authority resolution 禁止从 source_type 静默推导（见契约第 7 章）。`content_hash`（= `source_content_hash`）= SHA-256(exact source bytes)，与 `entity_digest`（JCS canonicalized digest_preimage）语义不同。

## 7. Snapshot 映射

`EMH-SNAP-0001` 映射为 Snapshot 实体（SNAP-ULID）+ `legacy_ids: ["EMH-SNAP-0001"]`：
- `canonical_revision`：GOAL 0 fixture 的固化版本（如 fixtures.jsonl 的 git 状态）；
- `room_states`：GLOBAL(ALWAYS) / sandbox-alpha(ACTIVE) / sandbox-beta(CLOSED) 各自当前 Memory/Decision 集合（从 fixture 推导）；
- `source_revisions`：来自 work_mode.json 的 `source_snapshots`（quant / ai_gate / lost_found / rail_generalization 的 HEAD 或 SOURCE_NOT_STABLE）。

## 8. Relation 映射

GOAL 0 中的隐式关系 → Canonical Relation（**架构修正轮裁定：Relation 是跨实体 supersession 的唯一正式事实源**）：

| GOAL 0 表达 | Canonical Relation |
|---|---|
| DECISION-002 `supersedes: ["DECISION-001"]` | `DEC-2 --SUPERSEDES--> DEC-1` |
| MEM-ALPHA-007 `superseded_by: ["DECISION-002"]` | 同上（单边 canonical，读取派生反向） |
| MEM-ALPHA-007 `superseded_by: ["DECISION-002"]`（跨类型） | `DEC-2 --SUPERSEDES--> MEM-ALPHA-007` | Final Hardening H2：跨类型与同类型一律 Relation-only；entity 不持久化任何 supersession 字段，残留字段被 schema 拒绝 |
| DECISION-002 evidence 含 incident | `DEC-2 --TRIGGERED_BY--> INC-2026-05-20` |
| MEM-BETA-003「参考了」 | `MEM-BETA-003 --MOTIVATED_BY--> INC-2026-05-20` |
| MEM-ALPHA-002 `refs: ["DECISION-002"]` | `MEM-ALPHA-002 --RELATES_TO--> DEC-2` |
| EDGE-001（cross-room） | `REL-<ULID>`（跨 room 显式边） |

## 9. Canary 的处理

Canary 属于 validation/testing memory，**不得成为真实项目工程记忆类别的默认范式**。映射规则：
- Canary 资产保留在测试层（`tests/`、fixture 层），不进入 Canonical Core 的正式 Room；
- 若未来需要保留 Canary 记录，映射为 `SYSTEM` 类型 Room 内、provenance 为 `SYNTHETIC_FIXTURE`/`SYNTHETIC` 的实体；
- 任何 Canary 内容不得被投影到 ChatGPT-facing Read Model 的默认检索空间。

## 9.5 legacy id policy（架构修正轮收口）

- legacy ID（`legacy_ids` / `legacy_refs`）：**opaque、non-empty、bounded length（≤128，schema `maxLength`）、not canonical ID**；
- 只用于迁移兼容，**禁止从 legacy 字符串推导语义**（不解析 `MEM-`、`user-ruling://` 等字符串的内容含义）；
- 不继续精雕 legacy 格式（pattern 已放宽到 `^[A-Za-z0-9_.:/#-]{1,128}$`）。

## 10. 明确不迁移 / 不修改

- `fixtures/goal0/`：**不删除、不改写**。
- `readmodel/` 与 `github-readmodel/` 的 GOAL 0 历史测试事实：**不修改**。
- `tests/goal0/`：**不修改**（validate.py 仍是对 GOAL 0 资产的校验）。
- work_mode.json：保留 GOAL 0 状态，本 Goal 不改动其 GOAL 0 字段。
- 本映射是「未来迁移说明」，迁移动作属于后续 Goal（Read Model Builder / Real Project Ingestion 阶段）。
