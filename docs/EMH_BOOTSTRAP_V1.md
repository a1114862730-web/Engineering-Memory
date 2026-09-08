# EMH_BOOTSTRAP_V1

本协议是可访问 EMH 读能力的 AI client / registered AI Partner 恢复工程事实的统一工程上下文启动入口。ChatGPT Connector 是其中一种实际调用路径，不是本协议的唯一适用者。本协议只编排已经存在的 EMH 读能力，不创建新工具、不修改 Canonical，也不授予任何写权限。

## 适用时机

以下任一条件成立时，必须执行本协议：

- 新建可访问 EMH 的 AI client 会话或窗口；
- 当前会话尚未取得本项目的 EMH Context Pack；
- 项目身份、Canonical revision 或工程状态不确定；
- 用户明确要求从 EMH 恢复当前工程上下文。

同一会话已取得当前 Context Pack 且没有 revision 漂移证据时，不重复 Recall。

## 必需读取顺序

1. 完整读取本文件 `docs/EMH_BOOTSTRAP_V1.md`。
2. 完整读取仓库本地 Front Door `AGENTS.md`，继承当前产品主线、安全边界与施工纪律。
3. 仅当本窗口承担 Executor 提交职责时，在提交 Receipt 前读取 `docs/EMH_EXECUTOR_FRONTDOOR_V1.md`。该文件不是 EMH 读启动的写权限来源。

文件上下文只规定工作流与边界；工程状态事实必须来自下述 EMH 读链。

## 启动读链

### 0. AUTH_PROBE

首次接入或新 MCP client 必须在 Bootstrap 前调用：

```text
emh_actor_context()
```

`tools/list success != authenticated`，`tool visibility != onboarding success`。只有响应同时满足以下条件才可继续：

```yaml
status: OK
result.actor.registered: true
result.actor.onboarding_status: ENABLED
result.actor.actor_id: <expected actor>
```

缺失 credential、无效 credential、disabled Actor 或 identity 不符均必须停止，不得继续真实写入。`emh_actor_context` 不要求 Project membership；后续 Project-scoped 调用仍独立执行 binding gate。

AUTH_PROBE 只消费已经由 transport boundary 解析出的 stable `actor_id`。当前 Resident 继续使用 `LEGACY_FIXED`；未激活的 SDK auth 测试路径使用 request-scoped verified principal → explicit transport binding → existing Actor Registry。OAuth subject、scope、issuer、client name、model name与 Receipt executor 均不得直接当作 Actor 或 Project membership。M1/M2 代码能力不等于 production OAuth ready。

### 1. 解析项目

调用：

```text
emh_project_context(project_id=<explicit project id>)
```

- 优先使用用户、任务卡或 Project Registry 已明确的 `project_id`。
- 不得猜测、自动注册项目或提交 `room_id`。
- 若省略 `project_id` 返回 `ProjectResolutionError`，必须要求或只读解析显式项目 ID 后再做一次 bounded retry；不得把错误折成空上下文或 PASS。
- 保存返回的 `project.project_id`、`scope.active_project_room_id` 和 `canonical_revision`。

### 2. 恢复 CURRENT_CONTEXT

对同一显式项目调用一次：

```text
emh_recall(
  query="恢复当前工程状态",
  project_id=<same project id>,
  intent="CURRENT_CONTEXT",
  include_history=false,
  include_provenance=true
)
```

- `current_context.memories/decisions/incidents/constraints` 只能总结
  `result.included` 中的事实，并保留实体 ID、status/freshness 与必要 provenance。
- `current_context.projection` 是只读派生层，固定包含 `active_goal`、
  `current_phase`、`latest_decision`、`next_action`、`blockers`。每个字段必须
  返回 `value/status/source/reason`；无可信来源时必须返回
  `status=EVIDENCE_GAP` 与 `value=null`，禁止猜值。
- Projection 先确定 Goal-bound 主线，再选择字段来源。最新且有效的
  `MAINLINE_NAVIGATION` 必须是 checkpoint-bound `APPROVED` Receipt，并显式提供
  `active_goal`、`lane_state`、`current_phase`、`latest_decision`、`next_action` 与
  `blockers`；缺字段、无可比较 observation time、无有效 Goal identity 或冲突均
  fail closed，不能替换已有有效主线。未出现显式主线锚点时才使用 legacy
  Goal-bound source fallback。
- 主线确定后，`current_phase`、`latest_decision`、`next_action` 与 `blockers` 只在
  active Goal 和有效锚点时间范围内选择。Receipt-backed 来源依次为 checkpoint-bound
  Approved Receipt、explicit Structured Goal State、Receipt-derived state；source
  eligibility、Goal closeout 与 currentness gate 仍先行生效。只接受 exact
  Receipt/Canonical 字段与 digest/checkpoint locator；不得读取聊天推断当前状态，也
  不得把 `NAVIGATION_ONLY` Handoff Snapshot 当事实。
- Receipt 字段先作为历史事实保留，再对 `next_action` 与 `blockers` 判断当前性：
  `DETECTED/PREPARED/READY_FOR_REVIEW` 为 `AVAILABLE`；`APPROVED` 且存在
  checkpoint binding 仍为 `AVAILABLE`，因为 Canonical commit 只验证该记录，
  不会自动废止记录自身的动作或阻塞；`REJECTED` 为 `INVALID`；其余返回
  `EVIDENCE_GAP`。后续只有包含该字段的更新显式事实才能替换旧值。选择时先按
  固定来源优先级，再在同一优先级内比较时间；同一时点存在不同值时必须返回
  `EVIDENCE_GAP`，不得写成“最新时间永远赢”。
- `active_constraints` 取自 `result.included.constraints`；为空时输出空列表并标记 `EVIDENCE_GAP`，禁止从仓库背景或旧会话补造 Canonical 约束。
- Recall 聚合仍从 `result.included.decisions` 取得具有可比较 Canonical 时间字段的
  最新 native Canonical Decision，但它不是无条件优先。只有该 Decision 的
  `goal_id` 与 Projection 的 active Goal 精确一致时，它才以
  `CANONICAL_DECISION` 来源成为 Projection 的 `latest_decision`；unbound、Goal
  mismatch 或 active Goal 不可用时保留 `EVIDENCE_GAP`，不得覆盖 Goal-bound
  Receipt state。Bootstrap 的 consumer-facing `latest_decision` 只采用最终
  `AVAILABLE` 的 Projection 值；两边均无可用值时输出 `null` 并保留 gap。
- `excluded`、`warnings` 与 freshness 不得静默丢弃；它们必须影响输出中的 gaps/warnings。

### 3. 检查读模型

对同一显式项目调用：

```text
emh_inspect(kind="projection", project_id=<same project id>)
```

要求：

- 三次调用均为 `status=OK`；
- 三次调用的 `project.project_id` 完全一致；
- 三次调用的 `canonical_revision` 完全一致；
- Inspect 显示 SQLite 为 `CURRENT_AT_CHECKPOINT`、FTS 为 `CURRENT_AT_PROJECTION`、read model 为 `OK`。

任一要求不满足时输出 `ENGINEERING_CONTEXT_NOT_READY`，保留真实错误或 revision drift，不得继续声称上下文恢复完成。

## 输出合同

成功时必须输出以下结构，字段不得省略：

```yaml
ENGINEERING_CONTEXT_READY:
  canonical_revision: journal:<sha256>
  project:
    project_id: project:...
    title: ...
    active_project_room_id: ROOM-...
  current_context:
    memories: []
    decisions: []
    incidents: []
    constraints: []
    projection:
      projection_version: EMH_CURRENT_CONTEXT_PROJECTION_V1
      active_goal:
        value: GOAL-...
        status: AVAILABLE
        source:
          type: APPROVED_RECEIPT_CHECKPOINT
          locator: receipt:EFR-...#/goal_id
        reason: null
      current_phase:
        value: null
        status: EVIDENCE_GAP
        source: null
        reason: DATA_MISSING
      latest_decision: {value: null, status: EVIDENCE_GAP, source: null, reason: DATA_MISSING}
      next_action:
        value: {action: HUMAN_REVIEW_DRAFT_AND_DECIDE_GATEWAY_SUBMISSION}
        status: AVAILABLE
        source: {type: APPROVED_RECEIPT_CHECKPOINT, locator: receipt:EFR-...#/next_actions/0}
        reason: null
      blockers:
        value: [{type: DATA_MISSING}]
        status: AVAILABLE
        source: {type: APPROVED_RECEIPT_CHECKPOINT, locator: receipt:EFR-...#/unresolved}
        reason: null
  active_constraints: []
  latest_decision: null
  evidence_gaps:
    - ...
  warnings: []
```

`current_context` 的事实桶可以为空，但只能在原样输出 `EVIDENCE_GAP` 后仍视
具体任务决定是否继续；不得用旧窗口内容填充。Projection 中缺失字段不单独
阻止读链 ready，但必须逐字段标记 `EVIDENCE_GAP`。`active_constraints` 或
`latest_decision` 为空也不单独阻止读链 ready，但必须显式记录 gap。
历史 `value` 只有在字段 `status=AVAILABLE` 时才表示当前可执行状态；
`INVALID` 与 `EVIDENCE_GAP` 仅用于追溯或提示人工裁决，不得重新进入旧路线。
旧值被更新显式事实替换后仍保留在历史证据中，但不再作为 Projection 当前值。

失败时必须输出：

```yaml
ENGINEERING_CONTEXT_NOT_READY:
  project_id: project:... | null
  observed_canonical_revisions: []
  failed_step: emh_actor_context | emh_project_context | emh_recall | emh_inspect | revision_consistency
  error: ...
  evidence_gaps: []
```

## 权限与安全边界

- MCP Bootstrap 全程只调用 `emh_actor_context`、`emh_project_context`、`emh_recall`、`emh_inspect`；本地 CLI 入口不以 MCP credential 作为 transport authentication。
- 不调用 `emh_memory_work`、`emh_relation_work` 或 `emh_submit_engineering_receipt`。
- 不读取、输出或传递 tunnel runtime key、Credential Manager blob、写入令牌或其他 secret。
- MCP authenticated Actor、Policy/Audit、Room 解析、confirmation 与 Canonical transaction 边界继续生效；Bootstrap 不绕过这些边界。
- SDK auth path 的 principal carrier 只存在于请求 context；请求结束后必须清除。原始 Authorization material 不得进入 Bootstrap 响应、日志、Receipt、Candidate、Canonical 或 binding store。
- `ENGINEERING_CONTEXT_READY` 只证明该 revision 的读上下文已经恢复，不证明内容已完成迁移、不批准 Canonical 写入，也不授权 Git 操作。
