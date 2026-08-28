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
