# GOAL-EMH-3 Final Report — 受控真实摄入管道 v0.1

执行日期：2026-08-11。本报告按任务文档 §31 模板输出，全部数据来自真实执行（`e2e/emh3/run_e2e.py` 与 `python -m unittest` 全仓库测试套件），非推断。

```yaml
RESULT:
  GOAL_EMH_3_CONTROLLED_REAL_INGESTION: COMPLETE
  OVERALL: PASS
  ALLOW_NEXT_INGESTION_STAGE: TRUE

INGESTION_CONTRACT:
  envelope: 完整实现——ingestion_id / ingestion_schema_version(0.1) / received_at /
    source_type / source_ref / source_revision / source_content_hash /
    requested_room_id / producer / adapter_id / adapter_version / payload；
    envelope 以 canonical JSON 持久化于 ingestion/envelopes/，结构由 schema 校验
  source_identity: source_content_hash = SHA-256(exact source bytes)，与
    normalized interpretation 严格分离；identity 由 adapter 产生、envelope 携带、
    dedup/registry 全链一致（E2E: 190c8a70ed7e2f58b2020be63fb13528b37602311582eeefa3fa998edc873e7d）
  adapters: LocalFileAdapter（exact bytes + SHA-256 source identity，
    source_type=TEST_RESULT/POWERSHELL_FACT 真实使用）；adapter 接口预留扩展
  room_admission: 仅 project:sandbox-alpha（ROOM-01KZPXRCB7NSH7E1F2V0XSABSY）；
    GLOBAL/CLOSED/unknown room -> ROOM_ADMISSION_DENIED + 零 journal append（R1-R4 覆盖）

SENSITIVITY:
  classification: 五级全实现——PUBLIC_SAFE / INTERNAL / CONFIDENTIAL /
    SECRET_BLOCKED / UNKNOWN_REVIEW_REQUIRED（S1-S5 覆盖）；
    E2E 真实运行事实分类为 PUBLIC_SAFE
  secret_block: synthetic-secret bundle -> SECRET_BLOCKED，
    0 events appended，journal unchanged（journal_hashes 前后一致，
    source_content_hash=3f8eacf202a4a1147fde1cd30246965cc0364af224301d10920312b50bb61e20）
  canonical_secret_absence: SECRET_BLOCKED 阻断于 classify 阶段（零 canonical
    append，且不进 registry 状态机，F4 验证）

PROVENANCE:
  capture: 真实运行事实捕获——真实执行 unittest（envelope+sensitivity 套件）
    并捕获 stdout 为 source bytes（98 bytes，Ran 25 tests / OK），
    写入 e2e/emh3/sources/ingestion-tests-2026-08-11.txt
  authority: Ingestion 不是 Canonical Authority；只有 Journal accepted event
    是 canonical truth（ingestion 产出以 extensions/候选形式存在，未自称权威）
  claim_domain: claim 为工程运行事实陈述（"25 个测试全部通过"），
    非 authoritative 声明，附 source hash 可复核
  traceability: source bytes -> source_content_hash -> envelope
    (ING-01KZPXRCTZXEJ2DRRAVHY3A17F) -> candidates
    (PROV-0ZRYVBY53T6ZCXCDS9CMS10PQD / MEM-19S4109F8XMP8HT45DB88A9WNN) ->
    journal events (EVT-01KZPXRD4BJE89RWHACFD0GRC9 / EVT-01KZPXRD4GAY5Z94F0RAYXGHY8)
    -> checkpoint -> sqlite -> fts5 -> read model candidate，全链可审计

DRY_RUN:
  deterministic: 同一 bundle 两次 dry_run 产出确定性 candidate IDs
    （seed = SHA-256(JCS({source_content_hash, entity_type, index}))）
  journal_unchanged: DRY_RUN 前后 journal_hashes 完全一致（零 append，零 checkpoint）
  review_packet: admission=ADMITTED / sensitivity=PUBLIC_SAFE /
    candidates=[PROVENANCE, MEMORY]（2 个）供人工审查，人工边界在
    explicit approve 处强制

COMMIT:
  approval: explicit approve（approval_note="E2E real run approve"），
    无隐式 commit 路径
  events: 2 events（PROVENANCE -> MEMORY 顺序），producer=INGESTOR、
    actor=ingestion:{ingestion_id}、occurred_at=received_at（C2 验证）；
    canonical_revision=journal:139403ba515a971187e5f635a0bd27fe5e5493f45768fc0886acc95a0ca1075f
  checkpoint: CHK-01KZPXRD4R6WZZ8PAN0WDH2A6K（journal head 对齐后创建）
  partial_failure_semantics: 无 multi-event transaction（冻结 Journal Contract）——
    append 部分失败 -> PARTIALLY_COMMITTED、checkpoint 失败 ->
    COMMITTED_UNCHECKPOINTED、下游失败 -> DOWNSTREAM_PROJECTION_FAILED，
    状态如实记录且可 retry 续跑（F1-F3 覆盖）

IDEMPOTENCY:
  ingestion_id: 同 ingestion_id 同 hash 已 committed -> IDEMPOTENT_REPLAY
    （E2E 重放同一 bundle 验证：0 新事件，registry 保持 COMMITTED_CHECKPOINTED）
  source_hash: 同 id 不同 hash -> REJECT；不同 id 同 hash -> DUPLICATE_SOURCE
    （D1-D4 覆盖；dedup 只认字节 identity，不比 claim）
  committed_retry: COMMITTED_CHECKPOINTED 再 approve -> IDEMPOTENT_REPLAY 早退
  downstream_retry: PARTIALLY_COMMITTED / COMMITTED_UNCHECKPOINTED /
    DOWNSTREAM_PROJECTION_FAILED 可 retry 续跑（continuation 状态跳过 dedup
    短路；journal 领先 checkpoint 时先 heal 对齐再续跑，I1-I4 覆盖）

FULL_CHAIN:
  journal: events.jsonl + journal_head（canonical truth，2 个新事件）
  sqlite: canonical_projection.sqlite3，health=CURRENT_AT_CHECKPOINT
  fts5: fts5_discovery.sqlite3（trigram tokenizer，MEMORY 索引），
    health=CURRENT_AT_PROJECTION
  readmodel_candidate: e2e/emh3/readmodel-candidate/ 19 files、
    build_status=READY、output_digest=daec3dd7d7248ce580d954e3c29cb7ceb26e51bbc38cc7cc80d455d41dfc1799、
    manifest artifact_role=GENERATED_READMODEL_CANDIDATE
  room_isolation: 实体仅落入 sandbox-alpha room；GLOBAL promotion 禁用；
    canonical 重开（read-only engine）验证两实体存在且 state_digest 一致
    （d43068cdfa9eccdbea33b28bf4c6da01fe6ccf5c20b4850db9a470360743cbd6）

VALIDATION:
  tests: 全仓库 328 tests OK（52.7s）——ingestion 68（E1-E4/R1-R4/S1-S5/
    P1-P5/D1-D4/C1-C4/I1-I4/F1-F4/X1-X5）+ runtime 260（既有套件零回归）
  e2e: run_e2e.py 真实全链 PASS——bootstrap canonical world -> 真实运行事实
    捕获 -> LocalFileAdapter -> DRY_RUN -> review packet -> explicit approve ->
    COMMIT -> Journal -> Checkpoint -> SQLite -> FTS5 -> Read Model Candidate ->
    canonical reopen 验证 -> replay（零新事件）-> secret block（零 append）
  rejection_paths: SECRET_BLOCKED / ROOM_ADMISSION_DENIED / REJECT /
    DUPLICATE_SOURCE / 非法枚举 / 缺失 provenance 等拒绝路径全部测试覆盖
  forbidden_scope: runtime/ 零修改（全部冻结）；无自动 supersession /
    promotion / conflict winner；未接 Quant / AI-GATE / Tencent Memory

FILES_CREATED:
  ingestion 包（13）:
    - ingestion/__init__.py
    - ingestion/adapters/__init__.py
    - ingestion/adapters/local_file.py
    - ingestion/envelope.py            # Ingestion Envelope + 确定性 ULID
    - ingestion/ids.py                 # ingestion_id 生成
    - ingestion/sensitivity.py         # 五级敏感性分类
    - ingestion/router.py              # RoomAdmission（仅 sandbox-alpha）
    - ingestion/normalizer.py          # candidate 生成 + provenance completeness
    - ingestion/provenance_check.py    # provenance 实体校验
    - ingestion/dedup.py               # DedupRegistry（字节 identity）
    - ingestion/receipt.py             # Receipt 持久化
    - ingestion/registry.py            # IngestionRegistry（七态）
    - ingestion/pipeline.py            # IngestionPipeline（DRY_RUN/approve/commit/retry）
  tests/ingestion（11）:
    - tests/ingestion/__init__.py
    - tests/ingestion/test_helpers.py
    - tests/ingestion/test_envelope.py         # E1-E4
    - tests/ingestion/test_sensitivity.py      # S1-S5
    - tests/ingestion/test_router.py           # R1-R4
    - tests/ingestion/test_normalizer.py       # P1-P5
    - tests/ingestion/test_pipeline_dryrun.py  # D1-D4
    - tests/ingestion/test_pipeline_commit.py  # C1-C4
    - tests/ingestion/test_pipeline_idempotency.py  # I1-I4
    - tests/ingestion/test_pipeline_failure.py # F1-F4
    - tests/ingestion/test_full_chain.py       # X1-X5
  e2e/emh3（可重复审计沙箱）:
    - e2e/emh3/run_e2e.py
    - e2e/emh3/e2e-report.json
    - e2e/emh3/sources/ingestion-tests-2026-08-11.txt   # 真实运行事实
    - e2e/emh3/sources/synthetic-secret-bundle.txt      # secret block 演示源
    - e2e/emh3/canonical/*      # journal/checkpoints/sqlite/fts5/writer.lock
    - e2e/emh3/ingestion/*      # envelopes/receipts/registry.jsonl
    - e2e/emh3/readmodel-candidate/*   # 19 files read model 候选

FILES_MODIFIED:
  - work_mode.json（goal GOAL-EMH-0 -> GOAL-EMH-3；其余字段不变）
  runtime/ 零修改（冻结约束保持）

KNOWN_LIMITATIONS:
  - 第一阶段仅 LocalFileAdapter 与 sandbox-alpha 单 room（GLOBAL/CLOSED/unknown 拒绝）
  - GLOBAL promotion 禁用；read model 候选需人工审查后才能成为正式记忆
  - 无 multi-event transaction（冻结 Journal Contract），partial failure 如实记录
  - 无多源并发摄入协调（受 writer_lock 单 writer 约束）
  - E2E source 为该次真实测试执行事实，非 fixture 复用

OPEN_QUESTIONS:
  - 下一阶段 adapter 扩展（web/API/DB sources）优先级与 source_type 枚举扩展
  - sandbox-alpha 之外的 room 准入策略与多 room 路由参数化
  - claim 置信度分级是否需要新枚举（当前 claim 仅随 provenance 记录，无分级）

STOP:
  GOAL_EMH_3_CONTROLLED_REAL_INGESTION_AWAITING_CHATGPT_REVIEW
```
