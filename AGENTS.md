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
3. **工程生命周期自记账**：EMH 是工程生命周期账本，不只是最终结果存储。Executor、reviewer、诊断、修正及 Git closeout 执行体各自负责将自己形成的工程生命周期事实经 Receipt Gateway 写入 EMH；同一 Goal 下不同 Actor 追加各自 provenance 是正常且必要的。无 EMH 接入时返回结构化 `EMH_HANDOFF` 并停止该工程链的后续推进，不得伪称已生成 Receipt、Candidate 或 Canonical effect。
4. **Agent != Canonical Writer**：Agent 只作为 evidence producer，不得直接写 canonical。
5. **Receipt != Durable Canonical Memory**：Receipt 本身不是 Canonical；普通工程记录在机器合同完整通过后，由 `EMH_MACHINE_CONTRACT` 经既有 digest-bound WriteLoop/Pipeline 晋升。真正 authority-changing/destructive mutation 与 `MANUAL` 模式仍停在人工确认边界。
6. **Machine Fact > Agent Self-report**：机器事实（Git/PowerShell 输出）可信度最高；Agent 自报不自动提升。
7. 事实类 Canonical write 走既有 IngestionPipeline；RELATION 走既有 RelationWork；禁止第三条 journal writer。
8. Secret / credential 不得进入 material store / candidate payload / canonical。
9. **ROUTINE_RECORD_PIPELINE_NON_BLOCKING**：Routine append-only engineering recording is a default authorized capability of EMH. Future authorization, confirmation, security, policy or governance mechanisms MUST NOT make per-record human approval a prerequisite for routine engineering memory ingestion. 普通工程记录默认可写；安全机制约束 destructive mutation、authority change 与 high-impact Relation，不得以保护名义阻断正常工程记忆流。
10. **大 Goal 连续执行**：一个统一 Goal 可以在同一任务内按阶段执行，但 `Phase != Package Boundary`。只要目标、授权范围、架构与安全模型未改变，普通 friction、局部修复和有界验证应在包内消化并继续；只有真实边界才允许停止或另开任务。`1 个主包 + 1 次综合复核 + 必要时 1 个统一修复/收口包` 是推荐模式，不是硬性数量上限。
11. **CONTINUOUS_FRICTION_FEEDBACK**：执行体在调查、施工、验证、复核或真实 Client 使用期间必须持续识别有复用价值的工程摩擦，并在最终返回中始终包含结构化 `FRICTION_FEEDBACK`；没有摩擦时显式返回 `FRICTION_FEEDBACK: []`。每项必须区分 `EMH_PRODUCT`、`ORCHESTRATION_TEMPLATE`、`HOST_CLIENT_EXTERNAL` 与 `EXECUTOR_SELF_ERROR`，并给出本包已修、外部不可控但可诊断，或机器证明非产品缺陷的处置。摩擦反馈是证据，不自动扩大 allowlist、写权限、产品范围或 Canonical authority，也不得因最终 PASS 而省略。

## 工程生命周期闭环

- 有工程意义的 `PASS`、`FAIL`、`BLOCKED`、设计/复核结果、反例、`EVIDENCE_GAP`、Owner 或其他获授权裁决、修正、Git closeout、阶段迁移、Goal/阶段收口、摩擦及下一动作，默认由形成该事实的同一执行体记录。只读取证一旦形成上述结果，也属于生命周期事实。
- 普通任务默认按 `执行 → 验证 → 读取实时 emh_write_contract → 同一执行体提交 Receipt → 核验 Receipt → Candidate → Canonical/readback → handoff` 结束；成功 handoff 不得早于 EMH 生命周期回读。始终遵守实时合同的机器/人工审批与安全边界，不得直接写 Canonical。
- 工程结果已形成而 EMH 记录失败时，保留原有 `PASS`/`FAIL` 等工程事实，明确报告 `EMH_RECORDING: BLOCKED_OR_FAILED`，并停止该链后续工程推进；不得为继续推进而改写结果。
- `EMH_WRITE: FORBIDDEN` 仅用于尚未形成应记录结果的纯只读取证、明确的安全/审批/裁决边界，或任务卡写明理由的例外。它不再是普通工程任务的默认值。
- Git 证明代码、提交、树和 diff；Handoff 传递执行体之间的事实；EMH 记录 Goal 生命周期、工程事实、判断、决策、状态迁移、provenance 和证据绑定。任何改变或解释工程生命周期的事实，不得只存在于一个 AI 对话中。

## ChatGPT 读启动

- 新窗口恢复工程状态时，先完整执行 `docs/EMH_BOOTSTRAP_V1.md`，再开始工程判断或施工。
- 只有在 `emh_project_context → emh_recall(CURRENT_CONTEXT) → emh_inspect` 三段读链通过并输出 `ENGINEERING_CONTEXT_READY` 后，才可声称已从 EMH 恢复工程上下文。
- Bootstrap 只建立读上下文，不授予 Candidate approval、Canonical write、Git closeout 或其他写权限。

## 独立攻击复核与跨窗口继承（EMH_AP_V1）

- 任何**独立复核 / 攻击复核 / 精确区间复核**任务，开工前先读协议：
  [`docs/contracts/EMH_INDEPENDENT_ATTACK_REVIEW_PROTOCOL_V1.md`](docs/contracts/EMH_INDEPENDENT_ATTACK_REVIEW_PROTOCOL_V1.md)
  ——毒药哨兵（`os._exit(97)`，禁用 `assert`）、控制翻转、宿主隔离、可证伪四附录 + 强制输出块。
- 可执行工具箱：[`tools/attack/`](tools/attack/README.md)。复核期工具，不属于产品运行时，也不被 `tools/run_tests.ps1` 收集。
- **跨窗口继承（CONTINUITY）**：新窗口不继承任何对话记忆。任务卡未明确给出包号 / 区间 / 授权时，先读
  [`docs/reviews/HANDOFF.md`](docs/reviews/HANDOFF.md) 取当前阶段、下一棒候选与残留 dossier，
  然后**回读并重验**该 dossier（至少抽查一项重跑）；禁止直接沿用历史结论。
- 协议与工具箱只约束“如何取证”，**不授予任何写权限**；授权范围永远来自本轮任务卡或用户直接指令。

## EMH MCP 使用纪律

### 触发规则

- 用户输入“继续 EMH”或“恢复工程状态”时，完整执行 [`docs/EMH_BOOTSTRAP_V1.md`](docs/EMH_BOOTSTRAP_V1.md) 定义的 Bootstrap 读取流程。
- 用户输入“保存到 EMH”或“按合同保存”，或本轮任务形成应记录的工程生命周期事实时，进入 [`docs/EMH_EXECUTOR_FRONTDOOR_V1.md`](docs/EMH_EXECUTOR_FRONTDOOR_V1.md) 定义的 EMH 提交流程；明确的写入例外仍按上节处理。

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

`command exit != 0` 本身不等于任务失败，也不自动等于 `HARD_STOP`。失败后先检查是否产生部分写入，再判断失败性质、工程事实影响、授权范围内的恢复路径，以及继续是否会污染现场、伪造事实或突破安全边界；任何现场处置都不得扩大本轮授权文件、覆盖禁止范围、修改冻结核心或改变产品路线。禁止用 `COMMAND_FAILED → IMMEDIATE_TASK_STOP` 代替工程判断，也禁止为了继续而绕过安全门。

- **NOTE_ONLY**：`rg` / grep / find 无匹配、预期探测空结果、展示性提示或不影响后续机器事实的普通噪声。若命令语义本就是“查有没有”，`NO_MATCH != EXECUTION_FAILURE`；记录后继续。
- **FIELD_RETRY**：工具或执行载体的可恢复摩擦，尚未证明产品错误。刷新真实上下文后做有事实依据的 bounded retry；禁止盲目重复、安装依赖、修改全局环境或无限重试。
- **FIELD_REPAIR**：测试已进入真实实现，根因位于当前 Goal 的授权写集。执行 `inspect → diagnose → repair → targeted retest → regression`；普通 assertion/error 不自动中止整个 Goal。
- **CONTROLLED_FIELD_LOOP**：同一 Goal 内若出现 `探测 → 局部问题 → bounded repair → targeted verification` 的同类有限循环，只要仍在授权 scope 且不改变架构或安全模型，允许包内继续；不得机械裂成连续 FIX 小包。
- **HARD_STOP**：仅用于真实边界，包括 secret/credential 或安全风险、数据完整性或真实产品断言失败且继续会产生错误结果、未知/越界写入、无法解释的外部 worktree mutation、未知 hang 且继续可能污染现场、必须突破授权范围、必须修改 `runtime/` 或 `schema/v0.1/`、新增 Schema 或改变权限模型、架构/产品第一性冲突、关键机器证据缺失且继续只能猜、不可逆或 destructive Git 风险、必须修改全局环境，或目标操作失败且不存在授权范围内的等价恢复路径。停止报告必须给出 `failed_operation`、`failure_class`、`evidence`、`why_not_retry`、`why_not_field_repair` 与 `blocked_remaining_work`。

已验证的现场例：`PATCH_CONTEXT_MISMATCH → FIELD_RETRY`；`WRONG_TEST_EXECUTION_CARRIER → FIELD_RETRY`；`TARGETED_TEST_FAILURE_IN_AUTHORIZED_SCOPE → FIELD_REPAIR`；`rg` exit 1 先判定是否仅为 no-match，不得仅按退出码 Hard Stop。战略层的 Goal、架构、授权与冻结边界仍由用户/ChatGPT 决定；Codex 只处理当前范围内的实现、测试和现场摩擦。

## Retired Runtime Capture

- Runtime Event / Runtime Capture 是历史探索，不再是 active product path，也不得被新 Agent 作为正式工程任务的必经入口。
- 历史说明保留在 `docs/RUNTIME_EVENT_PROTOCOL_V0_1.md` 与 `docs/RUNTIME_CAPTURE_BRIDGE_V0_1.md`，只用于解释被吸收的安全不变量。
- 保留的不变量：原子持久化、sanitized diagnostics、secret zero-footprint、provenance、authority discipline、receipt-before-delete 思想。
- Quant 侧旧 hooks 不在本仓库施工范围；只登记为 `CROSS_REPO_RETIREMENT_FOLLOWUP`。
