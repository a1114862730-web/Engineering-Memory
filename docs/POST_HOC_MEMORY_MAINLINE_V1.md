# Post-hoc Engineering Memory Mainline V1

> Status: ACTIVE ARCHITECTURE
> Goal: `GOAL-EMH-P2-POST-HOC-MEMORY-MAINLINE-1`

## Product mainline

```text
Existing Engineering Materials
→ Material Intake
→ Memory Synthesis
→ Memory Publishing
→ Fresh AI Readback
```

工程正常发生，EMH 事后理解。工程不需要接入实时控制面，也不依赖 Goal、Task Card、Guard、Runtime Event、emitter、daemon、resident worker 或特定 AI/vendor。延迟整理是合法且预期的。

## Material Intake / 取料

三个产品入口共享同一 `AdapterResult` / ingestion envelope：

1. Generic Project Material：Markdown、TXT、JSON、项目文档、task card、AI 施工/复核报告、测试报告与普通工程 evidence。
2. Git Material：repository identity、commit identity/metadata、changed files、patch/summary、bounded history、branch/HEAD facts；全程只读。
3. Handoff / Conversation Material：Markdown、JSON 或普通文本 handoff，不要求原始聊天实时接入。

Batch Driver 接受显式 material list、manifest 或 bounded directory。逐项结果隔离，单项失败不污染其他材料；使用 source hash、material-set digest 与现有 dedup 支持重跑，不建立 queue、daemon 或新 state machine。

所有入口统一保证 exact bytes / SHA-256、stable source identity、UTF-8/size boundary、sensitivity/secret gate、provenance 与安全的确定性错误码。材料类型通过 `source_type` 表达，不为每种文件创建 Adapter。

## Memory Synthesis / 炒菜

Synthesis 组合多份真实材料形成一个 Engineering Memory Candidate，不逐文件复制为长期记忆。Package 2 支持：

- what happened / current state / completed work；
- decisions 与材料显式给出的 why；
- engineering friction 与 adaptation/repair；
- verification evidence；
- unresolved items / next route；
- stale / superseded references（材料明确提供时）。

冲突材料保留 source attribution，不自动选胜者。证据不足输出 `EVIDENCE_GAP`；不得凭空补齐因果。Synthesis 只产生 operational Candidate，Agent interpretation 不自动升级为 Human Ruling。

## Memory Publishing / 上菜

```text
Engineering Memory Candidate
→ prepare / sensitivity / room / review packet
→ explicit human approve with digest binding
→ existing IngestionPipeline
→ Journal / Checkpoint / SQLite / FTS / Read Model
→ Publish Gate
→ Recall / API / MCP
```

发布复用唯一 canonical path。Current / Historical / Stale / Decision、SUPERSEDES direction、authority 与 provenance 合同保持不变。Read Model 是可重建派生产物，Publish Gate 独立验证。

## Five-package route

- Package 1：Room / Canonical / Provenance / Authority / Read Model foundation（保留）。
- Package 2：本文件描述的完整 post-hoc mainline（当前施工）。
- Package 3：episode、advanced causal inference、conversation distillation、cross-session synthesis、automatic stale ageing（不在本包施工）。
- Package 4：vendor-neutral continuity；复用现有 MCP/API/recall，不扩张远程多租户平台。
- Package 5：UI；本包不做 UI 重设计。

## Retired realtime architecture

Runtime Event / Runtime Capture 是历史探索，不是第二条 intake 主线。吸收并保留的通用不变量包括 secret zero-footprint、provenance/authority discipline、atomic persistence、sanitized diagnostics、quarantine pattern 与 receipt-before-delete 思想。

被退役的产品壳包括 emitter、collector、Runtime bridge、submitter、activation mode、process-lineage dependency、TASK_* realtime wiring、capture CLI 与 realtime event whitelist。Quant 侧 hooks 属于跨仓后续，不在本 Goal 修改。
