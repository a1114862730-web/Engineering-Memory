# Runtime Capture Bridge V0.1 — Historical Record

> Status: RETIRED / DO NOT ACTIVATE
> Active architecture: `docs/POST_HOC_MEMORY_MAINLINE_V1.md`

Runtime Capture Bridge 曾为 Execution Guard、Git facts 与 Agent receipt 提供 outbox/submitter/emitter 接线。Package 2 已吸收有长期价值的安全思想，并退役 realtime shell。仓库不再提供 capture activation mode、outbox、submitter、sensor、bridge 或 capture CLI。

## Absorbed safety doctrine

- atomic persistence：temp → fsync → atomic replace；
- receipt-before-delete：先形成 durable result，再移除可重试输入；
- quarantine is not raw archive：只保留 bounded hash 与固定 reason code；
- persistent diagnostics 不保存 exception 原文、actual input value 或攻击者控制字段名；
- unknown/invalid input fail closed；
- Git facts 与 Memory delivery facts 分域；Memory 失败不得反向改变工程仓库；
- Agent evidence 固定为 interpretation，不自动变成 Human Ruling。

现 Batch Material Driver 不复用 DurableOutbox：工程材料本身可重复读取，恢复与幂等由 source hash、batch result、material-set digest 与 existing dedup 完成。没有 daemon、resident worker 或 queue/state-machine dependency。

## Retirement boundary

已退役：Runtime bridge、submitter、outbox、sensor event builders、activation mode、process-lineage dependency、TASK_* realtime wiring、capture CLI 及相应 tests/fixtures。

继续保留且与 realtime 无关：普通 `RuntimeReceiptAdapter` evidence 能力、shared sensitivity/provenance/authority contracts、Candidate/approval path、resident API/MCP server。

Quant 侧旧 Runtime hooks 只登记为跨仓后续；本 Goal 不修改 `D:\quant-research-workbench`。
