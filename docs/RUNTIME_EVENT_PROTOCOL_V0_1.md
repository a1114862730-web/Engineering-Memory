# EMH Runtime Event Protocol V0.1 — Historical Record

> Status: RETIRED
> Active architecture: `docs/POST_HOC_MEMORY_MAINLINE_V1.md`

Runtime Event Protocol 曾探索以 emitter → collector → Candidate 捕获实时工程事件。该路线已经退出产品主线；相关 emitter、collector、event whitelist、semantic event ledger、CLI 与 fixtures 已删除。本文不是运行说明，不得据此恢复 realtime control-plane dependency。

当前产品不要求 Goal、Task Card、Guard、Runtime Event 或特定执行器。正式路线只有：

```text
Existing Engineering Materials
→ Material Intake
→ Memory Synthesis
→ Memory Publishing
→ Readback
```

## Absorbed invariants

历史探索验证且由现主线继续执行的通用边界：

- exact source bytes + SHA-256 + stable source identity；
- secret zero-footprint 与结构化 safe diagnostics；
- source authority 不因 producer 自报而提升；
- Agent interpretation != Human Ruling；
- Candidate != Canonical；人工 review/approve 与 digest binding 保留；
- duplicate protection、provenance、Room admission 与 publish validation 保留；
- 单项失败必须 fail closed，不得伪装 PASS 或完整因果。

这些能力现在分别由 `ingestion/`、`console/console_runtime/write_loop.py`、frozen `runtime/` 与 `readmodel/` 承担，不存在 Runtime Event 第二主线。

## Retired surface

- `console_runtime.runtime_events` package；
- Runtime Event emitter / collector / event contract / event-level dedup ledger；
- `capture*` CLI；
- realtime Runtime Event tests 与 fixture。

Quant 侧历史 hooks 不在本仓库；其退役是 `CROSS_REPO_RETIREMENT_FOLLOWUP`。
