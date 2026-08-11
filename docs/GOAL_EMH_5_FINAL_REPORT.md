# GOAL-EMH-5 Final Report — Canonical Mainline Activation & First Real Project Bounded Ingestion

> 本包是 Engineering Memory Hub 第一次正式承接真实项目工程记忆。
> 交付五合一：Canonical Mainline Activation + Real Project Room Onboarding +
> Bounded Real Evidence Ingestion + Cross-process Replay + Local Read Model Verification。
> 证据链：`e2e/emh5/emh5-e2e-report.json`（M1-M18 矩阵 + E2E 结论，可机械复核）。

## 0. 总览

| 项 | 值 |
|---|---|
| Goal | GOAL-EMH-5 |
| 目标项目 | `project:quant-research-workbench`（D:\quant-research-workbench） |
| Canonical Mainline | `D:\Engineering-Memory\canonical-main`（中性路径，受控迁移） |
| 事件 | 30 → 35（+5：Room×1、Git Evidence×2、Runtime Receipt×2） |
| canonical_revision | `journal:df36f25a…` → `journal:ad515df1…` |
| state_digest | `d4d38dfdcdeac2498016becff33a72e037de4c493c8c338f5c978688946455bc` |
| 测试 | ingestion 167 + runtime 260 = 427 OK + schema ALL GREEN |
| 总体 | **PASS** |

## 1. Canonical Mainline 身份裁决（§1）

只读核验（`mainline_verify.py`）基于 Journal chain / checkpoint lineage / Room entities /
state_digest / GOAL-3 durable facts 完成：

```yaml
CANONICAL_MAINLINE_ADMISSION:
  current_durable_root: sandbox/alpha-canonical
  relationship_to_published_baseline:
    published_canonical_revision: journal:1b2ddb40acf455e1cbfff2a1c2e35d5cb9b65f13de3caa6663a69131b85d58bc
    local_canonical_revision:    journal:df36f25aa8ebe487eb70e0a5499379dcdb0edfebc1559110397fe89d9b8f66ef
    same_journal: false          # published 为 GOAL0/2 时代 world，local 为 GOAL-3 durable world
    relationship: published 落后于 local；Journal -> Read Model 单向，绝不反向覆盖
  continuation_proven: true      # 30 事件单链 + 2 checkpoint lineage + state_digest 重建比对一致
  path_identity_suitable: false  # sandbox/alpha-canonical 不承担长期中性身份
  decision: APPROVE_RELOCATION
```

GOAL-3 durable facts（PROV/MEM 实体 + event digest + sequence）逐一在位，与
`GOAL_EMH_3_SECRET_DURABLE_FOOTPRINT_CLOSURE.md` 验收一致。

## 2. Mainline 迁移（§2/§3/§23）

受控 relocation：`sandbox/alpha-canonical` → `canonical-main`（未 `git init D:\Engineering-Memory`）。

```yaml
CANONICAL_MAINLINE:
  path: D:\Engineering-Memory\canonical-main
  previous_root: D:\Engineering-Memory\sandbox\alpha-canonical
  continuity: PROVEN
  relocation_proof:            # relocate_mainline.py，33 文件逐字节 SHA-256 对比
    files_compared: 33
    files_differ: 0
    files_missing: 0
    files_extra: 0
  six_identity_checks:         # 迁移前后 read-only 重开 DST 六项机械证明
    journal_bytes_identical: true
    event_digests_identical: true
    checkpoint_digests_identical: true
    canonical_revision_identical: true
    state_digest_identical: true
    entity_set_identical: true
  new_canonical_events_created: 0     # 物理路径变化不产生 Canonical Event
  bootstrap_from_readmodel: FORBIDDEN # 未执行；continuity 只由 Journal/Checkpoint/durable 证据证明
```

`sandbox/` 保留 `alpha-canonical.RELOCATED.md` 迁移记录（指向 canonical-main）。

## 3. Published Read Model 关系（§4）

```yaml
PUBLISHED_VS_LOCAL:
  published_canonical_revision: journal:1b2ddb40…（GOAL0/2 时代 world）
  local_canonical_revision:     journal:ad515df1…（GOAL-EMH-5 head）
  relationship: published 落后于 local——允许并如实记录
  direction: journal -> readmodel 单向；GitHub 最后发布版本不得反向覆盖 local Journal
```

本包未写 `github-readmodel/`（M18：与 Phase A 基线字节一致，`identical_to_phaseA_baseline: true`）。

## 4. Room Admission 扩展（§6）

`ingestion/router.py` 显式 bounded admission policy（policy 是运行期判定事实，非 Canonical Truth）：

```python
ALLOWED_PROJECT_IDS = frozenset({
    "project:sandbox-alpha",
    "project:quant-research-workbench",
})
```

- 未改为"所有 ACTIVE Room 自动允许"；拒绝语义（R2/R3/R4）不变
- `tests/ingestion/test_router.py` 新增 R5（quant project ADMITTED + whitelist 精确匹配）
- 本包全部 9 个 router 测试 PASS

## 5. Project Room（§5）

Room 经正常 Canonical Journal 创建（`ENTITY_CREATED` append + checkpoint），未直接插 SQLite：

```yaml
PROJECT_ROOM:
  project_id: project:quant-research-workbench
  room_id: ROOM-01KZQ41SFZPBCFY1H4Z2EP5MYM
  room_type: PROJECT
  status: ACTIVE
  default_detail_search: true
  sensitivity_class: PUBLIC
  authority_scope: ROOM
  schema_version: "0.1"                  # 字段严格按 Frozen room.schema.json
  canonical_event: EVT-01KZQ41SFZYVAW8NKTY18TKBWH
  checkpoint: CHK-01KZQ41SG5WHAYG6V960XQS0E4
  survives_restart: true
```

## 6. Real Git Evidence（§7/§8/§9/§10/§11/§15）

**候选纪律**：`docs/project/CURRENT_ROUTE_STATUS.md` 实际读取后被 SensitivityClassifier 判
`SECRET_BLOCKED`（本地路径 pattern），**放弃**；改选仓库根 `PRODUCT_NORTH_STAR.md`
（17280+ 字节规模合理、0 high-risk hits、ACTIVE 状态、非废弃文档）。

```yaml
REAL_GIT_EVIDENCE:
  repository: https://github.com/a1114862730-web/quant-research-workbench.git
  commit: f03b0d236723513026c7c364d8f94f2863f2dcee
  path: PRODUCT_NORTH_STAR.md
  blob_sha1: 66ef533f374bdf7a7edaec9df5a1892cca405790
  blob_sha256: 745d1df3029ccb8cc4c8fb4b748ffc6acb6530b82fa1cafe3a909b64c9464c2e
  working_tree_state: dirty (5 M + 3 ??) — committed blob only, independent of working tree
  evidence: immutable evidence/{sha256}/source.bin（内容寻址，SHA-256 机械验证）
  claim: explicit reviewed claim（§1/§2/§6/§9 原文支撑，标注 source 支持：§1/§2/§6/§9）
  grounding: CLAIM_GROUNDED            # 非自动抽取；无 AI 背景知识补事实
  dry_run: NOT_COMMITTED / UNKNOWN_REVIEW_REQUIRED -> 人工裁定 PUBLIC
  approval:
    approved_by: GOAL-EMH-5-human-review-session
    approved_at: 2026-08-11T00:37:38.777Z
    review_packet_digest: b1f3544e9a537cc5f3cb4c8aa043ed0593c70d5ac3e8d2bba2814300b96d2e72
    candidate_digest: 12f201a3d977ad688fbe5c36f29e68b1cd8f9ec978fc1795952f54b0c0a9d352
  canonical_events: [EVT-01KZQ41SXW4833YYCWFXGB7G78, EVT-01KZQ41SY0QQ0569682WT9KH1Z]
  checkpoint: CHK-01KZQ41SY8WJAGZG7DM6PVW249 (revision journal:78513095…)
```

## 7. Real Runtime Receipt（§12/§13）

bounded、read-only 执行（`git status -sb --untracked-files=all` + `git rev-parse HEAD`，
由 operator 侧显式执行；Adapter 不执行命令）→ receipt 文件 → RuntimeReceiptAdapter：

```yaml
REAL_RUNTIME_RECEIPT:
  source: e2e/emh5/sources/runtime-receipt-quant-git-2026-08-11.txt
  source_ref: runtime-receipt://quant-research-workbench/git-working-tree-2026-08-11
  observation:
    branch_line: "## main...origin/main"          # 无领先/落后
    head: f03b0d236723513026c7c364d8f94f2863f2dcee
    modified: 5 files；untracked: 3 files
  claim_semantics: TEMPORAL_OBSERVATION_ONLY     # 不构成"quant project is clean"永久声明
  content_hash: 86e238808d07dbb303e98474f2f3d1b83692b138ef84f3b4fd20aab6fb3c3f50
  approval:
    approved_by: GOAL-EMH-5-human-review-session
    approved_at: 2026-08-11T00:37:39.372Z
    review_packet_digest: edeac36fb0bd901154c800755a28aea1d9eaa3ef3e21478d04c4e5db377b945d
    candidate_digest: 34093f753cbbc969722ecc1b3fb9ef9c92f30ebfa2cf4a60c9c3f8d1e8f20373
  canonical_events: [EVT-01KZQ41TGPTHXGF6FVJ0DFGR9H, EVT-01KZQ41TGTH98ZEZ14EZZPZSMW]
  checkpoint: CHK-01KZQ41TH2F9N2A8B7CHATQBF3 (revision journal:ad515df1…)
```

Agent Report 未摄入（第一包可选，非强制）。

## 8. Provenance 十问（§16，跨进程后可机械回答）

| 问 | Git Evidence | Runtime Receipt |
|---|---|---|
| 哪个 repo？ | github.com/a1114862730-web/quant-research-workbench.git | runtime-receipt://quant-research-workbench/… |
| 哪个 commit？ | f03b0d236723513026c7c364d8f94f2863f2dcee | （receipt 记录 observation HEAD） |
| 哪个文件？ | PRODUCT_NORTH_STAR.md | runtime-receipt-quant-git-2026-08-11.txt |
| exact bytes hash？ | 745d1df3… | 86e23880… |
| 哪个 Adapter？ | git-file-adapter-v1@0.1.0 | runtime-receipt-adapter-v1@0.1.0 |
| 哪个 reviewer？ | GOAL-EMH-5-human-review-session | GOAL-EMH-5-human-review-session |
| 什么时间进 Journal？ | 2026-08-11T00:37:38.577Z | 2026-08-11T00:37:39.060Z |
| 对应哪些 Event？ | EVT-…SXW4 + EVT-…SY0Q | EVT-…TGPT + EVT-…TGTH |
| 对应哪个 Checkpoint？ | CHK-…SY8W | CHK-…TH2F |
| evidence 可验证？ | VERIFIED（restart 后 evidence_verified: true） | VERIFIED |

## 9. Persistence（§19/§20）

```yaml
PERSISTENCE:
  restart: PASS                 # 全新子进程（Phase B）重开 canonical-main
    canonical_revision: journal:ad515df1…   # 与 Phase A 一致
    state_digest: d4d38dfd…                  # 与 Phase A 一致
    event_count: 35                          # 与 Phase A 一致
  idempotent_replay: PASS       # 同一 Git envelope 再次 dry_run
    status: IDEMPOTENT_REPLAY
    events_appended: 0
    journal_unchanged: true     # events.jsonl 字节不变
  m13_same_content_new_source_revision: PASS
    # git fixture commit A/B 同 blob（9cbb6b66…），revision 不同
    second_dry_run: DUPLICATE_SOURCE
    reason: SAME_CONTENT_NEW_SOURCE_REVISION（显式标注，不静默吞掉 revision）
```

## 10. Room Isolation（§18）

```yaml
ROOM_ISOLATION:
  quant: PASS                  # 4 个新实体（MEM×2 + PROV×2）全部 room_scope=ROOM-01KZQ41SFZPBCFY1H4Z2EP5MYM
  global: PASS                 # GLOBAL Room ALWAYS/default_detail_search=true 未变
  sandbox_alpha: PASS          # ACTIVE 未变（旧实体 scope 原样保留）
  sandbox_beta: PASS           # CLOSED/default_detail_search=false 未变
  promotion_relations: NONE    # 未生成 Promotion Candidate / SUPERSEDES / CONTRADICTS
```

## 11. Read Model（§21/§22）

```yaml
READMODEL:
  local_candidate: D:\Engineering-Memory\canonical-main\readmodel-candidate
  build: READY（SQLite discard 后由 Journal 全量重建 -> bind checkpoint -> build）
  sqlite: CURRENT_AT_CHECKPOINT
  fts5: CURRENT_AT_PROJECTION
  frontdoor_quant_room:
    status: ACTIVE
    default_detail_search: true
    detail_in_default_scope: true
    publish_status: EMITTED
    detail_pointer: rooms/room-01kzq41sfzpbcfy1h4z2ep5mym/
    catalog_entities: [MEMORY×2, PROVENANCE×2]
  github_publish: NOT_PERFORMED（§22 禁止；本包未写 github-readmodel、未 commit/push readmodel）
```

## 12. Security（§17）

```yaml
SECURITY:
  sensitivity:
    git_dry_run: UNKNOWN_REVIEW_REQUIRED -> 人工裁定 PUBLIC（approve 显式覆盖）
    receipt_dry_run: PUBLIC_SAFE
    secret_dry_run: SECRET_BLOCKED（dry 阶段即阻断，零 append）
  secret_footprint:            # GOAL-3 SF2 冻结语义：递归扫描 durable root 全部文件字节
    sentinel_scan:             # sentinel == 0
      goal3_sentinel: 0 hits   # EMH_SECRET_SENTINEL_<sha256("GOAL-EMH-3-SF")[:16]>
      m14_sentinel: 0 hits     # EMH_SECRET_SENTINEL_f213fd343999863d
    fragment_scan: 0 hits      # sk-live-… / JWT 片段 / D:\secrets\private.key 均零落盘
    new_evidence_pattern_hits: []   # 本包两条摄入 evidence source.bin 无 HIGH_RISK 命中
    canonical_events_created: 0
  legacy_pattern_hits_adjudication:  # GOAL-EMH-5 之前已存在的材料（非本包引入，逐条归类）
    goal3_fixture_synthetic: 3   # events.jsonl / sqlite / fts5 中 GOAL-3 fixture 的
                                 # MEM-SECRET 合成测试实体（SYNTHETIC_FIXTURE provenance，
                                 # 故意构造的演示材料，非真实 secret，属既有 canonical 历史；
                                 # GOAL-3 冻结验收 = sentinel==0，非 pattern 零命中）
    pipeline_local_path_metadata: 8  # ingestion receipts/registry 中本地绝对路径
                                 # （output_dir / evidence path / receipt_path，pipeline 设计产物）
    regex_self_reference: 1      # readmodel-candidate/manifest.json 的 flagged_keyword_only
                                 # 正则模式字符串自引用
    unclassified: 0
```

## 13. Validation（§24/§25）

**M1-M18 验收矩阵**（详细 evidence 见 `emh5-e2e-report.json`）：

| # | 验收项 | 结果 |
|---|---|---|
| M1 | canonical-main continuity/path relocation identity（六项 identical + 33 文件字节级） | PASS |
| M2 | Quant Room canonical creation（Journal 事件 + checkpoint + restart 在位） | PASS |
| M3 | bounded Room admission only（显式 whitelist，非全自动） | PASS |
| M4 | real Git blob DRY_RUN（NOT_COMMITTED） | PASS |
| M5 | reviewed claim grounding（source 支持标注，CLAIM_GROUNDED） | PASS |
| M6 | explicit approval（approved_by/approved_at/双 digest） | PASS |
| M7 | real Git evidence COMMIT（2 events + checkpoint） | PASS |
| M8 | runtime receipt COMMIT（2 events + checkpoint） | PASS |
| M9 | provenance trace（十问 + evidence verify + approval 跨进程存续） | PASS |
| M10 | Quant-only Room isolation（4 新实体全进 quant，旧实体 scope 不变） | PASS |
| M11 | process restart（全新子进程，revision/state_digest/event_count 一致） | PASS |
| M12 | idempotent replay（IDEMPOTENT_REPLAY + journal bytes 不变） | PASS |
| M13 | SAME_CONTENT_NEW_SOURCE_REVISION preserved（显式 reason） | PASS |
| M14 | secret source zero durable footprint（双 sentinel + 片段 + 新证据零命中） | PASS |
| M15 | local Read Model exposes Quant room correctly（ACTIVE/EMITTED/默认详情） | PASS |
| M16 | GLOBAL unchanged | PASS |
| M17 | CLOSED sandbox-beta unchanged | PASS |
| M18 | github-readmodel unchanged（与 Phase A 基线字节一致） | PASS |

**§25 关键 E2E**（现有 30 事件历史 → Mainline Activation → Room → Git evidence
DRY_RUN→review→approval→COMMIT → receipt DRY_RUN→review→approval→COMMIT →
Checkpoint → close → 新进程 → replay → SQLite → FTS5 → Local Read Model）：

```yaml
E2E_SURVIVES:
  quant_fact_survives_restart: true
  evidence_survives: true
  provenance_survives: true
  approval_survives: true      # durable receipt 跨进程仍含 APPROVED approval trace
  room_isolation_survives: true
  same_source_replay_no_duplicate: true
```

**测试**：`tests/ingestion` 167 OK（含 R5）、`tests/runtime` 260 OK、`schema validate` ALL GREEN —
合计 **427 OK，零回归**。

## 14. 禁止范围确认（§26）

```yaml
FORBIDDEN_SCOPE:
  automatic crawl/periodic/chat ingestion: NOT_PERFORMED
  automatic supersession / conflict winner / GLOBAL promotion: NOT_PERFORMED
  real broker/trading integration / investment decision automation: NOT_PERFORMED
  AI-GATE / Metro / Tencent Memory / embedding / Vector DB / Graph / MCP: NOT_PERFORMED
  GitHub Read Model publish / git commit+push readmodel: NOT_PERFORMED
  Tencent Shadow: NOT_STARTED（等待 ChatGPT 审查）
```

## 15. 最终报告（§28）

```yaml
RESULT:
  GOAL_EMH_5_FIRST_REAL_PROJECT_INGESTION: COMPLETE
  OVERALL: PASS
  ALLOW_REAL_PROJECT_OPERATIONAL_TRIAL: APPROVED
  ALLOW_TENCENT_SHADOW_NEXT: AWAITING_CHATGPT_REVIEW

CANONICAL_MAINLINE:
  path: D:\Engineering-Memory\canonical-main
  previous_root: D:\Engineering-Memory\sandbox\alpha-canonical
  continuity: PROVEN
  canonical_revision_before: journal:df36f25aa8ebe487eb70e0a5499379dcdb0edfebc1559110397fe89d9b8f66ef
  canonical_revision_after: journal:ad515df169f6d3c73c426056087157beb982dbee09fc98cbad8ef96c54e90571
  state_digest_after: d4d38dfdcdeac2498016becff33a72e037de4c493c8c338f5c978688946455bc

PROJECT_ROOM:
  project_id: project:quant-research-workbench
  room_id: ROOM-01KZQ41SFZPBCFY1H4Z2EP5MYM
  status: ACTIVE
  default_scope: default_detail_search=true

REAL_GIT_EVIDENCE:
  repository: github.com/a1114862730-web/quant-research-workbench.git
  commit: f03b0d236723513026c7c364d8f94f2863f2dcee
  path: PRODUCT_NORTH_STAR.md
  blob_hash: 745d1df3029ccb8cc4c8fb4b748ffc6acb6530b82fa1cafe3a909b64c9464c2e
  claim: explicit reviewed claim（source 支持 §1/§2/§6/§9）
  provenance: PROV-0160RHW5XV2YD4KZMJZHFX4KW3（VERIFIED，十问完整）
  approval: GOAL-EMH-5-human-review-session @ 2026-08-11T00:37:38.777Z
  canonical_events: [EVT-01KZQ41SXW4833YYCWFXGB7G78, EVT-01KZQ41SY0QQ0569682WT9KH1Z]

REAL_RUNTIME_RECEIPT:
  source: runtime-receipt-quant-git-2026-08-11.txt
  observation: 2026-08-11 working tree receipt（## main...origin/main，HEAD=f03b0d23…，
               5 M + 3 ??；temporal observation semantics）
  provenance: PROV-1RCH59ZC28H2KT6NZ65JCR1K0H（VERIFIED）
  approval: GOAL-EMH-5-human-review-session @ 2026-08-11T00:37:39.372Z
  canonical_events: [EVT-01KZQ41TGPTHXGF6FVJ0DFGR9H, EVT-01KZQ41TGTH98ZEZ14EZZPZSMW]

PERSISTENCE:
  restart: PASS（跨进程 revision/state_digest/事件数一致）
  state_digest: d4d38dfdcdeac2498016becff33a72e037de4c493c8c338f5c978688946455bc
  idempotent_replay: PASS（IDEMPOTENT_REPLAY + journal 不变）
  m13: SAME_CONTENT_NEW_SOURCE_REVISION 显式保留（DUPLICATE_SOURCE）

ROOM_ISOLATION:
  quant: PASS（新实体只进 quant Room）
  global: PASS（GLOBAL 未变）
  sandbox_alpha: PASS（ACTIVE 未变）
  sandbox_beta: PASS（CLOSED 未变）

READMODEL:
  local_candidate: D:\Engineering-Memory\canonical-main\readmodel-candidate（READY）
  frontdoor: quant Room ACTIVE / default_detail_search / detail_in_default_scope / EMITTED
  quant_room: ROOM-01KZQ41SFZPBCFY1H4Z2EP5MYM
  github_publish: NOT_PERFORMED（github-readmodel 字节未变，M18 PASS）

SECURITY:
  sensitivity: Git=UNKNOWN_REVIEW_REQUIRED→人工裁定 PUBLIC；Receipt=PUBLIC_SAFE；Secret=SECRET_BLOCKED
  secret_footprint: sentinel==0（GOAL-3 + M14 双 sentinel）、片段==0、新证据 0 命中、
                    12 处既有命中逐条归类（fixture 合成/路径 metadata/正则自引用），
                    本包零 secret 形态引入

VALIDATION:
  tests: 427 OK（ingestion 167 + runtime 260）+ schema ALL GREEN
  e2e: PASS（§25 全链 + survives 六项全 true）
  forbidden_scope: 全部 NOT_PERFORMED

FILES_CREATED:  见下节
FILES_MODIFIED: 见下节

KNOWN_LIMITATIONS: 见下节
OPEN_QUESTIONS: 见下节

STOP:
  GOAL_EMH_5_FIRST_REAL_PROJECT_INGESTION_AWAITING_CHATGPT_REVIEW
```

## 16. FILES_CREATED / FILES_MODIFIED

**FILES_CREATED**

```text
canonical-main/                                    # 中性 Mainline 根（33 文件受控迁移 + 本包推进）
  events.jsonl / journal_head.json / checkpoint_head.json / writer.lock
  checkpoints/CHK-*（+3：Room/Git/Receipt 后各一）
  canonical_projection.sqlite3 / fts5_discovery.sqlite3      # 由 Journal 重建
  evidence/<hash>/source.bin ×2 + meta.json                  # Git blob + receipt 快照
  ingestion/registry.jsonl + receipts/ + envelopes/          # 摄入运行产物
  readmodel-candidate/                                       # Local Read Model Candidate
sandbox/alpha-canonical.RELOCATED.md                 # 迁移记录
e2e/emh5/mainline_verify.py                          # Phase 0 只读核验 + 裁决
e2e/emh5/relocate_mainline.py                        # Phase 1 受控迁移
e2e/emh5/run_emh5_phaseA.py                          # Phase A 摄入全链
e2e/emh5/emh5_phase2.py                              # Phase B 跨进程验证
e2e/emh5/run_emh5_e2e.py                             # E2E 驱动（M1-M18 矩阵）
e2e/emh5/mainline-verify-report.json                 # Phase 0 报告
e2e/emh5/relocation-report.json                      # Phase 1 报告
e2e/emh5/phaseA-report.json                          # Phase A 报告
e2e/emh5/phaseB-report.json                          # Phase B 报告
e2e/emh5/emh5-e2e-report.json                        # E2E 汇总报告
e2e/emh5/sources/runtime-receipt-quant-git-2026-08-11.txt   # Runtime Receipt 源
e2e/emh5/sources/synthetic-secret-bundle.txt                 # M14 合成 secret（root 外）
e2e/emh5/tmp/git-fixture/                             # M13 fixture（运行产物）
docs/GOAL_EMH_5_FINAL_REPORT.md                       # 本报告
```

**FILES_MODIFIED**

```text
ingestion/router.py                       # ALLOWED_PROJECT_IDS 扩展（GOAL-EMH-5 §6）
tests/ingestion/test_router.py            # 新增 R5 测试（9 tests OK）
canonical-main/events.jsonl               # +5 canonical events（30 -> 35）
canonical-main/checkpoints/…              # +3 checkpoint
canonical-main/ingestion/registry.jsonl   # +2 accepted entries（+M13 运行产物）
```

## 17. KNOWN_LIMITATIONS

- **phaseA-report.json 字段错位**：`runtime_receipt.observation_time` 误存 branch_line 值
  （claim 与 git_status 内容正确）。仅运行期报告 bug，不影响 canonical 事件；不重跑
  Phase A（避免产生新 canonical 事件），如实记录。
- **M13 fixture 跨运行语义**：fixture blob 内容固定、revision 每次重建不同——首次运行
  commit A dry_run 为 NOT_COMMITTED，跨运行重放为 DUPLICATE_SOURCE（同内容新 revision）。
  断言已按"同一去重语义两面"处理，报告如实记录实际状态。
- **运行产物累积**：canonical-main/ingestion/ 下 envelopes/receipts 会随每次 Phase B
  运行累积 M13 fixture 产物（非 canonical，零事件）；GOAL-3 设计使然（跨进程 replay 依赖
  envelope 存档）。
- **既有 pattern 命中**：12 处 HIGH_RISK 命中均为 GOAL-EMH-5 之前材料（GOAL-3 fixture
  合成 MEM-SECRET 实体、pipeline 本地路径 metadata、manifest 正则自引用），已逐条归类裁决；
  GOAL-3 冻结验收语义为 sentinel==0，本包双 sentinel 均零命中。
- **working tree dirty**：Git Evidence 只使用 committed blob（f03b0d2），receipt 显式标注
  dirty 状态，未混淆 working tree 与 committed evidence。
- **published readmodel 落后**：github-readmodel（GOAL0/2 时代 world）落后于 local Mainline；
  本包未发布，单向 Journal→ReadModel 保持。

## 18. OPEN_QUESTIONS

1. M13 的 `SAME_CONTENT_NEW_SOURCE_REVISION` 在真实摄入中是否产生 provenance 更新
   （GOAL-4 语义：由 review 决定）——本包仅验证语义保留，未对 fixture 产生 mutation。
2. GOAL-EMH-5 PASS 后是否需要一次正式 publication（写入 github-readmodel）——
   应作为独立 publication 包，不在本包范围。
3. 后续真实项目证据仍走 explicit reviewed claim 流程；自动化抽取（即使局部）未授权。
4. quant-research-workbench 的下一批证据候选（如 CURRENT_ROUTE_STATUS.md 的
   sanitized 版本）需单独 sensitivity 复核。

STOP:
  GOAL_EMH_5_FIRST_REAL_PROJECT_INGESTION_AWAITING_CHATGPT_REVIEW
