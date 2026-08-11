# GOAL-EMH-3 — Durable Canonical Admission Closure

> 性质声明：**不是新 Goal**。本报告是 GOAL-EMH-3 Controlled Real Ingestion Pipeline v0.1
> 的最终准入收口，只关闭 G1（DURABLE_CANONICAL_ROOT）、G2（IMMUTABLE_EVIDENCE_RETENTION）、
> G3（EXPLICIT_APPROVAL_AUDIT）。未重新设计 ingestion pipeline；未修改任何冻结组件
> （Canonical Schema v0.1 / Journal Engine Contract / Checkpoint Contract / SQLite authority /
> FTS5 authority / Read Model authority / Room semantics）；现有 ingestion 组件仅完成
> 持久化/审计所需的最小扩展（`ingestion/approval.py`、`ingestion/evidence_store.py` 新增，
> `ingestion/pipeline.py` 扩展 approve gate / evidence snapshot / receipt 审计字段）。

---

## 执行摘要（真实执行）

2026-08-11 真实执行 durable E2E（`e2e/emh3/run_durable_e2e.py`，双进程，无 fixture 硬编码）：

```text
外部 source（98 bytes，真实 unittest 执行 stdout，Ran 20 tests / OK）
→ LocalFileAdapter（exact SHA256）
→ DRY_RUN（review_packet_digest R）
→ explicit approval of R（approved_by=GOAL-EMH-3-durable-closure-e2e）
→ immutable evidence snapshot（evidence/<sha256>/source.bin，98 bytes）
→ COMMIT（2 journal events）
→ Checkpoint X（CHK-01KZPZ2AFAKBRAH7FA8RRDE33X）
→ 关闭所有句柄
→ 全新 python 子进程（Phase B，零内存态继承）
→ 重开同一 root：journal chain 校验 / 加载 checkpoint X / SQLite rebuild /
  FTS rebuild / Read Model Candidate / 跨进程 replay / source mutation
→ OUTCOME: PASS
```

Phase B 跨进程断言全部成立：**same canonical_revision / same checkpoint_id /
same state_digest / same event IDs / same entity IDs / same source provenance**。

---

# Final Report

```yaml
RESULT:
  GOAL_EMH_3_DURABLE_ADMISSION_CLOSURE: COMPLETE
  OVERALL: PASS
  ALLOW_CONTROLLED_REAL_INGESTION_V0_1_CLOSEOUT: APPROVED

DURABLE_CANONICAL_ROOT:
  path: sandbox/alpha-canonical/
  restart_replay: PASS（Process A commit → close all handles → 全新子进程 Process B
    reopen same root → journal chain 校验 → 加载 checkpoint X → state_digest 一致）
  canonical_revision: journal:a8508502f81f3ad660d31f0009c5630576014e6e193b8c49c892e7c3b603b66b
  state_digest: db3fb413b3dac9758f03704e790d0ebcdf8f059e1f4e78955063b6ccd86ca11f

EVIDENCE_STORE:
  model: content-addressed immutable evidence（concept evidence/<sha256>/source.bin；
    实际路径 sandbox/alpha-canonical/evidence/<sha256>/source.bin + meta.json）
  exact_bytes: 98（store.load == 原始 source bytes）
  content_hash: 44f6f9f76210e1f123f63eae45bf8ee7a0fe0b656ad2b0541b585da405bb2ec3
  source_mutation_test: PASS（source 改写为 version B，mutated hash
    478ce2f99a48fb6df21e7e330f05dbaa52f25aaf098338decf28d741a819f3c4 ≠ content_hash；
    evidence 仍 version A、verify=True、Canonical Memory journal 不变）
  secret_retention: 0 bytes（SECRET_BLOCKED 在 evidence snapshot 之前早退；
    evidence store 恒 0 secret bytes；registry 无条目；无 receipt 文件——
    secret source hash 不落任何审计文件；仅既有 envelope 存档（engine 契约）
    含 hash，已在 KNOWN_LIMITATIONS 声明）

APPROVAL_AUDIT:
  approved_by: GOAL-EMH-3-durable-closure-e2e
  approved_at: 2026-08-10T23:10:32.799Z
  review_packet_digest: 6dd8fed147ffb9ab83b70ba01cc1092ace4f12f890e9ba6000327c6e4b704ab4
  candidate_binding: PASS（receipt approval.review_packet_digest == dry_run
    review_packet_digest == commit review packet digest；candidate_digest
    2dd6aa3c4489075ff241af5e17e3c3503a29173f091528d549e3202a5a00dbf2 可从 journal
    实体机械重算，剥离引擎注入的 entity_digest 字段）
  stale_approval: PASS（DA6：source 变更后复用旧 digest → APPROVAL_STALE → zero
    Journal append；必须重新 dry-run / approve B）

PERSISTENT_IDEMPOTENCY:
  registry: PASS（registry.jsonl append-only 持久化于 durable root；跨进程判
    IDEMPOTENT_REPLAY 读磁盘，非进程内 cache）
  receipt: PASS（receipts/<ingestion_id>.json 持久化，含 approval/evidence/
    review_packet_digest/candidate_digest）
  retry_after_restart: PASS（全新子进程 approve 同一 ingestion →
    IDEMPOTENT_REPLAY，events_appended=0，journal_unchanged=true，
    registry_status=COMMITTED_CHECKPOINTED）

FULL_CHAIN:
  journal: PASS（events.jsonl + journal_head.json；Phase B chain 校验通过，
    event IDs 一致：EVT-01KZPZ2AESE1ZRGM89EFVDVRP1 / EVT-01KZPZ2AEYTQYEKQ0EJGSGNXV0）
  checkpoint: PASS（checkpoints/checkpoint-CHK-01KZPZ2AFAKBRAH7FA8RRDE33X.json；
    重启后 checkpoint_id / canonical_revision / state_digest 与 commit 时完全一致）
  sqlite: PASS（Phase B 从 durable journal 重建 →
    projection_health=CURRENT_AT_CHECKPOINT，projection_digest 与 commit 时一致）
  fts: PASS（Phase B FTS5 sync → CURRENT_AT_PROJECTION）
  readmodel: PASS（ReadModelCandidate build → READY，19 files，output_digest
    c91c0922d89e399d93c4d7b37ab8d0e6efce2b6ab1b6d405d584635b7c027aea）

ROOM_ISOLATION:
  sandbox_alpha: ADMITTED → COMMITTED_CHECKPOINTED（唯一允许的真实摄入房间）
  global: ROOM_ADMISSION_DENIED + zero append（DA10）
  closed: ROOM_ADMISSION_DENIED + zero append（DA10）

VALIDATION:
  original_tests: 328（68 ingestion + 260 runtime/schema，零回归）
  new_tests: 10（DA1-DA10 durable admission failure tests）
  total: 338（全部通过）
  restart_e2e: PASS（run_durable_e2e.py 真实双进程执行，
    durable-e2e-report.json: e2e/emh3/durable-e2e-report.json）

BLOCKERS: []

STOP:
  GOAL_EMH_3_DURABLE_ADMISSION_CLOSURE_AWAITING_CHATGPT_REVIEW
```

---

## G1 — Durable Canonical Root 关闭证据

| 要求 | 证据 |
|---|---|
| 明确、持久化的 sandbox-alpha Canonical Runtime root | `sandbox/alpha-canonical/`（路径依现有 `sandbox/` 实验载体区裁定，未 `git init`，未触碰 github-readmodel） |
| 跨进程存在 | Phase A（commit + checkpoint X + close every handle）→ 全新 `python` 子进程 Phase B 重开同一 root |
| validate Journal chain | Phase B `mode_verify` 以 read-only 重放整条 journal（engine.open 即链校验） |
| load checkpoint X + replay + verify state_digest | Phase B `canonical_revision` / `checkpoint_id` / `state_digest` 与 Phase A 快照逐字节一致 |
| same canonical_revision / event IDs / entity IDs / source provenance | revision `journal:a85085...`、checkpoint `CHK-01KZPZ2AFAKBRAH7FA8RRDE33X`、事件 ID、实体 ID（PROV-1QKP6M1MQ0J3BNCWHFKWVTD93P / MEM-0GX7Q630XMYQ7CJ18350VCCPFN）、provenance `content_hash` 均一致 |
| 不依赖之前进程内存状态 | Phase B 是独立 subprocess（`sys.executable` 全新进程），零内存态继承 |

持久化布局（durable root 顶层）：

```text
sandbox/alpha-canonical/
├── events.jsonl                 # Journal（append-only）
├── journal_head.json            # Journal head
├── checkpoint_head.json         # Checkpoint head
├── checkpoints/                 # Checkpoint X（含 bootstrap checkpoint）
├── canonical_projection.sqlite3 # SQLite authority（投影）
├── fts5_discovery.sqlite3       # FTS5 authority
├── ingestion/
│   ├── registry.jsonl           # 七态 dedup registry（append-only，跨进程）
│   ├── envelopes/<ING-...>.json # envelope 存档（既有行为）
│   └── receipts/<ING-...>.json  # receipt（approval/evidence 审计字段）
├── evidence/<sha256>/           # G2 immutable evidence store
│   ├── source.bin               # exact original bytes（原子写入）
│   └── meta.json                # content_hash / bytes / immutable / provenance 指向
└── readmodel-candidate/         # Read Model Candidate（catalog + rooms）
```

## G2 — Immutable Evidence Retention 关闭证据

- **模型**：content-addressed immutable evidence carrier。`evidence/<sha256>/source.bin`
  按内容寻址；同 hash 已存在时机械验证字节一致后返回既有记录（不重写）；写入采用
  `tempfile.mkstemp + os.replace` 原子替换。
- **三条 hash 恒等式**（DA4 机械验证）：

```text
stored bytes SHA256（44f6f9f7...2ec3）
== envelope source_content_hash（44f6f9f7...2ec3）
== Provenance source_content_hash（44f6f9f7...2ec3）
```

- **Mutable Source Test**（DA3 + E2E Phase B）：source vA → ingest → snapshot A →
  改 vB → `store.load` 仍 version A、`verify=True`、mutated hash ≠ content_hash、
  `journal_hashes(root)` 不变（Canonical Memory 不因外部 source 修改而改变）。
- **定位**：Evidence Store 不是 Canonical Truth、不是 Memory Entity；不进入 journal，
  仅由 Provenance `content_hash` 可验证地指向。
- **Secret Evidence Policy**（DA7）：`SECRET_BLOCKED` 早退发生在 gate/snapshot 之前：

```text
SECRET_BLOCKED:
  canonical_append: 0
  immutable_evidence_store: 0 secret bytes（total_bytes() == 0 机械断言）
  registry: 无条目
  receipt: 无文件（不落任何文件，含 hash）
```

  secret source hash 采用**保守策略：不保存**——任何审计载体（receipt/registry/
  evidence meta）都不出现 secret 指纹；阻断理由只出现在内存态报告与日志。
- **UNKNOWN / REVIEW_REQUIRED**：第一版采用 `not retained until approved`——
  `_snapshot_evidence` 仅在 approval gate 通过后调用，阻断/待审内容永不进入
  evidence store（无 quarantine 实现，因此不存在误当 canonical evidence store 的路径）。

## G3 — Explicit Approval Audit 关闭证据

- **机械语义**：每个 COMMIT receipt 固定记录 `approved_by` / `approved_at` /
  `review_packet_digest` / `candidate_digest` / `approval_status`（字段名见
  `_approval_gate` 与 receipt payload）。
- **Approval Binding**（DA5）：approved review packet digest == commit review packet
  digest。`candidate_digest`（normalized packet identity）可从 journal 实体机械重算
  （剥离引擎 append 注入的 `entity_digest` 字段——它不属于 normalizer 产出，
  注入会破坏确定性重算），与 receipt 记录一致。
- **Approval Mutation Test**（DA6）：DRY_RUN A → approve A → modify source →
  candidate B → commit with approval A → `APPROVAL_STALE`（expected_digest ≠
  actual_digest）+ `events_appended: 0` + journal_hashes 不变；随后重新
  dry-run / approve B 成功。STOP 语义：APPROVAL_STALE 是阻断态，不入 registry、
  不产生 receipt。
- **三级绑定**：explicit `approval_digest` > 同 ingestion dry_run receipt 的
  `review_packet_digest`（binding_source=dry_run_receipt）> 无先期 dry_run 时
  本次即批准（C4 自包含兼容，binding_source=explicit_approval_digest）。

## First Durable Controlled Ingestion

- 证据不是凭空硬编码 fixture：`e2e/emh3/sources/durable-ingestion-tests-2026-08-11.txt`
  是 2026-08-11 真实执行 `tests.ingestion.test_router` + `tests.ingestion.test_normalizer`
  的 stdout（98 bytes，Ran 20 tests / OK），bounded、safe（PUBLIC_SAFE）、non-secret、
  previously absent（canonical world 中不存在该 source）、clear provenance
  （TEST_RESULT / active room / claim 记录执行事实）、sandbox-alpha only。
- 全链串联：source bytes → adapter exact SHA256 → DRY_RUN → review packet digest R →
  explicit approval of R → immutable evidence snapshot → COMMIT → 2 journal events →
  checkpoint X → close → 新进程 → reopen → SQLite rebuild → FTS rebuild → Read Model
  Candidate → 跨进程 replay（零新事件）→ source mutation（evidence 不变）。

## Failure Tests（DA1-DA10，全部真实通过）

```text
DA1  durable commit survives process restart        PASS（子进程重开同 root，实体/provenance 在位）
DA2  checkpoint revision identical after reopen     PASS（checkpoint_id / revision / state_digest 一致）
DA3  source mutation does not mutate evidence       PASS（version B 改写后 evidence 仍 version A）
DA4  evidence hash mechanically verifies            PASS（stored SHA256 == envelope == provenance）
DA5  approval packet digest binding                 PASS（receipt 审计字段 + candidate_digest 机械重算）
DA6  stale approval rejected                        PASS（APPROVAL_STALE + zero append + 重新 approve B）
DA7  secret source not retained                     PASS（evidence 0 bytes + registry 无条目 + 无 receipt）
DA8  replay after process restart no new event      PASS（IDEMPOTENT_REPLAY + journal_unchanged）
DA9  downstream rebuild from durable journal        PASS（CURRENT_AT_CHECKPOINT / CURRENT_AT_PROJECTION / READY）
DA10 sandbox-alpha only; GLOBAL/CLOSED unchanged    PASS（ROOM_ADMISSION_DENIED + zero append）
```

## 保持不动 / 禁止 清单确认

- 未修改：Canonical Schema v0.1、Journal Engine Contract、Checkpoint Contract、
  SQLite Projection authority、FTS5 authority、Read Model authority、Room semantics、
  github-readmodel。
- 未重新设计：Envelope / Adapter / Sensitivity / Router / Normalizer / Dedup /
  Receipt / Pipeline（仅 `pipeline.py` 最小扩展 + 两个新增模块 approval / evidence_store）。
- 未引入：Quant ingestion、AI-GATE ingestion、Metro ingestion、自动 repository
  crawling、自动 chat harvesting、自动 promotion、自动 supersession、自动 conflict
  winner、Tencent Memory。

## KNOWN_LIMITATIONS

1. **envelope 存档含 secret hash**：`ingestion/envelopes/<id>.json` 是既有引擎契约
   （envelope 存档含 `source_content_hash`），本轮未改动。任务要求"允许 receipt 保存
   必要非敏感 metadata"且 secret hash 保守策略不落 receipt/registry/evidence——
   本实现满足该策略；envelope 存档为 v0.1 既有行为，作为已知边界声明，后续版本若需
   收紧可在 envelope 契约层面处理（本轮禁止修改 Envelope 契约）。
2. **跨进程并发写**：沿用 WriterLock 单写者契约（非本轮范围）。
3. **E2E root 可重复重建**：`run_durable_e2e.py` 每次运行重建
   `sandbox/alpha-canonical/` 以保证可重复审计；最后一次运行状态即持久 runtime。

---

_证据产物：`e2e/emh3/durable-e2e-report.json`（canonical JSON）、
`sandbox/alpha-canonical/`（持久 runtime）、`tests/ingestion/test_durable_admission.py`
（DA1-DA10）、`tests/ingestion/da_restart_worker.py`（跨进程 worker）、
`e2e/emh3/run_durable_e2e.py` + `e2e/emh3/durable_phase2.py`（双进程 E2E）。_
