# EMH Runtime Event Protocol V0.1

> Canonical Protocol Source（GOAL-EMH-NATURAL-MEMORY-FORMATION-1 / Package A）
> 契约 ID：`EMH_RUNTIME_EVENT_V0_1`

本协议是 EMH 自然记忆形成的第一层：标准工程事件通过**统一入口**被校验、
过滤、去重并进入现有 Candidate 流程。本协议**不是** Journal envelope 的
替代品，**不建立**第二套 canonical schema，Collector **不是新的事实源**。

```text
Local Runtime Event
        ↓
Common Runtime Event Contract（EMH_RUNTIME_EVENT_V0_1）
        ↓
Generic Emitter（本地校验）
        ↓
Generic Collector（validate → noise → dedup → mapping → intake）
        ↓
Existing Candidate Pipeline（EMH_MEMORY_CANDIDATE_V1；人工 approve 保留）
```

## 1. Event Envelope（最小化）

```yaml
runtime_event_version: "0.1"      # required
event_type:                        # required；白名单见 §3
source_type:                       # required；4 类分类见 §2
occurred_at:                       # required；ISO-8601
summary:                           # required；非空字符串
project_id: room_id: goal_id: task_id:   # optional（Runtime/Collector 上下文）
actor: source_ref:                 # optional
evidence_refs: metadata:           # optional
```

- 不要求所有 optional 字段都有值；
- 未知字段一律拒绝（fail closed，防止拼写错误静默通过）；
- `supersedes` 不允许成为普通字段——关系变更必须走现有 Relation 机制；
- 事件本身（canonical JSON bytes）即 evidence 的 exact source bytes，
  进入既有受控 envelope store；Candidate JSONL 只存 source ref/hash。

## 2. Source Classification（4 类）

| 分类 | 语义 | 受控通道 |
|---|---|---|
| `MACHINE_GENERATED` | Git / PowerShell / Execution Guard / 测试程序 / 文件系统 / 未来受控 runtime | RuntimeReceiptAdapter（`RUNTIME_RECEIPT`） |
| `AGENT_REPORTED` | Codex / DeepSeek / Gemini / MiMo / Hermes / Future Agent；**不得自动提升 authority** | AgentReportAdapter（`AGENT_REPORT`，authority_hint 固定 `AGENT_INTERPRETATION`） |
| `HUMAN_RULING` | DECISION / SCOPE_CHANGED approval / GOAL_CLOSED / GOAL_REOPENED 等治理裁决；本包不自动生成 | **拒绝自动 intake**（人工通道） |
| `DERIVED` | 由已有事实推导的系统性事件 | RuntimeReceiptAdapter；**不得升级为 Human Ruling** |

## 3. Event Type 白名单与 Candidate 映射

| Event Type | Candidate Type |
|---|---|
| TASK_STARTED / TASK_BLOCKED / TASK_RESUMED / SCOPE_CHANGE_REQUESTED / SCOPE_CHANGED / BASELINE_VERIFIED / WORKTREE_VERIFIED | `RUNTIME_OBSERVATION` |
| TASK_COMPLETED / GIT_CLOSEOUT / GOAL_CLOSED / GOAL_REOPENED | `TASK_CLOSEOUT` |
| DECISION | `DECISION` |
| READONLY_VERDICT / REDTEAM_VERDICT | `RUNTIME_OBSERVATION`（verdict 只是 evidence producer 输出） |

禁止为 Runtime Event 复制新 Candidate 类型（无 `TASK_STARTED_CANDIDATE` 等）。
`PASS` 三个字符**不自动创建 Current Fact / Promotion / GOAL_CLOSED**。

## 4. Collector 职责与禁止

职责仅限：receive → validate → noise_filter → semantic_dedup →
event_to_candidate_mapping → existing intake。

禁止：auto approve / auto promote / auto supersede / auto close goal /
auto judge PASS / auto judge Agent 正确性 / 直接 Journal append /
直接 SQLite write / 直接 Read Model write。

## 5. Noise Filter v0（保守机械过滤）

- 第一层降噪 = **显式 event_type 白名单 + 显式 producer emission**
  （Collector 不监听终端所有文本；只有主动送入标准 Envelope 的事件才进入）；
- 第二层 = 保守机械模式：`rg no match` / single shell quoting error /
  pytest running/collecting/progress / temporary debug output /
  temporary SQL print / one-off retry / 命令回显提示符；
- `metadata.noise: true` 显式标记直接过滤；
- 不做复杂 AI 判断。

## 6. Semantic Dedup（Runtime Event 级最小去重）

- stable event key = SHA-256(JCS({event_type, project_id, goal_id, task_id,
  source_ref, occurred_at}))；缺失字段以空串规范化；
- ledger：`console/run/runtime_event_ledger.jsonl`（非 canonical，可重建）；
- 目标：同一 emitter 因 retry 重发同一事件，不产生重复 Candidate；
- 不设计复杂全局 matching engine；首版不做跨进程原子化（顺序 retry 已覆盖）。

## 7. Dry-run / Observe-only

`dry_run` 必须零写入（不创建 Candidate、不写 Journal、不写 ledger、不修改
canonical / Read Model），但可查询 ledger 报告 duplicate。receipt 字段：
`accepted / event_type / source_type / mapped_candidate_type /
noise_filtered / duplicate / candidate_would_be_created / reason /
candidate_id / dry_run / event_key`。

## 8. 边界（Package A）

- 不接真实 AI 触发器（Codex / DeepSeek / Gemini / MiMo / Hermes 配置、
  终端监听、聊天解析、memory bridge 全部禁止，属下一包）；
- 不接 Execution Guard / M2-4A（禁止修改 D:\quant-research-workbench）；
- 不修改 Journal / checkpoint / projection / readmodel / canonical-main /
  github-readmodel；不引入 daemon / broker / Redis / Kafka / 新数据库；
- Runtime Event 进入 Candidate 后仍走 prepare → review → approve
  （AUTO_APPROVE = FORBIDDEN）；成功标准是事件自然进入 Candidate 层，
  而非全自动写进长期记忆。

## 9. 实现入口

- 契约/校验：`console/console_runtime/runtime_events/contract.py`
- 采集器：`console/console_runtime/runtime_events/collector.py`
- 去重：`console/console_runtime/runtime_events/dedup.py`
- 发射器：`console/console_runtime/runtime_events/emitter.py`（Python API +
  最小 CLI：`python -m console_runtime.runtime_events.emitter emit ...`）
- WriteLoop 受控通道：`WriteLoop.intake_runtime_receipt`
  （`console/console_runtime/write_loop.py`，镜像 intake_agent_report 模式）
- 合成 fixture：`fixtures/runtime_events/fixtures.json`
