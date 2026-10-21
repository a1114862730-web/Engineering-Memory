# EMH_EXECUTOR_FRONTDOOR_V1

执行 AI 在施工、只读复核、设计或失败任务结束时，必须交回足够形成 [`ENGINEERING_FACT_RECEIPT_V1`](contracts/ENGINEERING_FACT_RECEIPT_V1.md) 的工程事实。普通工程生命周期记账按根 [`AGENTS.md`](../AGENTS.md) 的默认授权，由形成事实的同一执行体通过本入口提交并精确回读；真正 Human HIGH、MANUAL 或明确写入例外继续遵守实时合同。完整协议见 [`EMH_SUBMISSION_PROTOCOL_V1`](contracts/EMH_SUBMISSION_PROTOCOL_V1.md)。

## 你需要做什么

1. 仅提交 `project_id`；不得提交或伪造 `room_id`。
2. 如实区分事实、决策、摩擦、验证、未解决事项与下一步。
3. 只读复核使用 `actor_role=READ_ONLY_REVIEWER`，Git 必须为空。
4. 失败任务使用 `outcome.result=FAILED/BLOCKED`；不要声称完成或 CURRENT closure。
5. 只有在提交时重新取得当前机器 Git HEAD、并要求 Gateway 精确核验时，才填
   `git.after.head`。历史工程事实对应的 commit 放入 `evidence[]`，不得混作当前
   submission guard。
6. 不确定内容进入 `unresolved` / `EVIDENCE_GAP`，禁止猜测统一事实。

### Phase transition 导航状态

当 Receipt 声明阶段迁移并更新当前导航时，`outcome.resulting_state`（或其
`current_context` 对象）必须在同一 Receipt 内同时给出 `current_phase`、
`latest_decision`、`next_action` 与 `blockers`。`blockers` 的非空列表设置当前
阻断，空列表显式清除当前阻断；省略该字段不表示沿用旧 checkpoint 的阻断。

`unresolved` 记录本次工程交账中尚未解决的事项，不自动等同于当前 Goal 的导航
阻断。为兼容已经存在的 phase-transition Receipt，投影只可在同一导航 Receipt
省略 `blockers` 且其顶层 `unresolved` 为非空列表时，将该列表作为有来源标记的
兼容 fallback；否则必须返回 `EVIDENCE_GAP`。任何情况下都不得从更旧 Receipt
继承与新阶段或新 decision 矛盾的 blockers。

## 无 EMH 接入执行体的交账材料

无 EMH 接入不免除工程交账。执行体至少返回以下 handoff facts；它们不是正式 Wire Receipt schema，提交者仍须在提交前读取 live `EMH_WRITE_FRONTDOOR_CONTRACT_V1`，按当前 closed envelope 生成 Receipt：

```yaml
EMH_HANDOFF:
  goal_id:
  task_id:
  result:
  facts:
  decisions:
  meaningful_friction:
  verification:
  unresolved:
  next_actions:
  constraints:
  git_facts_if_applicable:
  observation_facts_if_applicable:
```

若任务以 `HARD_STOP` 结束，`EMH_HANDOFF` 还必须携带以下停止报告字段：

```yaml
EMH_HANDOFF:
  hard_stop:
    failed_operation:
    failure_class:
    evidence:
    why_not_retry:
    why_not_field_repair:
    blocked_remaining_work:
```

这些字段只同步顶层现场处置规则的报告要求，不新增 machine gate、failure class 或 Wire schema。

具备接入时，默认链路是 `执行 → 验证 → 同一执行体读取 live contract → Receipt Gateway → Receipt/Candidate/Canonical 精确回读 → handoff`；普通记账不逐条等待人工确认。无接入或明确审批边界时返回结构化材料，由获授权提交者接续；不得把 handoff 自报成 Receipt、Candidate 或 Canonical effect。

阶段收口须明确 phase 与父 Goal 状态；阶段 `CLOSED` 不等于父 Goal `CLOSED`，不得为仅关闭阶段选择 `GOAL_CLOSEOUT`。Git commit、主分支集成、push、生产激活与各自验收分别声明。型号与 Actor 不构成裁决权，具体权限来自 Owner 与正式合同。

若 Task Card 已携带由机器证据支持的 `extensions.goal_node` parentage，执行 AI 应原样回传，不得自行补造、修改，或根据名称、时间和相邻历史推断 parentage。`EMH_GOAL_NODE_V1` 没有 `phase` 字段；阶段只能留在 Task Card 文本、facts 或 `task_id`，不得扩展为 `goal_node.phase`。

### Continuous friction feedback

每个执行体的最终返回都必须包含 `FRICTION_FEEDBACK`，包括最终结果为 PASS 或本轮没有摩擦时。该段是 Executor evidence/report contract，不是新的 Wire Receipt 字段；正式提交者将其中有意义的条目映射到 Receipt 的 `friction`、`facts`、`verification` 或 `unresolved`，并继续读取 live write contract。

```yaml
FRICTION_FEEDBACK:
  - id:
    layer: preflight | lookup | result_shape | context_payload | git_hygiene | contract | docs | runtime | host_client
    observed: <exact machine fact or direct product-use observation>
    severity: BLOCKER | REAL_FRICTION | PAPER_CUT
    owner: EMH_PRODUCT | ORCHESTRATION_TEMPLATE | HOST_CLIENT_EXTERNAL | EXECUTOR_SELF_ERROR
    disposition: FIXED_IN_SAME_PACKAGE | EXTERNALLY_UNCONTROLLABLE_BUT_DIAGNOSABLE | PROVEN_NOT_PRODUCT_DEFECT
    suggestion: <bounded actionable direction>
```

没有条目时必须返回 `FRICTION_FEEDBACK: []`。执行体必须把自身命令、参数或工具使用错误标为 `EXECUTOR_SELF_ERROR`，不得包装成产品缺陷。反馈不扩大任务授权、不自动触发施工、不代表 Candidate approval 或 Canonical effect，也不得因为最终 PASS 而省略。

## 标准执行顺序

```text
Produce / edit Receipt
    ↓
Validate Receipt
  (schema + identity + secret preflight)
    ↓
Read live write contract
    ↓
Submit through Receipt Gateway
    ↓
Machine contract approval / actual Human HIGH or MANUAL boundary
    ↓
Exact Receipt → Candidate → Canonical readback
```

### Resident Runtime 生效闭环

磁盘代码正确、Git 提交完成或本地测试通过，只能证明磁盘施工结果；它们不能证明
驻留进程已经重新加载代码：`DISK_CODE_PASS != RUNTIME_ACCEPTANCE`。涉及 Resident
Runtime 的施工必须把磁盘验证与运行态验证分别取证。

需要判断是否刷新 Resident Runtime 的改动包括但不限于 MCP server、orchestrator、
MCP tool surface、runtime domain/capability、Resident Python process 会加载的模块、
Runtime configuration，以及 Connector 实际依赖的运行时代码。固定收尾链为：

1. 完成代码施工；
2. 完成磁盘级测试；
3. 确认 Git 与 worktree 状态；
4. 明确判断本轮改动是否影响 Resident Runtime；
5. 若影响且本轮已授权生产刷新，绑定精确制品、身份和范围后使用既有官方 refresh/restart 路径；未授权时记录 `RUNTIME_ACCEPTANCE=NOT_PERFORMED` 及后续所需权限，仍可完成独立的源码交付；
6. refresh 后重新执行 live machine acceptance；
7. 只有磁盘级与运行态级证据均通过，才可声明 `RUNTIME_ACCEPTANCE`，或执行
   runtime-sensitive Goal closeout。

当前 EMH Resident MCP Gateway 的正式 carrier 是仓库 installer 注册的 Windows
Scheduled Task `EMH-MCP-Gateway`，正式 endpoint 为 `127.0.0.1:8790/mcp`。执行体
必须先从现有 installer、task state、listener ownership 与 PID file 重新证明这一
身份，再操作已注册的同一 task；不得凭历史命令或 PID 猜测。若仓库已有正式路径，
禁止临时启动第二套 MCP server、自造后台进程、换端口冒充正式 Runtime、绕过正式
Connector 链，或把临时 Python 进程结果当作 Resident Runtime 结果。

Live acceptance 至少检查 Resident health、真实 `tools/list` 名称与数量，并通过正式
MCP/Connector 执行至少一个只读能力调用；按任务需要使用带显式 `project_id` 的
`emh_health`、`emh_bootstrap`、`emh_project_context` 或 `emh_inspect`。发生 refresh
时，验收调用必须在 refresh 后重新发起，不得复用 refresh 前结果。

### Client Tool Schema 漂移纪律

`fresh conversation != fresh MCP schema`。服务端 tool schema 变化后，执行体必须比较
自身实际可见 schema 与 server 当前 `tools/list`；新建 conversation 不能单独证明 adapter
或 Host process 已刷新工具注册表。发现不一致时固定执行：

```text
schema drift detected
  -> do not guess undeclared parameters
  -> fail closed
  -> return CLIENT_SCHEMA_REFRESH_REQUIRED with the required refresh class
  -> wait for Owner adapter / Host reload when required
  -> recheck fresh client-visible schema against current server tools/list
```

Owner 负责需要的 client adapter / Host reload 与 secret 注入边界。若 server raw
`tools/list` 已机械证明正确，client schema stale 不要求重启 Gateway，也不要求变更
credential。执行体不得把任务卡中的参数提示当作 client schema，或用猜测调用绕过门禁。

```yaml
RUNTIME_ACCEPTANCE:
  requires:
    - disk_tests_pass
    - resident_runtime_refresh_assessed
    - resident_runtime_refreshed_when_required
    - live_runtime_machine_readback_pass
```

`resident_runtime_refresh_assessed=false` 时不得声明 Runtime Acceptance。推荐的最小
执行回报为：

```yaml
RUNTIME_REFRESH:
  required: true|false
  reason: <为什么需要或不需要>
  official_refresh_path_used: <实际路径或 NOT_APPLICABLE>
  live_acceptance: PASS|FAIL|NOT_APPLICABLE
```

当磁盘代码与测试已正确，但 Resident Runtime 尚未刷新、导致 live MCP 仍表现旧行为
时，使用以下现场分类：

```yaml
DISK_CODE_PASS_RUNTIME_STALE:
  classification: FIELD_REPAIR
```

该情形不自动等于代码施工失败，也不自动创建新 Goal；应留在当前 Goal，在生产刷新
已获授权时经正式路径刷新并重新执行 live acceptance。此分类本身不授予生产刷新、
任务 enable 或解除 containment 的权限。只有 Runtime 无法启动、官方刷新路径损坏、
refresh 后 live behavior 仍与 disk code 矛盾、安全边界异常，或出现无法解释的状态
污染时，才升级 failure 分类。

从仓库根执行唯一标准本地验证入口：

```powershell
.\.venv\Scripts\python.exe .\console\emh.py validate-receipt --file <receipt.json>
```

该命令只读取 UTF-8 JSON，依次完成 schema normalization、Receipt identity 与
structured semantic secret preflight。PASS 输出包含 `status`、`receipt_id`、`digest`
与 `secret_preflight`；BLOCK 诊断只包含结构位置、规则编号、类型、长度与 redacted
shape，不输出命中原文、完整命令或 secret 片段。该命令不解析 Project、不调用
Receipt Gateway、不创建 Candidate、不写 Audit/Checkpoint/Canonical。使用
`console/emh.py` 的绝对路径时，也可从非仓库 cwd 调用；Agent 不需要配置
`PYTHONPATH`、直接 import 内部模块或重复运行第二条 secret 检查命令。

机械规则：Do not copy a historical evidence commit into `git.after.head`.
不得为了让 Submission 通过而把未经本次提交机器观测的 HEAD 填入该字段。

## 提交入口

- Primary：MCP `emh_submit_engineering_receipt(receipt)`。
- Secondary：CLI
  `.\.venv\Scripts\python.exe .\console\emh.py submit-receipt --file <receipt.json>`。
- 本轮无 Receipt REST 写接口。

两个载体共用同一内部 Receipt Gateway。执行 AI 不需要理解 Candidate、prepare、WriteLoop、Journal 或 checkpoint 编排。

## 如何处理结果

- `REVIEW_REQUIRED`：`MANUAL`、机器合同不完整或 high-impact 边界停在受控
  review/approve；尚未改变 CURRENT。
- `ACCEPTED`：机器合同完整的 routine record 已由 `EMH_MACHINE_CONTRACT` 通过既有
  WriteLoop/Pipeline 完成 digest-bound 晋升，或同一已批准事实发生幂等重放；必须用
  `canonical_effect`、`canonical_revision` 与 exact readback 区分并核验。
- `CONFLICT`：baseline、Git 或 identity 冲突；不得静默覆盖。
- `REJECTED`：合同、项目、Room、secret、policy 或受控 prepare 未通过。
- `RETRYABLE_ERROR`：EMH 传输/可用性摩擦；不等于工程任务失败，可重试同一 Receipt。

Raw Material Synthesis 仅保留为 legacy import / recovery / unstructured fallback；正常工程主链不再依赖重解析 Markdown 来猜 CURRENT。

## Cross-AI continuity 与 Final Acceptance friction

真实 Cross-AI continuity challenge 使用 non-secret、system-grade CSPRNG，最小熵
128 bits。任务卡保持 implementation-neutral：不强制 Web Crypto、Python `secrets`、
Windows CNG 或任何特定 runtime API，也不请求 EMH RNG API。

若 Task / Executor Receipt 获批后才发现 meaningful friction，Executor 不得修改历史
Receipt 或 approved Candidate claim。必须把它合并进 Final Acceptance closeout Receipt，
或单独提交 `ENGINEERING_USAGE_FRICTION` Receipt；禁止静默遗漏或只保留在聊天。

### Focused observation fields and local validation boundary

`emh_write_contract(section="RECEIPT_FIRST")` exposes the existing
`observation_binding`, shared with FULL. Its required_for types provide
`extensions.observation.observed_at`, `target`, and nullable
`target_revision` before submission. Use the actual observation time and
target; ingestion time does not replace them. This metadata grants no authority.

`validate-receipt` remains schema normalization, identity and secret preflight.
Its PASS does not certify live Actor/Project access, current generation/write
readiness, all Gateway admission conditions, or a durable effect. Existing
Receipt preparation and the authoritative Gateway retain their responsibilities;
this documentation adds no validator or submission path.

### Recovery when the unavailable write surface is the recording target

Ordinary engineering recording remains required. When the failed component is
the recording write surface itself, preserve the original outcome, input/key,
response classification and temporary evidence/EMH_HANDOFF. Only an already
precise, still-valid authorization for that same installation/operation can
allow its bounded repair or formal resume before the unavailable recording
succeeds. Do not require a successful write through the broken surface as a
prerequisite to its authorized recovery.

The recovery scope does not release unrelated downstream engineering. Unknown
control, process, authority or business effects stop their affected branch;
security refusal is not bypassed. No alternative Canonical writer, new
permission/state, changed request identity or automatic replay is introduced.

After actual write-surface and caller-generation admission are restored, the
same executor resolves the original response using the unchanged input/key and
existing read-only confirmation/persistent proof. PROCESSING, timeout, missing
result and UNKNOWN do not prove no effect. A submission requires known effect
classification and its applicable original/precise continuation authority;
ordinary recording itself does not gain a new per-record approval gate.

Record the original failure/PARTIAL and recovery facts without rewriting prior
APPROVED history, then complete actual Receipt/Candidate/Canonical/checkpoint
readback before handoff. Each reviewer records its own deferred ruling. Client
configuration, actual connection, read identity and real write acceptance remain
separate evidence, as specified by the Local STDIO Connector contract.
