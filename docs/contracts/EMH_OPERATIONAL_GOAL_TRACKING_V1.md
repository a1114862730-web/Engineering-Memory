# EMH Operational Goal Tracking V1

合同版本：`EMH_OPERATIONAL_GOAL_TRACKING_V1`。

本合同是 Operational Goal Tracking Layer V1 的现行合同。基础 Goal Ledger 与最小 Goal Family 只读 projection 已按独立施工授权实现；Handoff、真实历史 reconciliation、Candidate approval、Canonical write 与 Git closeout 仍不由本文授权。

## 1. Purpose and Authority Boundary

Goal Tracking Layer 是由既有 receipt、candidate、handoff pointer 与 canonical revision 派生的 operational projection。它是可删除、可重建的 read-side view，用于回答 Goal 的操作状态与继续工作入口。

Goal Tracking Layer 是：

- operational projection；
- derived view；
- rebuildable。

Goal Tracking Layer 不是：

- Canonical entity；
- Memory truth；
- second source of truth。

核心不变量：

> 删除 Goal Ledger 后，系统仍可由 receipt + candidate + canonical 重建。

Ledger、Projection 或 Handoff Snapshot 的存在、缺失、损坏或滞后都不得改变 Canonical 事实。任何冲突以既有 receipt evidence、Candidate review 状态、人工 digest-bound approval 与 Canonical Journal 为准；不得以 Goal Tracking Layer 覆盖、补写或推断 Canonical。

## 2. Goal Ledger Contract

### 2.1 Path and role

固定路径：

```text
console/run/goal-ledger.jsonl
```

Goal Ledger 是 append-only event index。每行是一个完整 JSON event；只追加，不原地更新、不删除旧 event、不通过重写历史表达当前状态。Ledger 仅保存引用与行完整性信息，不保存业务 claim、事实内容或派生状态。

该路径已由 Phase B 实现。Goal Family 继续复用同一路径，不创建第二套 Task Tree Store，也不迁移或重写既有 V1 行。

### 2.2 Closed field set

Ledger event 只允许下列字段：

```yaml
goal_ledger_version:
event_id:
goal_id:
project_id:
event_type:
timestamp:
digest:
receipt_ref:
candidate_ref:
handoff_ref:
canonical_revision:
```

`goal_ledger_version`、`event_id`、`goal_id`、`project_id`、`event_type`、`timestamp` 与 `digest` 是每个 event 的必需字段。四个引用字段 `receipt_ref`、`candidate_ref`、`handoff_ref`、`canonical_revision` 按 event 语义使用；无对应对象时省略，不得用它们承载内嵌 payload。

所有引用必须指向既有系统中的对象身份。引用只提供定位能力，不复制被引用对象的内容，不提高来源 authority，也不使 Ledger 成为对象存在、审批或 Canonical 提交的唯一证据。

### 2.3 Goal Family structure source

Project 是 Goal forest；一个 Root Goal 是一棵 tree；施工、审计、复核、修复、重测、阻断与 closeout package 是 node。节点身份继续使用 `receipt.goal_id`，父子结构只来自可解析 Receipt 的可选字段：

```yaml
extensions:
  goal_node:
    version: EMH_GOAL_NODE_V1
    root_goal_id: GOAL-...
    parent_goal_id: GOAL-... | null
    relation_type: ROOT | AUDIT | CONSTRUCTION | REVIEW | FIX | RETEST | CLOSEOUT | BLOCKER
```

`relation_type` 只表达节点在树内的角色，不表达因果关系。`TRIGGERED_BY`、`DERIVED_FROM`、`MOTIVATED_BY` 与 `FOLLOWS` 均不是合法 node role。跨 Root 因果不得把 Goal ID 直接放入 Canonical Relation endpoint；未来可在 operational 层保存轻量 locator，Closeout 后再由 Canonical MEMORY/DECISION 使用既有 RelationWork。

ROOT 必须满足 `goal_id == root_goal_id`、`parent_goal_id=null` 与 `relation_type=ROOT`。非 ROOT 必须有 root 与 parent，禁止 self-parent。Projection 还必须拒绝 cycle、缺失 parent 与 cross-root parent。

历史 Receipt 没有 `extensions.goal_node` 时仍然合法，但 parentage 固定为 `NOT_RECORDED`。禁止从 Goal 名称、后缀、时间顺序、聊天或 Agent interpretation 推断 parent/root；历史树必须通过后续受控 reconciliation Receipt 补证。

### 2.4 Line integrity digest

`digest` 固定定义为：

```text
JCS-SHA256(
  event_without_digest
)
```

其中 `event_without_digest` 是移除顶层 `digest` 字段后的完整 event；JCS 使用 RFC 8785 JSON Canonicalization Scheme，SHA-256 作用于 JCS 结果的 UTF-8 bytes。

该 digest 只是 Ledger 行完整性摘要，不是：

- receipt digest；
- Candidate digest；
- Canonical identity；
- approval binding；
- authority proof。

写入前必须计算并校验 digest；读取时 digest 不匹配的行不得进入 Projection，并应以 fail-closed 的诊断结果暴露。不得用重新计算并覆盖 digest 的方式修复既有行。

### 2.5 Forbidden fields and content

Ledger event 禁止出现以下字段或字段族：

```yaml
status:
goal_status:
current_*:
latest_*:
closeout_state:
handoff_pointer:

claim:
payload:
facts:

room_id:
room_resolution:

secret:
```

`current_*` 与 `latest_*` 表示所有以前缀 `current_` 或 `latest_` 命名的字段。closed field set 之外的任何字段均拒绝写入。Secret、credential 或其可逆表示不得进入 Ledger；`receipt_ref` 等引用也不得伪装为 secret carrier。

## 3. Event Type Contract

`event_type` 是固定闭集：

```yaml
RECEIPT_ACCEPTED
CANDIDATE_READY
CANDIDATE_APPROVED
CANDIDATE_REJECTED
HANDOFF_CONTINUATION
```

语义如下：

| event_type | 表示的索引事实 | 必须可解析的引用 |
|---|---|---|
| `RECEIPT_ACCEPTED` | Receipt Gateway 已接受一个与 Goal 关联的 receipt | `receipt_ref` |
| `CANDIDATE_READY` | 与 Goal 关联的 Candidate 已进入待 review 状态 | `candidate_ref`；存在来源 receipt 时同时使用 `receipt_ref` |
| `CANDIDATE_APPROVED` | 与 Goal 关联的 Candidate 已由既有人工 digest-bound 流程批准 | `candidate_ref`；Canonical 已提交时使用 `canonical_revision` |
| `CANDIDATE_REJECTED` | 与 Goal 关联的 Candidate 已被既有 review 流程拒绝 | `candidate_ref` |
| `HANDOFF_CONTINUATION` | 新 append-only Handoff Snapshot 为该 Goal 提供继续工作入口 | `handoff_ref`；同时使用其 `receipt_ref` 与 `candidate_ref`（如适用） |

Event 只索引其所引用对象中已经成立的状态，不能通过单独追加 Ledger event 创造 receipt、改变 Candidate 状态、批准 Candidate 或生成 Canonical effect。未知 `event_type` 必须拒绝写入；不得静默忽略、降级为通用类型或借扩展字段绕过闭集。

## 4. Goal Projection Contract

### 4.1 Interface and nature

只读查询接口复用既有 `emh_inspect`：

```text
kind=goal_current
kind=goal_history, identifier=<exact root_goal_id>
kind=goal_evidence, identifier=<exact goal_id>
```

`goal_current` 只返回当前 Root、root lifecycle、唯一 active leaf、blocker、next action 与 evidence gaps；`goal_history` 返回指定 Root 的 tree/nodes；`goal_evidence` 只返回 Receipt、Candidate、Canonical、Handoff 与已有 provenance locator，不默认展开完整证据内容。未知精确 ID 返回 `NOT_FOUND`，不得 fuzzy guess。

输出闭集：

```yaml
UNKNOWN
ACTIVE
WAITING_REVIEW
READY_FOR_CLOSEOUT
BLOCKED
CLOSED
```

`goal_status(goal_id)` 是 runtime calculation 和 read-only projection。它不是 stored state，不是 lifecycle database，也不得把计算结果回写到 Ledger、Receipt、Candidate 或 Canonical。

节点同时派生 `lifecycle_status` 与 `result_status`。前者使用本节既有 lifecycle 闭集；后者原样保留 Receipt `outcome.result` 的 `UNKNOWN | PASS | PARTIAL | FAILED | BLOCKED | NO_CHANGE | EVIDENCE_GAP`。显示层可以把 `PARTIAL` 呈现为 WARN，但不得反向改写 Receipt。

Projection 必须按引用读取真实 receipt outcome、Candidate 状态与 Canonical effect；Ledger event 只用于定位和排序，不能替代被引用对象。无法解析引用、digest 无效、Goal/Project 身份不一致或证据冲突时，不得猜测状态；实现阶段必须以可诊断的 fail-closed 结果处理，而不是伪造统一事实。

### 4.2 Ordered derivation rules

规则按下列固定优先级自上而下求值，命中后停止：

1. `UNKNOWN`

   指定 `goal_id` 没有任何有效 Ledger event。

2. `CLOSED`

   同一 Goal 的有效引用链同时证明：

   ```text
   GOAL_CLOSEOUT receipt
   +
   approved TASK_CLOSEOUT candidate
   ```

   Candidate 必须由既有人工 digest-bound approval 批准，并与该 `GOAL_CLOSEOUT` receipt 的证据链绑定。仅有 `CANDIDATE_APPROVED` Ledger event、普通 approved Candidate 或 Canonical SUMMARY 都不足以单独判为 `CLOSED`。

3. `BLOCKED`

   按 `timestamp` 确定的 latest accepted receipt，其真实 `outcome.result` 为：

   ```text
   BLOCKED
   ```

   排序相同时使用稳定 `event_id` 次序作为确定性 tie-break；Ledger 不复制 `outcome.result`，Projection 必须解析 `receipt_ref`。

4. `WAITING_REVIEW`

   存在与该 Goal 关联的 pending Candidate，即 Candidate 已准备供 review，但尚无与其 digest 绑定的 `APPROVED` 或 `REJECTED` 终态。

5. `READY_FOR_CLOSEOUT`

   latest accepted receipt 的真实 `outcome.result` 属于：

   ```text
   PASS
   PARTIAL
   NO_CHANGE
   ```

   并且该 Goal 没有 pending Candidate，且尚未满足 `CLOSED` 条件。

6. `ACTIVE`

   至少存在一个有效 Ledger event，但不满足以上任何状态条件。

该顺序具有规范性。尤其是：`CLOSED` 优先于后来观察到的其他操作提示；`BLOCKED` 优先于 pending review；`READY_FOR_CLOSEOUT` 不是 closeout 授权，也不表示 Goal 已关闭。

## 5. Closeout Contract

V1 不引入新的 close system。Closeout 必须复用既有 Receipt Gateway、Candidate review、人工 digest-bound approval 与 Canonical commit 路径：

```text
Goal
  ↓
Closeout Package
  ↓
GOAL_CLOSEOUT Receipt
  ↓
TASK_CLOSEOUT Candidate
  ↓
Human digest-bound approve
  ↓
Canonical SUMMARY
```

`GOAL_CLOSEOUT` 只是既有 receipt envelope 中的 `receipt_type` token，不是 Schema change，不是新的 Canonical entity，也不自行产生 closeout authority。Closeout Package 是 Phase E 的未来输入合同，不是新的事实库或写入通道。

只有与 `GOAL_CLOSEOUT` receipt 证据链绑定的 `TASK_CLOSEOUT` Candidate 经人工 digest-bound approve 后，Projection 才能判定 `CLOSED`。Agent 自报、构造完成、测试通过、Receipt 接收、Candidate ready、Ledger event 或 `READY_FOR_CLOSEOUT` 均不能代替该人工门。

明确禁止：

- auto close；
- scheduler；
- daemon；
- agent self-close；
- 旁路 Receipt Gateway；
- 直接写 Canonical；
- 以 Ledger event 充当 approval。

## 5.1 Forest, cross-root, and reconciliation boundary

两棵 Root tree 不因执行时间相邻而形成 parent-child。Goal ID 不是现有 Canonical Relation endpoint；本版本不修改 Relation schema，也不建设复杂 cross-root graph。Goal Tree 只索引 Receipt/Candidate/Canonical evidence locator，不复制事实或证据正文。

Direct AGENT_REPORT Candidate 没有可解析 EFR Receipt 时，可以继续作为独立 evidence locator，但不得产生 structural Goal node。Project ID tree 与 Human Confirmation blocked tree 的历史 parentage 均属于后续 reconciliation，不在 runtime construction 中补写。

## 6. Handoff Continuation Contract

V1 定义未来快照合同：

```text
EMH_HANDOFF_SNAPSHOT_V2
```

这是 pointer-only、append-only、`NAVIGATION_ONLY` 的合同；Phase A 不实现或写入快照。V2 字段为：

```yaml
snapshot_id:
snapshot_reason:
receipt_ref:
candidate_ref:
current_revision_ref:
canonical_effect:
parent_snapshot_ref:
continuation_pointer:
authority: NAVIGATION_ONLY
canonical_source: false
current_projection_source: false
```

字段语义：

- `receipt_ref` 与 `candidate_ref` 指向继续工作所依据的既有证据链对象；
- `current_revision_ref` 只定位生成快照时观察到的 Canonical revision，不宣称其永久 current；
- `canonical_effect` 只记录被引用流程已产生的 effect，不由 Snapshot 创造 effect；
- `parent_snapshot_ref` 指向前一快照以形成 append-only continuation chain；
- `continuation_pointer` 只定位下一步入口，不承载 claim、facts 或状态真相；
- 三个固定 authority 字段不得被调用方提升或覆盖。

既有 `EMH_HANDOFF_SNAPSHOT_V1` 及任何旧 Snapshot 不得修改、迁移或回填 V2 字段。新 Snapshot 只能 append，不得原地更新父 Snapshot。V2 不进入 Canonical、Recall/FTS 的事实层或 CURRENT projection，也不能成为 Goal Projection 的第二来源；Projection 仍由 Ledger 定位并由 receipt、candidate 与 canonical 证据求值。

## 7. Project Onboarding Boundary

Project onboarding 仅定义以下人工受控流程：

```text
PROJECT_DIR_MAP
        ↓
project-registry.json
        ↓
Receipt
        ↓
Human create Room
```

边界如下：

- `PROJECT_DIR_MAP` 提供本地目录到显式 `project_id` 的候选映射，不授予项目身份或 Room authority；
- `project-registry.json` 只承担既有 Project Registry 身份解析职责，不保存 Goal 状态；
- Receipt 必须携带显式 `project_id` 并通过既有 Gateway、Registry 与安全门；
- Room 必须由 Human 显式创建；自动推断目录、注册项目或创建 Room 均不成立。

明确禁止：

- 自动注册；
- 自动建 Room；
- installer；
- 扫描目录后隐式产生 project identity；
- 以 onboarding 完成状态替代 Receipt、Candidate review 或 Canonical authority。

Phase F 只可形成 runbook；它不得增加权限系统、后台服务或自动化写面。

## 8. Construction Roadmap

固定路线：

```text
Phase A
  Contract

Phase B
  Goal Ledger (implemented)

Phase C
  Minimum Goal Family projection (implemented by authorized package)

Phase D
  Handoff V2

Phase E
  Closeout Package

Phase F
  Runbook
```

每个阶段都必须具备：

- 独立授权；
- 独立验证；
- 独立 Receipt。

禁止跨阶段施工。已实现的 Ledger/Projection 不授权 Handoff、reconciliation、closeout 执行、Candidate approval、Canonical write 或 Git closeout，也不改变 Canonical Schema、Room、Relation endpoint、permission system 或 deployment 状态。

## 9. Explicit Non-Authorization

本合同在当前 Goal Family runtime package 后仍固定以下边界：

```yaml
CANONICAL_WRITE: false
CANONICAL_SCHEMA_CHANGE: false
GOAL_LEDGER_REUSE: true
SECOND_GOAL_STORE: false
GOAL_FAMILY_PROJECTION_IMPLEMENTED: true
REAL_RECONCILIATION: false
NEW_DATABASE: false
NEW_STATE_MACHINE: false
NEW_PERMISSION_SYSTEM: false
AUTHORIZE_CLOSEOUT_IMPLEMENTATION: false
AUTO_CLOSE: false
```

任何工具暴露、路径存在、既有 Candidate 类型或文档中的未来流程描述，都不构成 Candidate approval、Canonical write、真实 reconciliation 或后续阶段施工授权。
