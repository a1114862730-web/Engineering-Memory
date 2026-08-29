# EMH_EXECUTOR_FRONTDOOR_V1

执行 AI 在施工、只读复核、设计或失败任务结束时，必须交回足够形成 [`ENGINEERING_FACT_RECEIPT_V1`](contracts/ENGINEERING_FACT_RECEIPT_V1.md) 的工程事实；只有具备 EMH 接入且获得本轮提交授权的执行体才按本入口提交。完整协议见 [`EMH_SUBMISSION_PROTOCOL_V1`](contracts/EMH_SUBMISSION_PROTOCOL_V1.md)。

## 你需要做什么

1. 仅提交 `project_id`；不得提交或伪造 `room_id`。
2. 如实区分事实、决策、摩擦、验证、未解决事项与下一步。
3. 只读复核使用 `actor_role=READ_ONLY_REVIEWER`，Git 必须为空。
4. 失败任务使用 `outcome.result=FAILED/BLOCKED`；不要声称完成或 CURRENT closure。
5. 只有在提交时重新取得当前机器 Git HEAD、并要求 Gateway 精确核验时，才填
   `git.after.head`。历史工程事实对应的 commit 放入 `evidence[]`，不得混作当前
   submission guard。
6. 不确定内容进入 `unresolved` / `EVIDENCE_GAP`，禁止猜测统一事实。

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

当前默认链路是 `执行 AI 返回 → 用户 + ChatGPT 审阅 → 提交者读取 live contract → EMH Front Door`，不得描述成自动提交，也不得把 handoff 自报成 Receipt、Candidate 或 Canonical effect。

若 Task Card 已携带由机器证据支持的 `extensions.goal_node` parentage，执行 AI 应原样回传，不得自行补造、修改，或根据名称、时间和相邻历史推断 parentage。`EMH_GOAL_NODE_V1` 没有 `phase` 字段；阶段只能留在 Task Card 文本、facts 或 `task_id`，不得扩展为 `goal_node.phase`。

## 标准执行顺序

```text
Produce / edit Receipt
    ↓
Validate Receipt
  (schema + identity + secret preflight)
    ↓
Human / Review Gate
    ↓
Submit Receipt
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
5. 若影响，使用仓库既有的官方 refresh/restart 路径；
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

该情形不自动等于代码施工失败，也不自动创建新 Goal；应留在当前 Goal，刷新官方
Runtime 后重新执行 live acceptance。只有 Runtime 无法启动、官方刷新路径损坏、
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

- `REVIEW_REQUIRED`：回执已通过受控预检，等待人类 review/approve；尚未改变 CURRENT。
- `ACCEPTED`：已存在同一已批准事实，常见于幂等重放。
- `CONFLICT`：baseline、Git 或 identity 冲突；不得静默覆盖。
- `REJECTED`：合同、项目、Room、secret、policy 或受控 prepare 未通过。
- `RETRYABLE_ERROR`：EMH 传输/可用性摩擦；不等于工程任务失败，可重试同一 Receipt。

Raw Material Synthesis 仅保留为 legacy import / recovery / unstructured fallback；正常工程主链不再依赖重解析 Markdown 来猜 CURRENT。
