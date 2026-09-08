# Engineering Memory Hub

Engineering Memory Hub（EMH）接收执行 AI 主动提交的结构化工程事实回执，经项目隔离与证据校验后进入同一 Receipt Gateway。机器合同完整、非 `MANUAL` 的 routine record 由 `EMH_MACHINE_CONTRACT` 通过既有 digest-bound WriteLoop/Pipeline 自动晋升；`MANUAL`、机器合同不完整或真正 high-impact 的操作仍停在人类确认边界。

```text
Engineering Task → Executor AI → ENGINEERING_FACT_RECEIPT_V1
    → Receipt Gateway → Project/Room Binding → Candidate
    → routine machine-contract promotion | MANUAL/high-impact human boundary
    → Canonical/Journal → Read Model → Future AI Readback
```

执行 AI 只负责交账，不负责宣布 Canonical truth。工程仍不依赖 Runtime Event、emitter、daemon 或 resident worker；EMH Core 不增加 mandatory LLM。

Executor 稳定入口：[`docs/EMH_EXECUTOR_FRONTDOOR_V1.md`](docs/EMH_EXECUTOR_FRONTDOOR_V1.md)。Receipt 合同：[`docs/contracts/ENGINEERING_FACT_RECEIPT_V1.md`](docs/contracts/ENGINEERING_FACT_RECEIPT_V1.md)。提交协议：[`docs/contracts/EMH_SUBMISSION_PROTOCOL_V1.md`](docs/contracts/EMH_SUBMISSION_PROTOCOL_V1.md)。未来项目接入与历史捕获的标准入口：[`docs/EMH_ROUTINE_CAPTURE_PIPELINE_V1.md`](docs/EMH_ROUTINE_CAPTURE_PIPELINE_V1.md)。Conversation extraction 的唯一协议来源：[`docs/EMH_CONVERSATION_EXTRACTION_PROTOCOL_V1.md`](docs/EMH_CONVERSATION_EXTRACTION_PROTOCOL_V1.md)。

## 当前架构

| 层 | 入口 | 责任 |
|---|---|---|
| Receipt Intake | `console/console_runtime/receipt_gateway.py` | 固定信封、项目解析、Room 硬绑定、digest/重放、baseline/Git 冲突、transport/ingestion 分层 |
| Controlled Admission & Promotion | `console/console_runtime/write_loop.py` + `ingestion/` | 既有 envelope/sensitivity/admission/normalize、Candidate、routine machine-contract promotion 与保留的人类确认边界 |
| Memory Publishing | frozen `runtime/` + `readmodel/` | Journal、Checkpoint、SQLite、FTS、Read Model、Publish Gate |
| Readback | `console/console_runtime/recall.py` + API/MCP | Current / History / Why / Decision / Evidence / Provenance / Timeline |

Raw material intake/synthesis 继续作为 legacy import、recovery 和 unstructured fallback，不是正常 Receipt 主链。Canonical 合同：[`docs/CANONICAL_MEMORY_CONTRACT_V0_1.md`](docs/CANONICAL_MEMORY_CONTRACT_V0_1.md)。

Legacy fallback 的兼容链继续保留：`Material Intake（取料） → Memory Synthesis（炒菜） → Memory Publishing（上菜）`。该链用于旧项目导入和非结构化材料恢复，不参与正常 Receipt-first CURRENT 判定。

## 安全与权威边界

- Adapter 只获取来源并形成统一 envelope；不直接写 canonical。
- Secret rejection 保持 zero-footprint；未知或矛盾事实不得静默折成成功结论。
- Agent interpretation 不等于 Human Ruling，人工批准也不自动改变来源 authority。
- Canonical write 只通过既有路径 A（事实类 `IngestionPipeline._commit`）或路径 B（RELATION `RelationWork._commit_record`）；Receipt Gateway 不建路径 C，approval 继续绑定 candidate/review-packet digest。
- `runtime/` 与 `schema/v0.1/` 是冻结核心；派生 Read Model 可重建，Publish Gate 独立校验。
- generated 与最终 publish tree 均由同一独立字节级 sanitization oracle 校验；语义 gate 不能替代敏感内容 gate。

## 测试执行合同

从仓库根运行 `tools/run_tests.ps1 -Python <python.exe> -Suite full`。也可显式设置 `EMH_TEST_PYTHON`，或使用项目本地 `.venv\Scripts\python.exe`；runner 不猜 PATH、不自动安装依赖或创建环境。`-Suite targeted` 只运行本轮 Material Mainline 定向回归，不能替代 full closeout evidence。

## 历史路线

Runtime Event / Runtime Capture 已退出 active product path。两份原协议文档仅作为历史记录，说明曾经探索的安全不变量；旧 capture CLI、activation mode、emitter/collector/outbox wiring 不是当前入口。

GOAL-0 fixture、旧 catalog、历史 final reports 与旧 E2E 仍可用于回归和考古，但不代表当前产品事实。
