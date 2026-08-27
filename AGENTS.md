# AGENTS.md — Engineering Memory 本地 Front Door

```yaml
project_identity: Engineering Memory Hub
project_id: project:engineering-memory
bootstrap_command: .venv\Scripts\python.exe console\emh.py bootstrap --project project:engineering-memory
engineering_map_pointer: docs/engineering-map/map.yaml
```

新 AI 第一跳：先使用上述显式 `project_id` 执行只读 Bootstrap；仅当任务涉及施工或修改时，才按需读取机器地图中的对应 `execution_locator` 区域。地图只负责导航，不代表当前工程状态，也不得覆盖 Canonical 或 Current Context。

> 本文件是本地永久入口（pointer-only，不复制整套协议）。
> ChatGPT 新窗口读入口：`docs/EMH_BOOTSTRAP_V1.md`。
> Executor 入口：`docs/EMH_EXECUTOR_FRONTDOOR_V1.md`。

## 固定规则

1. **产品主线**：Engineering Task → Executor Receipt → Receipt Gateway → Project Room → machine contract → Canonical → Readback。
2. **Canonical Memory Contract**：`docs/CANONICAL_MEMORY_CONTRACT_V0_1.md`。
3. 执行 AI 完成、阻塞或复核任务后主动提交 Receipt；Runtime Event / emitter / daemon 均不是必要前提。
4. **Agent != Canonical Writer**：Agent 只作为 evidence producer，不得直接写 canonical。
5. **Receipt != Durable Canonical Memory**：Receipt 本身不是 Canonical；普通工程记录在机器合同完整通过后，由 `EMH_MACHINE_CONTRACT` 经既有 digest-bound WriteLoop/Pipeline 晋升。真正 authority-changing/destructive mutation 与 `MANUAL` 模式仍停在人工确认边界。
6. **Machine Fact > Agent Self-report**：机器事实（Git/PowerShell 输出）可信度最高；Agent 自报不自动提升。
7. 事实类 Canonical write 走既有 IngestionPipeline；RELATION 走既有 RelationWork；禁止第三条 journal writer。
8. Secret / credential 不得进入 material store / candidate payload / canonical。
9. **ROUTINE_RECORD_PIPELINE_NON_BLOCKING**：Routine append-only engineering recording is a default authorized capability of EMH. Future authorization, confirmation, security, policy or governance mechanisms MUST NOT make per-record human approval a prerequisite for routine engineering memory ingestion. 普通工程记录默认可写；安全机制约束 destructive mutation、authority change 与 high-impact Relation，不得以保护名义阻断正常工程记忆流。

## ChatGPT 读启动

- 新窗口恢复工程状态时，先完整执行 `docs/EMH_BOOTSTRAP_V1.md`，再开始工程判断或施工。
- 只有在 `emh_project_context → emh_recall(CURRENT_CONTEXT) → emh_inspect` 三段读链通过并输出 `ENGINEERING_CONTEXT_READY` 后，才可声称已从 EMH 恢复工程上下文。
- Bootstrap 只建立读上下文，不授予 Candidate approval、Canonical write、Git closeout 或其他写权限。

## EMH MCP 使用纪律

### 触发规则

- 用户输入“继续 EMH”或“恢复工程状态”时，完整执行 [`docs/EMH_BOOTSTRAP_V1.md`](docs/EMH_BOOTSTRAP_V1.md) 定义的 Bootstrap 读取流程。
- 用户输入“保存到 EMH”或“按合同保存”时，进入 [`docs/EMH_EXECUTOR_FRONTDOOR_V1.md`](docs/EMH_EXECUTOR_FRONTDOOR_V1.md) 定义的 EMH 提交流程。

### 执行纪律

- 先读取上述入口合同与 [`docs/contracts/EMH_MCP_USAGE_PROTOCOL_V1.md`](docs/contracts/EMH_MCP_USAGE_PROTOCOL_V1.md)，再执行 EMH 动作。
- 禁止凭经验调用 `emh_memory_work`；禁止猜测字段；禁止绕过 Receipt Gateway；禁止直接修改 Canonical。
- 工具暴露的 action 或字段只是现有闭集合同，不自动授予 Candidate、Relation、Canonical 或其他写权限。

## Receipt-first 安全契约

- MCP 与 CLI 必须共用同一个 Receipt Gateway；Receipt 只能提交 project_id，Room 由 Canonical 唯一解析。
- Receipt exact bytes 继续经过 AdapterResult / envelope、SHA-256、source identity、UTF-8/size 与 sensitivity gate。
- Batch 只处理显式 material list / manifest / bounded directory；逐项隔离，可重跑，不依赖 daemon、resident worker 或 Runtime Event。
- baseline、Git 或事实冲突返回 `CONFLICT` / `EVIDENCE_GAP`，禁止伪造统一事实或因果。
- **CONTENT_IMPORTANCE != WRITE_ACTION_RISK**：`DECISION`、`GOAL_CLOSEOUT`、`PASS/WARN/FAIL/BLOCKED` 等记录标签不自动等于 high-impact。Agent interpretation 不自动升级为 Human Ruling；普通记录走机器合同与 digest binding，真正 authority-changing/destructive mutation 继续要求人工确认。
- High-impact Relation 的本地确认只可由 `emh relation confirm-local` 调用既有 `RelationWork.confirm_local` 签发；MCP `relation.commit` 只消费 operation-bound、one-shot、TTL-bound confirmation，public `confirm=true` 不构成确认。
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
