# AGENTS.md — Engineering Memory 本地 Front Door

> 本文件是本地永久入口（pointer-only，不复制整套协议）。
> 施工包：GOAL-EMH-NATURAL-MEMORY-FORMATION-1（Pre-B Foundation）。

## 固定规则

1. **Runtime Event Protocol**：`docs/RUNTIME_EVENT_PROTOCOL_V0_1.md`（canonical protocol source）。
2. **Canonical Memory Contract**：`docs/CANONICAL_MEMORY_CONTRACT_V0_1.md`。
3. 正式工程任务应进入 Runtime Event Lifecycle（emitter → collector → candidate → review → approve）。
4. **Agent != Canonical Writer**：Agent 只作为 evidence producer，不得直接写 canonical。
5. **Captured Runtime Event != Durable Canonical Memory**：事件只是 Candidate，晋升必须人工 approve。
6. **Machine Fact > Agent Self-report**：机器事实（Git/PowerShell 输出）可信度最高；Agent 自报不自动提升。
7. Canonical write 只能通过 frozen ingestion pipeline。
8. Secret / credential 不得进入 runtime capture / outbox / candidate payload。

## Emitter 安全契约（Pre-B 硬化）

- CLI 默认 dry-run；显式 `--commit` 才允许真实 intake；`--commit` 与 `--dry-run` 互斥。
- Python API 默认 `dry_run=True`；`Collector` 默认 `enable_real_intake=False`。
- 真实写必须显式 `occurred_at` + 稳定 `source_ref`（或 `report_id`），否则 `REAL_WRITE_REJECTED`。
- 去重为跨进程原子 claim-first：`claim → confirm / release`（PENDING/CONFIRMED/RELEASED）。
