# EMH Write Front Door Contract V1

稳定版本：`EMH_WRITE_FRONTDOOR_CONTRACT_V1`。

本文是面向 AI 调用者的人类可读入口。机器可读单一事实源位于
`console/console_runtime/write_frontdoor_contract.py`，并通过只读 MCP 工具
`emh_write_contract()` 原样暴露。调用者只有 EMH tools、没有仓库文件或聊天上下文时，
必须先调用该工具，不得从本文截图、旧会话或测试代码猜 request。

本合同只公开既有能力，不新增权限，不修改 Candidate lifecycle、WriteLoop、Receipt
Gateway、approval policy 或 Canonical transaction。

## 1. 第一条路由规则

工程任务的完成、失败、阻塞或摩擦记录，主入口始终是 Receipt-first：

```text
emh_write_contract
  -> emh_submit_engineering_receipt
  -> Receipt Gateway
  -> Candidate / READY_FOR_REVIEW
  -> human review
  -> trusted digest-bound approval
  -> Canonical commit
  -> readback
```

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
    - lifecycle and human approval boundary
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

返回 `REVIEW_REQUIRED` 只表示形成待 Review Candidate，`canonical_effect` 仍是
`NONE_PENDING_HUMAN_REVIEW`；它不是 approve、CURRENT 更新或 Canonical write。

## 4. Candidate Action Registry

Wire action 使用不带 namespace 的精确字符串：

- 只读：`list`、`inspect`；
- 受控操作：`create`、`revise`、`attach_evidence`、`reject`、`prepare`；
- 人工确认边界：`approve`、`ingest`。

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
human confirmation。

## 5. Lifecycle

Candidate 的既有状态闭集是：

```text
DETECTED
  -> PREPARED (controlled internal transition)
  -> READY_FOR_REVIEW
  -> APPROVED | REJECTED | STALE | FAILED
```

`DRAFT` 和 `CANONICAL` 不是 Candidate status。`READY_FOR_REVIEW` 是 Agent 停止点，
不是批准。`APPROVED` 表示 trusted approval 与 Canonical commit 已完成，实际效果必须
从 `canonical_refs` 和 readback 核验，不能从 Agent self-report 推断。

Revision 或 evidence 变化会使旧 review binding 失效；旧 digest 不得重用。Agent 不得
自行 approve、不得直接写 Canonical，也不得把 Candidate 队列当作第二事实源。

## 6. Security Boundary

固定不变量：

- Agent 是 evidence producer，不是 Canonical Writer；
- Receipt 不是 Durable Canonical Memory；
- 不自动 approve；
- public caller 不能选择 Room；
- public confirm/digest 不是 trusted human confirmation；
- secret/credential 不得进入 Receipt、Candidate payload 或 Canonical；
- contract visibility 不授予 action authority；
- 所有事实类 Canonical commit 继续走既有 IngestionPipeline。

## 7. Fresh-agent Acceptance

一个没有当前聊天、没有仓库文件访问、只有 EMH tools 的新 Agent，必须能够仅从
`tools/list` 与 `emh_write_contract` 回答：

1. 工程摩擦使用 `emh_submit_engineering_receipt`；
2. Receipt request 的 required/optional/forbidden 字段是什么；
3. Candidate action 的精确 wire name 与 request closed set 是什么；
4. `READY_FOR_REVIEW` 后必须停在 human boundary；
5. 工具可见性、Agent 自报或测试通过都不等于 Canonical effect。

任一答案仍依赖聊天人工解释时，本 Front Door 验收失败。

## 8. Goal Repair Record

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
`emh_submit_engineering_receipt → Candidate → human review` 进入受控流程；本文和
`emh_write_contract` 的 repair record 本身不产生 Candidate、approve 或 Canonical write。
