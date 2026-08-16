# AGENTS.md — Engineering Memory 本地 Front Door

> 本文件是本地永久入口（pointer-only，不复制整套协议）。
> 当前正式主线：GOAL-EMH-P2-RECEIPT-FIRST-MEMORY-FACTORY-1。
> Executor 入口：`docs/EMH_EXECUTOR_FRONTDOOR_V1.md`。

## 固定规则

1. **产品主线**：Engineering Task → Executor Receipt → Receipt Gateway → Project Room → Review → Canonical → Readback。
2. **Canonical Memory Contract**：`docs/CANONICAL_MEMORY_CONTRACT_V0_1.md`。
3. 执行 AI 完成、阻塞或复核任务后主动提交 Receipt；Runtime Event / emitter / daemon 均不是必要前提。
4. **Agent != Canonical Writer**：Agent 只作为 evidence producer，不得直接写 canonical。
5. **Receipt != Durable Canonical Memory**：Receipt 经 Gateway 形成 Candidate，晋升仍必须人工 approve。
6. **Machine Fact > Agent Self-report**：机器事实（Git/PowerShell 输出）可信度最高；Agent 自报不自动提升。
7. 事实类 Canonical write 走既有 IngestionPipeline；RELATION 走既有 RelationWork；禁止第三条 journal writer。
8. Secret / credential 不得进入 material store / candidate payload / canonical。

## Receipt-first 安全契约

- MCP 与 CLI 必须共用同一个 Receipt Gateway；Receipt 只能提交 project_id，Room 由 Canonical 唯一解析。
- Receipt exact bytes 继续经过 AdapterResult / envelope、SHA-256、source identity、UTF-8/size 与 sensitivity gate。
- Batch 只处理显式 material list / manifest / bounded directory；逐项隔离，可重跑，不依赖 daemon、resident worker 或 Runtime Event。
- baseline、Git 或事实冲突返回 `CONFLICT` / `EVIDENCE_GAP`，禁止伪造统一事实或因果。
- Agent interpretation 不自动升级为 Human Ruling；canonical write 继续要求人工 review/approve 与 digest binding。
- 正式测试入口：仓库根执行 `tools/run_tests.ps1 -Python <python.exe> -Suite full`；也可显式设置 `EMH_TEST_PYTHON`。禁止猜 PATH、自动安装依赖或自动创建环境。
- Handoff Snapshot 只能保存 pointer/context，不得进入 CURRENT 或成为第二事实源。
- Raw Material Synthesis 仅作 legacy/recovery/unstructured fallback；禁止继续扩展万能 parser。

## 本地施工现场处置

命令退出码是事实证据，不直接等于 Goal 裁决。失败后先检查是否产生部分写入，再按语义分类；任何现场处置都不得扩大本轮授权文件、覆盖禁止范围、修改冻结核心或改变产品路线。

- **FIELD_RETRY**：工具或执行载体的可恢复摩擦，尚未证明产品错误。刷新真实上下文后做有事实依据的 bounded retry；禁止盲目重复、安装依赖、修改全局环境或无限重试。
- **FIELD_REPAIR**：测试已进入真实实现，根因位于当前 Goal 的授权写集。执行 `inspect → diagnose → repair → targeted retest → regression`；普通 assertion/error 不自动中止整个 Goal。
- **HARD_STOP**：secret/credential 或安全风险、未知/越界写入、无法解释的外部 worktree mutation、必须突破授权范围、必须修改 `runtime/` 或 `schema/v0.1/`、架构/产品第一性冲突、不可逆或 destructive Git 风险、必须修改全局环境才能继续。

已验证的现场例：`PATCH_CONTEXT_MISMATCH → FIELD_RETRY`；`WRONG_TEST_EXECUTION_CARRIER → FIELD_RETRY`；`TARGETED_TEST_FAILURE_IN_AUTHORIZED_SCOPE → FIELD_REPAIR`；`rg` exit 1 先判定是否仅为 no-match，不得仅按退出码 Hard Stop。战略层的 Goal、架构、授权与冻结边界仍由用户/ChatGPT 决定；Codex 只处理当前范围内的实现、测试和现场摩擦。

## Retired Runtime Capture

- Runtime Event / Runtime Capture 是历史探索，不再是 active product path，也不得被新 Agent 作为正式工程任务的必经入口。
- 历史说明保留在 `docs/RUNTIME_EVENT_PROTOCOL_V0_1.md` 与 `docs/RUNTIME_CAPTURE_BRIDGE_V0_1.md`，只用于解释被吸收的安全不变量。
- 保留的不变量：原子持久化、sanitized diagnostics、secret zero-footprint、provenance、authority discipline、receipt-before-delete 思想。
- Quant 侧旧 hooks 不在本仓库施工范围；只登记为 `CROSS_REPO_RETIREMENT_FOLLOWUP`。
