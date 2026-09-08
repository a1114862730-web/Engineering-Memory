# ENGINEERING_FACT_RECEIPT_V1

稳定版本：`EMH_ENGINEERING_FACT_RECEIPT_V1`。

本合同固定工程交账信封，不固定项目业务词汇。执行 AI 是 evidence producer，不能指定 Canonical Room、不能自行提升 authority、不能宣布 Canonical CURRENT。Receipt Gateway 把合法回执送入既有 Candidate/Review/WriteLoop 流程；普通工程记录在机器合同完整通过后可由 `EMH_MACHINE_CONTRACT` digest-bound 晋升，真正 authority-changing/destructive mutation 与 `MANUAL` 模式仍需人工确认。

```json
{
  "receipt_version": "EMH_ENGINEERING_FACT_RECEIPT_V1",
  "receipt_id": "可省略；若提供必须等于 EFR-<内容摘要前32位大写>",
  "project_id": "project:example",
  "goal_id": "GOAL-ID 或 null",
  "task_id": "TASK-ID 或 null",
  "actor": "CODEX",
  "actor_role": "CONSTRUCTOR",
  "receipt_type": "CONSTRUCTION",
  "baseline": {"revision": "journal:... 或 null", "starting_state": {}},
  "outcome": {"result": "PASS", "resulting_state": {}},
  "facts": [], "decisions": [], "friction": [], "verification": [],
  "unresolved": [], "next_actions": [], "constraints": [], "evidence": [],
  "git": {"before": null, "after": null},
  "extensions": {}
}
```

## 稳定字段

- `goal_id` 与 `task_id` 至少一个非空。
- `actor_role`：`CONSTRUCTOR | READ_ONLY_REVIEWER | DESIGNER | ORCHESTRATOR | OTHER`。
- `outcome.result`：`PASS | PARTIAL | FAILED | BLOCKED | NO_CHANGE | EVIDENCE_GAP`。
- 八个内容列表允许任意 bounded JSON 业务对象；新增业务内容放入列表或 `extensions`，不增加 Core regex。
- `git.before/after` 可为 `null`；当前 schema 的无 Git guard 合法表达是
  `"git": {"before": null, "after": null}`。`READ_ONLY_REVIEWER` 不得提交 Git
  状态；设计任务无 Git 合法。
- 顶层字段为 closed envelope；`room_id` / `canonical_room_id` 非法。Room 只能由 `project_id → Project Registry → exactly one Canonical ACTIVE Room` 解析。
- Receipt 最大 1 MiB、单列表最多 256 项、嵌套最多 8 层；不接受 float，避免跨实现不稳定序列化。

## Identity 与 authority

Receipt digest 是去掉 `receipt_id` 后的规范 JCS-SHA256；`receipt_id` 由 digest 派生。JSON 对象键顺序不改变身份。同一内容重放必须返回同一 Candidate/结果，不能重复产生 canonical event 或 CURRENT effect。

Agent 自报、`outcome.result=PASS` 和 Git 字段都只是待核证证据。`AGENT_REPORT` 保持 `OPERATIONAL_SECONDARY / INTERPRETATION / UNVERIFIED` 默认权威；`EMH_MACHINE_CONTRACT` 表示机器合同晋升身份，不把 Agent 来源伪装为机器事实或 Human Ruling。

## Observation Binding Lite

Observation Binding 复用既有 Receipt actor/provenance 与 Normalizer，不建立独立
Observation 系统。事实源只在开放扩展点：

```json
{
  "extensions": {
    "observation": {
      "observed_at": "2026-08-27T12:30:00Z",
      "target": "runtime:emh-mcp-gateway",
      "target_revision": "pid:29208"
    }
  }
}
```

- `observed_at` 是事实实际发生、观察或验证的 RFC3339 时间；它沿既有
  WriteLoop normalization 参数进入 `MEMORY.observed_at`。
- `captured_at` 是 EMH 摄入时间，继续由 envelope/机器时钟生成并写入
  `PROVENANCE.captured_at`。Receipt 顶层不开放 `captured_at`；扩展中的同名字段
  也不能覆盖机器时间。两种时间不可相互替代。
- observer 继续使用 `receipt.actor`、`receipt.actor_role` 与既有 provenance。
  身份绑定不提升 authority；Agent observation 仍沿用既有
  `OPERATIONAL_SECONDARY / INTERPRETATION` 语义。
- `target` 是被观察对象；`target_revision` 为 string 或 null，词汇开放，可表达
  `pid:`、`commit:`、`journal:`、`sha256:`、`receipt:`、`activation:` 等实例，
  中央不限定为 PID。
- `RUNTIME_ACCEPTANCE`、`INCIDENT_HISTORY`、`ENGINEERING_USAGE_FRICTION`、
  `VERIFICATION`、`SELF_USAGE_TEST` 必须携带该三字段结构；无实例/版本概念时
  `target_revision` 使用 null。
- `READ_ONLY_INVESTIGATION`、`READ_ONLY_REVIEW` 仅在结论绑定特定 Runtime、
  Commit、Canonical Revision、文件版本或 Connector 实例时建议携带。
- 普通 `CONSTRUCTION`、`FIX`、`GOAL_CLOSEOUT` 等 Receipt 与未知类型不强制
  observation；未知类型仍走 neutral fallback，不要求中央注册。
- ReceiptGateway 从 `extensions.observation` 单向派生
  `observation_observed_at`、`observation_target`、
  `observation_target_revision` Recall claim header。Header 仅为派生展示，不是第二
  事实源，也不得反向维护 extensions。
- MCP transport actor 来自 authenticated MCP context；Receipt 的 `actor` 与
  `actor_role` 来自 `receipt.executor` 语义并表示工程执行 provenance；policy
  principal 来自 authenticated actor/policy evaluation。三者可以不同，transport
  authentication 不会改写 Receipt executor，Receipt executor 也不能认证 caller。
  `WEB_CHATGPT / ORCHESTRATOR` 只是兼容示例，不是 universal identity。身份冲突
  fail closed，不静默改写、不中途创建 Candidate，也不产生 Canonical effect。

## Git Evidence 语义

### SUBMISSION_TIME_HEAD_GUARD

`git.after.head=X` 只表示提交时 Git guard：Receipt Gateway 必须从 Project Registry
解析唯一仓库根，重新取得机器 `HEAD`，并要求 `HEAD == X`。仓库在事实发生后已经
前进时，旧 X 不得继续充当当前 submission guard；不相等必须返回
`GIT_HEAD_MISMATCH → CONFLICT`，且在 Candidate/Canonical 写入前停止。

### HISTORICAL_GIT_EVIDENCE

历史工程事实对应的 commit X 放入 `evidence[]`，以 commit、artifact locator、digest
或 `source_ref` 表达 provenance。历史 commit 存在不代表当前 HEAD，也不触发或替代
`git.after.head` 核验。若 Agent 没有资格声明当前 submission guard，使用现有合法空
表达 `"git": {"before": null, "after": null}`；不得为了通过 Gateway 而复制历史
commit 或随手填写当前 HEAD。

## Current 与失败语义

- Receipt 接收本身不等于 CURRENT 更新；普通首次提交只有在完整机器合同通过并完成既有 Pipeline commit 后才返回 `ACCEPTED + CANONICAL_COMMITTED`。`MANUAL` 或机器证据不完整返回 `REVIEW_REQUIRED`。
- `FAILED/BLOCKED/EVIDENCE_GAP` 映射为 incident-style Candidate，不能伪造成任务完成，但失败或阻塞事实本身允许作为普通工程历史晋升。产品口径中的 `WARN/FAIL` 分别使用稳定枚举 `PARTIAL/FAILED`。
- `DECISION` 与 `GOAL_CLOSEOUT` 是记录内容/类型，不因重要性自动成为 high-impact；`CONTENT_IMPORTANCE != WRITE_ACTION_RISK`。
- baseline revision 或可核验 Git `after.head` 冲突时，返回 `CONFLICT`，且在 Candidate/Canonical 写入前停止。
- 全文仍经过现有 envelope、sensitivity、admission、normalize 与 review-packet gates。
