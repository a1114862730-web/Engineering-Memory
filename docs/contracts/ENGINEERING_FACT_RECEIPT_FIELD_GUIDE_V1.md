# Engineering Fact Receipt Field Guide V1

> 本文不是新的合同，不新增字段、不新增状态、不新增权限，仅解释 `ENGINEERING_FACT_RECEIPT_V1`。

本指南面向需要把任务执行结果交给 Receipt Gateway 的 Agent。唯一稳定合同仍是 [`ENGINEERING_FACT_RECEIPT_V1`](ENGINEERING_FACT_RECEIPT_V1.md)；提交仍须经过既有 Gateway、Candidate、Review 与人工 digest-bound approval。Receipt 不是 Canonical，Agent 不是 Canonical Writer。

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

`goal_id` 与 `task_id` 至少一个非空。`project_id` 只标识 Project；不得提交或推断 `room_id`。`baseline.revision` 不可核实时使用 `null`，不能伪造。Git 信息只能来自真实机器探测；不可用时记录 `EVIDENCE_GAP`。

## 2. 最小执行顺序

1. 从任务卡取得 `project_id`、Goal/Task identity、actor 与约束。
2. 收集实际 facts、friction、verification 和 evidence；缺失证据显式保留为 `EVIDENCE_GAP`。
3. 生成完整 closed-envelope JSON，不新增顶层字段。
4. 通过 `emh submit-receipt --file <receipt.json>` 提交到共享 Receipt Gateway。
5. 将 `REVIEW_REQUIRED` 理解为待人工复核，不执行 approve、ingest 或 Canonical write。

## 3. 当前 Agent 示例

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

## 4. W5 首次运行准备边界

首次真实运行只应提交工程事实，例如授权文件、实际测试结果、当前 outcome 与下一步 review。不得写入“EMH 成功”“系统完成”等架构或战略结论。本指南、模板和 helper 只完成准备；真实提交必须另获用户授权。
