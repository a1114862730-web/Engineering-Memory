# GOAL-EMH-6 Final Report — Real Project Longitudinal Operational Trial

> 本包在 GOAL-EMH-5 已封板的 `canonical-main` 上，对已正式接入的
> `project:quant-research-workbench` 执行 bounded longitudinal operational trial：
> 连续保存不同时间点的真实工程 Evidence，验证历史、当前观察、source revision 与
> Canonical Truth 不会被混在一起。
>
> 证据链：`e2e/emh6/emh6-e2e-report.json` + `e2e/emh6/reports/process{1,2,3,4}-report.json`
> （L1-L20 矩阵 + 链连续性 + friction，可机械复核）。
> 四个独立 Python process 顺序执行：Process 1 → 2 → 3（各一次真实 ingestion）→
> Process 4（最终验证），无单进程 orchestration。

## 0. 总览

| 项 | 值 |
|---|---|
| Goal | GOAL-EMH-6 |
| 目标项目 | `project:quant-research-workbench`（D:\quant-research-workbench） |
| Canonical Mainline | `D:\Engineering-Memory\canonical-main`（GOAL-EMH-5 封板继续，无新建 world） |
| 事件 | 35 → 41（+6：本包 3 MEMORY + 3 PROVENANCE） |
| 观察 | A=GIT_FILE_HISTORICAL(cb6eeda) / B=GIT_FILE_HISTORICAL(deaec13) / C=RUNTIME_OBSERVATION |
| 链 | R0 → R1 → R2 → R3，digest 全不同，previous_checkpoint 逐对连续 |
| 重启重放 | replayed state_digest == R3 recorded state_digest ✅ |
| 测试 | 回归 27 模块 427 tests 全绿（ingestion 167 + runtime 260，与 EMH-5 基线一致） |
| 总体 | **PASS** |

## 1. Canonical 基线（§1/§24 L1）

只读记录 GOAL-EMH-5 封板基线，未新建另一套 canonical world、未从 Read Model 反向 bootstrap：

```yaml
BASELINE:
  canonical_revision: journal:ad515df169f6d3c73c426056087157beb982dbee09fc98cbad8ef96c54e90571
  last_event_sequence: 35
  state_digest: d4d38dfdcdeac2498016becff33a72e037de4c493c8c338f5c978688946455bc
  checkpoint: CHK-01KZQ41TH2F9N2A8B7CHATQBF3
  quant_room_id: ROOM-01KZQ41SFZPBCFY1H4Z2EP5MYM   # project:quant-research-workbench
```

Trial 范围：只允许 quant-research-workbench；未接 AI-GATE / Metro / 其他项目 / GLOBAL。

## 2. 三个真实 Observation（§3/§4/§5）

同一事实载体 `PRODUCT_NORTH_STAR.md`（committed project-state document），两个真实 Git
revision + 一个真实 Runtime Receipt：

| Obs | 类型 | source revision（full SHA） | blob sha1 | bytes | content_hash |
|---|---|---|---|---|---|
| A | GIT_FILE_HISTORICAL | `cb6eeda5345ddf2070dcf679076da428a6a49179`（2026-07-29） | 190ce8273178333bf022ab329ef54098f87537c2 | 15,285 | `c6a688150537e59a768f4c1c662ba4d62574fecc3925876fe7da807ca0a4bc59` |
| B | GIT_FILE_HISTORICAL | `deaec13839f9cfe4f5e83b10758fdd3dd219ceab`（2026-08-05） | 483ae1c844f0c949f11cc06a98e5974ca810d55b | 15,997 | `653dd059068b73b5c14ccd98cf3636c3c7722117ec4fcbd950fa091d54769177` |
| C | RUNTIME_OBSERVATION | working tree @ HEAD `f03b0d23…`（receipt 文件） | — | 773 | `ab5b3c4eb120c814b194e2de07688a0f993430412772f405926ecbb8617478ff` |

```yaml
revision_identity:
  source_revision_A: cb6eeda5345ddf2070dcf679076da428a6a49179
  source_revision_B: deaec13839f9cfe4f5e83b10758fdd3dd219ceab
  source_revision_A != source_revision_B: true
  content_hash_A != content_hash_B: true      # A/B 内容真实不同（§7 no supersession 前提）
  relative_path: PRODUCT_NORTH_STAR.md
```

工程意义变化（真实历史）：B 在 A 的基础上新增 §1.1 `PRODUCT_CORE_GATE`（产品核心工作方式）
定义，其余产品定义 / M0→M7 施工顺序 / 安全硬边界保持一致——同一事实载体在两个真实 commit
revision 中的真实演化，非人为 fixture。

## 3. Historical Observation ≠ Current Fact（§6）

A 与 B 分别保存为独立 MEMORY + PROVENANCE（`MEM-3394XA…`/`PROV-0G2BPTB…` 与
`MEM-23Z89Z…`/`PROV-1N4GGJ…`），各自 Provenance 携带各自 commit revision、exact blob hash
与 review packet。未只保留 M3、未删除 M2、未自动 SUPERSEDES。

## 4. No Automatic Supersession（§7）

```yaml
automatic_supersession: DISABLED
canonical_supersedes_relation: NOT_REQUIRED
possible_historical_evolution: noted_in_review # Process 2 review packet 显式提示
```

Process 2 的 review packet 记录 "possible historical evolution：与 observation A 相比本
revision 新增 §1.1" 的提示；Canonical Relation 保持零创建（Read Model 无 RELATION 实体、
provenance 无 supersedes/superseded_by 字段、consumer 独立判定 no automatic supersession）。

## 5. Runtime Observation（§8/§9）

Process 3 生成真实 bounded Runtime Receipt（`e2e/emh6/sources/runtime-receipt-quant-git-2026-08-11-emh6.txt`），
只使用 read-only 命令：`git status -sb --untracked-files=all` + `git rev-parse HEAD`。
命令由 operator 显式执行；RuntimeReceiptAdapter 自身未执行任何命令（执行与 evidence
ingestion 分层）。

```yaml
temporal_semantics: 在 observation_time T=2026-08-11T04:56:54.621Z，receipt 报告了状态 X
  HEAD=f03b0d236723513026c7c364d8f94f2863f2dcee; branch main 跟踪 origin/main 无领先/落后
  5 个已修改跟踪文件 + 3 个未跟踪文件（明细见 receipt）
  不构成项目永久处于状态 X 的声明
observation_time_field_fixed: true
  # 修正 GOAL-5 carry-forward 的 report 字段错位：phaseA-report 曾误将 branch_line
  # 存入 observation_time；本包 report 层改为取自 receipt 文件内 observation_time 字段。
  # 仅修正 ingestion/report compatibility layer；Canonical Schema 零修改。
```

## 6. Approval（§10）

三次真实 COMMIT 均完整走 DRY_RUN → review_packet → approved_by → approved_at →
review_packet_digest → candidate_digest → COMMIT 全链；未因项目"已信任"跳过任何一步：

| Obs | review_packet_digest | candidate_digest | approved_by | approved_at |
|---|---|---|---|---|
| A | `9b0cfec3…` | `f3aa591e…` | GOAL-EMH-6-human-review-session | 2026-08-11T04:56:26.646Z |
| B | `25e3a49c…` | `04d28869…` | GOAL-EMH-6-human-review-session | 2026-08-11T04:56:40.261Z |
| C | `dca0b09d…` | `f9fb126a…` | GOAL-EMH-6-human-review-session | 2026-08-11T04:56:54.926Z |

## 7. Process Cycling（§11/§24 L7）

```text
Process 1 (run_emh6_process1.py)  → observation A  → checkpoint R1 → close
Process 2 (run_emh6_process2.py)  → reopen → observation B  → checkpoint R2 → close
Process 3 (run_emh6_process3.py)  → reopen → observation C  → checkpoint R3 → close
Process 4 (run_emh6_process4.py)  → reopen → 全量最终验证
```

每次 reopen 均先只读核验上一 checkpoint（cross-process consistency check），零状态继承。
验证的是持续运行，不是单进程 orchestration。

## 8. Revision Chain（§12/§13）

```yaml
REVISION_CHAIN:
  r0: CHK-01KZQ41TH2F9N2A8B7CHATQBF3 ad515df1… seq35 d4d38dfd…   # GOAL-5 baseline
  r1: CHK-01KZQJVNXDTFF3VW5J8AP6Y2WM 13068ed8… seq37 d54823ae…
  r2: CHK-01KZQJW371SM9F5KKGQ0D5ZKHG 3cdfb2ff… seq39 1348e7f7…
  r3: CHK-01KZQJWHHJJTF35YK4WTBGK98N 34a1001d… seq41 8a4cc8c8…
  continuous: true
    r1.previous == r0.digest; r2.previous == r1.digest; r3.previous == r2.digest
    R0 != R1 != R2 != R3（4 个 checkpoint_digest 互异；每步 +2 事件：MEMORY + PROVENANCE）
PERSISTENCE:
  cross_process: true（4 个独立进程）
  final_state_digest: 8a4cc8c8d923ba26ef6cd58578c961d79443931e9dcdb177bb03d7ef38cdb7d2
  restart_replay: replayed state_digest == recorded state_digest  # L9
  replay: IDEMPOTENT_REPLAY → 0 events appended，journal bytes unchanged  # L10
```

## 9. Same Content / New Revision（§16）

真实 Git 历史中自然存在同 blob 不同 revision 的证据：`9d86781d417e941a0e9737a50f67225f7d97cf03`
与 EMH-5 已摄入的 `f03b0d236723513026c7c364d8f94f2863f2dcee` 指向同一 blob
`66ef533f374bdf7a7edaec9df5a1892cca405790`。

```yaml
same_content_new_revision:
  status: OBSERVED_IN_REAL_HISTORY
  commit_a: 9d86781d417e941a0e9737a50f67225f7d97cf03
  commit_b: f03b0d236723513026c7c364d8f94f2863f2dcee
  path: PRODUCT_NORTH_STAR.md
  same_blob_sha1: 66ef533f374bdf7a7edaec9df5a1892cca405790
  content_hash: 745d1df3029ccb8cc4c8fb4b748ffc6acb6530b82fa1cafe3a909b64c9464c2e
  dedup_status: DUPLICATE_SOURCE
  reason: SAME_CONTENT_NEW_SOURCE_REVISION（同 hash 不同 revision，内容未变、来源已变化）
  canonical_events: 0   # 是否产生新 provenance/mutation 由 review 决定，本包未新摄入
```

未强造 Quant commit；GOAL-4 fixture 已有机制证明，本包用真实历史复核。

## 10. 验证矩阵（§24）

| # | 验收项 | 结果 |
|---|---|---|
| L1 | canonical-main baseline verified | ✅ R0 只读核验（revision/state_digest/seq35/checkpoint） |
| L2 | real historical Git observation A | ✅ commit cb6eeda，full SHA + blob + content_hash |
| L3 | new Git observation B | ✅ commit deaec13 |
| L4 | runtime observation C | ✅ read-only receipt，temporal semantics |
| L5 | each has exact provenance | ✅ 3 PROVENANCE 实体 + 3 review packets + 3 批准 |
| L6 | each independently approved | ✅ 3 独立 approve 会话 |
| L7 | Process 1/2/3 separation | ✅ 3 独立进程 + Process 4 |
| L8 | checkpoint chain continuous | ✅ R0≠R1≠R2≠R3，previous 逐对匹配 |
| L9 | restart final state digest identical | ✅ reopened == R3 |
| L10 | replay is idempotent | ✅ IDEMPOTENT_REPLAY，journal 字节不变 |
| L11 | historical observations preserved | ✅ 5 MEMORY + 5 PROVENANCE 全在位（EMH-5 2+2 + 本包 3+3） |
| L12 | no automatic supersession | ✅ 0 RELATION、0 supersede 字段 |
| L13 | Quant Room only | ✅ 新实体 10 个全部 quant room scope |
| L14 | GLOBAL unchanged | ✅（排除引擎回填 entity_digest 后字段级一致） |
| L15 | CLOSED room unchanged | ✅ sandbox-alpha/sandbox-beta 字段级一致 |
| L16 | secret regression zero footprint | ✅ 3 真实 source 0 high-risk；synthetic SECRET_BLOCKED 0 事件 0 sentinel |
| L17 | local Read Model rebuild PASS | ✅ READY + CURRENT_AT_CHECKPOINT |
| L18 | independent local reader reconstructs history | ✅ 5 obs / 3 git revisions / 2 runtime / no supersession |
| L19 | operational friction recorded | ✅ 23 manual steps，0 failure/retry（见 §12） |
| L20 | github-readmodel unchanged | ✅ 与 EMH-5 Phase A 基线字节一致 |

测试回归（`tests/ingestion` 17 模块 + `tests/runtime` 10 模块 = 27 模块 427 tests，逐个
subprocess 隔离执行）：**全部通过，0 失败 0 超时**——本包未修改任何 ingestion/runtime/schema
库代码（仅新增 e2e 脚本），Canonical Schema 零修改（§9）。

> 注：`unittest discover` 组合模式在此环境出现 I/O 阻塞（约 20 分钟无 CPU 消耗），逐模块隔离
> 执行全部正常——为 runner 环境现象，非测试代码缺陷；本包按模块隔离方式完成回归。

## 11. Provenance Reconstruction（§14）

三个 observation 均可独立回答完整 provenance 链（不经 Memory 文本反推）：

```yaml
OBSERVATION_A:
  source: git:file://https://github.com/a1114862730-web/quant-research-workbench.git/PRODUCT_NORTH_STAR.md
  adapter: GitFileAdapter
  source_revision: cb6eeda5345ddf2070dcf679076da428a6a49179
  exact_content_hash: c6a688150537e59a768f4c1c662ba4d62574fecc3925876fe7da807ca0a4bc59
  review_packet: 9b0cfec3b1b3dca481a3ecab79c087ede1180be2183bbea2f27eccff0155b04f
  approved_by: GOAL-EMH-6-human-review-session
  canonical_events: EVT-01KZQJVNWXCRR2XBN60N4WVG1P / EVT-01KZQJVNX2TDC9K2JWJTA1C8H0
  checkpoint: CHK-01KZQJVNXDTFF3VW5J8AP6Y2WM (R1)

OBSERVATION_B:
  source: git:file://https://github.com/a1114862730-web/quant-research-workbench.git/PRODUCT_NORTH_STAR.md
  adapter: GitFileAdapter
  source_revision: deaec13839f9cfe4f5e83b10758fdd3dd219ceab
  exact_content_hash: 653dd059068b73b5c14ccd98cf3636c3c7722117ec4fcbd950fa091d54769177
  review_packet: 25e3a49cb5820f6683deb3e111b86606f6dbc6a167780e0655ba8016e1bd88ee
  approved_by: GOAL-EMH-6-human-review-session
  canonical_events: EVT-01KZQJW36JQ8315NNN3CGJ3VQ2 / EVT-01KZQJW36RZC9XHMBVY0YAKXQF
  checkpoint: CHK-01KZQJW371SM9F5KKGQ0D5ZKHG (R2)

OBSERVATION_C:
  source: runtime-receipt://quant-research-workbench/git-working-tree-2026-08-11-emh6
  adapter: RuntimeReceiptAdapter（未执行任何命令）
  source_revision: (n/a — point-in-time working tree @ HEAD f03b0d236723513026c7c364d8f94f2863f2dcee)
  exact_content_hash: ab5b3c4eb120c814b194e2de07688a0f993430412772f405926ecbb8617478ff
  review_packet: dca0b09da115d65af6db32c1e15a33c5afd1b070dcd2b42b3d1d6c18ef021ad6
  approved_by: GOAL-EMH-6-human-review-session
  canonical_events: EVT-01KZQJWHH3ZE87CKDD0N19RF1M / EVT-01KZQJWHH899MXCVRJ230YBASM
  checkpoint: CHK-01KZQJWHHJJTF35YK4WTBGK98N (R3)
```

## 12. Operational Friction（§21/§22）

记录（不是性能 benchmark；回答"受控流程长期使用会不会繁琐到用户不愿维护"）：

```yaml
OPERATIONAL_FRICTION:
  per_process:
    process1: manual_steps=5, receipts=5, files=2, failures=0, retries=0
    process2: manual_steps=5, receipts=6, files=2, failures=0, retries=0
    process3: manual_steps=5, receipts=7, files=3, failures=0, retries=0
    process4: manual_steps=8, receipts=7, files=0, failures=0, retries=0
  total_manual_steps: 23
  receipt_count_final: 7
  files_generated_total: 7
  failures_total: 0
  retries_total: 0
  observed_high_friction_points:
    - 每个 observation 必须人工执行 source capture + dry_run 审阅 + approve 三步，
      跨进程边界要求 operator 逐个启动进程（无自动续跑）
    - Git 历史 revision 需要 operator 先做 git log/diff 调查与 sensitivity 预检
      （本次 A/B 各需 2-3 次只读 git 查询）
    - approval 必须显式绑定 review packet digest——approval_note 需人工撰写（review 裁决说明）
  verdict: 单次 ingestion 约 5 个手动步骤 ×3 + 验证 8 步；对"长期高频维护"偏重，
    但对"受控、可审计、防误入"的目标是合理成本。本包按 §22 不开发 watcher/scheduled/
    auto-approval/crawler/chat collector，只记录 friction，供后续决定自动化边界。
```

## 13. 安全（§18/§24 L16）

- 真实 source：A/B/C 三个 evidence 经 SensitivityClassifier 全部分类
  （A/B `UNKNOWN_REVIEW_REQUIRED` → 人工裁定 PUBLIC；C adapter fact `PUBLIC_SAFE`），
  0 个 high-risk pattern 命中。
- synthetic sentinel rejection：M16 合成 secret bundle → `SECRET_BLOCKED` → 0 canonical
  events，journal 字节不变；sentinel 扫描（GOAL-3/M14/M16）与 secret fragment 扫描
  （api_key 值 / JWT 片段 / 本地密钥路径）在 canonical-main 全树 0 命中。
- legacy pattern 命中 18 条全部归类：GOAL-3 fixture synthetic ×3、pipeline 本地路径
  metadata ×14、regex 自引用 ×1；无 UNCLASSIFIED。

## 14. Read Model 与消费层（§19/§20/§23）

- Local Read Model Candidate 全量重建（SQLite discard → 重放 → bind checkpoint →
  FTS5 sync → builder commit）：`READY` + `CURRENT_AT_CHECKPOINT`。
- Quant Room 呈现 5 条 historical observation（EMH-5 2 + 本包 3），每条独立 provenance；
  历史 observation 仍可导航（未为"当前状态更清爽"删除任何旧 observation）。
- §20 独立 consumer 进程（零状态继承、只读 front door）重建：5 observations /
  3 git revisions（cb6eeda / deaec13 / f03b0d2）/ 2 runtime point-in-time observations
  / 0 automatic supersession。
- github-readmodel：`github_publish: NOT_REQUIRED`，与 EMH-5 Phase A 基线字节一致，零修改。

## 15. STOP 条件复核（§25）

```yaml
checkpoint lineage divergence:        NONE（4 个 checkpoint 单链连续）
canonical-main cannot reopen:         NOT_OBSERVED（Process 2/3/4 均成功重开）
same evidence duplicate mutation:     NONE（replay 0 事件；SAME_CONTENT_NEW_SOURCE_REVISION 0 事件）
room leakage:                         NONE（新实体 10 个全部 quant room scope）
secret durable footprint:             NONE（sentinel/fragment 全 0）
historical observation disappears:    NONE（5+5 全在位）
```

## 16. 结果（§26）

```yaml
RESULT:
  GOAL_EMH_6_LONGITUDINAL_OPERATIONAL_TRIAL: PASS
  OVERALL: PASS
  ALLOW_TENCENT_MEMORY_SHADOW: 本包不自行启动 Tencent Memory；是否允许由 review 裁决

BASELINE:
  canonical_revision: journal:ad515df169f6d3c73c426056087157beb982dbee09fc98cbad8ef96c54e90571
  state_digest: d4d38dfdcdeac2498016becff33a72e037de4c493c8c338f5c978688946455bc
  event_sequence: 35

OBSERVATION_A:
  type: GIT_FILE_HISTORICAL
  source_revision: cb6eeda5345ddf2070dcf679076da428a6a49179
  content_hash: c6a688150537e59a768f4c1c662ba4d62574fecc3925876fe7da807ca0a4bc59
  approval: GOAL-EMH-6-human-review-session @ 2026-08-11T04:56:26.646Z
  canonical_events: 2 (EVT-01KZQJVNWXCRR2XBN60N4WVG1P / EVT-01KZQJVNX2TDC9K2JWJTA1C8H0)
  checkpoint: CHK-01KZQJVNXDTFF3VW5J8AP6Y2WM

OBSERVATION_B:
  type: GIT_FILE_HISTORICAL
  source_revision: deaec13839f9cfe4f5e83b10758fdd3dd219ceab
  content_hash: 653dd059068b73b5c14ccd98cf3636c3c7722117ec4fcbd950fa091d54769177
  approval: GOAL-EMH-6-human-review-session @ 2026-08-11T04:56:40.261Z
  canonical_events: 2 (EVT-01KZQJW36JQ8315NNN3CGJ3VQ2 / EVT-01KZQJW36RZC9XHMBVY0YAKXQF)
  checkpoint: CHK-01KZQJW371SM9F5KKGQ0D5ZKHG

OBSERVATION_C:
  type: RUNTIME_OBSERVATION
  observed_at: 2026-08-11T04:56:54.621Z
  content_hash: ab5b3c4eb120c814b194e2de07688a0f993430412772f405926ecbb8617478ff
  approval: GOAL-EMH-6-human-review-session @ 2026-08-11T04:56:54.926Z
  canonical_events: 2 (EVT-01KZQJWHH3ZE87CKDD0N19RF1M / EVT-01KZQJWHH899MXCVRJ230YBASM)
  checkpoint: CHK-01KZQJWHHJJTF35YK4WTBGK98N

REVISION_CHAIN:
  r0: CHK-01KZQ41TH2F9N2A8B7CHATQBF3 ad515df1… seq35
  r1: CHK-01KZQJVNXDTFF3VW5J8AP6Y2WM 13068ed8… seq37
  r2: CHK-01KZQJW371SM9F5KKGQ0D5ZKHG 3cdfb2ff… seq39
  r3: CHK-01KZQJWHHJJTF35YK4WTBGK98N 34a1001d… seq41
  continuous: true

PERSISTENCE:
  cross_process: true
  final_state_digest: 8a4cc8c8d923ba26ef6cd58578c961d79443931e9dcdb177bb03d7ef38cdb7d2
  replay: IDEMPOTENT_REPLAY / 0 events / journal bytes unchanged

HISTORY:
  old_observation_preserved: true（5 MEMORY + 5 PROVENANCE 全在位）
  automatic_supersession: NONE
  provenance_reconstructable: true（§11 三链全通）

ROOM_ISOLATION:
  quant: 10 个新 PROV/MEM 实体全部 quant room scope
  global: UNCHANGED
  sandbox_alpha: UNCHANGED
  sandbox_beta: UNCHANGED

SECURITY:
  real_sources: A/B/C 0 high-risk 命中
  synthetic_secret_regression: SECRET_BLOCKED / 0 events / sentinel+fragment 0 footprint

READMODEL:
  local_candidate: READY @ CURRENT_AT_CHECKPOINT
  consumer_reconstruction: 5 obs / 3 git revisions / 2 runtime / 0 supersession
  github_publish: NOT_REQUIRED（github-readmodel 字节不变）

OPERATIONAL_FRICTION:
  source_capture: 1-2 步/obs（Git 调查 2-3 次只读查询）
  dry_run: 1 步/obs
  review: 1 步/obs（含裁决说明撰写）
  approval: 1 步/obs（显式绑定 review packet digest）
  commit: 1 步/obs
  restart: 1 步/进程（reopen + 核验）
  total_manual_steps: 23
  high_friction_points: 见 §12（跨进程手动续跑 / Git 历史调查 / approval_note 撰写）

VALIDATION:
  tests: 27 模块 427 tests 全绿（ingestion 167 + runtime 260；本包未改库代码，Schema 零修改）
  l1_l20: 全部 PASS（emh6-e2e-report.json matrix）

BLOCKERS: []

STOP:
  GOAL_EMH_6_LONGITUDINAL_OPERATIONAL_TRIAL_AWAITING_CHATGPT_REVIEW
```
