# Engineering Memory Hub

Engineering Memory Hub（EMH）在工程完成或暂停后读取已有材料，将有来源、可审核的工程总结发布为未来 AI 可回读的长期记忆。

```text
Existing Engineering Materials
            ↓
Material Intake（取料）
            ↓
Memory Synthesis（炒菜）
            ↓
Memory Publishing（上菜）
            ↓
Fresh AI / Future Chat Readback
```

工程不需要为了 EMH 改变执行方式。Goal、Task Card、Guard、Runtime Event、emitter、daemon 或 resident worker 都不是正式主线的前置条件；延迟整理是正常产品行为。

## 当前架构

| 层 | 入口 | 责任 |
|---|---|---|
| Material Intake | `ingestion/` | 普通项目材料、Git 历史与 handoff；exact bytes、SHA-256、来源身份、UTF-8/size、secret gate、批量逐项隔离 |
| Memory Synthesis | `ingestion/synthesis.py` + `console/console_runtime/write_loop.py` | 多材料归纳、冲突与 `EVIDENCE_GAP` 保留、Candidate、人工 review/approve |
| Memory Publishing | frozen `runtime/` + `readmodel/` | Journal、Checkpoint、SQLite、FTS、Read Model、Publish Gate |
| Readback | `console/console_runtime/recall.py` + API/MCP | Current / History / Why / Decision / Evidence / Provenance / Timeline |

Active architecture source：[`docs/POST_HOC_MEMORY_MAINLINE_V1.md`](docs/POST_HOC_MEMORY_MAINLINE_V1.md)。Canonical 合同：[`docs/CANONICAL_MEMORY_CONTRACT_V0_1.md`](docs/CANONICAL_MEMORY_CONTRACT_V0_1.md)。

## 安全与权威边界

- Adapter 只获取来源并形成统一 envelope；不直接写 canonical。
- Secret rejection 保持 zero-footprint；未知或矛盾事实不得静默折成成功结论。
- Agent interpretation 不等于 Human Ruling，人工批准也不自动改变来源 authority。
- Canonical write 只通过既有受控 pipeline；approval 与 candidate/review-packet digest 绑定。
- `runtime/` 与 `schema/v0.1/` 是冻结核心；派生 Read Model 可重建，Publish Gate 独立校验。
- generated 与最终 publish tree 均由同一独立字节级 sanitization oracle 校验；语义 gate 不能替代敏感内容 gate。

## 测试执行合同

从仓库根运行 `tools/run_tests.ps1 -Python <python.exe> -Suite full`。也可显式设置 `EMH_TEST_PYTHON`，或使用项目本地 `.venv\Scripts\python.exe`；runner 不猜 PATH、不自动安装依赖或创建环境。`-Suite targeted` 只运行本轮 Material Mainline 定向回归，不能替代 full closeout evidence。

## 历史路线

Runtime Event / Runtime Capture 已退出 active product path。两份原协议文档仅作为历史记录，说明曾经探索的安全不变量；旧 capture CLI、activation mode、emitter/collector/outbox wiring 不是当前入口。

GOAL-0 fixture、旧 catalog、历史 final reports 与旧 E2E 仍可用于回归和考古，但不代表当前产品事实。
