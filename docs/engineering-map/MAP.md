# EMH Engineering Map

> `map_version: 1.4.1`
> `source_head: 332e1390a4e2112637be14ceaf9f418d4bd2c73f`

本地图是 Engineering Memory Hub 的长期导航层，不是事实层或状态层。它帮助人和 AI 找到项目入口、合同、实现与测试；它不得承载或推断当前 Goal、当前 Phase、Next Action、约束、队列数量或工作树状态。

事实优先级保持不变：Canonical > Approved Receipt > Candidate > Engineering Map > 聊天或推测。当前状态必须通过 Bootstrap 与 Current Context Projection 恢复。

## Project Directory

`MAP.md` 的角色是 `HUMAN_READABLE_VIEW_OF_MAP_YAML`；`map.yaml` 是唯一机器导航源。先根据任务从 Project Directory 选择 Domain，再进入对应 Execution Locator；仅跨域任务跟随邻域，不默认加载全部详细地图。

| Domain | 何时进入 | Primary map |
| --- | --- | --- |
| `mcp_front_door` | Project Discovery、Bootstrap、MCP Front Door | `execution_locator.mcp_front_door` |
| `identity_access` | Actor、Project membership、transport authentication、AUTH support | `execution_locator.identity_access` |
| `context_recovery` | Recall、Health、Current Context Projection | `execution_locator.context_recovery` |
| `receipt_chain` | Receipt、Candidate、既有 Canonical promotion chain | `execution_locator.receipt_chain` |
| `evidence_provenance` | Evidence store/set、binary-safe intake、provenance | `execution_locator.evidence_provenance` |
| `goal_tree` | Goal lifecycle、Goal Tree、closed-Goal | `execution_locator.goal_tree` |
| `connector_transport` | MCP Server、Resident、Tunnel、transport lifecycle | `execution_locator.connector_transport` |
| `security_boundary` | Secret、authority、approval、human confirmation | `execution_locator.security_boundary` |
| `contracts` | Contract interpretation 与 implementation tracing | `execution_locator.contracts` |
| `tests` | Targeted verification 与正式 regression gate | `execution_locator.tests` |

## Project Asset Map

| 资产 | 职责 | 生命周期 / 边界 |
| --- | --- | --- |
| `AGENTS.md` | 固定项目身份、Bootstrap 第一条命令、地图指针 | 永久 Front Door；只放入口，不放完整协议 |
| `console/console_runtime/` | MCP、Bootstrap、Recall、Receipt Gateway、Candidate 生命周期、Goal Ledger / Projection、编排及 Transport / Resident integration | 活跃交互层；按地图定位后再修改 |
| `console/emh.py` | CLI 入口 | 活跃操作入口 |
| `console/console_runtime/actor_registry.py` | 已注册 AI Partner 身份名册 | 非 IAM、非岗位表、非权限矩阵；具体任务职责由 Task Card 决定 |
| `ingestion/` | 受控摄入、归一化、审批绑定与 Canonical commit | 活跃写链；语义受合同约束 |
| `runtime/` | Journal、Checkpoint、SQLite、FTS、Read Model | 冻结 Canonical 核心；导航层不得修改 |
| `schema/v0.1/` | Canonical JSON Schema | 冻结合同；导航层不得修改 |
| `canonical-main/` | Journal、checkpoint、SQLite、FTS 与 evidence | 最终事实存储；只能由批准后的既有写链追加 |
| `console/run/` | Candidate、Gateway audit、registry、token 与运行数据 | 非 Canonical 运行态；导航层不得写入 |
| `docs/contracts/` | 人类可读协议与边界 | 规则层；修改必须有精确授权 |
| `tests/` | ingestion、runtime、console、MCP、schema、goal0、goal ledger 验证 | 验证层；不等于 Git 或 Canonical closeout |
| `tools/run_tests.ps1` | 正式测试入口 | `targeted` 仅定向；`full` 使用 ingestion unittest discover，并显式执行 pytest-style structured secret test |
| `shadow/`、`e2e/`、`fixtures/`、`sandbox/` | 遗留、回归与考古资产 | 非当前事实源；处置需专项裁决 |

## Flow Map

读取链：

```text
MCP / CLI
  -> Bootstrap
  -> Project Context
  -> Recall(CURRENT_CONTEXT)
  -> Inspect / Projection
```

Bootstrap 恢复当前状态；地图只提供 `engineering_map_pointer`，不得把整张地图塞入 Current Context，也不得用地图填补 `EVIDENCE_GAP`。

Current Context 使用显式 `MAINLINE_NAVIGATION` 选择 Primary Mainline；仅在没有有效显式 Anchor 时保留 legacy `/goal_id` fallback。`lane_state` 闭集为 `ACTIONABLE`、`EXTERNAL_WAIT`、`INTERNAL_BLOCKED`，只读取显式字段。Bootstrap additive 投影有界 `parallel_lanes`，不回填历史 lane，也不引入 priority、score 或 scheduler。

写入链：

```text
Engineering Task
  -> Executor Receipt
  -> Receipt Gateway
  -> Candidate
  -> Human digest-bound Approval
  -> Canonical
  -> Projection / Readback
```

Agent 是 evidence producer，不是 Canonical writer。Receipt 不是 Durable Canonical Memory；Candidate 只有经过人工、digest-bound 的批准后才可能进入既有 Canonical 写链。

## Source Of Truth Map

| 对象 | 事实来源 | 导航说明 |
| --- | --- | --- |
| 代码 | Git | 以明确 HEAD 与 worktree 证据为准 |
| 工程事实 | Receipt | 仍需 Gateway 校验，不自动成为最终事实 |
| 审核内容 | Candidate | 仅待审核载体 |
| 最终事实 | Canonical | `canonical-main/` 中的 append-only 事实 |
| 当前展示 | Projection | Canonical 的派生当前读面，可重建 |
| 规则 | Contract | `docs/contracts/`、Canonical 合同与机器校验共同约束 |

README、地图、handoff snapshot、聊天与 AI 自报均不能替代上述事实源。

## Lifecycle Map

### Receipt

```text
produce -> console/emh.py validate-receipt -> Human / Review Gate
        -> submit to Gateway
        -> REVIEW_REQUIRED | ACCEPTED (idempotent replay)
        -> CONFLICT | REJECTED | RETRYABLE_ERROR
```

Receipt 必须显式携带 `project_id`；Room 由 Canonical 唯一解析。冲突保留为 `CONFLICT` 或 `EVIDENCE_GAP`，禁止补写统一叙述。

正式提交统一通过共享 Receipt Gateway 检查 `actor_registry.py` 中的 registered / enabled 身份。Registry 只确认 AI Partner 身份，不分配永久岗位、任务职责或写权限。

Receipt 本地 normalization / schema / identity 校验的唯一标准入口：

```powershell
.\.venv\Scripts\python.exe .\console\emh.py validate-receipt --file <receipt.json>
```

`receipt_schema.py` 继续是 implementation locator；外部执行者不直接 import，也不配置
`PYTHONPATH`。验证命令不提交 Receipt、不创建 Candidate、不写 Canonical。

### Candidate

```text
DETECTED -> PREPARED -> READY_FOR_REVIEW
                         -> APPROVED -> existing Canonical commit path
                         -> REJECTED
             \-> FAILED
```

`READY_FOR_REVIEW` 不等于批准、摄入或 Canonical mutation。

### Canonical

Canonical 只由既有 `IngestionPipeline` 事实路径或既有 `RelationWork` 关系路径写入；二者都受人工批准与 digest binding 约束，禁止建立第三条 journal writer。

## Relationship Map

| 合同 / 入口 | 实现定位 | 输出 |
| --- | --- | --- |
| `docs/EMH_BOOTSTRAP_V1.md` | `bootstrap.py`、`projects.py`、`recall.py` | `ENGINEERING_CONTEXT_READY` / fail-closed 诊断 |
| `docs/contracts/EMH_MCP_USAGE_PROTOCOL_V1.md` | `mcp_server.py`、`orchestrator.py` | 受策略与审计约束的 MCP 工具面 |
| `docs/contracts/ENGINEERING_FACT_RECEIPT_V1.md` | `console/emh.py validate-receipt`、`receipt_schema.py`、`receipt_gateway.py` | 本地 validation、Gateway result 与 Candidate |
| `docs/contracts/EMH_SUBMISSION_PROTOCOL_V1.md` | `receipt_gateway.py`、`write_loop.py` | Receipt-first 提交链 |
| `docs/CANONICAL_MEMORY_CONTRACT_V0_1.md` | `ingestion/`、`runtime/`、`schema/v0.1/` | Canonical journal 与派生读面 |
| Write Front Door 机器合同 | `write_frontdoor_contract.py` | 可发现的写入约束；不授予写权限 |
| Goal Tracking 合同 | `goal_ledger.py` | append-only、可重建的非 Canonical ledger |
| `docs/contracts/EMH_OPERATIONAL_GOAL_TRACKING_V1.md` | `goal_ledger.py`、`goal_projection.py`、`receipt_schema.py::_goal_node` | Goal Ledger 与只读 Goal Tree 投影；`EMH_GOAL_NODE_V1` 无 phase 字段 |
| `docs/contracts/PROJECT_REGISTRY_V1.md` | `projects.py`、`OrchestratorGateway.project_discover` | fail-closed Project Discovery 与 Registry |
| Exact Goal lookup response bound | `orchestrator.py::_exact_lookup`、`mcp_server.py::_bounded_exact_lookup_result` | exact identity、bounded history summary、omission counts 与实际 MCP envelope 硬门 |
| `docs/contracts/EMH_HUMAN_CONFIRMATION_BRIDGE_V1.md` | `relation_work.py::confirm_local` | operation-bound / one-shot / TTL-bound 人工确认 |
| `docs/contracts/EMH_EVIDENCE_SET_V1.md` | `ingestion/evidence_set.py` | immutable Evidence Set validation 与 manifest binding |

## Execution Locator Index

本表是机器地图 `execution_locator` 的人工索引。详细路径、合同与测试集合以 `map.yaml` 为导航载体；两张地图共享同一版本与 `source_head`，但都不承担当前状态。

| Locator key | Area | 基础职责 |
| --- | --- | --- |
| `mcp_front_door` | MCP / Front Door | 项目身份解析、只读 Bootstrap、MCP 编排、exact Goal 与 Write Contract bounded response 入口 |
| `identity_access` | Identity / Access | Actor identity、Project membership、transport authentication 与 principal binding |
| `context_recovery` | Context Recovery | Scoped Recall、显式 Mainline Navigation、`lane_state` 与有界 parallel lane 的 fail-closed Current Context Projection |
| `receipt_chain` | Receipt / Candidate / Canonical Write Chain | 只定位既有受控写链，不授予 Receipt、Candidate 或 Canonical 权限 |
| `evidence_provenance` | Evidence / Provenance | Evidence storage、Evidence Set、binary-safe intake 与 provenance |
| `goal_tree` | Goal / GoalTree | Append-only Goal Ledger、只读 Goal Tree 投影与 Goal Node 校验 |
| `connector_transport` | Connector / Transport / Resident | MCP 工具暴露、编排处理器及 transport / resident 层导航 |
| `security_boundary` | Security / Authority Boundary | 机器执行的授权、安全、审批与人工确认边界导航 |
| `contracts` | Contract Layer | 人类合同与机器合同入口 |
| `tests` | Verification | 定向验证与正式 full suite 入口 |

`receipt_chain.secret_gate` 是 `SECRET_BLOCKED` 的固定导航入口，依次定位 Receipt
submit entry、统一 classifier、structured classifier、冻结规则、audit sanitizer、
durable audit、聚焦测试与本地 safe diagnostic。该 locator 只用于导航，不表示真实
Receipt 已提交，也不表示 Fresh Window 已通过。

`mcp_front_door.exact_lookup_response_bound` 是 exact Goal bounded response 的固定导航
入口，定位一次性 Goal snapshot 聚合、最终实际 MCP envelope 测量、合同与两组回归测试。
它只负责 exact lookup；`goal_evidence` 与 Recall HISTORY 的深历史 wire bound 不在该
capability anchor 内。

`mcp_front_door.write_contract_response_bound` 定位 Write Contract 的最终实际 MCP
`CallToolResult` 测量、合同与回归测试。`FULL` 绑定正式 `MAX_TOOL_STRING_CHARS` hard
bound；focused section 继续保留各自的产品预算。

### Test Import Topology

正式全量入口保持：

```powershell
.\tools\run_tests.ps1 -Python <python.exe> -Suite full
```

`ingestion/` 是生产包，正常解析必须指向 `ingestion/__init__.py`。
`tests/ingestion/` 不设置 package marker；其 unittest 入口是
`python -m unittest discover -s tests/ingestion -p "test_*.py"`。pytest-style 的
`tests/ingestion/test_structured_secret_classification.py` 由正式 runner 显式纳入
pytest 清单，避免 unittest 静默跳过普通测试函数。

若 pytest collection 报告 `ingestion.sensitivity` 不存在，先定位
`FRICTION-007`：检查 `tests/ingestion/__init__.py` 是否被重新引入，以及正式 runner
是否仍使用 `discover -t .`；禁止用 `PYTHONPATH` 或全局 pytest 配置绕过。

## Historical Evidence Index

| 名称 | 路径 | 状态 | Why |
| --- | --- | --- | --- |
| Genesis bootstrap | `docs/genesis-bootstrap/` | FROZEN_EVIDENCE | digest-bound 首 Room 历史证据；禁止修改 |
| Goal 0 fixtures | `fixtures/goal0/` | FROZEN_EVIDENCE | 历史验证事实 |
| Runtime Capture protocols | `docs/RUNTIME_EVENT_PROTOCOL_V0_1.md`、`docs/RUNTIME_CAPTURE_BRIDGE_V0_1.md` | RETIRED | 只解释被保留的安全不变量 |
| Shadow | `shadow/` | LEGACY_NON_CANONICAL | 遗留实验；处置需专项裁决 |
| E2E / sandbox | `e2e/`、`sandbox/` | HISTORICAL | 回归与考古用途 |
| Work mode marker | `work_mode.json` | STALE_NON_AUTHORITATIVE | 不得复活为当前状态源 |

## Friction Registry Index

本节只保存索引；不得粘贴聊天原文、临时诊断或单次测试输出。

| ID | 名称 | 类型 | 状态 | 路径 |
| --- | --- | --- | --- | --- |
| FRICTION-001 | Fresh Window Project Discovery Block | NAVIGATION_GAP | ADDRESSED_BY_FRONT_DOOR | `AGENTS.md` |
| FRICTION-002 | Engineering Map Missing | KNOWLEDGE_NAVIGATION_GAP | ADDRESSED_BY_MAP | `docs/engineering-map/` |
| FRICTION-003 | Contract Discovery Gap | AI_TOOLING_GAP | INDEXED_FOR_FOLLOWUP | `docs/contracts/EMH_MCP_USAGE_PROTOCOL_V1.md` |
| FRICTION-004 | Execution Carrier Discovery Gap | EXECUTION_CARRIER_DISCOVERY_GAP | ADDRESSED_BY_CANONICAL_VALIDATION_ENTRY | `console/emh.py validate-receipt` |
| FRICTION-005 | Receipt Git Evidence Semantic Collision | RECEIPT_GIT_EVIDENCE_SEMANTIC_COLLISION | ADDRESSED_BY_FIELD_SEMANTIC_SEPARATION | `docs/contracts/ENGINEERING_FACT_RECEIPT_FIELD_GUIDE_V1.md` |
| FRICTION-006 | Secret-blocked Submission Classification Gap | SECRET_BLOCKED_SUBMISSION_CLASSIFICATION_GAP | ADDRESSED_BY_STRUCTURED_SECRET_CLASSIFICATION | `receipt_chain.secret_gate` |
| FRICTION-007 | Pytest Package Shadowing And Import Entry Gap | PYTEST_PACKAGE_SHADOWING_AND_IMPORT_ENTRY_GAP | ADDRESSED_BY_TEST_IMPORT_TOPOLOGY_ALIGNMENT | `tools/run_tests.ps1`、`tests/ingestion/` |
| FRICTION-008 | Areas And Execution Locator Drift | AREAS_VS_EXECUTION_LOCATOR_DRIFT | ADDRESSED_BY_DIRECTORY_AND_MAP_SET_INVARIANT | `project_directory`、`areas`、`execution_locator` |
| FRICTION-010 | AUTH-3 Support Evidence Navigation Gap | AUTH3_SUPPORT_EVIDENCE_NO_NAVIGATION_ENTRY | ADDRESSED_BY_IDENTITY_ACCESS_DOMAIN | `execution_locator.identity_access` |

## 使用与刷新纪律

新窗口先从 `AGENTS.md` 获得固定项目身份并执行 Bootstrap；只有施工或修改任务才按需读取 `map.yaml` 的对应 area。架构级变更收口必须核对 locator、test、do-not-touch 与 change-impact 段是否漂移，并更新 `source_head`。日常任务不得把阶段状态随手写入地图。
