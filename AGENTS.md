# AGENTS.md — Engineering Memory 本地 Front Door

```yaml
project_identity: Engineering Memory Hub
project_id: project:engineering-memory
bootstrap_command: .venv\Scripts\python.exe console\emh.py bootstrap --project project:engineering-memory
engineering_map_pointer: docs/engineering-map/map.yaml
```

新 AI 第一跳：先使用上述显式 `project_id` 执行只读 Bootstrap；仅当任务涉及施工或修改时，才按需读取机器地图中的对应 `execution_locator` 区域。地图只负责导航，不代表当前工程状态，也不得覆盖 Canonical 或 Current Context。

> 本文件是本项目永久入口与执行边界；具体协议沿下列入口读取。
> ChatGPT 新窗口读入口：`docs/EMH_BOOTSTRAP_V1.md`。
> Executor 入口：`docs/EMH_EXECUTOR_FRONTDOOR_V1.md`。

## 授权、角色与治理适用范围

- 本项目的执行权限来自 Owner 当前指令、任务卡和正式合同。型号只表示工作分配，不授予审批权；不得因为用户级模板或历史记录写着某个旧型号而阻止已获授权的执行体。执行、独立复核与人工裁决按本轮明确分工，不能由执行体自行兼任尚未授权的审批角色。
- 使用完整模型名称。分别记录 `requested_model`、`observed_model`、`model_evidence_source`；实际型号只接受可见客户端配置或可信运行元数据，不可观测时为 `UNKNOWN`。`CODEX`、`DEEPSEEK`、`WEB_CHATGPT` 等 Actor 只作 provenance，模型自述和 Actor 名称均不能证明实际型号；不反向改写历史记录。
- Owner 可以授权依据工程事实修订治理文件。执行前列明实际写集、禁止范围及适用 AGENTS 链；任务授权可明确允许将直接相关文件纳入开发范围，新增路径先记入精确清单并说明关联，不能自行突破冻结核心或禁止路径。精确路径卡仍按其 allowlist 执行。
- 治理修订不得成为 Agent 自行撤销安全规则的通用例外：平台/工具审批、秘密、系统权限、Human HIGH、Canonical writer 和明确生产边界持续有效。真实拒绝不能通过换工具、换身份、改名或要求用户代跑同一被拒效果规避。
- 治理候选须说明 base/commit、独立复核状态与拟应用位置；提交隔离分支不等于已对主仓、其他 worktree 或并发执行体生效。应用与交班须有明确范围，不批量同步用户级或其他项目规则。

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
- 阶段 `PASS_FINAL/CLOSED`、父 Goal closeout、Git commit、主分支集成、push 和生产激活分别取证、分别声明。阶段记录须明确 `phase` 与父 Goal 状态；只关闭阶段时不得选用 `GOAL_CLOSEOUT`。正式记录类型以实时合同为准，缺失时保留缺口，不手改投影或推断 parentage。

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
- 正式产品 full 入口：仓库根执行 `tools/run_tests.ps1 -Python <python.exe> -Suite full`；也可显式设置 `EMH_TEST_PYTHON`。所需验证由改动和任务合同决定，纯治理文档使用规则场景、链接与 diff 检查，不因此强制产品 full 或生产重启。解释器须用核验后的明确路径；本地环境按下节准入。
- Handoff Snapshot 只能保存 pointer/context，不得进入 CURRENT 或成为第二事实源。
- Raw Material Synthesis 仅作 legacy/recovery/unstructured fallback；禁止继续扩展万能 parser。

## 项目本地环境准入

已授权的构建、测试、验证确需环境时，执行体可在已注册或明确授权的 project/worktree 内自主创建或修复隔离环境，同时满足：

1. 使用已有官方 bootstrap 和足够固定、来源可核验的依赖合同；已有 lock/hash 必须遵守。缺包只补已批准的精确身份，禁止重解析 latest、擅改锁文件或安装未知依赖。缺少可信合同则报告具体缺口。
2. 核验解释器版本、架构、来源与依赖身份，优先可信缓存。安装依赖可能执行代码，不能仅凭“项目本地”推定可信；安装前明确仓外缓存、临时输出及副作用范围。
3. 不更改系统级 Python、共享 PATH、服务、驱动、共享 ACL、认证材料或安全策略；需要这些效果时取得额外明确权限。不得整体搬运别人的 venv 冒充当前环境。
4. 继续通过正式 source-carrier、rootdir、依赖与 SC/G1 路径门。可核验并绑定已存在的合格根或过程级环境变量；不得伪装路径、篡改环境描述或降低守卫。秘密不得进入日志、候选或 Canonical。
5. 分别记录测试解释器、依赖来源、源码 rootdir 与模型 provenance。使用其他 worktree 的解释器须披露并证明实际模块来源及门禁；路径来源本身既不证明有效，也不自动证明无效。

## 本地施工现场处置

`command exit != 0` 本身不等于任务失败，也不自动等于 `HARD_STOP`。本项目不采用用户级通用模板中的“命令失败立即停止”作为唯一判断。失败后先检查是否产生部分写入，再判断失败性质、工程事实影响、授权范围内的恢复路径，以及继续是否会污染现场、伪造事实或突破安全边界；任何现场处置都不得扩大本轮授权效果、覆盖禁止范围、修改冻结核心或改变产品路线。禁止用 `COMMAND_FAILED → IMMEDIATE_TASK_STOP` 代替工程判断，也禁止为了继续而绕过安全门。

- **NOTE_ONLY**：`rg` / grep / find 无匹配、预期探测空结果、展示性提示或不影响后续机器事实的普通噪声。若命令语义本就是“查有没有”，`NO_MATCH != EXECUTION_FAILURE`；记录后继续。
- **FIELD_RETRY**：工具或执行载体的可恢复摩擦，尚未证明产品错误。诊断脚本、调用参数、测试 fixture、合格根绑定、过程级环境变量、短时锁竞争与正式幂等重试可在既定权限内自主处理；依赖修复遵守本地环境准入。每次重试须有目的、次数/时间上限或新证据，稳定相同拒绝不得无限重试；仅等待正常锁释放，不强制破锁。超时先回读效果再重放同一请求，不换 submission key 掩盖未知效果。
- **FIELD_REPAIR**：测试已进入真实实现，根因位于当前 Goal 的授权写集。执行 `inspect → diagnose → repair → targeted retest → regression`；普通 assertion/error 不自动中止整个 Goal。
- **CONTROLLED_FIELD_LOOP**：同一 Goal 内若出现 `探测 → 局部问题 → bounded repair → targeted verification` 的同类有限循环，只要仍在授权 scope 且不改变架构或安全模型，允许包内继续；不得机械裂成连续 FIX 小包。
- **开发与精确激活**：开发包可在已授权开发范围内修复直接相关的实现、测试和合同，不因流程未逐步预写而逐项请示；精确生产激活只消费审核过的冻结字节，发现必须改源码时停止相应现场变更、形成新的修复候选，禁止以 loop 热补。保留首次失败、归因置信度及修复后验证，最后一次绿色不能覆盖失败历史。
- **HARD_STOP**：仅用于真实边界，包括 secret/credential 或安全风险、数据完整性或真实产品断言失败且继续会产生错误结果、未知/越界写入、无法解释的外部 worktree mutation、未知 hang 且继续可能污染现场、必须突破授权范围或修改本卡冻结/禁止的 `runtime/`、`schema/v0.1/` 等路径、未经授权新增 Schema 或改变权限模型、架构/产品第一性冲突、关键机器证据缺失且继续只能猜、不可逆或 destructive Git 风险、未经授权修改全局环境，或目标操作失败且不存在授权范围内的等价恢复路径。停止报告必须给出 `failed_operation`、`failure_class`、`evidence`、`why_not_retry`、`why_not_field_repair` 与 `blocked_remaining_work`。边界只阻断受影响工作项，其他已授权且独立的工作可继续。

主仓已有 dirty 时保留原字节与来源，采用隔离施工；禁止将 reset/stash/clean 或整理整个仓库作为开工前提。重启后 PID、端口或 boot 观察变化不直接证明损坏；先走正式只读身份与效果检查。自动恢复、任务 enable、服务重启与解除 containment 必须各自有持续有效的正式许可，不能从旧成功记录推导。

已验证的现场例：`PATCH_CONTEXT_MISMATCH → FIELD_RETRY`；`WRONG_TEST_EXECUTION_CARRIER → FIELD_RETRY`；`TARGETED_TEST_FAILURE_IN_AUTHORIZED_SCOPE → FIELD_REPAIR`；`rg` exit 1 先判定是否仅为 no-match，不得仅按退出码 Hard Stop。战略层的 Goal、架构、授权与冻结边界仍由用户/ChatGPT 决定；Codex 只处理当前范围内的实现、测试和现场摩擦。

## Retired Runtime Capture

- Runtime Event / Runtime Capture 是历史探索，不再是 active product path，也不得被新 Agent 作为正式工程任务的必经入口。
- 历史说明保留在 `docs/RUNTIME_EVENT_PROTOCOL_V0_1.md` 与 `docs/RUNTIME_CAPTURE_BRIDGE_V0_1.md`，只用于解释被吸收的安全不变量。
- 保留的不变量：原子持久化、sanitized diagnostics、secret zero-footprint、provenance、authority discipline、receipt-before-delete 思想。
- Quant 侧旧 hooks 不在本仓库施工范围；只登记为 `CROSS_REPO_RETIREMENT_FOLLOWUP`。
