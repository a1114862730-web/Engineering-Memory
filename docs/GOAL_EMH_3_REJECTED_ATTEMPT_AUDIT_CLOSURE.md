# GOAL-EMH-3 — Rejected Attempt Audit Closure

> 性质声明：**不是新 Goal**。这是 Controlled Real Ingestion v0.1 的最后一个收口项，
> 只关闭 `EVERY_INGESTION_ATTEMPT_HAS_DURABLE_NON_SENSITIVE_RECEIPT`。
> 未修改已通过的 Durable Canonical Root / Evidence Store / Approval Binding /
> Journal / Checkpoint / SQLite / FTS / Read Model / Room semantics；未重新设计
> ingestion pipeline；未重新发明状态机（沿用现有状态名）；未扩大 ingestion source。

---

## 核心原则（已机械落地）

> 任何 ingestion attempt 到达 terminal outcome 后，都必须存在 durable audit receipt。
> 包括成功、拒绝、幂等、部分失败。Receipt 不是 Canonical Truth、不是 Evidence、
> 不意味着 admitted——只是 operation audit trail。

统一出口：

```text
成功/部分失败  -> _finalize（journal 事件 -> checkpoint -> 下游 -> receipt + registry）
拒绝/幂等      -> _rejection（durable sanitized attempt receipt；不入 accepted registry）
receipt 写失败 -> AUDIT_PERSISTENCE_FAILED（显式失败态，保留错误证据）
```

所有 terminal 分支现在都收敛到这两个 receipt 写入出口之一——**未来新增拒绝分支
若忘记写 receipt，将直接违反 `audit_completeness()` invariant**（见下）。

### Receipt 的 audit 块（attempt 计数机械化）

每个 receipt 新增 `audit` 块（非敏感）：

```json
{
  "audit_schema_version": "0.1",
  "attempt_seq": 3,
  "attempted_at": "...",
  "attempt_status": "IDEMPOTENT_REPLAY",
  "attempt_history": [{"attempt_seq": 1, "status": "NOT_COMMITTED", "attempted_at": "..."},
                      {"attempt_seq": 2, "status": "COMMITTED_CHECKPOINTED", "attempted_at": "..."}],
  "durable_rejection_receipt": false,
  "secret_sanitized": true,
  "source_content_hash_persisted": false,
  "evidence_retained": false
}
```

同一 ingestion 多次 attempt（dry_run → commit → replay → retry）覆盖写同一 receipt
文件（retry 兼容），历史在 `attempt_history` 中机械保留。**audit completeness
invariant = Σ attempt_seq == 全部 attempt 数**——不被重试覆盖写误导。

---

# Final Report

```yaml
RESULT:
  GOAL_EMH_3_REJECTED_ATTEMPT_AUDIT_CLOSURE: COMPLETE
  OVERALL: PASS
  ALLOW_CONTROLLED_REAL_INGESTION_V0_1_CLOSEOUT: APPROVED

AUDIT_RECEIPTS:
  successful_attempt: PASS（COMMITTED_CHECKPOINTED receipt：approval/evidence/
    review_packet_digest 全审计字段；G3 trace 在重放/拒绝覆盖后经 _persist_attempt_receipt
    继承保留——E2E 真实验证：跨进程 replay 后 receipt 仍含 approval=APPROVED 与
    evidence verify=True）
  rejected_attempt: PASS（REJECTED / ROOM_ADMISSION_DENIED / SECRET_BLOCKED /
    APPROVAL_STALE 全部持久化 durable receipt，sanitized，不入 accepted registry）
  idempotent_attempt: PASS（IDEMPOTENT_REPLAY / DUPLICATE_SOURCE receipt；
    E2E 跨进程 replay 后 receipt 顶层 status=IDEMPOTENT_REPLAY，
    attempt_seq=3，history=[NOT_COMMITTED, COMMITTED_CHECKPOINTED]）
  partial_failure: PASS（PARTIALLY_COMMITTED / COMMITTED_UNCHECKPOINTED /
    DOWNSTREAM_PROJECTION_FAILED 经 _finalize 写 receipt——既有行为，本轮
    audit_completeness 覆盖 registry ⊆ receipts 不变式）

SECRET_BLOCK:
  receipt: present（durable rejection receipt，ingestion/receipts/<id>.json）
  secret_bytes_retained: 0（evidence store 0 bytes，AR3 机械断言）
  secret_hash_retained: false（audit.source_content_hash_persisted=false；
    receipt.envelope 无 source_content_hash；secret hash 不落任何审计载体）
  evidence_retained: 0（snapshot 在 approval gate 之后，SECRET_BLOCKED 早退于前）
  canonical_events: 0（events_appended=0 + journal_hashes 不变，AR4）
  accepted_registry: none（registry 无条目，AR5；attempt receipt 与 accepted
    registry 分离——不把 rejected attempt 塞进 accepted-ingestion registry）

RESTART:
  rejected_receipt_survives: PASS（AR6 真实子进程重开 durable root：
    receipt_readable=True、receipt_status=SECRET_BLOCKED、durable_rejection_receipt=True）
  journal_unchanged: PASS（子进程 journal_hashes 与 Process A 完全一致）
  evidence_absent: PASS（子进程 evidence_entries=0 / evidence_bytes=0）

VALIDATION:
  original_tests: 338（68 ingestion + DA10 + 260 runtime/schema，零回归）
  new_tests: 11（AR1-AR11 rejected attempt audit）
  total: 349（全部通过：89 ingestion + 260 runtime/schema）
  byte_scan: PASS（AR2 对 receipt 文件做直接字节扫描：synthetic secret value /
    secret excerpt / Authorization material / API-key / password 均不在字节中；
    Python object 层双保险同样零命中）
  restart_e2e: PASS（run_durable_e2e.py 重跑：Phase A + 跨进程 Phase B 全链一致，
    durable-e2e-report.json 重新生成）

BLOCKERS: []

STOP:
  GOAL_EMH_3_REJECTED_ATTEMPT_AUDIT_CLOSURE_AWAITING_CHATGPT_REVIEW
```

---

## 状态映射（以当前实现为准，未发明状态机）

任务第 3 节要求的机械验证清单 → 当前实现状态名：

| 任务要求 | 当前实现状态 | AR 证据 |
|---|---|---|
| ROOM_ADMISSION_DENIED | `ROOM_ADMISSION_DENIED` | AR7 |
| SECRET_BLOCKED | `SECRET_BLOCKED` | AR1-AR6 |
| APPROVAL_STALE | `APPROVAL_STALE` | AR8 |
| CANDIDATE_INVALID / PROVENANCE_INCOMPLETE | `REJECTED`（同 ingestion_id 不同 hash 的身份冲突；provenance 机械校验失败抛 ProvenanceCheckError 于写入前 REJECT——现有语义） | AR9 |
| REVIEW_REQUIRED | `UNKNOWN_REVIEW_REQUIRED` 是 sensitivity 分类结果（非拒绝态；approve 阶段显式人工裁定），不在本收口新增状态 | — |
| 幂等 | `IDEMPOTENT_REPLAY` / `DUPLICATE_SOURCE` | E2E + AR11 |

## SECRET_BLOCKED 非敏感 receipt 内容（机械保证）

```text
ingestion_id                    ✓（顶层）
attempted_at                    ✓（audit.attempted_at）
adapter_id / requested_room_id  ✓（envelope summary，source_type/source_ref 等）
admission_status                ✓（admission.decision）
rejection_reason                ✓（errors）
evidence_retained=false         ✓（audit.evidence_retained）
canonical_append_count=0        ✓（journal.events_appended）
source_content_hash_persisted=false ✓（audit + envelope 无 hash）
durable_rejection_receipt=true  ✓（audit）
```

**剥离项**：`source_content_hash`（secret hash 可能构成敏感指纹，保守不落）、
`sensitivity.reasons`（匹配模式描述不落审计文件）。sanitize 标记
`audit.secret_sanitized=true` 机械可查；`audit_completeness()` 对拒绝/幂等 receipt
强制校验 sanitize（violations 含"未 sanitize"/"含 source_content_hash"两类）。

## AUDIT_PERSISTENCE_FAILED 语义（AR10）

- 拒绝已确定（如 SECRET_BLOCKED）但 receipt 持久化自身失败（OSError/ReceiptError）
  → 显式返回 `AUDIT_PERSISTENCE_FAILED`，**不得伪装成正常拒绝完成**；
- 错误证据保留在 report.errors（"attempt receipt 持久化失败 …"）；
- zero canonical append；不因此保存 secret bytes（evidence 0 bytes）；
- 不产生半成品 receipt 文件。

## audit_completeness() invariant（AR11 + 报告用）

```python
pipeline.audit_completeness() -> {
  "ok": bool, "receipt_count": int, "attempt_count": int,
  "status_counts": {...}, "violations": [...]}
```

1. 每个 durable receipt 的 status 属于已知 terminal/中间状态集合；
2. 每个 accepted registry 条目都有对应 receipt（registry ⊆ receipts）；
3. 拒绝/幂等类 receipt 必已 secret-sanitized（无 source_content_hash）；
4. **Σ attempt_seq == 全部 attempt 数**（attempt 计数无丢失，不被重试覆盖误导）。

AR11 真实构造 9 次 attempt（成功 ×3 / 幂等 ×1 / SECRET_BLOCKED ×1 /
ROOM_ADMISSION_DENIED ×1 / REJECTED ×1 / APPROVAL_STALE 链 ×3 中含 dry_run），
`attempt_count == 9`、`receipt_count == 7`（每 id 一个文件）、全部 terminal
outcomes 出现在 receipt 顶层或 attempt_history。

## 真实 E2E 证据（重跑 durable closure，无回归）

Phase A（dry_run NOT_COMMITTED → approve COMMITTED_CHECKPOINTED）→ 全新进程
Phase B（replay → IDEMPOTENT_REPLAY）后，durable root 中 receipt：

```text
status=IDEMPOTENT_REPLAY  attempt_seq=3
history=[NOT_COMMITTED, COMMITTED_CHECKPOINTED]
approval: APPROVED by GOAL-EMH-3-durable-closure-e2e（继承保留）
evidence: verify=True（继承保留）
```

证明：幂等重放覆盖写 receipt 时 **G3 approval trace 与 evidence 审计不丢失**，
且 3 次 attempt 全部机械可数。

## 保持不动 / 禁止 清单确认

- 未修改：Durable Canonical Root、Evidence Store、Approval Binding（gate 语义未变）、
  Journal / Checkpoint、SQLite / FTS / Read Model、Room semantics、github-readmodel。
- pipeline 最小扩展：拒绝/幂等分支统一写 receipt（`_rejection`）、receipt 增
  `audit` 块与 sanitize、`_persist_attempt_receipt` 继承、`audit_completeness()`、
  `AUDIT_PERSISTENCE_FAILED` 状态。registry 七态与 accepted 语义未变。
- 未引入：Quant / AI-GATE / Metro ingestion、自动 crawling / harvesting /
  promotion / supersession / conflict winner、Tencent Memory、新 ingestion source。

## KNOWN_LIMITATIONS

1. **envelope 存档含完整 payload**：`ingestion/envelopes/<id>.json` 是既有引擎
   契约（完整 envelope 含 base64 source），非本轮范围；审计链依赖它做 replay。
   SECRET_BLOCKED 的 envelope 存档同样存在（含 secret bytes base64）——这是 v0.1
   既有契约行为，与"receipt 零 secret"正交；收紧需在 Envelope 契约层面处理
   （本轮禁止修改 Envelope）。
2. **attempt_history 有界 32 条**：同一 ingestion 极端多次 attempt 时仅保留最近
   32 次历史摘要（status + attempted_at，非敏感）；attempt_seq 计数不受截断影响。
3. **receipt 单文件覆盖写**：receipt 是"最新状态"快照（retry 兼容），历史在
   audit.attempt_history；registry.jsonl 保留 accepted 状态机的 append-only 历史。

---

_证据产物：`tests/ingestion/test_rejected_attempt_audit.py`（AR1-AR11）、
`tests/ingestion/da_restart_worker.py`（mode=audit_reject 跨进程 worker）、
`ingestion/pipeline.py`（_rejection / audit 块 / audit_completeness）、
`e2e/emh3/durable-e2e-report.json`（重跑，无回归）、
`sandbox/alpha-canonical/ingestion/receipts/`（durable receipts）。_
