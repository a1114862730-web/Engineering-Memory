# GOAL-EMH-3 — Secret Durable Footprint Closure

> Controlled Real Ingestion v0.1 最后一个安全收口。不是新 Goal。
> 收口项：`SECRET_BLOCKED_MUST_LEAVE_ZERO_SECRET_BYTES_ANYWHERE_INSIDE_DURABLE_EMH_ROOT`
> 上一轮 Rejected Attempt Audit 已 PASS/CLOSED，其核心语义未修改。

## 1. 核心变更（唯一语义改动点：envelope 持久化时机）

`ingestion/pipeline.py` — `dry_run` / `approve` 中 `save_envelope` 从"入口无条件
存档"移到 **sensitivity gate 判定通过之后**：

- **SECRET_BLOCKED**：不保存 full envelope payload（sanitized metadata 仅进
  rejection receipt）；不把 secret bytes 转移到任何其它文件名继续保存
- **ROOM_ADMISSION_DENIED**：room 拒绝发生在 sensitivity gate 之前，source 未经
  判定 → 同样不存档
- **REJECTED（dedup 身份冲突，同 ingestion_id 不同 hash）**：篡改源未经判定 →
  不存档
- **IDEMPOTENT_REPLAY / DUPLICATE_SOURCE**：source_content_hash 已被既有
  accepted registry 条目验证非 secret → 存档安全，保留存档（跨进程 replay 依赖）
- 正常路径：通过 gate 后照常存档（审计 + 跨进程 replay）

Evidence Store、Receipt、AUDIT_PERSISTENCE_FAILED 语义零改动。Canonical Journal
Contract / Schema v0.1 未触碰。

补充（Receipt）：拒绝/幂等 receipt 显式写 `approval: {status: NOT_APPLICABLE}`
（任务允许项）；若旧 receipt 已有批准的 approval trace（拒绝覆盖旧 attempt），
继承之——G3 approval 绑定不因拒绝覆盖丢失（AR9 保持）。

## 2. 测试（SF1-SF11，tests/ingestion/test_secret_footprint.py）

Synthetic secret sentinel（确定性唯一值）：
`EMH_SECRET_SENTINEL_<sha256("GOAL-EMH-3-SF")[:16]>`，真实存在于 source 字节中；
source 构造于内存（测试 source 文件在 durable root 外部）。

| # | 断言 |
|---|------|
| SF1 | SECRET_BLOCKED 后 `ingestion/envelopes/<id>.json` 不存在 |
| SF2 | 递归扫描 durable root **全部文件字节**：sentinel == 0；receipts/journal/checkpoints 必被扫到；envelopes/registry/evidence/sqlite/fts 若存在必被扫到（不存在即零持久化） |
| SF3 | rejection receipt 存在：status=SECRET_BLOCKED、events_appended=0、evidence_retained=false、source_content_hash_persisted=false、approval=NOT_APPLICABLE、无 evidence 块、envelope 无 hash 键 |
| SF4 | receipt 字节 + 对象双扫描：sentinel / hunter2 / api-key / Bearer / payload 片段均不在 |
| SF5 | evidence store：0 entries / 0 bytes |
| SF6 | accepted registry 无条目 |
| SF7 | journal_hashes 前后一致；无 checkpoint 块 |
| SF8 | **跨进程**（真实新 python 进程，worker mode=footprint）：receipt 仍在、registry 无条目、evidence 0、journal_hashes 与 Process A 完全一致、递归扫描 == 0 |
| SF9 | secret **DRY_RUN** 单独执行：dry 阶段即阻断（SECRET_BLOCKED），无 envelope、扫描 == 0——不等 COMMIT 才清除 |
| SF10 | safe source 全链回归：DRY_RUN → approval → evidence snapshot → COMMIT → Journal → checkpoint；evidence SHA256 == source_content_hash == Provenance content_hash == receipt evidence hash；顺带 root 扫描 sentinel == 0 |
| SF11 | receipt 持久化失败（mock OSError）→ 显式 AUDIT_PERSISTENCE_FAILED，错误保留，**不回退为持久化 full secret envelope 当诊断证据**，扫描 == 0 |

跨进程 worker 新增：`da_restart_worker.py` `footprint` mode + 导出
`scan_secret_footprint()`（递归字节扫描）；`run_worker` 支持多参数（向后兼容）。

## 3. 验证结果

```text
tests/ingestion  100 tests OK   （原 89 + SF 11；AR1-AR11/DA1-DA10 零回归）
tests/runtime    260 tests OK
schema validate  RESULT: ALL GREEN
合计             360 tests OK   （原 349 全部保留 + 新增 11）

durable E2E（e2e/emh3/run_durable_e2e.py）: OUTCOME: PASS
  - DRY_RUN + review packet -> explicit approval + immutable evidence + COMMIT
  - Phase B 跨进程验证: revision/state/events/entities/provenance 全一致
  - replay(跨进程)=IDEMPOTENT_REPLAY，evidence 不受 source 变更影响
```

## 4. 已知限制

- `source_content_hash_persisted=false` 为保守策略：secret source 的 content hash
  可能构成敏感指纹，sanitized receipt 不保存 hash（receipt 以 attempt 审计元数据
  而非 hash 身份定位；原文件 hash 保留在调用方）。
- IDEMPOTENT_REPLAY / DUPLICATE_SOURCE 的 envelope 存档依赖"原 ingestion 已被
  accepted registry 验证非 secret"这一前置事实（dedup 只对已接受 hash 触发）。

## 5. Final Report

```yaml
RESULT:
  GOAL_EMH_3_SECRET_DURABLE_FOOTPRINT_CLOSURE: COMPLETE
  OVERALL: PASS
  ALLOW_CONTROLLED_REAL_INGESTION_V0_1_CLOSEOUT: APPROVED

ENVELOPE:
  runtime_full_payload: allowed          # 仅内存对象
  durable_secret_payload: NONE           # SECRET_BLOCKED 后任何路径均不落盘
  sanitized_record: PASS                 # receipt 只含非敏感审计元数据

SECRET_BLOCK:
  receipt: PASS                          # durable receipt 存在（attempt audit，非 admitted）
  evidence: PASS                         # evidence_snapshot_created=false, bytes=0
  registry: PASS                         # accepted registry 无条目
  journal: PASS                          # events_appended=0, journal_hashes 不变
  checkpoint: PASS                       # 未创建，checkpoint 文件不变
  source_hash: PASS                      # source_content_hash_persisted=false
  durable_root_byte_scan: PASS           # 递归字节扫描 secret sentinel == 0

RESTART:
  receipt_survives: PASS                 # 跨进程 receipt 仍可读（SF8）
  secret_bytes_after_restart: PASS       # 跨进程递归扫描 == 0（SF8）
  journal_unchanged: PASS                # 跨进程 journal_hashes 与 Process A 一致（SF8）

SAFE_SOURCE_REGRESSION:
  evidence_hash: PASS                    # evidence SHA256 == source_content_hash
  commit: PASS                           # == Provenance source_content_hash
  downstream: PASS                       # receipt evidence 同源（SF10）

VALIDATION:
  original_tests: 349
  new_tests: 11                          # SF1-SF11
  total: 360
  recursive_byte_scan: PASS              # 全 durable root 字节级，非 object 级

BLOCKERS: []

STOP:
  GOAL_EMH_3_SECRET_DURABLE_FOOTPRINT_CLOSURE_AWAITING_CHATGPT_REVIEW
```
