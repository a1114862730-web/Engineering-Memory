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
| `emh_actor_context` | 查看已认证 Actor 的 identity 状态与当前 Project bindings | 只读；需要有效 Actor credential，不要求 Project membership |
| `emh_bootstrap` | 通过 project context、`CURRENT_CONTEXT` recall 与 projection inspection 恢复工程项目上下文 | 只读、幂等；要求显式 `project_id`，任何不一致均 fail-closed |
| `emh_project_context` | 加载当前项目的 GLOBAL + ACTIVE Room 上下文与 CLOSED catalog | 只读 |
| `emh_recall` | 按项目作用域执行确定性 Recall | 只读；intent 使用现有闭集 |
| `emh_inspect` | 查看经脱敏的 Candidate、Relation、authority、audit、failure、projection 或 policy | 只读 |
| `emh_health` | 读取 Canonical、projection、FTS、read model 与受控工作流健康状态 | 只读 |
| `emh_explain` | 执行有界 WHY 遍历，如实报告证据链 gap | 只读；不推断缺失因果 |
| `emh_memory_work` | 通过现有受控 WriteLoop 处理 Memory Candidate | 含写 action；必须受 policy、review 与本文闭集约束 |
| `emh_submit_engineering_receipt` | 通过共享 Receipt Gateway 提交 `EMH_ENGINEERING_FACT_RECEIPT_V1` | 非只读、幂等；普通机器合同完整记录经既有 WriteLoop/Pipeline 晋升，MANUAL/不完整证据停审 |
| `emh_relation_work` | 对显式 Canonical Relation 执行现有受控 prepare/commit 工作流 | high-impact commit 只消费本地 CLI 签发的现有 operation-bound confirmation；Agent 自报无效 |

## 3.1 通用 Actor 准入与本地认证

MCP transport 不再永久等同于 `WEB_CHATGPT`。本地 owner 先在现有 CLI 控制面注册稳定 Actor；注册不要求 Project、Room、任务、Goal 或 workspace：

```text
emh actor register CLAUDE_LOCAL
emh actor list
emh actor show CLAUDE_LOCAL
emh actor disable CLAUDE_LOCAL
emh actor enable CLAUDE_LOCAL
```

首次 `register` 返回一次 opaque local credential。EMH 运行态只持久化 salted verifier，不持久化 credential 明文；credential 不得进入 Git、Receipt、Candidate、Canonical、Gateway audit 或日志。若 credential 丢失，本协议不授权从 verifier 恢复明文，也不授权 caller 自报 `{"actor":"CLAUDE_LOCAL"}` 代替认证。

MCP client 对 `127.0.0.1:8790/mcp` 的请求使用：

```text
Authorization: Bearer <local-actor-credential>
```

服务端执行 `credential → registered enabled actor_id`。缺失、未知或 disabled credential 分别 fail closed；Actor name、client name、model name及 Receipt 的 `actor` 字段均不是 transport authentication。

### 3.1.1 M1/M2 Transport Auth 薄适配能力（未激活）

代码装配面定义三个闭集 mode：`LEGACY_FIXED`、`DUAL`、`OAUTH_ONLY`。生产默认与当前 Resident 均保持 `LEGACY_FIXED`；本阶段没有 production external verifier、没有真实 Authorization Server 配置，也没有启用 `DUAL` / `OAUTH_ONLY`。后二者缺少显式 verifier、HTTPS issuer、resource 或 required scope 时必须在装配阶段 fail closed。

`DUAL` 只用于离线测试与后续受控迁移：无 transport profile 标记的现有 compatibility request 只进入既有 Actor opaque verifier；显式 `REMOTE_OAUTH` request 只进入 injected external verifier，不做 token 字符串形状猜测，也不在两个 verifier 之间 fall through。`OAUTH_ONLY` 将所有 Bearer 交给 external verifier，legacy opaque material 不得进入 Actor verifier。当前 Tunnel 不发送新的 profile 标记，也未改变参数。

SDK auth path 复用 MCP SDK 1.26.0 的 Bearer middleware、protected-resource metadata、`WWW-Authenticate`、required-scope enforcement 与 request context。EMH 的薄 adapter 只把 injected external verifier 已验证的 principal 放入 SDK `AccessToken` 子类；`client_id` 保持真实 client/azp，`actor_id` 不塞入 `client_id`。tool handler 通过 SDK `get_access_token()` 读取请求级 carrier，不再次解析 Authorization header。production external validation backend 仍为 `NOT_IMPLEMENTED`，deterministic verifier 只允许从测试依赖注入。

External principal 的显式绑定由本地 Owner CLI 管理：

```text
emh transport-principal list
emh transport-principal inspect <binding_id>
emh transport-principal bind --profile-id REMOTE_OAUTH --issuer <https issuer> --subject <subject> --client-id <client/azp> --actor-id <existing actor>
emh transport-principal disable <binding_id>
emh transport-principal enable <binding_id>
emh transport-principal unbind <binding_id>
```

运行时文件 `console/run/transport-principal-bindings.json` 只保存 exact `(profile, normalized issuer, subject, client/azp) → existing actor_id`、binding status 与时间戳；它不是 Canonical、Memory、credential store 或 Project membership source。bind 不创建 Actor、不启用 Actor、不创建 Project membership；resolve 每请求重新检查 binding status 与现有 Actor Registry。credential、token、refresh material、jti、signature、client secret、Project、Receipt role 与 Canonical authority 禁止进入该 store。

## 3.2 Actor 与现有 Project 的最小 Binding

Actor 可以保持零 Project，也可以加入多个 Project；一个 Project 可以保持零 Actor，也可以绑定多个 Actor。Owner 只对现有 Project 维护 membership：

```text
emh project bind-actor CLAUDE_LOCAL project:engineering-memory
emh project list-actors project:engineering-memory
emh project unbind-actor CLAUDE_LOCAL project:engineering-memory
```

Binding 只表达 `actor_id ↔ project_id`，不表达 owner/editor/viewer、任务岗位、永久 authority、Room membership 或 Session。`unbind` 只移除当前 membership，不修改历史 Receipt、Candidate、Provenance 或 Canonical，也不删除 Actor 或 Project。

Project-scoped Bootstrap、Recall、Context、Candidate inspection、Relation 与所有写调用至少要求：

```text
registered enabled Actor
+ resolved Project
+ valid Actor-to-Project binding
+ existing system-resolved Room
+ existing Receipt/Candidate policy gates
```

`ACTOR_NOT_REGISTERED`、`ACTOR_DISABLED`、`ACTOR_NOT_BOUND`、`AMBIGUOUS`、`NOT_FOUND` 或 resolution conflict 均不得进入写路径。未绑定但已认证的 Actor仍可使用 `emh_actor_context` 和 `emh_project_discover`；`emh_write_contract` 保持 context-free、read-only，便于发现 onboarding 要求。

## 3.3 Project Resolution 闭集

通用 MCP client 使用同一 Project Registry、Project Discovery 与 Canonical Room resolver。确定性优先级为：

1. explicit `project_id`；
2. exact / longest workspace mapping；
3. registered project root；
4. unique query alias；
5. natural-language candidate discovery（只返回候选，不作 best guess）。

若同时提供的 explicit Project 与 workspace/query 事实冲突，返回 resolution conflict；低优先级信息不得覆盖高优先级。最终只允许 `RESOLVED` 进入 project-scoped 操作；`AMBIGUOUS` 与 `NOT_FOUND` 均禁止写。Caller 始终不提供 `room_id`，Project → exactly one ACTIVE/default-detail Project Room 继续由既有 Canonical resolver 完成。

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

MCP transport Actor 与 Receipt executor provenance 严格分离：

```text
Authorization credential → transport_actor
Receipt actor + actor_role → executor provenance
```

两者可以相同，也可以不同。Transport authentication 不改写 Receipt executor；Receipt executor 字段也不能认证 MCP caller。响应与 Gateway audit 单独保留 transport Actor，既有 Agent Report / Provenance 路径继续保留 Receipt executor；credential material 两边都不记录。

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

## 11. Generic AI Onboarding Lifecycle

本协议面向标准 MCP client，而不是为每家 AI 建一套 Core adapter。ChatGPT、Claude Code、Cursor、Cline、DeepSeek、K3、Codex 与未来 MCP client 共用以下生命周期：

```text
EMH_LOCATE
→ SELF_DISCOVER
→ CAPABILITY_CHECK
→ ACTOR_RESOLVE_OR_REGISTER
→ PROJECT_DISCOVER
→ PROJECT_BINDING
→ TRANSPORT_CONFIG
→ SECRET_INJECTION_BOUNDARY
→ RELOAD_IF_REQUIRED
→ AUTH_PROBE
→ BOOTSTRAP
→ WRITE_CONTRACT
→ REAL_ACCEPTANCE
→ READY
```

### 11.1 EMH_LOCATE 与 Project 分离

`EMH_LOCATE` 是第 0 步。当前 deployment adapter 在 Gateway resident 启动时，把当前实际 endpoint、protocol 与 CLI entry 发布到标准 user-config 语义下的 `EMH_DISCOVERY_LOCATOR_V1`；`emh discover` 读取同一闭集 locator 并输出 JSON。Locator 的固定语义是“标准用户配置目录中的 EMH 门牌号”，不是某个 Windows 用户路径、仓库路径、端口或 Scheduled Task 名。

Client Adapter 按跨平台 user-config 约定解析门牌号：显式 `EMH_DISCOVERY_LOCATOR` override（受控测试/部署）优先，其次为 `$XDG_CONFIG_HOME/emh/locator.json`、`$LOCALAPPDATA/emh/locator.json`、`$APPDATA/emh/locator.json`，最后为 `<USER_HOME>/.config/emh/locator.json`。这些是 adapter 解析规则；协议不把任一当前机器展开后的绝对路径写死。

Locator 不要求 repo path、project path 或 `project_id`，不包含 Project membership、业务内容、credential、verifier、token、Canonical 或 Candidate payload。endpoint 与 CLI entry 是当前 deployment fact，不是跨平台协议常量。定位成功后，Project 获取必须继续调用现有 `emh_project_discover` / Project Registry；禁止把 Project 清单塞入 locator，也禁止全盘扫描 Git 仓库猜 Project。

### 11.2 责任边界

- AI：执行 `EMH_LOCATE`、self-discovery、capability check、`PROJECT_DISCOVER`、transport config、`AUTH_PROBE`、Bootstrap、Write Contract 与 real acceptance。
- Owner：授权 Actor registration 与 Project binding；通过可信边界注入 secret；必要时批准 client reload。
- EMH：发布稳定、机器可读、零 secret 的 discovery facts；执行 identity authentication、membership enforcement、Project resolution、diagnostic、Bootstrap/Recall/Receipt Front Door。
- Client Adapter：知道如何读取 machine-level locator，并声明 MCP capability、用户配置层、secret carrier、reload semantics 与 tool namespace。

不得为此新建 onboarding state machine、daemon/service、diagnostic service、client registry 或第二套 installation registry。

### 11.3 强制 AUTH_PROBE

`tools/list success != authenticated`，`tool visibility != onboarding success`。任何 MCP AI 在 Bootstrap 前必须调用 `emh_actor_context`，并同时验证：

```yaml
result.actor.registered: true
result.actor.onboarding_status: ENABLED
result.actor.actor_id: <expected actor>
authentication: valid
```

任一条件失败均禁止 Bootstrap 后的真实写入。`emh_actor_context` 不要求 Project membership；Project-scoped Bootstrap 仍会独立执行 membership gate。

### 11.4 Diagnostic Contract

| 状态 | 责任/动作 |
| --- | --- |
| `MCP_UNREACHABLE` | Client Adapter 检查 locator 返回的 endpoint 与 runtime |
| `ACTOR_CREDENTIAL_REQUIRED` | Owner 通过可信 carrier 注入 secret |
| `ACTOR_CREDENTIAL_INVALID` | 检查 carrier；必要时 `actor rotate-credential` 并按 client hint reload |
| `ACTOR_DISABLED` | Owner 执行 `actor enable` |
| `ACTOR_NOT_BOUND` | 现有码，合同含义等同 `ACTOR_NOT_MEMBER`；Owner bind Actor to Project |
| `PROJECT_NOT_FOUND` | 执行 project discovery；若确实不存在，由 Owner 注册 Project |
| `SECRET_BLOCKED` | 读取零原文 `diagnostic.field_path` 与 `diagnostic.rule_id`，先 sanitize 再提交 |

`SECRET_BLOCKED` 响应禁止包含命中原文、matched substring、credential/token、regex capture、secret value 或 path 原文值。它只指出安全结构位置与稳定规则标识。

#### 11.4.1 Fastpath Health Diagnostics

启用当前磁盘实现的 Gateway generation 在 `emh_health.result.mcp_runtime.fastpath`
返回 `EMH_FASTPATH_DIAGNOSTICS_V1`。该对象是 bounded、sanitized、generation-bound
的诊断快照：`diagnostic_only=true`、`canonical_fact=false`，不能作为 Canonical
事实或跨 restart 的累计账本。Gateway restart 会建立新的 `runtime_generation` 并把
generation-local 计数归零；历史 Gateway 日志与当前 generation state 是不同证据面。

只在 MCP request 完成后发布其 sanitized summary。当前 `emh_health` 请求不会进入它
自己返回的 `last_completed_request`；下一次 request 才能观察到前一次完成结果。
`completed_request_count` 以已完成 MCP request 为单位，`opens`、`path_counts`、
`fail_closed_count`、`unknown_path_count` 与 `fallback` 以这些请求内发生的 Canonical
open attempts 累计。`timing.restore_ms`、`chain_scan_ms`、`tail_ms` 先在每个 request
内对所有 open measurements 求和，再在当前 generation 内累计；任一次所需测量缺失、
非有限或无效后，对应 generation timing 保持 `null`。这里的 `null` 表示
`NOT_OBSERVED_OR_NOT_APPLICABLE`，不能解释为零耗时。`checkpoint_id` 与
`canonical_revision` 表示最后完成 request 的 final open identity，二者不完整时均为
`null`。

以下 first-health-sample 示例与实现 result shape 逐键校验：

<!-- FASTPATH_HEALTH_RESULT_EXAMPLE_START -->
```json
{
  "schema_version": "EMH_FASTPATH_DIAGNOSTICS_V1",
  "runtime_generation": "MCP-RUNTIME-example",
  "configured_enabled": true,
  "observation_status": "NO_COMPLETED_REQUESTS",
  "completed_request_count": 0,
  "opens": 0,
  "path_counts": {"DIRECT_RESTORE": 0, "RESTORE_PLUS_TAIL": 0, "FULL_REPLAY": 0},
  "fail_closed_count": 0,
  "unknown_path_count": 0,
  "fallback": {"count": 0, "reasons": {}},
  "timing": {"restore_ms": null, "chain_scan_ms": null, "tail_ms": null},
  "checkpoint_id": null,
  "canonical_revision": null,
  "last_completed_request": null,
  "diagnostic_only": true,
  "canonical_fact": false,
  "generation_bound": true,
  "bounded": true,
  "sanitized": true,
  "path_and_fallback_count_unit": "CANONICAL_OPEN_ATTEMPTS",
  "timing_semantics": "SUM_COMPLETED_REQUEST_OPEN_MEASUREMENTS",
  "identity_semantics": "LAST_COMPLETED_REQUEST_FINAL_OPEN",
  "current_health_request_not_included_until_completed": true
}
```
<!-- FASTPATH_HEALTH_RESULT_EXAMPLE_END -->

### 11.5 Secret Carrier、Tool Schema 与 Reload

`LOCAL_ENV_CARRIER` 适用于 local/self-hosted AI：config 只保存 env reference，Owner 注入 secret，AI 不读取值；若进程已启动，Client Adapter 可返回 `RELOAD_REQUIRED`。

`HOST_UI_SECRET` 适用于 hosted AI / Host connector：Owner 通过可信 Host UI 或 connector secret mechanism 输入；EMH wire protocol 仍为 Authorization Bearer；credential 不得进入 prompt、config report 或 Git。本协议只定义该合同，不实现 ChatGPT Host UI 或 hosted secret adapter。

Reload 闭集只有 `RELOAD_NOT_REQUIRED` 与 `RELOAD_REQUIRED`。适用原因包括：secret 在 client 启动后注入、transport 配置变化，以及 server tool schema 变化但 client 未发生 live schema refresh。具体操作 hint 由 Client Adapter 给出；EMH 不硬编码 DeepSeek、K3、Cursor、Claude 或其他 client 的 restart 命令。

**Fresh conversation != fresh MCP schema。** 当前 schema 的权威来源是 server 当前 `tools/list`，但 tool definition 可能由 client adapter 登记在每次 `tools/list`、transport connection、adapter/plugin instance、Host process 或 session 等不同作用域。新 conversation 只有在登记作用域就是 session，或 adapter 每个 session 都重新请求 `tools/list` 时，才足以刷新 schema；若登记在 adapter/plugin instance 或 Host process，且没有收到 `tools/list_changed` 或发生 transport reconnect，新 conversation 不是充分证据。

AI 必须检查自身实际可见 schema，并与 server 当前 `tools/list` 比较；不一致时不得依据任务卡猜未声明参数，必须 fail closed，返回 `CLIENT_SCHEMA_REFRESH_REQUIRED` 和所需 refresh class。Owner 执行 adapter/Host reload 与 secret 注入边界；当 server raw schema 已证明正确时，client schema stale 不要求重启 Gateway，也不要求变更 credential。EMH 发布当前 `tools/list` 和机器可读 lifecycle 合同，但不声称新 conversation 必然刷新工具。

机器合同的确定性决策为：server/client 都 current 或已收到 `tools/list_changed` 时 `RELOAD_NOT_REQUIRED`；可 reconnect 时 `MCP_TRANSPORT_RECONNECT`；stale process registry 时 `CLIENT_HOST_PROCESS_RELOAD`；静态 descriptor 时 `REGENERATE_OR_REFRESH_CLIENT_DESCRIPTOR`；server raw schema 本身 stale 时 `SERVER_SCHEMA_REPAIR`。最终验收必须比较 client-visible schema 与当前 server `tools/list`，不能以“已新建聊天”替代。

为保持既有 MCP wire bound，显式选择 `FULL` 时返回兼容 onboarding 内容、reload reasons、核心 schema 判据和 `detail_section: ONBOARDING` 指针；`FULL` 是显式选择的完整合同 section，不是无参数默认值。无参数发现入口继续为 `INDEX`。完整 registration scopes、refresh triggers、职责、descriptor 示例与决策表由同一工具的权威 `ONBOARDING` section 返回。这是现有 section selector 的有界表达，不是第二份合同。

### 11.6 Client Adapter Descriptor

Descriptor 仅为文档形态，不是 code registry/schema。最小字段为：

```yaml
client:
emh_discovery_method:
mcp_transport:
config_layer:
secret_carrier:
reload_semantics:
tool_namespace:
self_discovery_hint:
tool_schema_registration_scope:
tool_schema_refresh_events:
fresh_session_refreshes_tool_schema:
server_schema_change_reload_semantics:
```

DeepSeek Harness 首个真实样例：

```yaml
client: DeepSeek Harness
emh_discovery_method: STANDARD_USER_CONFIG_EMH_LOCATOR
mcp_transport: streamable-http
config_layer: user-owned Cordis patch
secret_carrier: LOCAL_ENV_CARRIER
reload_semantics: RELOAD_REQUIRED when env injected after process start or server schema changes without a live refresh event
tool_namespace: mcp__<serverName>__<tool>
self_discovery_hint: read the standard per-user EMH locator
tool_schema_registration_scope: HOST_PROCESS_OR_PLUGIN_INSTANCE
tool_schema_refresh_events:
  - TOOLS_LIST_CHANGED_NOTIFICATION
  - MCP_TRANSPORT_RECONNECT
fresh_session_refreshes_tool_schema: false
server_schema_change_reload_semantics: RELOAD_REQUIRED_WHEN_NO_LIST_CHANGED_OR_RECONNECT_OCCURRED
```

不得在 descriptor 中硬编码当前用户或仓库的绝对路径。

### 11.7 Receipt Producer Preflight 与 Owner UX

Receipt producer 必须在提交前主动 sanitize。机器本地绝对路径不得直接进入 Receipt/Canonical；应改写为 `$CLIENT_HOME/config.yml`、`<USER_HOME>/.client/config.yml` 或 `<PROJECT_ROOT>/relative/path`。`SECRET_BLOCKED` 是 fail-closed gate，不是靠试错发现内容禁令的策略；本包不改变 frozen sensitivity matcher 的跨平台策略。

Owner credential UX 只复用现有动作：

```text
ISSUE           → actor register
ROTATE / RENEW  → actor rotate-credential
REVOKE ACCESS   → actor disable
RESTORE ACCESS  → actor enable
```

普通用户无需理解 salt、verifier、SHA-256 或 registry internal schema；本包不新增 `renew` / `revoke` alias。

不同客户端的配置文件位置、UI 或 header 语法属于部署 adapter；Actor Registry、Binding、Project Resolution、Room Resolution、Receipt Gateway、WriteLoop 与 Canonical Pipeline保持同一 Core。本阶段具备未激活、无真实 backend 的 M1/M2 Resource Server assembly 与 principal binding 代码能力；不声明 production OAuth、Linux systemd、macOS launchd、跨平台 installer、RBAC、persistent Session 或 SaaS 已完成。

ChatGPT compatibility 由 `WEB_CHATGPT` 作为普通 registered Actor + local credential + Project binding 保留；它不再是 MCP 协议本身的身份。现有 CLI Receipt path 不使用 MCP credential，但继续在共享 Receipt Gateway 校验 executor Actor registration 并复用同一 Project → Room → WriteLoop → Canonical 主路。

## 12. Exact Lookup、Section Discovery 与身份标签

不知道 Receipt ID 时，先用 `emh_recall(intent="EVIDENCE", query=<主题词>)`
发现证据；若完整自然语言没有直接 FTS 命中，可只保留用户提供的主题词再查一次，
例如 `Fastpath`。从返回 claim 的 `task_id=` / `goal_id=`，或 CURRENT_CONTEXT
摘要的 `receipt_identity` 获取稳定身份，再调用 exact Task lookup 或
`emh_inspect(kind="goal_evidence", identifier=<原始 Goal ID>)`。Task lookup
返回 `AMBIGUOUS` 时沿其明确的 Receipt 候选继续读取，不根据相关度猜唯一结果。
Semantic Recall 用于发现，不保证自然语言“最新”具有 latest authority。
对于满足现有 eligibility、scope 与 budget gates 的直接 `user_query` evidence，Recall
的 query lane reservation 按可容纳的 user-query 需求计算；较弱的 project alias 或
background candidate 的更小需求不能机械压低该 reservation。该保证不承诺任意自然
语言 query 必然命中，也不选择 latest authority。需要 deterministic latest/recovery
时，必须沿 Receipt、Task、Goal identity 与 Current Context/Mainline Navigation 做 exact
navigation。

`locator="receipt:EFR-..."` 和含 `#/...` 的 locator 是 provenance 引用，
不是 exact_lookup 输入语法。复制结果时优先使用并列的 `receipt_id`、
`candidate_id`、`goal_id` 或 `task_id` 原始字段。`MEM-...` 等 Canonical entity
ID 也不是此入口的 Receipt identity；应沿该证据已有的 Task/Goal 身份继续恢复。
例如 `identifier="EFR-..."` 可查 Receipt，`identifier="receipt:EFR-..."`
会按原样 Task ID 查找并可能返回 `NOT_FOUND`；本说明不扩展 parser grammar。

已知稳定 identity 使用现有 `emh_inspect(kind="exact_lookup", identifier="...")`：
`EFR-` 机械解析为 Receipt、`CAND-` 为 Candidate、`GOAL-` 为 Goal，其余只做
exact `task_id` 比对。禁止 fuzzy、substring、embedding 与 FTS fallback；多份 exact
Task/Receipt binding 返回 `AMBIGUOUS`，不得选择“最新”或“最相关”。短 Goal 在完整表示
可进入最终 MCP wire bound 时保持既有数组 shape；长 Goal 返回 exact identity、
`history_summary`、有界数组前缀及每个数组的 sibling `*_omitted_count`。数组不得改成
`{returned, omitted_count}` 对象。`limit` 是每个 Goal 历史集合的请求上限，最终实际
MCP envelope 可以进一步缩小返回前缀，但必须同步增加 omission count，禁止静默省略。

已确认 `FOUND / GOAL` 只因表示过大而裁剪时，顶层保持 `status=OK`，并返回
`result.bounded=true` 与 `result.reason_code=EXACT_LOOKUP_RESPONSE_BOUNDED`；表示不完整
不等于事实证据缺失。最终 32768 字符硬门由 MCP Server 对实际 `CallToolResult` JSON-RPC
envelope 测量，Orchestrator 的集合预裁剪不构成最终 wire 证明。响应优先保留 exact
identity、Goal locator、history summary、omission counts 与 deep-history guidance。

`exact_lookup` 只提供 exact identity、有界摘要与可继续钻取的 locator。深历史继续使用
`emh_inspect(kind="goal_history", identifier=<exact root_goal_id>)`、
`emh_inspect(kind="goal_evidence", identifier=<exact goal_id>)` 或
`emh_recall(intent="HISTORY", ...)`。`goal_history` 与 `goal_evidence` 的最终 32768 字符
硬门同样由 MCP Server 对实际 `CallToolResult` JSON-RPC envelope 测量；短响应保持原始
shape，超界响应保留 exact Goal locator、确定性数组前缀及 sibling `*_omitted_count`，并以
`result.bounded=true`、`DEEP_HISTORY_RESPONSE_BOUNDED` 明示表示缩减。只有连 identity、
counts 与 locator 都无法在硬门内保留时，才 fail closed 为
`DEEP_HISTORY_RESPONSE_BOUND_EXCEEDED` / `EVIDENCE_GAP`；此时 identity 使用有界 locator
或稳定 SHA-256，非核心 residual metadata 只保留有界值或以 sibling `*_omitted=true` 与
`*_sha256` 明示省略，最终 fallback 本身仍须满足实际 wire hard bound，禁止静默截断。
非 Goal 的 Receipt、Candidate、Task、`NOT_FOUND` 与 `AMBIGUOUS` fail-closed 语义不变。

`emh_inspect.kind` 与 `emh_write_contract.section` 都是 tools schema 中的 closed enum。
Write Contract section 为 `FULL | INDEX | ONBOARDING | RECEIPT_FIRST |
RECEIPT_PRODUCER | GIT | CANDIDATE | RELATION | SECURITY`；省略 section 等价于
`INDEX`；`FULL` 只在显式选择时返回完整合同。未知值 fail closed 为
`UNKNOWN_WRITE_CONTRACT_SECTION`。该工具是
`CONTEXT_FREE_PUBLIC_READ`，无需认证；其 `UNAUTHENTICATED` access label 不是 Receipt
executor 或 policy principal，也不表示先前认证失效。

`FULL` 的正式 runtime hard bound 是实际 MCP `CallToolResult` wire 不超过 32768 字符；
24576 不是 `FULL` 的正式合同限制，也不得提前把仍处于正式 wire 能力范围内的完整合同
降级为 `WRITE_CONTRACT_RESPONSE_BOUND_EXCEEDED`。其他 focused section 继续使用各自的
产品预算。MCP 全局 32768 字符 hard bound 不变。

Receipt submit 响应分别标注 `authenticated_transport_actor`、`receipt_executor`、
`policy_evaluation_principal` 与 `tool_access_context`。MCP policy principal 等于已认证
transport Actor；Receipt executor 仍来自 Receipt 声明且不被改写。兼容字段 `actor`、
`transport_actor`、`executor_actor` 与 `policy.actor` 保留，credential value 永不返回。

Cross-AI continuity challenge 必须 non-secret，使用运行环境可用的 system-grade CSPRNG，
最小熵 128 bits；合同实现中立，不指定 Web Crypto、Python `secrets`、Windows CNG 或
任何必需 runtime API，也不新增 EMH RNG service。
