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
  锁目录：同父目录下 `.runtime_event_ledger.jsonl.lock/`（WriterLock，常驻）；
- 目标：同一 emitter 因 retry 重发同一事件，不产生重复 Candidate；
  **同一机器多 producer 进程并发提交同一事件，至多一个 Candidate**；
- 跨进程原子化采用 claim-first 协议（Pre-B §19-§23）：
  - `claim(event)`：进程锁内 reload ledger → 检查 stable key（PENDING /
    CONFIRMED 均视为已受理）→ 追加 PENDING 行 → fsync；只有 claim 成功者
    才允许进入 Candidate intake；
  - `confirm(event, candidate_id)`：intake 成功后 PENDING → CONFIRMED；
  - `release(event)`：intake 明确失败 → 删除 PENDING 行，允许安全 retry；
  - crash/orphan 恢复：进程 crash 由 OS 释放文件锁；残留 PENDING 行超过
    stale TTL（默认 600s）后由后续 claim 在锁内自动回收（保守、确定性可测）；
- 禁止 Redis / Kafka / broker / daemon / 新 DB service；复用 WriterLock /
  CandidateStore 既有锁模式；
- 旧格式行（无 status）视为 CONFIRMED，向后兼容。

## 7. Default Fail-safe（Pre-B §13-§16）

> 漏参数只能少写，不能多写。

- **CLI**：默认 observe / dry-run；显式 `--commit` 才允许真实 intake；
  `--commit` 与 `--dry-run` 为 argparse 互斥组（同时给出即报错，无含糊行为）；
  结构化 receipt 以 JSON 输出到 stdout（accepted=false 同样 JSON，退出码非 0）；
- **Python API**：`GenericEmitter.emit / emit_event` 与 `Collector.process`
  默认 `dry_run=True`；`Collector(enable_real_intake=False)` 默认关闭真实写；
  只有显式注入 test intake 或 `enable_real_intake=True` 才允许非 dry-run
  真实 intake；
- 非 dry-run 但 real intake 未显式启用 → fail closed：
  `accepted: false / reason: INTAKE_DISABLED / candidate_would_be_created: false`
  （字段以现有 receipt contract 为准，不另建第二 schema）。

## 8. Stable Producer Identity（Pre-B §17-§18）

- 不扩展 Runtime Event V0.1 schema（不新增 event_id / idempotency_key）；
- 真实 write 必须：
  - `occurred_at` 显式提供（emitter 层拒绝非 dry-run 缺省生成）；
  - 至少一个稳定生产者引用：`source_ref` 或 `metadata.report_id`；
    缺失 → `REAL_WRITE_REJECTED`（fail closed）；
- retry 必须重放第一次生成的原始 Runtime Event（不得在 retry 时重新生成
  occurred_at / source_ref）；相同 stable key 重发 → IDEMPOTENT（重复
  receipt，不创建新 Candidate）。

## 9. Dry-run / Observe-only

`dry_run` 必须零写入（不创建 Candidate、不写 Journal、不写 ledger、不修改
canonical / Read Model），但可查询 ledger 报告 duplicate。receipt 字段：
`accepted / event_type / source_type / mapped_candidate_type /
noise_filtered / duplicate / candidate_would_be_created / reason /
candidate_id / dry_run / event_key`。

## 9.1 Runtime Capture Persistent Error Contract

`RUNTIME_CAPTURE_PERSISTENT_ERROR_CONTRACT` 冻结以下边界：任何 durable
quarantine / receipt / sidecar / runtime metadata 的 validation diagnostic
只能由结构化固定错误码产生。允许持久化固定 `reason_code`、validator class、
contract version 与 schema-known `safe_field`；未知或攻击者可控字段名必须降级
为 `UNKNOWN_FIELD`。validator exception 只可在当前 call stack 内用于分类，
禁止持久化 `str(exc)` / `repr(exc)` / raw message / actual input value / raw
event。开发期 console traceback 与隔离测试失败输出不属于 durable artifact，
不受本条隐藏要求约束。

## 10. 边界（Package B：Runtime Capture Bridge 后）

- **Sensor 激活边界**：Execution Guard / Git / Agent Receipt 三类 Sensor 已通过
  薄 hooks 接线（`console/console_runtime/runtime_capture/` + Quant 侧
  `execution_guard/lib/memory_runtime_hooks.ps1`），但真实 Sensor 默认
  `EMH_RUNTIME_CAPTURE=off`；K3 独立红队 review 通过前不得持续激活
  （dry-run / outbox 受控模式允许）；
- **Mode 解析（Final Closure §6）**：normalization 只允许 case（ON / On → on），
  禁止 Trim / auto-correct / prefix / fuzzy；`"on "` / `" on"` / `"dry-run "`
  一律 `INVALID_MODE`（零 submit 零 Candidate，机器可读记录）。合法集合 exact
  match：`off` / `dry-run` / `outbox` / `on`。**OFF = 零文件写**（无 sidecar /
  outbox / temp_log / candidate；不要为了告诉别人 "memory is off" 制造 memory
  文件；INVALID_MODE 例外仅记录）；
- **Agent Receipt 缺口（Final Closure §11/§12）**：Agent 无可信结构化 final
  receipt 时上报 `NO_RECEIPT`（禁止终端抓取 / stdout 扫描 / 会话解析 / 从 exit
  code 猜 PASS）。`TASK_STARTED` / `TASK_COMPLETED` / `TASK_BLOCKED` /
  `GIT_CLOSEOUT` 等 Machine Facts 独立于 Agent Receipt——receipt 失败不破坏
  机器事实链，只是少一层 Agent Evidence；
- **空上下文字段（Final Closure §6）**：goal_id / task_id 为空时 contract 要求
  omit 字段（不传空字符串）；Guard 在脚本内部 validate（PowerShell binder 不设
  Mandatory，避免 binder 阶段失败被 trap 吞掉），业务失败以机器可读 capture
  status + `TASK_BLOCKED`（GUARD_TRAP）事件呈现，不产生假 normal 事件；
- 不接终端监听 / 聊天解析 / memory bridge（属后续包）；
- 不修改 Journal / checkpoint / projection / readmodel / canonical-main /
  github-readmodel；不引入 daemon / broker / Redis / Kafka / 新数据库
  （outbox 为 local-first 文件系统实现，见
  `docs/RUNTIME_CAPTURE_BRIDGE_V0_1.md`）；
- Runtime Event 进入 Candidate 后仍走 prepare → review → approve
  （AUTO_APPROVE = FORBIDDEN）；成功标准是事件自然进入 Candidate 层，
  而非全自动写进长期记忆；
- Agent Receipt 权威固定 `AGENT_INTERPRETATION`（`AGENT_REPORTED`），绝不
  自动提升为 HUMAN_RULING / CURRENT FACT / GOAL_CLOSED。

## 11. 实现入口

- 契约/校验：`console/console_runtime/runtime_events/contract.py`
- 采集器：`console/console_runtime/runtime_events/collector.py`
- 去重：`console/console_runtime/runtime_events/dedup.py`
- 发射器：`console/console_runtime/runtime_events/emitter.py`（Python API +
  最小 CLI：`python -m console_runtime.runtime_events.emitter emit ...`）
- WriteLoop 受控通道：`WriteLoop.intake_runtime_receipt`
  （`console/console_runtime/write_loop.py`，镜像 intake_agent_report 模式）
- 合成 fixture：`fixtures/runtime_events/fixtures.json`
- **Runtime Capture Bridge（Package B）**：
  `console/console_runtime/runtime_capture/`（outbox / submitter / bridge /
  sensor_contract）；CLI：`python console/emh.py capture|capture-agent-receipt|
  capture-flush|capture-status|capture-git-closeout`；运行说明见
  `docs/RUNTIME_CAPTURE_BRIDGE_V0_1.md`
