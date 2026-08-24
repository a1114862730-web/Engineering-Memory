# GOAL-EMH-CHATGPT-BRAIN-CONNECTION-LANDING-1 验收记录

验收日期：2026-08-22（Asia/Shanghai）

本记录只保存 sanitized 结果、标识符与状态，不保存 tunnel runtime key、Credential Manager blob、profile 值或其他 secret。

## 原始验收结论（2026-08-22 历史快照）

```yaml
EMH_CHATGPT_BRAIN_CONNECTION:
  tunnel: FAIL
  mcp_read: PASS
  bootstrap_protocol: PASS
  fresh_window_e2e: PASS
  canonical_revision_visible: PASS
  memory_migration_ready: FAIL
```

`tunnel=FAIL` 是安全验收结论，不代表当前 tunnel 不可用；fresh ChatGPT 读链已通过。失败原因是当前运行 profile 的 runtime key 存储与 ACL 不满足本刀安全检查。按任务边界，本轮没有查看 key 内容，也没有修改 profile、ACL 或认证结构。

`memory_migration_ready=FAIL` 表示下一阶段不得在当前安全缺口仍未裁决时宣称无条件 ready；不表示本轮实施了或需要实施 Memory Migration。

## Stage-4 当前状态对齐（2026-08-24）

原始 `tunnel=FAIL` 必须保留为 2026-08-22 的时点事实，不能回写成当时 PASS。其后已完成 secret 引用迁移、inline key 清理、ACL 收紧和既有 tunnel 重启；Stage-4 又执行了只读 live verification。当前状态与历史快照分层如下：

```yaml
EMH_CHATGPT_BRAIN_CONNECTION_CURRENT:
  workstream_status: COMPLETE
  tunnel_runtime:
    runtime_state: ready
    process_running: true
    ready: true
    healthy: true
    remote_lookup: PASS
    remote_error: ""
    mcp_target: http://127.0.0.1:8790/mcp
  security_boundary:
    secret_reference: FILE_BACKED
    managed_profile_possible_inline_key_count: 0
    legacy_profile_inline_key_count: 0
    profile_root_codex_sandbox_ace_count: 0
    state_root_codex_sandbox_ace_count: 0
  bootstrap_read:
    project_id: project:engineering-memory
    status: ENGINEERING_CONTEXT_READY
    canonical_revision_visible: PASS
    sqlite_fts_read_model_consistency: PASS
    evidence_gap: LATEST_DECISION_MISSING
  fresh_window_e2e:
    historical_acceptance: PASS
    rerun_in_stage_4: NOT_EXECUTED_BY_DESIGN
  memory_migration:
    status: NOT_EXECUTED_BY_DESIGN
    evidence_intake_allowed: false
  historical_unresolved_status: false
```

`control_plane_poll_health=unknown` 仅表示本次状态命令没有 live admin UI system snapshot；同一命令同时返回 `issues=[]`、`runtime_state=ready`、`ready=true`、`healthy=true`、remote lookup 成功和空 `remote_error`，因此它不构成本工作流的未决失败。Stage-4 没有重跑云端 fresh-window 任务，也不把该未执行项伪造成新的 E2E 证据；既有 fresh-window PASS 作为历史验收保留。

## Bootstrap 协议

- 唯一协议文件：`docs/EMH_BOOTSTRAP_V1.md`。
- 本地 Front Door：`AGENTS.md` 已增加 Bootstrap 指针和 ready gate。
- 固定读链：`emh_project_context → emh_recall(CURRENT_CONTEXT) → emh_inspect(kind=projection)`。
- 成功合同：`ENGINEERING_CONTEXT_READY`；失败合同：`ENGINEERING_CONTEXT_NOT_READY`。
- 权限：read-only；不授予 Candidate approval、Canonical write、Receipt submission 或 Git closeout。
- 本轮实测发现：当前连接省略 `project_id` 时返回 `ProjectResolutionError`；使用正式显式 ID 后 bounded retry 成功。协议已把该分支写为 fail-closed 规则。

## Fresh-window E2E

验收载体是一个新建的 ChatGPT 云端任务，不继承本窗口历史：

```yaml
task_id: 6a888bc6-20f4-83e8-975e-a3cae114404e
task_title: 验收上下文恢复
chatgpt_project: 本地记忆EMH
input_context:
  prior_session_context: FORBIDDEN
  explicit_project_id: project:quant-research-workbench
  canonical_revision_supplied_by_prompt: false
  current_engineering_state_supplied_by_prompt: false
write_tools_allowed: false
```

新任务独立调用三段读链并产生：

```yaml
ENGINEERING_CONTEXT_READY:
  canonical_revision: journal:9b194e8e763d15f1954ead974f7227dfa42f33479ce34241eaf7db886c49eb00
  project:
    project_id: project:quant-research-workbench
    title: Quant Research Workbench
  current_context:
    recorded_goal: GOAL-QT-M2-4-EVENT-INTELLIGENCE-ARCHITECTURE-REPAIR-1
    recorded_status: M2_4_ARCHITECTURE_REPAIR_1_CONSTRUCTION_COMPLETE_AWAITING_DELTA_ARCHITECTURE_RED_TEAM
    evidence_time: 2026-08-10/11
    temporal_only: true
  active_constraints: []
  latest_decision: null
  evidence_gaps:
    - CURRENT_CONTEXT 未召回 canonical constraint entity
    - CURRENT_CONTEXT 未召回 decision entity
    - 路线与 Git 证据是历史 observation，不是当前工作区实时事实
    - 部分材料 freshness_status=UNKNOWN 或 provenance=UNVERIFIED
  warnings: []
```

一致性证据：

```yaml
emh_project_context_status: OK
emh_recall_status: OK
emh_inspect_status: OK
project_id_consistent: true
canonical_revision_consistent: true
sqlite: CURRENT_AT_CHECKPOINT
fts: CURRENT_AT_PROJECTION
read_model: OK
```

证据缺口：ChatGPT 云端任务无法直接读取本地 worktree 中尚未发布的 `docs/EMH_BOOTSTRAP_V1.md`，因此它报告 `docs/EMH_BOOTSTRAP_V1.md_read=false`。本次 E2E 证明“fresh ChatGPT 能通过现有 EMH 读链恢复工程状态”，但不把本地文件可达性伪造为已验证；读链步骤与输出合同由验收提示显式给出。

## 安全检查

### Tunnel runtime key 与 profile

仅检查 metadata、字段名、值形态和 ACL；没有输出任何字段值。

```yaml
active_tunnel_process:
  executable: tools/tunnel-client/v0.0.11/tunnel-client.exe
  profile: emh-managed
  command_line_secret_argument: false
  outbound_established: true
  listener:
    address: 127.0.0.1
    public_or_lan: false
active_profile:
  path: C:/Users/Administrator/AppData/Roaming/tunnel-client/emh-managed.yaml
  runtime_key_field: control_plane.api_key
  runtime_key_value_form: NONEMPTY_LITERAL
  runtime_key_value_viewed_or_output: false
  acl:
    owner: BUILTIN/Administrators
    current_user: FullControl
    system: FullControl
    administrators: FullControl
    codex_sandbox_users: ReadAndExecute
  result: FAIL
legacy_profile:
  path: C:/Users/Administrator/AppData/Roaming/tunnel-client/emh.yaml
  runtime_key_field: api_key
  runtime_key_value_form: NONEMPTY_LITERAL
  runtime_key_value_viewed_or_output: false
  result: FAIL
```

### MCP 当前边界

```yaml
mcp_endpoint:
  address: 127.0.0.1
  port: 8790
  public_or_lan: false
actor:
  actor_id: WEB_CHATGPT
  role: ENGINEERING_ORCHESTRATOR
delegation_mode: CONFIRM_ON_HIGH_IMPACT
direct_journal_mutation: DENIED_BY_EXISTING_BOUNDARY
bootstrap_write_tools_called: false
result: PASS
```

## 未授权处置

本轮未执行以下动作：

- 未读取或打印 runtime key 内容；
- 未修改 tunnel profile、ACL、Credential Manager 或认证结构；
- 未创建 Schema、Conversation Event、Memory Migration、Context Builder 或 `emh_bootstrap` 工具；
- 未修改 Receipt Gateway、Journal、UI 或 EMH 核心；
- 未提交、暂存或推送 Git 变更。

上述原始安全缺口已由后续有界修复与 Stage-4 当前机器检查闭环。该闭环只证明当前连接、profile 引用形态与 ACL 边界达到启用条件；不授权新的 tunnel、认证、MCP、Candidate、Canonical 或 migration 能力。

## Landing closeout

```yaml
GOAL_EMH_CHATGPT_BRAIN_CONNECTION_LANDING_1:
  status: COMPLETE
  original_acceptance_preserved: true
  current_connection_ready: true
  historical_security_gap_resolved: true
  migration_executed: false
  migration_execution_status: NOT_EXECUTED_BY_DESIGN
  unresolved_workstream: false
```
