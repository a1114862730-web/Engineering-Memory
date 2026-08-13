# AGENTS.md — Engineering Memory 本地 Front Door

> 本文件是本地永久入口（pointer-only，不复制整套协议）。
> 施工包：GOAL-EMH-NATURAL-MEMORY-FORMATION-1（Pre-B Foundation）+
> GOAL-EMH-RUNTIME-CAPTURE-BRIDGE-1（Package B）。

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

## Runtime Capture Bridge（Package B / Final Closure）

- 运行说明：`docs/RUNTIME_CAPTURE_BRIDGE_V0_1.md`（outbox 状态机 / CLI / Sensor / 激活模式 / sidecar 契约 / quarantine / 自然接线 / Final Closure §8）。
- 实现：`console/console_runtime/runtime_capture/`；CLI：`python console/emh.py capture|capture-agent-receipt|capture-flush|capture-status|capture-git-closeout`。
- 真实 Sensor 默认 `EMH_RUNTIME_CAPTURE=off`；K3 独立红队 review 通过前不得持续激活（dry-run / outbox 受控模式允许）。mode 单一事实源在 Quant `execution_guard/lib/memory_runtime_hooks.ps1`；normalization 只允许 case（ON/on），**禁 Trim / auto-correct / prefix / fuzzy**——`"on "` / `" on"` 等一律 `INVALID_MODE`（零 submit 零 Candidate，机器可读记录）。合法集合 exact match：`off` / `dry-run` / `outbox` / `on`。
- **OFF = 零文件写**：off 时无 sidecar / outbox / temp_log / candidate（不要为了告诉别人 "memory is off" 制造 memory 文件；INVALID_MODE 例外仅记录）。
- **Quarantine ≠ raw payload archive**（P0）：损坏/非法 pending 只存 bounded bytes 的 SHA-256 + `safe_context: null`，绝不复制 raw payload / credential 形态值；禁止 move raw pending → quarantine。
- **Persistent Error Contract**（P0）：durable validation diagnostic 只允许固定 `reason_code` + schema-known `safe_field`；禁止持久化 validator exception 原文、actual input value 或攻击者控制的 field name（未知字段降级 `UNKNOWN_FIELD`）。
- **Receipt 先于 pending 删除**（P1）：submit accepted → durable receipt（temp→fsync→atomic replace）→ 成功后才 drop pending；receipt 失败 → pending 保留重试（宁可多投一次，不可两种证据一起消失）。
- **Empty Goal/TaskId 业务失败机器可见**（P2）：Guard 脚本内校验 throw → trap → TASK_BLOCKED（sidecar + outbox），非 binder 崩溃。
- Agent Receipt 权威固定 `AGENT_INTERPRETATION`（`AGENT_REPORTED`），绝不自动提升；无结构化回执 → `NO_RECEIPT`（禁终端抓取）；Machine Facts（TASK_STARTED/TASK_COMPLETED/TASK_BLOCKED/GIT_CLOSEOUT）独立于 Agent Receipt。
