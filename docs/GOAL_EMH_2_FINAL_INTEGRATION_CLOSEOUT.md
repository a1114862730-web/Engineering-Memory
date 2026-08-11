# GOAL-EMH-2 最终集成封板报告（Final Integration Closeout）

- 日期：2026-08-11
- 任务类型：`FINAL_INTEGRATION_CLOSEOUT`
- 代码变更：无（`CODE_CHANGE_REQUIRED=false`）
- Runtime 变更：无（`RUNTIME_CHANGE_ALLOWED=false`）
- Schema 变更：无（`SCHEMA_CHANGE_ALLOWED=false`）
- 结论：`GOAL_EMH_2_FINAL_INTEGRATION_CLOSEOUT: PASS` → `PASS_CLOSED`
- 终态标记：`GOAL_EMH_2_FINAL_INTEGRATION_CLOSEOUT_AWAITING_CHATGPT_RULING`

本报告只做全链事实对账与封板裁决，不开启任何新施工。

---

## 1. 对账方法与本轮实机证据

本轮未修改任何代码、未重建任何产物；全部结论基于：

1. 已发布产物（`github-readmodel/`）与 Publication receipt 的机械核验；
2. Publish Gate v0.1 五个只读门禁的**全新执行**结果；
3. Runtime 测试套件（260 项）的全量执行结果；
4. 源码中已声明的能力与已知限制（FTS5 tokenizer、schema gate、journal 语义）的静态核对；
5. 已登记的外部验证事实（Fresh Chat External Read，用户侧已执行并声明 PASS）。

### 1.1 发布门禁全新执行（readmodel/publish_gate_v0_1.py，只读）

| 门禁 | 结果 | 证据 |
|---|---|---|
| verify-candidate | **PASS** | 12/12 检查通过；`build_status=READY`、`artifact_role=GENERATED_READMODEL_CANDIDATE`、无 publish_state 残留字段、`canonical_revision == journal:<source_checkpoint_digest>`、磁盘 20 文件 SHA-256 与 manifest 全等 |
| sanitize | **WARN_REVIEW_REQUIRED → PASS_WITH_REVIEW** | 0 high-risk、0 leak、4 keyword-only（既有豁免：正则字面量 / digest 元数据 / fixture 人造值） |
| validate-tree（destination） | **PASS** | 73/73 检查通过；Front Door / registry / catalog / 指针 / default scope / CLOSED exclusion / stale / superseded / disputed / provenance / lineage / receipt pointer 全部成立 |
| tree-equality | **PASS** | 20 个 managed 文件：相对路径集相同、SHA-256 全等、无多余文件（仅 publisher-owned receipt 被正确排除） |
| verify-receipt | **PASS** | 字段完整；与 manifest 三 digest 一致；`git_commit` 存在于 `main` 分支、作者可读、tree 含 README+manifest |

### 1.2 Runtime 测试套件全量执行

```
python -m unittest discover -s tests/runtime -p "test_*.py"
Ran 260 tests in ~35s
OK
```

覆盖：Journal Engine（hash chain / checkpoint / canonical revision / duplicate semantics / replay / safe integer / lifecycle）、Schema Gate、Entity Create Validation、SQLite Deterministic Projection（delete-and-rebuild / incremental equivalence / corruption discard / lag / checkpoint binding）、FTS5 Discovery（room boundary / discovery）、Read Model Builder、Writer Lock、JCS Conformance。

### 1.3 发布身份四元组核验（与任务声明逐项一致）

| 身份 | 值 | 核验方式 |
|---|---|---|
| canonical_revision | `journal:1b2ddb40acf455e1cbfff2a1c2e35d5cb9b65f13de3caa6663a69131b85d58bc` | receipt + candidate manifest + destination manifest + README 四源一致；receipt 中 `source_checkpoint_digest` 相同 |
| builder_output_digest | `56a5fe324c1c68cb31623762810aeb8dbc22c5c32014800730a1d6e3b350bed4` | receipt `source_candidate_output_digest` == manifest `output_digest`（verify-receipt 机械断言） |
| published_content_commit | `a2c0da0f6cbd6b0ea337ed1f93a60073ce4a1c8b` | `git cat-file` 存在、`branch --contains main`、tree 含 README/manifest |
| receipt_head | `72a8c198906f24245d8557eafdf4f7b7f9c57456` | `git rev-parse HEAD` == 该值；工作树干净 |

三层身份隔离成立：`canonical_revision ≠ builder output_digest ≠ git commit`，语义分别对应 Journal revision / Builder artifact identity / Publication revision。

### 1.4 环境事实

- Python `sqlite3.sqlite_version = 3.53.1`，FTS5 + trigram 机械探测通过（`FTS_SCHEMA_VERSION=2`）。
- 主工作区 `d:\Engineering-Memory` 非 git 仓库；`github-readmodel` 为 git 仓库且 HEAD 干净。
- 已发布 Read Model 结构：Front Door（`EMH_FRONTDOOR_V1`）→ Room Registry（3 rooms）→ Catalog → scoped Room Detail；CLOSED room 摘要存在于 `catalog/closed-room-summaries/`。

---

## 2. 全链权威层级（最终确认）

```text
Canonical Journal
↓
Deterministic Replay
↓
Checkpoint
↓
SQLite Projection
↓
FTS5 Discovery
↓
Read Model Builder
↓
Controlled Publish
↓
Fresh Chat Consumption
```

AUTHORITY_STACK：

| 层 | role |
|---|---|
| journal | CANONICAL_TRUTH |
| checkpoint | CANONICAL_REVISION_IDENTITY |
| sqlite | DERIVED_STATE_PROJECTION |
| fts5 | DERIVED_DISCOVERY |
| readmodel | EXTERNAL_CONSUMPTION_PROJECTION |
| github | PUBLICATION_TRANSPORT_AND_HISTORY |

明确否定关系（无任何事实冲突）：

```text
Git commit ≠ canonical_revision
SQLite state ≠ canonical authority
FTS rank ≠ truth
Read Model ≠ truth source
SQLite 可删除；Journal 无法从 SQLite 重建。
```

---

## 3. 各层能力确认

### 3.1 Journal Engine v0.1（canonical authority）

single_stream / deterministic_sequence / event_hash_chain / event_digest / checkpoint /
canonical_revision / schema_gate / entity_digest(H1) / state_digest(H4) /
safe_integer_domain / lifecycle_validation / duplicate_semantics /
deterministic_replay / single_writer：全部 **PASS**（对应测试套件全绿）。
`committed_history_rewrite: FORBIDDEN`。

### 3.2 SQLite Deterministic Projection v0.1（DERIVED_ONLY）

journal→sqlite 单向 / deterministic_rebuild / delete_and_rebuild /
incremental_full_equivalence / checkpoint_binding / state_digest_verification /
current_at_checkpoint / current_uncheckpointed / lag_detection /
corruption_discard_rebuild / concurrent_applier_serialization：全部 **PASS**。

### 3.3 FTS5 Discovery v0.1（DISCOVERY_ONLY）

- sqlite 3.53.1 / tokenizer=trigram：确认（源码 + 实机探测）。
- chinese_search_gte_3_chars：**PASS**。
- two_char_chinese：**KNOWN_LIMITATION**（`<3` 字符 token 不返回结果，代码如实记录不静默降级）。
- literal_query_safety / deterministic_rebuild / room_isolation /
  cross_room_relation_scope / closed_room_default_exclusion：**PASS**。
- FTS 不参与 authority / freshness ruling / current-answer ruling / supersession / canonical revision。

### 3.4 Room Isolation（真实链验证）

```text
Closed ≠ Invisible                    → registry/catalog discoverable + summary readable
Closed Detail ≠ Current Default Context → detail 默认排除，显式 scope 才可读
```

- Default Detail Scope：`GLOBAL/ALWAYS + ACTIVE(default_detail_search=true)`。
- Room registry 实况：`ROOM-...GFMBB`（ACTIVE, detail_in_default_scope=true）、
  `ROOM-...1VD2`（CLOSED, detail_in_default_scope=false, summary_pointer 存在）、
  `ROOM-...QR04V`（GLOBAL, ALWAYS, detail_in_default_scope=true）。
- Relation required Room scope = **complete required-room set**（非 from_entity room only）。

### 3.5 Historical / Causal Memory

Builder 与 Fresh Chat 均证明：stale / superseded / disputed / provenance /
decision_lineage 全部 preserved（validate-tree 结构性断言通过：
stale 条目 `freshness_status=STALE`、superseded 条目 `superseded_by` 非空、
disputed section 非空、decision lineage chain ≥2、provenance `referenced_by` 全解析）。

SUPERSEDES 为 relation-only canonical truth；禁止 `latest timestamp wins`、
`latest ULID wins`、`FTS score wins`。

### 3.6 DISPUTED Semantics

`CONTRADICTS` 双方证据在 Read Model 中保留；无最终裁决时输出
`CURRENT_RULING_NOT_COMPUTED`，不自动选 winner（安全选择，非失败）。

### 3.7 Deterministic Read Model Builder v0.1

projection_input=CURRENT_AT_CHECKPOINT / fts_truth_dependency=NONE /
deterministic_rebuild / frontdoor / registry / catalog / room_summary_detail /
supersession_lineage / dispute_representation / provenance_navigation /
sanitization_candidate_policy：全部 **PASS**。
固定 Bootstrap：README → EMH_FRONTDOOR_V1 → Room Registry → Catalog → Scoped Room Detail。

### 3.8 Read Model Publication（Publish Gate v0.1）

destination=github-readmodel / controlled_sync / byte_level_sanitization
（PASS_WITH_REVIEW）/ managed_tree_equality / git_diff_gate / commit / push：
全部 **PASS**（1.1 节全新执行证据）。
Publication metadata 三层身份隔离成立（1.3 节）。

### 3.9 Fresh Chat External Read（已登记外部验证）

```yaml
FRESH_CHAT_EXTERNAL_READ:
  result: PASS
  full_repo_search_required: false
  fts_required_for_truth: false
  closed_detail_loaded_by_default: false
  newest_wins_used: false
  broken_frontdoor_pointer_observed: false
  publication_metadata_contradiction: false
```

Fresh Chat 成功恢复：canonical_revision / Room default scope / CLOSED Room policy /
current/stale/superseded Memory / Decision lineage / CONTRADICTS-DISPUTED /
Provenance / publication identity。
结论：**External Consumption Path = PROVEN**。

---

## 4. 冻结边界（FROZEN_COMPONENTS）

以下组件进入 `v0.1 STABLE / FROZEN_FOR_NEXT_PHASE`：

```text
Event / Checkpoint Contract
Journal Engine
Schema Gate
SQLite Projection
FTS5 Discovery
Read Model Builder
Read Model Publish Gate
Front Door Protocol
Room Isolation Semantics
```

"Frozen" 含义：后续 GOAL 不得因实现方便随意改变这些契约；如需语义升级，必须
`explicit versioned change + migration + regression replay`，不得静默修改。
Canonical Schema v0.1 保持 `FROZEN`（GOAL-EMH-1 移交，本阶段未重新设计）。

---

## 5. 已知非阻断限制（KNOWN_LIMITATIONS，仅登记）

| 限制 | 状态 | 影响 |
|---|---|---|
| Windows durability | file_fsync=supported；atomic_replace=used；directory_fsync=unavailable；power_loss_durability=BEST_EFFORT_NOT_PROVEN | 不影响当前闭环 |
| FTS 2 字中文 | supported=false；KNOWN_LIMITATION | 不阻断 closeout；不为它扩 tokenizer |
| Nested Relation | Schema v0.1 endpoint type 不含 RELATION → canonical reachable=false；FTS 递归 scope 仅 DEFENSIVE_ONLY | 不得把 synthetic defensive fixture 描述为真实 canonical runtime 支持 |
| Current Ruling | 输出 `CURRENT_RULING_NOT_COMPUTED`；完整 automatic conflict adjudication 未实现 | 安全选择，非失败 |
| Sanitization | field allowlist + BLOCK/REDACT + byte-level final scan + manual review | 对 synthetic Read Model 足够；真实项目 ingestion 前必须重新设置更严格的 source-side admission/sensitivity policy |

### Carry-forward（台账滞后，非冲突）

- `work_mode.json` 仍声明 `goal: GOAL-EMH-0`、`quant: SOURCE_NOT_STABLE`
  （GOAL-EMH-0B 时代遗留，未被纳入发布 allowlist，不参与任何 canonical 事实）。
  按封板规则登记为低风险台账滞后，不重新打开 Runtime；由 GOAL-EMH-3 入口流程统一刷新。

---

## 6. GOAL-EMH-3 准入

- `ALLOW_GOAL_EMH_3: true`（本报告 PASS_CLOSED 后生效）。
- 核心问题切换：从"记忆系统能不能可靠保存和读取事实？"
  正式变为"真实工程事实怎样安全进入 Canonical Memory？"
- 允许研究：source adapters / ingestion envelope / normalization /
  provenance capture / room assignment / deduplication before append /
  sensitivity classification / candidate promotion / human review / ingestion receipts。
- 第一轮禁止：automatic memory extraction from every conversation /
  automatic global promotion / automatic conflict winner / direct project write-back。
- 建议接入顺序：
  1. sandbox-alpha controlled real ingestion
  2. one bounded real project evidence feed
  3. replay / provenance / room-isolation verification
  4. broader project adapters
- 硬前提：先证明 ingestion 不破坏已经闭合的 canonical stack。

## 7. 腾讯 Memory 接入位置（不进入 GOAL-EMH-2）

```text
GOAL-EMH-3 Real Ingestion Pipeline
  → controlled real project ingestion
    → Tencent Memory Shadow Integration
```

第一阶段仅允许作为 `recall / consolidation / candidate memory shadow`；
不得成为 Canonical Truth / canonical revision authority / automatic promotion authority。

---

## 8. 最终裁决

未发现任何会推翻以下任一事实的冲突：

```text
Canonical authority（Journal）
Revision identity（Checkpoint digest）
Deterministic rebuild（SQLite / Builder / FTS / 发布树）
Room isolation（default scope / CLOSED 语义）
External fixed-path consumption（Front Door 协议 + Fresh Chat）
```

```yaml
GOAL_EMH_2_FINAL_INTEGRATION_CLOSEOUT:
  result: PASS
  status: PASS_CLOSED
  CANONICAL_SCHEMA_V0_1: FROZEN
  JOURNAL_ENGINE_V0_1: FROZEN_FOR_NEXT_PHASE
  SQLITE_PROJECTION_V0_1: FROZEN_FOR_NEXT_PHASE
  FTS5_DISCOVERY_V0_1: FROZEN_FOR_NEXT_PHASE
  READMODEL_BUILDER_V0_1: FROZEN_FOR_NEXT_PHASE
  PUBLISH_GATE_V0_1: FROZEN_FOR_NEXT_PHASE
  EXTERNAL_READ_PATH: PROVEN
  ROOM_ISOLATION: PROVEN
  HISTORICAL_CAUSAL_RECONSTRUCTION: PROVEN
  ALLOW_GOAL_EMH_3: true
  BLOCKERS: []
```

```text
STOP: GOAL_EMH_2_FINAL_INTEGRATION_CLOSEOUT_AWAITING_CHATGPT_RULING
```
