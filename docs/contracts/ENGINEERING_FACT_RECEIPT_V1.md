# ENGINEERING_FACT_RECEIPT_V1

稳定版本：`EMH_ENGINEERING_FACT_RECEIPT_V1`。

本合同固定工程交账信封，不固定项目业务词汇。执行 AI 是 evidence producer，不能指定 Canonical Room、不能自行提升 authority、不能宣布 Canonical CURRENT。Receipt Gateway 只把合法回执送入既有 Candidate/Review 流程；Canonical 仍需人工 digest-bound approve。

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
- `git.before/after` 可为 `null`。`READ_ONLY_REVIEWER` 不得提交 Git 状态；设计任务无 Git 合法。
- 顶层字段为 closed envelope；`room_id` / `canonical_room_id` 非法。Room 只能由 `project_id → Project Registry → exactly one Canonical ACTIVE Room` 解析。
- Receipt 最大 1 MiB、单列表最多 256 项、嵌套最多 8 层；不接受 float，避免跨实现不稳定序列化。

## Identity 与 authority

Receipt digest 是去掉 `receipt_id` 后的规范 JCS-SHA256；`receipt_id` 由 digest 派生。JSON 对象键顺序不改变身份。同一内容重放必须返回同一 Candidate/结果，不能重复产生 canonical event 或 CURRENT effect。

Agent 自报、`outcome.result=PASS` 和 Git 字段都只是待核证证据。`AGENT_REPORT` 保持 `OPERATIONAL_SECONDARY / INTERPRETATION / UNVERIFIED` 默认权威，人工 approve 也不把来源伪装为机器事实。

## Current 与失败语义

- Receipt 接收不等于 CURRENT 更新；正常首次提交返回 `REVIEW_REQUIRED`。
- `FAILED/BLOCKED/EVIDENCE_GAP` 映射为 incident-style Candidate，不能伪造成任务完成。
- baseline revision 或可核验 Git `after.head` 冲突时，返回 `CONFLICT`，且在 Candidate/Canonical 写入前停止。
- 全文仍经过现有 envelope、sensitivity、admission、normalize 与 review-packet gates。
