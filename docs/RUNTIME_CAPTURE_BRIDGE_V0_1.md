# Runtime Capture Bridge V0.1（GOAL-EMH-RUNTIME-CAPTURE-BRIDGE-1）

本地工程运行时 → 既有 EMH 记忆管线的 durable capture 桥。本文件是
`docs/RUNTIME_EVENT_PROTOCOL_V0_1.md` 的 Package B 运行补充；协议契约本身
（envelope / 4 类 source / stable key / Pre-B fail-safe）不变。

## 1. 架构

```text
Local Runtime（Execution Guard / Git+PowerShell / Agent Receipt / Future Sensors）
→ Generic Runtime Capture（console_runtime.runtime_capture.sensor_contract）
→ Durable Outbox（console/run/runtime-event-outbox/，local-first 文件系统）
→ Submitter → 既有 GenericEmitter → 既有 GenericCollector（noise/dedup/mapping/claim）
→ 既有 CandidateStore（DETECTED）→ prepare → review → approve → Canonical Journal
```

禁止：第二套 schema / 第二套 collector / 直接写 Journal / daemon / Redis /
Kafka / cloud queue / 新数据库服务。Outbox 是**本地持久化与重试**层；
**逻辑去重**仍由既有 Collector SemanticDedup（claim/confirm/release）负责。

## 2. 实现入口

| 模块 | 职责 |
|---|---|
| `console/console_runtime/runtime_capture/outbox.py` | DurableOutbox：pending / receipts / quarantine；temp → fsync → atomic replace |
| `console/console_runtime/runtime_capture/submitter.py` | 投递 pending → GenericEmitter（enable_real_intake 显式） |
| `console/console_runtime/runtime_capture/bridge.py` | capture / flush / status 编排 + secret gate + 状态机分类 |
| `console/console_runtime/runtime_capture/sensor_contract.py` | 三类 Sensor 事件构造 + 最小字段白名单 |
| `console/emh.py` | CLI：`capture` / `capture-agent-receipt` / `capture-flush` / `capture-status` / `capture-git-closeout` |

Outbox 数据只进 `console/run/runtime-event-outbox/`（Root Git ignore），
布局：`pending/`（单事件文件 = `<stable_event_key>.json`）、`receipts/`、
`quarantine/`、`outbox-status.json`（最近 submit 审计）。

## 3. 状态机（§18）

| 状态 | 含义 | 处置 |
|---|---|---|
| `REJECT` | validate 失败 / secret 形态 / 真实写缺稳定身份 | 不入 outbox，零持久化 |
| `PENDING` | capture 成功但 submit 暂败（可重试） | 保留 pending，flush 重试 |
| `ACKNOWLEDGED` | 已受理，Candidate 已创建 | 写 receipt，移除 pending |
| `ACKNOWLEDGED_DUPLICATE` | collector 判定幂等重复 | 写 receipt，移除 pending |
| `FILTERED` | 确定性业务过滤（noise / HUMAN_RULING） | 写 receipt，移除 pending |
| `QUARANTINED` | 永久契约失败（`VALIDATION_FAILED` 前缀） | sanitized 元数据记录（Final Closure §2：quarantine ≠ raw payload archive；绝不含 credential 形态值） |

写入顺序（§14）：validate → stable key → secret gate → atomic persist →
submit → **receipt（temp → fsync → atomic replace）→ 成功后才移除 pending**
（Final Closure §3：receipt 先于 pending 删除；receipt 持久化失败 → pending
保留可重试，宁可多投一次，不可本地两种证据一起消失）。submit 失败 →
PENDING 保留，事件不丢失；flush 单坏事件不阻断全部队列（quarantine 后继续）。

### 3.1 损坏 pending → sanitized quarantine（Final Closure §2，P0）

任何 unparseable / invalid contract / 非法 stable key 的 pending 文件：

处理顺序（**禁止** move raw pending → quarantine——那只是换了 secret 的目录）：

1. read bounded bytes（`QUARANTINE_READ_BOUND_BYTES` = 256 KiB；超限记录
   `truncated=true`，哈希为 bounded 前缀哈希）；
2. 计算 SHA-256 与 source_size；
3. 将不可信 event context 整体省略为 `safe_context: null`；validation
   diagnostic 只经固定错误码映射，不复制 validator exception message；
4. 写 sanitized quarantine record（temp → fsync → atomic replace，先 durable）；
5. 删除原始 pending（删除失败 → 原始保留待重试，不丢证据）。

quarantine 记录只含 `source_filename` / `source_sha256` / `source_size` /
`stable_event_key_if_known` / `reason_code` / `validator_class` /
`safe_field` / `contract_version` / `quarantined_at` / `safe_context`——
原始内容（raw JSON / event / credential 形态值）永不落盘。adversarial
canary 测试（password / token / API-key / Windows credential / nested
metadata 形状）扫描 quarantine 全文必须零命中。
- `status()` 的 `pending_count` / `quarantine_count` 反映真实可处理队列
  （损坏文件不得残留 pending 计数）。

## 4. CLI 用法

```powershell
# 观察模式（默认；零写入）
python console/emh.py capture --event-type TASK_STARTED --source-type MACHINE_GENERATED `
  --summary "..." --project-id project:quant-research-workbench --goal-id GOAL-X --task-id TASK-X

# 真实 capture（必须显式 occurred-at + source-ref；缺省由 bridge fail-closed 拒绝）
python console/emh.py capture --event-type TASK_COMPLETED --source-type MACHINE_GENERATED `
  --summary "..." --occurred-at 2026-08-12T00:00:00.000Z --source-ref guard:TASK-X:complete:... `
  --commit

# outbox-only（受控探针：只入 outbox，不投递）
python console/emh.py capture --event-type TASK_STARTED --source-type MACHINE_GENERATED `
  --summary "..." --occurred-at ... --source-ref ... --commit --no-submit

# Agent Receipt（stdin / JSON 文件）
python console/emh.py capture-agent-receipt --receipt-json receipt.json --commit

# flush pending -> submit -> receipt（全成功/空队列 exit 0；有 PENDING/QUARANTINED 时 exit 2）
python console/emh.py capture-flush
# 只读状态
python console/emh.py capture-status

# Git closeout 机器事实（generic；前置判定全满足才形成 GIT_CLOSEOUT；
# 任一不满足 -> BLOCKED exit 3，不产生事件；只读探测）
python console/emh.py capture-git-closeout --repo-root D:\quant-research-workbench `
  --project-id project:quant-research-workbench --goal-id GOAL-X --task-id TASK-X --commit --no-submit
```

`--commit` 与 `--dry-run` 互斥（argparse fail closed）。真实 capture 强制
显式 `occurred_at` + 稳定生产者引用（`source_ref` / `metadata.report_id`），
否则 `REAL_WRITE_REJECTED`。

## 5. 三类 Sensor（§23-§45）

1. **Execution Guard**（Quant 侧薄 hooks，非阻塞）：
   `execution_guard/prepare.ps1` session 建立 → `TASK_STARTED`；
   `complete.ps1` result=PASS → `TASK_COMPLETED`；result=FAIL_* →
   `TASK_BLOCKED`；prepare/complete 早期 throw 由顶层 `trap` 统一兜底 →
   `TASK_BLOCKED`（Red-Team §14，最薄统一 failure boundary）。空 goal
   （Red-Team §8）：`prepare.ps1` 的 `Goal` 不设 Mandatory（空字符串在
   binder 阶段被拒发生在 trap 安装之前 → 事件静默消失），改为脚本内
   校验 throw（`Goal is required.`）→ trap 已安装 → `TASK_BLOCKED`
   机器可见（sidecar + outbox），调用方语义不变（仍非零退出）。只转发
   Guard 实测机器值（baseline head / tests status / changed file count），agent
   自报不得伪装 machine fact。
2. **Git closeout Orchestrator**：`scripts/git_closeout.ps1` 是**项目正式 Git
   closeout 唯一入口**（Final Closure §7：正常收口本来就调用它，而不是先
   git 收口再"记得"运行 memory sensor）。职责分层：
   - Orchestrator：existing closeout validation → 明确授权的 Git closeout
     动作（`-CommitPaths` + `-Message`，可选 `-Push`）→ verify post-head →
     verify clean → 冻结 Git facts → **自动**进入 Memory preflight 与 Generic
     EMH Git Sensor（零额外 memory 动作，`extra_memory_action_required=false`）；
     Memory preflight 只裁决 Memory Capture 是否可运行，**不得否决已授权的 Git
     动作，也不得回滚已经完成的 Git 动作**（完整权力边界见 §8.7）；
   - Generic EMH Git Sensor（`emh.py capture-git-closeout`）：永远只读 Git
     facts，永远不能 git add/commit/push。
   前置全 clean（post_head 存在 / worktree / staged / untracked /
   index.lock）才形成 `GIT_CLOSEOUT`；任一不满足 → `GIT_CLOSEOUT_BLOCKED`
   （不产生事件，机器原因输出）。这里的“前置”仅是 Sensor 事件形成条件，
   **不是** Git action 的执行条件。
3. **Agent Receipt（Official Agent Task Completion Carrier）**：
   `scripts/complete_task.ps1` 是模型无关的正式任务完成载体（Final Closure
   §9/§10/§11）：建立 structured receipt destination（`<RuntimeRoot>/<TaskId>/agent-receipt.json`）→
   承接正式 Agent task 收口 → 取得真实 producer 的结构化 final receipt
   （`-ReceiptJson` / `-ReceiptFile`；无 → `NO_RECEIPT`，绝不终端抓取）→
   传递给 `execution_guard/complete.ps1 -AgentReceiptPath` 自动接线
   `AGENT_REPORTED`。`scripts/emit_agent_receipt.ps1` 提供参数 / stdin 薄适配。
   Standard Receipt Contract：`actor / receipt_type / result / summary /
   occurred_at / source_ref / evidence_refs / metadata`（EMH 侧最小必填：
   actor / project / goal / task / receipt_type / summary / source_ref /
   occurred_at）。authority 固定 `AGENT_REPORTED` / `AGENT_INTERPRETATION`，
   绝不自动提升为 HUMAN_RULING / CURRENT FACT / GOAL_CLOSED / PROMOTION。
   Machine Facts（TASK_STARTED / TASK_COMPLETED / TASK_BLOCKED /
   GIT_CLOSEOUT）独立于 Agent Receipt（§12）。

### 5.1 SCOPE_CHANGED（Red-Team §13）

Quant 当前无 scope-refresh / authorization-refresh 执行入口（机器事实：
全仓 grep `refresh` 零命中；`execution_guard/policy.json` 为静态策略；
`inspect.ps1` 只读、无刷新命令）→ `SCOPE_CHANGED = NOT_APPLICABLE_WITH_EVIDENCE`。
未来若出现真实 scope-refresh choke point（old_scope_digest != new_scope_digest
且已正式生效），才允许 emit；不得在代码中伪装接线。

### 5.2 每次 capture 的机器可读 sidecar（Red-Team §1/§2/§3）

Guard 每次 hook 在 session 目录写 `memory_capture.json`（与 `session.json`
同生命周期；早期 throw 场景写 `<RuntimeRoot>/memory_capture-<task>.json`；
**`EMH_RUNTIME_CAPTURE=off` 时零 sidecar 零文件写**——不要为了告诉别人
"memory is off" 反而制造一个 memory 文件；INVALID_MODE 例外：fail closed
但必须机器可读地记录 invalid mode）：

- 状态：`DURABLY_CAPTURED`（ACKNOWLEDGED* / FILTERED）| `DURABLY_PENDING`
  （PENDING：submit 暂不可用但 outbox 已 durable，任务可继续）| `FAILED`
  （REJECT / CLI 不可用，不得静默消失）| `SKIPPED_MODE_OFF` |
  `INVALID_MODE` | `SKIPPED_INVALID_CONTEXT` | `DRY_RUN` | `BLOCKED`；
- 每条含 `event_type` / `status` / `source_ref` / `reason` /
  `path_normalization_status` / `occurred_at`；
- 不污染 Guard stdout、不改变 exit code、不覆盖 `session.json` 权威字段；
- TEMP 日志（`%TEMP%\emh_runtime_capture_hooks.log`）降级为 diagnostic only，
  不是 capture 状态的唯一事实。

## 6. 激活控制（§66：K3 review 前默认 off；fail closed）

| `EMH_RUNTIME_CAPTURE` | 行为 |
|---|---|
| `off`（默认） | **零动作 = 零文件写**（Final Closure §5）：runtime_event none / outbox none / candidate none / sidecar none / temp_log none / filesystem_write none |
| `dry-run` | 调 capture 但无 `--commit`（零写入） |
| `outbox` | `--commit --no-submit`（只入 outbox，不投递） |
| `on` | `--commit`（完整链路） |
| 其他（typo / mixed invalid / whitespace） | `INVALID_MODE`：fail closed，零 submit 零 Candidate（Red-Team §4 / Final Closure §4） |

mode 解析单一事实源：`execution_guard/lib/memory_runtime_hooks.ps1`
`Normalize-RuntimeCaptureMode`（hooks / git_closeout.ps1 / Guard 调用点共用）；
**不存在 unknown → on 的 fallback**。空值 = off（默认）。

**normalization 只允许 case normalization**（ON/On/on → on）；**禁止 Trim /
auto-correct / prefix match / fuzzy match**——`"on "` / `" on"` / `" on "` /
`"dry-run "` 一律 `INVALID_MODE`（Final Closure §4：配置错误时系统不得主动
猜用户想开启更强权限）。合法集合必须 exact match：`off` / `dry-run` /
`outbox` / `on`。`EMH_RUNTIME_CAPTURE=" "`（纯空格）是显式非法值，
必须 `INVALID_MODE` 而不是 fallback 到 off。

其他环境变量：`EMH_CLI`（emh.py 路径，缺省 `D:\Engineering-Memory\console\emh.py`）、
`EMH_PYTHON`、`EMH_RUN_DIR`（outbox 根覆盖，测试隔离用）。
hooks 失败一律非阻塞（诊断只写日志文件 `emh_runtime_capture_hooks.log`，零 console 输出），
绝不改变 Guard 退出码与输出；guard session ref 一律规范化（repo-relative /
`opaque:session:<sha256>`，Red-Team §6/§7），绝对 Windows 路径永不进入
Runtime Event payload（防止 SECRET_BLOCKED 确定性冲突）。

dry-run 零 artifact（Red-Team §25，方案 B）：`capture` 默认 dry-run 在
bridge 层 commit=False 提前返回——不创建 outbox 目录、不初始化任何 lock、
零文件写（架构上无 lock artifact，无需 lazy lock 初始化）。

## 7. 安全契约（Pre-B 继承）

- CLI / API 默认 dry-run；显式 `--commit` 才允许真实写入；
- 真实写必须显式 `occurred_at` + 稳定 `source_ref` / `report_id`；
- secret gate：将完整 validated Runtime Event envelope 序列化为 canonical
  JSON，并由既有 SensitivityClassifier 递归扫描；因此 project_id / goal_id /
  task_id / actor / source_ref / summary / evidence_refs / metadata（含 nested
  key/value）及未来 contract 字段不存在逐字段漏接。命中 high-risk secret
  形态 → `SECRET_BLOCKED`，拒绝 receipt 同时 redact event/source/ref/key，
  pending / receipt / quarantine / Candidate 均零写入；
- Sensor 侧 metadata 最小字段白名单（禁止环境变量 dump / session raw JSON /
  credentials / token）；
- `RUNTIME_CAPTURE_PERSISTENT_ERROR_CONTRACT`：任何 durable quarantine /
  receipt / sidecar / runtime metadata 的 validation diagnostic 只能来自固定
  `reason_code` 与 schema-known `safe_field` 白名单；validator exception object
  只可在当前 call stack 内分类，禁止将 `str(exc)` / `repr(exc)` / raw message /
  actual input value 持久化。未知字段名降级为 `UNKNOWN_FIELD`；
- dedup 为既有跨进程原子 claim-first（claim → confirm / release）。

## 8. Final Closure 语义冻结（GOAL-EMH-RUNTIME-CAPTURE-BRIDGE-1 Final）

### 8.1 P0 — Quarantine Secret Safety（quarantine ≠ raw payload archive）

- 处理顺序：read bounded bytes → SHA-256 → `safe_context: null` → sanitized
  record（temp → fsync → atomic replace）→ 删除原始 pending；
- **禁止** move raw pending → quarantine；quarantine 记录绝不含 raw event /
  raw JSON / pending 内容 / credential 形态值 / validation exception message /
  环境 / 终端内容；
- validation error 只持久化固定 `reason_code`、validator class、contract
  version 与 schema-known `safe_field`；任意未知 field name 降级为
  `UNKNOWN_FIELD`；
- adversarial tests：password / token / API-key / Windows credential /
  nested metadata secret / invalid JSON 含 secret 文本 → 扫描 quarantine
  全文找不到原 secret canary。

### 8.2 P1 — Receipt Before Pending Delete（证据黑洞消灭）

- submit accepted → durable write receipt（temp → fsync → atomic replace）→
  **只有成功后才 drop pending**；receipt 持久化失败 → pending 保留，
  retry 可再次 submit（下游 idempotency：duplicate → `ACKNOWLEDGED_DUPLICATE`）；
- 宁可多投一次，不可本地两种证据一起消失；fault-injection 测试：submit
  accepted + receipt write failure → pending remains → restart → retry →
  duplicate acknowledged → receipt durable → pending removed。

### 8.3 P1 — Mode Parser 严格 Fail Closed

见 §6：case normalization only，禁 Trim / auto-correct / prefix / fuzzy；
`"on "` 等一律 `INVALID_MODE`（zero side effect / zero Candidate），机器可读
capture status 记录 invalid mode。

### 8.4 P1 — off 必须真正等于 OFF

`OFF: runtime_event none / outbox none / candidate none / sidecar none /
temp_log none / filesystem_write none`——off 是彻底没有 Memory Runtime 行为
（§5.2 / §6）。

### 8.5 P2 — Empty Goal / TaskId 业务失败机器可见

- `prepare.ps1` / `complete.ps1` 的 Goal / TaskId **不设 Mandatory**（binder
  失败发生在 trap 安装之前 → 失败静默消失）；改为脚本内校验 throw → 顶层
  trap 已安装 → `TASK_BLOCKED` 机器可见（sidecar + outbox）；
- 空 TaskId 的 trap 也发射 `TASK_BLOCKED`（Machine Fact 独立于上下文，§12；
  goal/task 字段 omit 以符合 contract）；
- 不产生 fake normal event（仍是业务失败 + 非零退出）。

### 8.6 P3 — Natural Capture 正式入口

- Git：`scripts/git_closeout.ps1` 升级为**项目正式 Git closeout
  orchestrator**（授权 add/commit/push + 自动 GIT_CLOSEOUT capture）；
  Generic EMH Git Sensor 永远只读；`extra_memory_action_required=false`；
- Agent：`scripts/complete_task.ps1` 是**模型无关 Official Agent Task
  Completion Carrier**（真实 producer → structured receipt → Guard complete
  自动 AGENT_REPORTED；无 receipt → `NO_RECEIPT`）；
- 禁止终端抓取 / tail / stdout 猜测（§11）；Agent Receipt failure 不影响
  Machine Facts 链（§12）。

### 8.7 Git / Memory Independence（合同同步）

本节同步两个独立且共同构成 Git / Memory Independence 的修复；两者不得混为
同一个修复：

1. **Fact Separation**（Quant `facad6b`）：Git Fact 与 Memory Delivery Fact
   分域表达。`receipt_v3` 必须保留四个事实域：

   ```yaml
   receipt_v3:
     git_operation:
     git_verification:
     memory_capture:
     closeout_verified:
   ```

   `closeout_verified` **只由 Git verification 决定**，不得由
   `memory_capture.status` 决定。
2. **Execution Separation**（Quant `b63099b`）：Git Execution Authorization
   与 Memory Runtime Availability 分离。Memory runtime preflight 仍然是
   Memory domain 的必经检查，但其裁决权只限于 Memory Capture；它不得决定
   已获授权的 Git action 是否执行。

权力与事实边界如下；这是概念顺序，不把实现代码的逐行顺序写死：

```text
authorized Git closeout
→ Git action
→ Git facts frozen
→ Git verification
→ Memory preflight
→ Memory capture
→ receipt combines independent facts
```

Memory preflight **没有被废除**。它继续检查 EMH runtime identity resolution、
EMH CLI sanity、runtime dependency readiness 与 capture import graph readiness。
例如 `EMH_CLI_NOT_FOUND`、`EMH_PYTHON_OVERRIDE_INVALID`、
`EMH_RESIDENT_RUNTIME_NOT_FOUND`、`EMH_RESIDENT_RUNTIME_INVALID`、
`EMH_RUNTIME_DEPENDENCY_CHECK_FAILED` 或
`EMH_CAPTURE_IMPORT_GRAPH_CHECK_FAILED`，必须记录为：

```yaml
memory_capture:
  status: PRECHECK_FAILED
```

这些 Memory 失败不得改写为 `Git action = skipped`。同理，Memory capture
失败不得把已经完成的 Git action 回滚或重写为 Git 失败。以下混合状态均为
合法且互不矛盾的事实组合：

```yaml
# Case A — Git closeout 成功；Memory Capture 本轮不可用
git_operation: { committed: true, pushed: true }
git_verification: { status: VERIFIED }
memory_capture: { status: PRECHECK_FAILED }

# Case B — Git push 与 Memory preflight 分别失败
git_operation: { committed: true, pushed: false }
git_verification: { status: NOT_VERIFIED }
memory_capture: { status: PRECHECK_FAILED }

# Case C — Git 与 Memory 两域均成功
git_operation: { committed: true, pushed: true }
memory_capture: { status: DURABLY_CAPTURED }

# Case D — Git 成功；capture mode 为 off
git_operation: { committed: true, pushed: true }
memory_capture: { status: SKIPPED_MODE_OFF }
```

Orchestrator 的进程退出码只表达 Git closeout 成败，不把 Memory availability
提升为 Git execution veto：

| 结果 | exit |
|---|---:|
| Git 成功、Memory 成功 | `0` |
| Git 成功、Memory preflight 失败 | `0` |
| Git 成功、Memory capture 失败 | `0` |
| Git commit 失败 | `1` |
| Git push 失败 | `1` |

因此 `Memory failure != Git closeout process failure`，而真实 Git failure 仍是
真实 closeout failure。本节不改变 §6 的 mode 合同：missing / empty
`EMH_RUNTIME_CAPTURE` 仍默认为 `off`，合法值仍仅为 `off` / `dry-run` /
`outbox` / `on`，invalid mode 仍 fail closed；也不改变 Runtime Event →
Candidate → human review/approve → Canonical Journal 的 authority boundary，或
`AGENT_REPORTED = AGENT_INTERPRETATION` 且不等于 `HUMAN_RULING` 的合同。

## 9. 测试入口

```powershell
python -m pytest tests/console/test_runtime_capture_outbox.py -q          # 状态机/顺序/secret
python -m pytest tests/console/test_runtime_capture_sensors.py -q         # Guard/Git/AgentReceipt
python -m pytest tests/console/test_runtime_capture_e2e.py -q             # Sensor→Candidate 全链路
python -m pytest tests/console/test_runtime_capture_crash_concurrency.py  # crash/并发
python -m pytest tests/console/test_runtime_capture_remediation.py -q    # Red-Team 受控失败（§28）
python -m pytest tests/console/test_runtime_capture_final_closure.py -q  # Final Closure adversarial（§21）
```

Quant 侧：`tests/test_memory_natural_wiring.py`（自然接线）+ `tests/test_memory_final_closure.py`
（mode whitespace / off 零文件写 / 空 TaskId / 官方 closeout / Agent Carrier）。

全部测试使用 isolated tmp world（EMH_RUN_DIR / ledger / CandidateStore
均指向 tmp），禁止触碰 production canonical / CandidateStore。
