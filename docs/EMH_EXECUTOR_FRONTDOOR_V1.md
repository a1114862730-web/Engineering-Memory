# EMH_EXECUTOR_FRONTDOOR_V1

执行 AI 在施工、只读复核、设计或失败任务结束时，提交一份 [`ENGINEERING_FACT_RECEIPT_V1`](contracts/ENGINEERING_FACT_RECEIPT_V1.md)。完整协议见 [`EMH_SUBMISSION_PROTOCOL_V1`](contracts/EMH_SUBMISSION_PROTOCOL_V1.md)。

## 你需要做什么

1. 仅提交 `project_id`；不得提交或伪造 `room_id`。
2. 如实区分事实、决策、摩擦、验证、未解决事项与下一步。
3. 只读复核使用 `actor_role=READ_ONLY_REVIEWER`，Git 必须为空。
4. 失败任务使用 `outcome.result=FAILED/BLOCKED`；不要声称完成或 CURRENT closure。
5. 有机器 Git 事实时填 `git.after.head`；EMH 会以 Registry 中的项目根只读核验。
6. 不确定内容进入 `unresolved` / `EVIDENCE_GAP`，禁止猜测统一事实。

## 提交入口

- Primary：MCP `emh_submit_engineering_receipt(receipt)`。
- Secondary：CLI `emh submit-receipt --file <receipt.json>`。
- 本轮无 Receipt REST 写接口。

两个载体共用同一内部 Receipt Gateway。执行 AI 不需要理解 Candidate、prepare、WriteLoop、Journal 或 checkpoint 编排。

## 如何处理结果

- `REVIEW_REQUIRED`：回执已通过受控预检，等待人类 review/approve；尚未改变 CURRENT。
- `ACCEPTED`：已存在同一已批准事实，常见于幂等重放。
- `CONFLICT`：baseline、Git 或 identity 冲突；不得静默覆盖。
- `REJECTED`：合同、项目、Room、secret、policy 或受控 prepare 未通过。
- `RETRYABLE_ERROR`：EMH 传输/可用性摩擦；不等于工程任务失败，可重试同一 Receipt。

Raw Material Synthesis 仅保留为 legacy import / recovery / unstructured fallback；正常工程主链不再依赖重解析 Markdown 来猜 CURRENT。
