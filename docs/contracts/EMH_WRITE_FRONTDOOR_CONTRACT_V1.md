# EMH Write Front Door Contract V1

稳定版本：`EMH_WRITE_FRONTDOOR_CONTRACT_V1`。

本文是面向 AI 调用者的人类可读入口。机器可读单一事实源位于
`console/console_runtime/write_frontdoor_contract.py`，并通过只读 MCP 工具
`emh_write_contract()` 原样暴露。调用者只有 EMH tools、没有仓库文件或聊天上下文时，
必须先调用该工具，不得从本文截图、旧会话或测试代码猜 request。

本合同公开既有能力及普通记录的机器合同晋升规则；不新增 Candidate lifecycle、
Journal writer、confirmation store 或 Canonical transaction。

## 1. 第一条路由规则

工程任务的完成、失败、阻塞或摩擦记录，主入口始终是 Receipt-first：

```text
emh_write_contract
  -> emh_submit_engineering_receipt
  -> Receipt Gateway
  -> Candidate / READY_FOR_REVIEW
  -> PolicyEngine candidate.approve
  -> EMH_MACHINE_CONTRACT digest-bound approval (routine, complete, non-MANUAL)
  -> Canonical commit
  -> readback
```

`MANUAL`、机器合同不完整或真正 authority-changing/destructive mutation 仍停在 trusted human confirmation boundary。内容重要性不等于写动作风险；`DECISION`、`GOAL_CLOSEOUT`、失败或阻塞记录不会仅因标签被升级为 high-impact。

`emh_memory_work` 是显式授权下的 Candidate 例外入口，不是正常工程事实提交入口。
工具可见、action 可见或字段可见都不构成写授权。

## 2. Tool Identity

```yaml
tool:
  name: emh_write_contract
  effect: READ_ONLY
  project_context_required: false
  chat_context_required: false
purpose:
  discover:
    - intent routing
    - Receipt request contract
    - Candidate action registry
    - required, optional and forbidden fields
    - routine machine-promotion lifecycle and human confirmation boundary
    - correct and incorrect calls
```

`tools/list` 中的 server instructions、`emh_memory_work` description 与
`emh_submit_engineering_receipt` description 都必须把调用者指向该工具。

## 3. Receipt-first Request

调用：

```json
{
  "receipt": {
    "receipt_version": "EMH_ENGINEERING_FACT_RECEIPT_V1",
    "project_id": "project:example",
    "goal_id": "GOAL-EXAMPLE",
    "task_id": null,
    "actor": "CODEX",
    "actor_role": "CONSTRUCTOR",
    "receipt_type": "CONSTRUCTION",
    "baseline": {"revision": null, "starting_state": {}},
    "outcome": {"result": "PASS", "resulting_state": {}},
    "facts": [],
    "decisions": [],
    "friction": [],
    "verification": [],
    "unresolved": [],
    "next_actions": [],
    "constraints": [],
    "evidence": [],
    "git": {"before": null, "after": null}
  }
}
```

Required、optional、内容列表、actor role 与 outcome 枚举由
`console/console_runtime/receipt_schema.py` 提供，`emh_write_contract` 动态暴露。
Receipt 是 closed envelope：任何未列入 `required_fields` 或 `optional_fields` 的
顶层字段都禁止。`room_id` 与 `canonical_room_id` 是显式禁止示例；Receipt 只提交
`project_id`，Room 由 Canonical Registry 唯一解析。

返回 `ACCEPTED + CANONICAL_COMMITTED` 表示普通记录已经由
`EMH_MACHINE_CONTRACT` 通过既有 WriteLoop/Pipeline 晋升；必须继续以
`canonical_revision`、Candidate `canonical_refs` 和 readback 核验。返回
`REVIEW_REQUIRED` 表示 `MANUAL`、证据不完整或 high-impact 边界，
`canonical_effect=NONE_PENDING_HUMAN_REVIEW`。

### 3.1 Current Context 导航语义

`MAINLINE_NAVIGATION` 是唯一显式改变项目 Primary Mainline 的 Receipt semantic。
它必须在 `outcome.resulting_state` 中同时提供：

```yaml
active_goal: GOAL-...
lane_state: ACTIONABLE | EXTERNAL_WAIT | INTERNAL_BLOCKED
current_phase: ...
latest_decision: ...
next_action: ...
blockers: []
```

`lane_state` 只能来自上述显式字段；不得从 blocker class、friction owner、Goal 名称
或自由文本推断。存在有效、已批准且 Canonical checkpoint-bound 的
`MAINLINE_NAVIGATION` 后，普通 Receipt 只记录自身工程事实，不能再通过 `/goal_id`
回退覆盖主线。只有不存在有效显式 Anchor 时，历史 `/goal_id` 选择规则才作为 legacy
fallback 保留。

Current Context 可读取键闭集为 `active_goal`、`current_phase`、`latest_decision`、
`next_action`、`blockers`、`lane_state`；Bootstrap 另外投影有界
`parallel_lanes`。自创 `resulting_state` 键不会获得投影语义。并行 lane 仅从未 closeout
Goal 的最新显式 `lane_state` checkpoint 派生，不做历史回填、优先级、评分或调度。

## 4. Candidate Action Registry

Wire action 使用不带 namespace 的精确字符串：

- 只读：`list`、`inspect`；
- 受控操作：`create`、`revise`、`attach_evidence`、`reject`、`prepare`；
- approval 请求：`approve`、`ingest`；只有 Policy 对机器合同完整的 routine action 返回 `ALLOW` 时才可内部绑定当前 digest，其他情况保持人工确认边界。

`candidate.create` 是内部 policy action 名，不是 wire action。`ingest` 是当前
orchestrator 对 approve 路径的兼容别名，不是绕过审批的第三条路径。

每个 action 的 `required_fields`、`optional_fields`、`allowed_fields`、
`at_least_one_of` 与 `forbidden_fields` 均由 `emh_write_contract` 返回。任何不在
对应 `allowed_fields` 中的 request key 都必须按 `INVALID_FIELD` fail-closed。

显式授权下的正确 Candidate 示例：

```json
{
  "action": "create",
  "request": {
    "project_id": "project:example",
    "candidate_type": "INCIDENT",
    "claim": "A bounded engineering friction was observed.",
    "claim_domain": "RUNTIME",
    "evidence_text": "Exact sanitized evidence for review."
  }
}
```

错误示例：

```json
{"action":"candidate.create","request":{}}
{"action":"create","request":{"room_id":"ROOM-..."}}
{"action":"approve","request":{"confirm":true}}
```

第三例不能构成 trusted approval；caller 提供的 confirm 或 public digest 不能自我满足
human confirmation，也不能伪装成 `EMH_MACHINE_CONTRACT`。

## 5. Lifecycle

Candidate 的既有状态闭集是：

```text
DETECTED
  -> PREPARED (controlled internal transition)
  -> READY_FOR_REVIEW
  -> APPROVED | REJECTED | STALE | FAILED
```

`DRAFT` 和 `CANONICAL` 不是 Candidate status。`READY_FOR_REVIEW` 不是批准；Receipt
主链可在同一调用内由 Policy 判定并经 machine contract 晋升，`MANUAL/high-impact`
则停在此处。`APPROVED` 表示 digest-bound approval 与 Canonical commit 已完成，实际效果必须
从 `canonical_refs` 和 readback 核验，不能从 Agent self-report 推断。

Revision 或 evidence 变化会使旧 review binding 失效；旧 digest 不得重用。Agent 不得
自行 approve、不得直接写 Canonical，也不得把 Candidate 队列当作第二事实源。

## 6. High-impact Relation Confirmation

Relation 不走 Receipt auto-promotion。生产链复用已有两端：

```text
emh_relation_work(action="prepare")
  -> REQUIRE_CONFIRMATION (high-impact type)
  -> emh relation confirm-local <operation_id>
       --review-packet-digest-confirm <digest>
       --approved-by <local_actor>
  -> emh_relation_work(action="commit")
  -> existing RelationWork commit
```

本地 CLI 直接调用已有 `RelationWork.confirm_local`。Confirmation 绑定 operation 与当前
review digest、默认 TTL 15 分钟、一次性消费并记录 ISSUED/CONSUMED 审计事件。
`SUPERSEDES`、`CONTRADICTS`、`RESOLVES`、`TRIGGERED_BY`、`INVALIDATES` 保持
high-impact；routine Relation 的既有 ALLOW 行为不变。public `confirm=true`、public digest
或 AI 自报“用户确认”均不能签发 trusted confirmation。

## 7. Security Boundary

固定不变量：

- Agent 是 evidence producer，不是 Canonical Writer；
- Receipt 不是 Durable Canonical Memory；
- 不做 unconditional auto-approve；普通 Receipt 仅在机器合同完整通过时晋升；
- machine approver 固定为 `EMH_MACHINE_CONTRACT`，不得复用 `WEB_CHATGPT`、`cli-user` 或 UI 身份；
- public caller 不能选择 Room；
- public confirm/digest 不是 trusted human confirmation；
- secret/credential 不得进入 Receipt、Candidate payload 或 Canonical；
- contract visibility 不授予 action authority；
- 所有事实类 Canonical commit 继续走既有 IngestionPipeline。

长期反回潮约束：

> **ROUTINE_RECORD_PIPELINE_NON_BLOCKING** — Routine append-only engineering
> recording is a default authorized capability of EMH. Future authorization,
> confirmation, security, policy or governance mechanisms MUST NOT make
> per-record human approval a prerequisite for routine engineering memory
> ingestion.

普通工程记录默认可写。未来的 Relation Confirmation、权限管理、Actor Authority、UI
安全控制或 Host Attestation 必须位于 Routine Record 主链之外。安全机制约束 destructive
mutation、authority change 与 high-impact Relation，不得以保护名义阻断正常工程记忆流。

## 8. Fresh-agent Acceptance

一个没有当前聊天、没有仓库文件访问、只有 EMH tools 的新 Agent，必须能够仅从
`tools/list` 与 `emh_write_contract` 回答：

`generic_ai_onboarding.tool_schema_lifecycle` 把 client schema refresh 明确为机器合同：
server 当前 `tools/list` 是 schema 单一事实源；登记作用域由 adapter 决定，可位于每次
`tools/list`、transport connection、adapter/plugin instance、Host process 或 session。
`fresh_conversation_proves_fresh_schema=false`；只有 session 级登记或每 session 重新拉取
`tools/list` 时，新会话才足够。refresh trigger 闭集为 `TOOLS_LIST_CHANGED_NOTIFICATION`、
`MCP_TRANSPORT_RECONNECT`、`CLIENT_ADAPTER_RELOAD` 与 `CLIENT_HOST_PROCESS_RELOAD`，验收
必须比较 client-visible schema 与 server 当前 `tools/list`。

`reload.reasons` 同时覆盖启动后 secret 注入、transport 配置变化和无 live refresh 的
server schema 变化。`schema_refresh_decision` 确定性映射为：双方 current 或已收到
`tools/list_changed` 时 `RELOAD_NOT_REQUIRED`；可 reconnect 时
`MCP_TRANSPORT_RECONNECT`；process registry stale 时 `CLIENT_HOST_PROCESS_RELOAD`；静态
descriptor 时 `REGENERATE_OR_REFRESH_CLIENT_DESCRIPTOR`；server raw schema stale 时
`SERVER_SCHEMA_REPAIR`。client reload 是 Owner action；server raw schema 正确时，不要求
Gateway restart 或 credential change。

Descriptor 仍是 `DOCUMENTED_DESCRIPTOR_NOT_CODE_REGISTRY`，在既有字段后增加
`tool_schema_registration_scope`、`tool_schema_refresh_events`、
`fresh_session_refreshes_tool_schema` 与 `server_schema_change_reload_semantics`。DeepSeek
Harness 示例只记录通用、已证明的 process/plugin 登记作用域与 notification/reconnect
refresh 语义，不包含 PID、版本、绝对路径或当前用户信息，也不代表所有 client 行为。

显式选择 `FULL` 时，为保持既有 32768-char MCP wire hard bound，保留兼容 onboarding 内容并返回
reload reasons、核心 schema 判据及 `detail_section: ONBOARDING` 指针；完整 lifecycle、
descriptor 与决策表位于同一权威工具的 `ONBOARDING` section，不形成第二份合同。
`FULL` 的正式 runtime hard bound 是实际 MCP `CallToolResult` wire 不超过 32768 字符；
24576 不是 `FULL` 的正式合同限制。`INDEX`、`RECEIPT_FIRST`、`GIT` 等 focused section
继续保留各自的产品预算，不能由 `FULL` 的 hard bound 替代。

1. 工程摩擦使用 `emh_submit_engineering_receipt`；
2. Receipt request 的 required/optional/forbidden 字段是什么；
3. Candidate action 的精确 wire name 与 request closed set 是什么；
4. 普通 Receipt 如何从 `READY_FOR_REVIEW` 经 `EMH_MACHINE_CONTRACT` 晋升，以及 `MANUAL/high-impact` 何时停在 human boundary；
5. 工具可见性、Agent 自报或测试通过都不等于 Canonical effect；
6. fresh conversation 为什么不证明 fresh schema，以及 schema drift 对应哪一种 refresh action。

任一答案仍依赖聊天人工解释时，本 Front Door 验收失败。

## 9. Goal Repair Record

以下是本 Goal 的 non-Canonical implementation evidence，不冒充已批准的 EMH
Incident、Decision 或 Human Ruling：

```yaml
incident:
  id: EMH_WRITE_FRONTDOOR_CONTRACT_DISCOVERY_FRICTION
  observed: MCP-only caller could see emh_memory_work but not its action/request contract
  cause: CAPABILITY_EXISTS_CONTRACT_HIDDEN
  repair: TOOLS_LIST_VISIBLE_READ_ONLY_WRITE_CONTRACT

decision:
  id: EMH_EXTERNAL_TOOL_CONTRACT_VISIBILITY_POLICY
  rule: >
    Every core AI-callable capability must expose a Front Door Contract and must not
    depend on source-code guessing.

canonical_effect: NONE
```

若未来获得 Receipt submission 授权，这两项只能经
`emh_submit_engineering_receipt → Candidate → machine contract / policy` 进入受控流程；本文和
`emh_write_contract` 的 repair record 本身不产生 Candidate、approve 或 Canonical write。

## 10. Section Selector 与 Cross-AI Closeout

`emh_write_contract(section=...)` 提供闭集 section：`FULL`、`INDEX`、`ONBOARDING`、
`RECEIPT_FIRST`、`RECEIPT_PRODUCER`、`GIT`、`CANDIDATE`、`RELATION`、`SECURITY`。
无参数等价于 `INDEX`，完整权威合同的既有键不删除；未知 section 返回 `REJECTED /
UNKNOWN_WRITE_CONTRACT_SECTION`，不得模糊猜测。每个 section 都返回 contract version、
selected section、`authoritative: true`、available sections 与 result。该入口是
`CONTEXT_FREE_PUBLIC_READ`，access identity 不是 Receipt executor 或 policy principal。

Cross-AI continuity challenge 是 non-secret；生成端必须使用 system-grade CSPRNG，最小
熵 128 bits。合同不规定 Web Crypto、Python `secrets`、Windows CNG 或其他 runtime API，
也不要求 EMH 提供 RNG API。

若 approved Receipt/Candidate 之后才发现 meaningful friction，必须在 Final Acceptance
closeout Receipt 中合并，或另交 `ENGINEERING_USAGE_FRICTION` Receipt。禁止修改已批准
Receipt、修改已批准 Candidate claim、静默遗漏或只留在聊天。机器合同以
`late_discovered_friction.consolidation_required=true`、历史 mutation forbidden 与两条
allowed route 暴露同一规则。
