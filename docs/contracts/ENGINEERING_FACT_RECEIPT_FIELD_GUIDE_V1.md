# Engineering Fact Receipt Field Guide V1

> 本文解释完整 `ENGINEERING_FACT_RECEIPT_V1` 与同工具接受的薄编译输入 `EMH_RECEIPT_PRODUCER_INPUT_V1`；它不新增状态、权限、审批或 Canonical 写入口。

本指南面向需要把任务执行结果交给 Receipt Gateway 的 Agent。最终正式 Receipt 仍是 [`ENGINEERING_FACT_RECEIPT_V1`](ENGINEERING_FACT_RECEIPT_V1.md)；Producer 只把闭集语义输入机械编译为该 Receipt，并通过同一个 `emh_submit_engineering_receipt` 进入既有 Gateway、Candidate、Machine Contract / Review 与 Canonical 主链。Receipt 不是 Canonical，Agent 不是 Canonical Writer。

## 1. TASK_EXECUTION_RECEIPT 映射

```text
任务执行结果
    ↓
ENGINEERING_FACT_RECEIPT_V1
```

| 工程信息 | Receipt 字段 | 填写边界 |
|---|---|---|
| 修改内容 | `facts` | 只写可由 diff、文件或运行结果定位的事实 |
| 决策依据 | `decisions` | 保留依据和被拒绝方案；Agent 判断仍是待复核解释 |
| 遇到问题 | `friction` | 记录失败命令、错误码、冲突和未闭合原因 |
| 验证结果 | `verification` | 区分已执行、失败与未执行，不以测试替代 Git 或 Canonical 事实 |
| 当前状态 | `outcome` | 使用合同已有的 `result` 与 `resulting_state` |
| 下一步 | `next_actions` | 写明 review、修复或人工裁决，不暗示已获权限 |
| 限制 | `constraints` | 保留 allowlist、冻结范围和未授权动作 |
| 证据 | `evidence` | 提供机器输出、locator、digest 或明确 `EVIDENCE_GAP` |

`goal_id` 与 `task_id` 至少一个非空。`project_id` 只标识 Project；不得提交或推断 `room_id`。在完整 Receipt 路径中，`baseline.revision` 不可核实时使用 `null`，不能伪造；在 Producer 路径中，调用方不得提供 `baseline` 或 Git 机器字段。

### Phase transition resulting state

会改变当前导航的阶段迁移 Receipt 必须把以下四个字段放在同一
`outcome.resulting_state`（或同一 `resulting_state.current_context`）中：

```text
current_phase, latest_decision, next_action, blockers
```

`blockers` 非空列表表示设置当前 blockers；`blockers: []` 表示显式清除；省略
`blockers` 不得被解释为静默继承旧 checkpoint 的 blockers。旧格式兼容仅允许投影
使用同一导航 Receipt 的非空顶层 `unresolved` 作为带明确来源的 fallback；同
Receipt 没有该 fallback 时返回 `EVIDENCE_GAP`，不得跨 Receipt 回退。

顶层 `unresolved` 仍是工程未解决事项记录，不是 `blockers` 的通用别名。新的阶段
迁移 Receipt 应显式填写 `resulting_state.blockers`；兼容 fallback 只用于读取既有
Receipt，不是继续省略该字段的 authoring 许可。持久全局约束继续放在
`constraints`，不得伪装为当前 Goal blockers。

### meaningful friction 边界

应记录改变工程路线或设计、暴露产品缺陷、导致 STOP/WARN/FAIL 或额外修复、重复出现且未来有复用价值、造成事实/版本/观察来源误判，或影响最终 closeout 的摩擦。

单次普通 `rg` no-match、无影响的瞬时工具重试、展示性日志噪声，以及未改变工程状态的普通命令摩擦，默认不升格为 meaningful friction。该判断是交账指南，不是新的 machine gate；命令退出码本身也不能替代失败分类或工程判断。

### Executor `FRICTION_FEEDBACK` 映射

Executor 的标准交账报告始终包含 `FRICTION_FEEDBACK`；无条目时显式返回空数组。每项使用以下闭集分类，以便提交者区分产品债务、编排模板缺口、外部 Host/Client 边界和执行体自身错误：

```yaml
FRICTION_FEEDBACK:
  - id:
    layer: preflight | lookup | result_shape | context_payload | git_hygiene | contract | docs | runtime | host_client
    observed:
    severity: BLOCKER | REAL_FRICTION | PAPER_CUT
    owner: EMH_PRODUCT | ORCHESTRATION_TEMPLATE | HOST_CLIENT_EXTERNAL | EXECUTOR_SELF_ERROR
    disposition: FIXED_IN_SAME_PACKAGE | EXTERNALLY_UNCONTROLLABLE_BUT_DIAGNOSABLE | PROVEN_NOT_PRODUCT_DEFECT
    suggestion:
```

`FRICTION_FEEDBACK` 是交账报告段，不是 `EMH_ENGINEERING_FACT_RECEIPT_V1` 的新顶层字段。提交者读取 live contract 后，把有意义的条目映射到 Receipt 的 `friction`，并按需要把机器事实分别放入 `facts`、`verification` 或 `unresolved`；不得复制成第二套互相漂移的 payload。反馈是证据，不自动扩大 allowlist、写权限、产品范围或 authority，也不能冒充施工结论。自身命令、参数或载体错误必须标为 `EXECUTOR_SELF_ERROR`；最终 PASS 不能成为省略反馈的理由。

## 2. Thin Receipt Producer 输入

Producer 与完整 Receipt 共用 `emh_submit_engineering_receipt(receipt=<object>)`，不新增 MCP 工具。Dispatch 只看显式 discriminator：

| 输入 | discriminator | 行为 |
|---|---|---|
| 完整 Receipt | `receipt_version: EMH_ENGINEERING_FACT_RECEIPT_V1` | 原 Gateway 路径不变 |
| Producer input | `producer_input_version: EMH_RECEIPT_PRODUCER_INPUT_V1` | 先编译，再进入同一 Gateway |
| 两者同时存在或两者都缺失 | — | fail closed，不猜测 |

Producer input 是 closed object。必填字段为：

```text
producer_input_version, project_id, goal_id, task_id, executor,
receipt_type, outcome, facts, decisions, friction, verification,
unresolved, next_actions, constraints, evidence, git_evidence_mode
```

可选字段只有 `baseline_starting_state`、`extensions` 与 `working_dir`。`executor` 只允许 `actor` 与 `actor_role`；`actor_role` 继续使用完整 Receipt 的正式枚举。Transport Actor 来自 authenticated MCP context，既不覆盖 `executor`，也不能由 `executor` 自报取得访问权限。

调用方不得提供以下机器字段：

```text
receipt_version, receipt_id, baseline, git, canonical_revision,
candidate_id, checkpoint_id, transport_actor, room_id, canonical_room_id
```

Producer 每次调用都从当前 Project Canonical 读取 fresh revision，并写入 `baseline.revision`。`git_evidence_mode` 只有两个值：

- `NOT_APPLICABLE` → `git.before=null` 且 `git.after=null`；
- `CURRENT_PROJECT_STATE` → 未提供 `working_dir` 时保持原有唯一注册 Git root 行为；提供时先把它解析为 concrete worktree root，再以 Project Registry 绑定的 registered repository identity、相同 Git common-dir 和 live `git worktree list` membership 验证，最后从该 worktree 读取当前 HEAD 和完整 porcelain-v1 到 `git.after`。

`working_dir` 是可选 locator，不是 Project authority，也不授予任意 filesystem path Git 身份。它只可与 `CURRENT_PROJECT_STATE` 一起使用。Producer 先验证并冻结 concrete worktree root；Gateway 在提交时独立重做相同 membership 验证后才比较 HEAD。foreign repository、nested foreign repository、removed/stale/prunable worktree、ambiguous registered repository identity 或 HEAD/path 偷换均 fail closed。Git common-dir 只证明 registered Project repository membership，不取代 Project Registry。

Producer 不读取长报告、不从 prose 推断事实、不改写或删减事实、不实现第二套 secret scanner / baseline guard / Git guard，也不自动重试真实并发冲突。编译结果在本次 Gateway submit 期间不可变。Producer 自身拒绝发生在 Candidate 创建前，返回的安全诊断只包含 `field_path` 与 `rule_id`，`candidate_id=null`、`canonical_effect=NONE`。

示例：

```yaml
producer_input_version: EMH_RECEIPT_PRODUCER_INPUT_V1
project_id: project:engineering-memory
goal_id: GOAL-EXAMPLE
task_id: TASK-EXAMPLE
executor:
  actor: CODEX
  actor_role: CONSTRUCTOR
receipt_type: TASK_COMPLETED
outcome:
  result: PASS
  resulting_state:
    status: EXAMPLE_COMPLETE
facts:
  - fact: Bounded engineering work completed.
decisions: []
friction: []
verification: []
unresolved: []
next_actions: []
constraints:
  - constraint: NO_DIRECT_CANONICAL_WRITE
evidence: []
git_evidence_mode: CURRENT_PROJECT_STATE
working_dir: D:\Engineering-Memory-wt-selected-binding
baseline_starting_state: {}
```

## 3. Git guard 与历史 Git evidence

| 需求 | 应放哪里 |
|---|---|
| Submission 时要求当前仓库 HEAD 必须等于 X | `git.after.head`；它是 `SUBMISSION_TIME_HEAD_GUARD` |
| 历史事实发生于 commit X | `evidence[]`；使用 commit、artifact locator、digest / `source_ref` 表达历史 provenance |
| 设计或历史记录没有当前 Git guard 权威 | 使用现有合法空表达 `git: {before: null, after: null}` |
| 当前 HEAD 是多少 | 只有提交者在提交时重新执行机器探测后才能声明 |

`git.after.head=X` 的精确含义是：未提供 `working_dir` 时，Gateway 必须在提交时从
Project Registry 解析唯一注册的 primary Git 根；提供 `working_dir` 时，Producer
选择并冻结经验证的 registered-project worktree，Gateway 再独立复验同一个 concrete
worktree。`X` 是这个 selected validated worktree 在提交时的 `HEAD`，并且必须满足
`HEAD == X`。caller path 本身没有 authority。旧 commit 即使真实存在，也不能表示
“事实发生时 HEAD 曾是 X”；它若与当前 HEAD 不同，继续放在 `git.after.head` 必须得到
`GIT_HEAD_MISMATCH → CONFLICT`。

历史 commit 进入 `evidence[]` 不会自动成为当前 Git guard，也不授予 Candidate、
Canonical 或 CURRENT 权限。不得为了让 Submission 通过而随手填入当前 HEAD；只有
Receipt producer / actor 本轮实际重新建立该机器事实时才能声明。

## 4. 最小执行顺序

1. 先调用只读 `emh_write_contract`，读取当前 Producer 输入闭集和正式枚举。
2. 从任务卡取得 `project_id`、Goal/Task identity、executor 与约束。
3. 收集 compact sanitized atomic facts、friction、verification 和 evidence；缺失证据显式保留为 `EVIDENCE_GAP`。
4. 生成 closed Producer input；不填写 Canonical revision、Git HEAD、Room、Candidate 或 transport Actor。
5. 通过 `emh_submit_engineering_receipt` 提交；Producer 机械补齐机器字段，既有 Gateway 执行同源 schema、sensitivity、Actor、baseline、Git、policy 与 Candidate 门禁。
6. 遇到 `BASELINE_REVISION_CONFLICT` 或 Git conflict 时停止，不自动刷新后重试。
7. 将 `REVIEW_REQUIRED` 理解为待人工复核，不执行未授权的 approve、ingest 或直接 Canonical write。

## 5. 当前 Agent 示例

以下内容全部是 `EXAMPLE_ONLY`，不得作为真实 Receipt 重放。示例中的 Project、Goal、Task、事实和证据均为占位内容。

### ChatGPT

```yaml
EXAMPLE_ONLY: true
actor: CHATGPT
actor_role: ORCHESTRATOR
receipt_type: TASK_ORCHESTRATION
git:
  before: null
  after: null
outcome:
  result: NO_CHANGE
  resulting_state:
    status: AWAITING_CONSTRUCTION
```

ChatGPT 只编排任务与裁决边界；示例不授予 approval 或 Canonical write。

### Codex

```yaml
EXAMPLE_ONLY: true
actor: CODEX
actor_role: CONSTRUCTOR
receipt_type: CONSTRUCTION
facts:
  - fact: authorized files changed
verification:
  - check: git diff --check
    result: PASS
outcome:
  result: PASS
  resulting_state:
    status: AWAITING_READ_ONLY_REVIEW
```

Codex 只报告施工与机器验证证据；`PASS` 不表示 Candidate 已批准或 Canonical 已更新。

### DeepSeek

```yaml
EXAMPLE_ONLY: true
actor: DEEPSEEK
actor_role: READ_ONLY_REVIEWER
receipt_type: READ_ONLY_REVIEW
git:
  before: null
  after: null
outcome:
  result: NO_CHANGE
  resulting_state:
    status: REVIEW_REPORTED
```

`READ_ONLY_REVIEWER` 的 `git.before` 与 `git.after` 必须为 `null`。Review 不是 Human Ruling，也不产生写权限。

## 6. 首次运行准备边界

首次真实运行只应提交工程事实，例如授权文件、实际测试结果、当前 outcome 与下一步 review。不得写入“EMH 成功”“系统完成”等架构或战略结论。本指南、模板和 helper 只完成准备；真实提交必须另获用户授权。

## 7. Cross-AI Challenge 与迟发现摩擦

Cross-AI continuity challenge 不是 secret。客户端按自身运行环境选择 system-grade
CSPRNG，最小熵 128 bits；不得把 Web Crypto、Python `secrets`、Windows CNG 或任何
特定 runtime API 写成跨 AI 的唯一实现要求，也不得为此请求新 EMH RNG 服务。

Meaningful friction 若在原 Task/Executor Receipt 已提交并批准后才发现，不回写历史：

- 在 Final Acceptance closeout Receipt 的 `friction`/事实中统一合并；或
- 单独提交 `receipt_type: ENGINEERING_USAGE_FRICTION`。

禁止修改 approved Receipt、修改 approved Candidate claim、静默省略或只留在聊天。
最终验收必须检查迟发现摩擦已进入上述至少一条正式路线。
