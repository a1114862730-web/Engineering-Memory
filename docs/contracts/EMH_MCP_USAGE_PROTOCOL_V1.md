# EMH MCP Usage Protocol V1

## 1. 文档定位

本文档是面向 Agent 的 EMH 操作协议说明，用于暴露已有 Contract 与受控入口。

> 本文档仅公开已有 runtime contract，不修改权威来源。

本文档不是新的 Contract，不新增 EMH 能力、字段、状态、枚举或写权限。权威定义仍位于：

- `console/console_runtime/orchestrator.py`：工作流 action、逐 action 请求字段闭集与执行路由；
- `console/console_runtime/contracts.py`：Candidate、Recall 与 Context Pack 的现有合同常量；
- [`EMH_BOOTSTRAP_V1`](../EMH_BOOTSTRAP_V1.md)：读启动流程；
- [`EMH_EXECUTOR_FRONTDOOR_V1`](../EMH_EXECUTOR_FRONTDOOR_V1.md)：Executor Receipt 提交入口。

## 2. 先读合同，再执行动作

Agent 不得从聊天意图直接推导工具参数。在调用 EMH 之前，必须先读取与意图对应的入口合同和本协议，然后仅使用合同明示的 action 与字段。

若当前 AI 没有本地 shell、filesystem 或 Git 访问能力，不得自行声称本地 Git、文件、测试或运行时机器事实；这类事实必须来自具有相应本地能力的执行体或可核验机器证据。

禁止：

- 凭经验调用 `emh_memory_work`；
- 猜测字段或传入合同外字段；
- 绕过 Receipt Gateway；
- 直接修改 Canonical。

## 3. 工具清单

| 工具 | 现有用途 | 边界 |
| --- | --- | --- |
| `emh_bootstrap` | 通过 project context、`CURRENT_CONTEXT` recall 与 projection inspection 恢复工程项目上下文 | 只读、幂等；要求显式 `project_id`，任何不一致均 fail-closed |
| `emh_project_context` | 加载当前项目的 GLOBAL + ACTIVE Room 上下文与 CLOSED catalog | 只读 |
| `emh_recall` | 按项目作用域执行确定性 Recall | 只读；intent 使用现有闭集 |
| `emh_inspect` | 查看经脱敏的 Candidate、Relation、authority、audit、failure、projection 或 policy | 只读 |
| `emh_health` | 读取 Canonical、projection、FTS、read model 与受控工作流健康状态 | 只读 |
| `emh_explain` | 执行有界 WHY 遍历，如实报告证据链 gap | 只读；不推断缺失因果 |
| `emh_memory_work` | 通过现有受控 WriteLoop 处理 Memory Candidate | 含写 action；必须受 policy、review 与本文闭集约束 |
| `emh_submit_engineering_receipt` | 通过共享 Receipt Gateway 提交 `EMH_ENGINEERING_FACT_RECEIPT_V1` | 非只读、幂等；普通机器合同完整记录经既有 WriteLoop/Pipeline 晋升，MANUAL/不完整证据停审 |
| `emh_relation_work` | 对显式 Canonical Relation 执行现有受控 prepare/commit 工作流 | high-impact commit 只消费本地 CLI 签发的现有 operation-bound confirmation；Agent 自报无效 |

## 4. Read Flow

用户说“继续 EMH”或“恢复工程状态”时，执行 [`EMH_BOOTSTRAP_V1`](../EMH_BOOTSTRAP_V1.md) 规定的读链：

```text
Bootstrap
  ↓
emh_project_context
  ↓
emh_recall(intent=CURRENT_CONTEXT)
  ↓
emh_inspect(kind=projection)
```

只有 Bootstrap 规定的项目标识、status、`canonical_revision` 与 read model 检查全部通过后，才能输出 `ENGINEERING_CONTEXT_READY`。该结果不授予写权限。

Bootstrap 的 `current_context` 保留 Recall 的 `memories`、`decisions`、
`incidents`、`constraints` 分桶，并增加
`projection: EMH_CURRENT_CONTEXT_PROJECTION_V1`。Projection 仅作 read-time
派生，不是 Canonical、Candidate、Goal Ledger 或新 Memory 类型。其来源优先级
固定为：Canonical Decision > checkpoint-bound Approved Receipt > explicit
Structured Goal State > Receipt-derived state。每个字段必须携带 source locator；
缺失或冲突时返回 `EVIDENCE_GAP`，禁止从当前/历史聊天补全。Handoff Snapshot
保持 `NAVIGATION_ONLY`，不得作为 Projection 事实源。

Receipt 是历史事实，不天然代表当前状态。Projection 对 `next_action` 与
`blockers` 使用 Candidate lifecycle 与 checkpoint binding 做最小当前性判定：
pending Candidate 为 `AVAILABLE`；checkpoint-bound `APPROVED` Candidate 为
`AVAILABLE`；`REJECTED` Candidate 为 `INVALID`；无充分状态证据时为
`EVIDENCE_GAP`。较新的显式后继值按既有优先级/时间选择替代旧值；commit 本身不
supersede 自己携带的动作或 blockers。`INVALID` 保留 exact `value/source` 供追溯，
调用方只能把 `AVAILABLE` 解释为当前动作或当前阻塞。该判定不读取动作文本、聊天、
文件时间或 Handoff Snapshot，也不修改 Receipt/Candidate/Canonical。

## 5. Write Boundary

用户说“保存到 EMH”或“按合同保存”时，先进入 [`EMH_EXECUTOR_FRONTDOOR_V1`](../EMH_EXECUTOR_FRONTDOOR_V1.md) 定义的提交流程。

写入不是：

```text
聊天内容
  ↓
memory.create
```

而是：

```text
Conversation
  ↓
Evidence / Receipt
  ↓
Controlled Workflow
  ↓
Candidate
  ↓
machine contract / policy
  ↓
Canonical（routine）或 human boundary（MANUAL/high-impact）
```

Candidate 不等于 Durable Canonical Memory；普通记录由 `EMH_MACHINE_CONTRACT` 经 digest-bound WriteLoop/Pipeline 晋升，真正 authority-changing/destructive mutation 与 MANUAL 模式继续受人工确认约束。Agent 只产生 evidence，不是 Canonical Writer。

## 6. Receipt-first 原则

`ENGINEERING_FACT_RECEIPT_V1` 优先于裸 Candidate 操作。正常工程任务应通过 Executor Front Door 将 Receipt 提交到 MCP 与 CLI 共用的 Receipt Gateway；Receipt 只提交 `project_id`，Room 由 Canonical 唯一解析。Receipt 先形成并 prepare Candidate；机器合同完整的 routine record 随后以 `EMH_MACHINE_CONTRACT` 调用既有 digest-bound approve。`DECISION`、`GOAL_CLOSEOUT` 或结果好坏不单独构成 high-impact。

High-impact Relation 的 confirmation 生产入口是本地 CLI：`emh relation confirm-local <operation_id> --review-packet-digest-confirm <digest> --approved-by <local_actor>`。它直接复用 `RelationWork.confirm_local` 的 operation binding、one-shot、默认 15 分钟 TTL 与 append-only confirmation audit；MCP `relation.commit` 只消费它，不能由 `confirm=true` 或 AI 自报签发。

`emh_memory_work(action="create", ...)` 的存在不构成绕过 Receipt-first 主链的授权。只有明示合同、任务授权与 policy 同时允许时，才可进入对应 Candidate action。

## 7. `emh_memory_work` 现有闭集

### 7.1 Action

`console/console_runtime/orchestrator.py` 当前定义以下 action：

- 只读：`inspect`、`list`；
- 受控写：`create`、`revise`、`attach_evidence`、`reject`、`prepare`、`approve`、`ingest`。

`ingest` 在当前 orchestrator 中与 `approve` 进入同一批准路径。这是已有实现事实，不是新 action 或新授权。

### 7.2 逐 action 允许的 request 字段

下表原样暴露 `_CANDIDATE_REQUEST_FIELDS` 的允许键闭集。“允许键”不表示每个键都是必填项，也不表示已获得该 action 的写权限。

| action | request 允许字段 |
| --- | --- |
| `list` | `project_id`, `actor` |
| `inspect` | `project_id`, `candidate_id`, `actor` |
| `create` | `project_id`, `candidate_type`, `claim`, `claim_domain`, `evidence_text`, `report_id`, `source_revision`, `sensitivity_hint`, `confidence`, `source_filename`, `actor` |
| `revise` | `project_id`, `candidate_id`, `claim`, `claim_domain`, `confidence`, `sensitivity_hint`, `actor` |
| `attach_evidence` | `project_id`, `candidate_id`, `evidence_text`, `report_id`, `source_revision`, `sensitivity_hint`, `source_filename`, `attachment_type`, `actor` |
| `reject` | `project_id`, `candidate_id`, `reason`, `actor` |
| `prepare` | `project_id`, `candidate_id`, `actor` |
| `approve` | `project_id`, `candidate_id`, `confirm`, `candidate_digest_confirm`, `review_packet_digest_confirm`, `approval_note`, `actor` |
| `ingest` | `project_id`, `candidate_id`, `confirm`, `candidate_digest_confirm`, `review_packet_digest_confirm`, `approval_note`, `actor` |

### 7.3 Candidate 合同指针

`console/console_runtime/contracts.py` 当前定义：

- `candidate_type`：`DECISION`、`INCIDENT`、`RUNTIME_OBSERVATION`、`TASK_CLOSEOUT`、`EXPLICIT_REMEMBER`；
- `status`：`DETECTED`、`PREPARED`、`READY_FOR_REVIEW`、`APPROVED`、`REJECTED`、`STALE`、`FAILED`；
- Candidate 最小合同字段：`candidate_id`、`candidate_type`、`project_id`、`room_id`、`claim`、`claim_domain`、`evidence`、`created_at`、`candidate_digest`、`status`；
- Candidate evidence 字段：`source_type`、`source_ref`、`source_revision`、`content_hash`、`observation_time`。

这些是已有合同的引用指针；Agent 不得新增、替换或自由生成字段、状态或枚举。

## 8. 闭集错误解释

EMH 对 action 和 request 字段执行闭集校验：

- `UNKNOWN_ACTION`：action 不在当前 workflow action 目录中，或不在 `memory_work` 的已有 action 集合中。
- `INVALID_FIELD`：request 包含对应 action 允许字段集之外的键。

遇到上述错误时，Agent 应重新读取权威合同并校正请求；禁止通过猜测字段、自由生成 action 或绕过 Gateway 来处置。

## 9. 权限不可推导

工具列表、action 列表、请求字段和状态机的公开只解决可发现性，不更改 policy、confirmation、review、digest binding、Canonical transaction 或任务卡授权边界。

## 10. Write Front Door 发现入口

MCP-only Agent 在任何写调用前必须先调用只读 `emh_write_contract()`。该工具不要求
project 或聊天上下文，返回 Receipt-first intent route、完整 Receipt request、
Candidate action/request closed set、真实 lifecycle、Relation 本地确认入口、routine machine-promotion 与人工确认边界。

Human-readable 对应合同是
[`EMH_WRITE_FRONTDOOR_CONTRACT_V1`](EMH_WRITE_FRONTDOOR_CONTRACT_V1.md)。机器可读
单一事实源是 `console/console_runtime/write_frontdoor_contract.py`；orchestrator 的
closed-field validator 与 MCP discovery 共用该 registry，禁止复制出另一套 action 或
request schema。

`tools/list → emh_write_contract → emh_submit_engineering_receipt` 是记录工程结果、失败、
阻塞或摩擦的默认发现链。`emh_memory_work` 只在任务明示 Candidate 操作且 policy 允许时
使用；不得把内部 Candidate 状态暴露成 Agent 必须自行编排的正常提交流程。
