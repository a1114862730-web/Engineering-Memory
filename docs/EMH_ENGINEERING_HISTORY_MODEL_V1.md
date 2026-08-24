# EMH Engineering History Model — Design Decision V1

> GOAL: `GOAL-EMH-ENGINEERING-HISTORY-MODEL-DESIGN-1`
> DATE: 2026-08-22
> TYPE: `DESIGN_DECISION`（纯设计裁决，零代码 / 零 Schema / 零 Canonical 写入）
> 状态：`DESIGN_DECISION_COMPLETE / CURRENT_ARCHITECTURE_ALIGNED`
>
> 本裁决回答一个问题：**一个工程 Goal 的完整生命周期如何进入 EMH，使 EMH 不仅能回答「当前是什么」，还能回答「为什么变成现在这样」。**
>
> Stage-4 最终裁决（2026-08-24）：接受本文的核心架构结论。Goal 是结构化 keying/聚合概念，不是新的 Canonical 实体；L0–L3 继续复用既有 Evidence、Receipt、Handoff、Canonical 与 Relation 合同。Conversation Extraction 已由 `a25d2600f05bdd02a6810c9c162dd67ad5f84acb` 落库，Goal Ledger Phase B 已由 `dde76424b3635ee49bd15439a91dcbfae6068124` 落库；topics goal keying 与 Phase-C Goal Projection/Goal View 未实现，并在本 Recovery Goal 中明确为 `NOT_EXECUTED_BY_DESIGN`。该裁决不授权新 Schema、Runtime 扩展、Candidate、Canonical 或历史迁移执行。
>
> 审查基线（逐项读过的真实实现，非猜测）：
> - `docs/CANONICAL_MEMORY_CONTRACT_V0_1.md`（8 实体契约、Relation-only supersession、authority partial order、current-answer eligibility、Digest Contract）
> - `schema/v0.1/`（room/memory/decision/incident/provenance/relation/snapshot/promotion/common/enums）
> - `runtime/envelope.py`（journal 实体类型 = MEMORY/DECISION/INCIDENT/PROVENANCE/RELATION/PROMOTION/ROOM）
> - `console/console_runtime/receipt_schema.py`（ENGINEERING_FACT_RECEIPT_V1，goal_id/task_id 稳定字段）
> - `console/console_runtime/receipt_gateway.py`（submit → Registry → Room 解析 → replay/baseline/Git/policy → candidate → prepare → REVIEW_REQUIRED）
> - `console/console_runtime/handoff_snapshot.py`（EMH_HANDOFF_SNAPSHOT_V1，pointer-only）
> - `console/console_runtime/write_loop.py` + `ingestion/normalizer.py`（candidate → PROVENANCE + MEMORY 归一化）
> - `console/console_runtime/recall.py`（8 intent、L1/L2/L3、WHY 因果链）
> - `docs/EMH_BOOTSTRAP_V1.md`、`docs/contracts/*`、`docs/POST_HOC_MEMORY_MAINLINE_V1.md`

---

## 0. 总裁决一句话

**「工程历史模型」不需要任何新 Schema 实体。** 它是现有 8 实体的**组合 + 读模型投影**问题。原始设计时识别出的非实体缺口，是把 `goal_id` 从「回执里的字符串 + claim 里的文本」升级为**结构化 goal keying（派生 Goal Ledger / Goal View）**；其中 Goal Ledger Phase B 已落地，topics keying 与 Goal Projection/Goal View 未执行。Goal 是一级**概念**（keying/聚合对象），不是一级**Canonical 实体**。

---

## 1. Q1：Goal 是否应该成为 EMH 一级概念？

### 1.1 事实盘点

| 现状 | 载体 |
|---|---|
| goal_id 已是一等公民身份字段 | `ENGINEERING_FACT_RECEIPT_V1.goal_id`（必填 goal_id 或 task_id，规范化非空） |
| goal_id 进入 canonical 的方式 | 仅作为 claim 文本行 `goal_id=...`（`receipt_gateway._claim`），**无结构键、无检索结构、无 Relation 端点** |
| goal 的生命周期痕迹 | receipt 序列（EFR-* 内容寻址）+ Handoff Snapshot `current_goal_ref` + gateway audit + candidate/approval 记录 |
| goal 的「当前状态」 | 派生自：最新 ACTIVE Decision + FRESH Memory + 最新 receipt 的 unresolved/next_actions |

### 1.2 裁决

```yaml
goal_entity:
  required: NO   # 作为 Canonical Schema 新实体：否
  first_class_concept: YES   # 作为 keying / 聚合概念：是
```

**reason（为什么不做 ENGINEERING_GOAL 实体）：**

1. **Goal 状态永远是派生的，不是独立事实源。** Goal 的「当前是什么 / 为什么变成这样」完全可由 Decision + Receipt + Evidence + Relation 聚合得出。若新增 Goal 实体，它必须维护 goal_status / goal_scope / goal_outcome 等字段，这些字段的每一次更新都必须与 receipt/decision 同步——**这正是契约反复禁止的第二事实源 split-brain**（例：`Handoff Snapshot 只能保存 pointer/context，不得进入 CURRENT 或成为第二事实源`）。Rule：一个状态若可由既有实体确定性派生，就不得物化为新实体。
2. **生命周期已有正式载体。** Goal 的开放→收尾不应新建生命周期机，而应由 receipt 序列（outcome=PASS/PARTIAL/BLOCKED/FAILED/EVIDENCE_GAP）+ Decision（PROPOSED→…→SUPERSEDED）+ Room（ACTIVE→CLOSED）联合表达。新增生命周期 = 新增第二套 truth。
3. **聚合视图是读模型职责。** 契约第 16 章明确：Read Model 是白名单投影、可重建派生产物。Goal View 正属于这一层（`emh_recall(intent=GOAL)` / `emh_inspect(kind="goal")` 的投影），不进入 Journal 实体表。

**为什么仍要把它升为一级 keying 概念（原始设计缺口，现已按非 Canonical 投影路径部分实现）：**

现状缺口是真实的：canonical 层**无法结构性地回答「Goal X 的全部事实」**——只能靠 FTS 撞 claim 文本里的 `goal_id=...`，脆弱且不可契约化。补法（零 Schema 变更）：

1. **摄入期结构化打标**：候选/记忆的 `topics` 增加规范标签 `goal:<goal_id>`（topics 是自由字符串数组，已存在，无需 Schema 变更）。Provenance 侧 `source_ref` 已绑定 receipt（EFR-*），receipt 携带 goal_id——来源链自动成立。
2. **操作层 Goal Ledger（派生索引，非 canonical）**：在 gateway run 目录派生 `goal:<goal_id> → [receipt_ids, candidate_ids, handoff_snapshot_ids]` 索引，纯投影、可重建。
3. **未来可选**：`GOAL_REGISTRY_V1`（goal_id → project_id / 标题 / 状态提示），与 `PROJECT_REGISTRY_V1` 同纪律——registry 只做身份映射，**Goal 状态仍由 canonical + receipts 派生**，registry 不得维护第二份 Goal 真相。

Stage-4 实现对齐：上述第 2 项的 Goal Ledger Phase B 已完成；第 1 项 topics 标签与 Goal Projection/Goal View（Phase C）没有实现。由于 Stage-4 禁止扩展新能力，它们以 `NOT_EXECUTED_BY_DESIGN` 结束，不作为本设计裁决的未闭环施工项。

结论：**Goal = Decision + Receipt + Evidence + Relation 的聚合视图，加一个结构化 goal key。不新增实体。**

---

## 2. Q2：工程历史四层模型验证

| 层 | 设计 | 当前 EMH 支持度 | 缺什么 | 需要新实体？ |
|---|---|---|---|---|
| **L0 Conversation Evidence**（ChatGPT 原始讨论） | 原始对话作为 evidence producer | **PARTIAL（按设计）**：material intake 支持 Handoff/Conversation Material；`CHAT_RECORD` 已在 `provenanceSourceType`（INTERPRETATION / UNVERIFIED）；exact bytes 入 envelope store | 无第一方 conversation 实体——**这是刻意的**：raw chat 明令不得进入 canonical 与 ChatGPT-facing projection（契约 16 章）。缺的是 Q5 的 sanitized extraction 协议，不是实体 | **否**。CHAT_RECORD 只作 Provenance 存在 |
| **L1 Engineering Evidence Archive**（字节级证据档案） | Diff / Artifact / 机器输出 | **SUPPORTED**：ingestion envelope store（exact bytes + SHA-256 + source identity + replay）；`ENGINEERING_FACT_RECEIPT_V1` 内容寻址（EFR-`<digest32>`）；Provenance `content_hash = SHA-256(exact bytes)`；git.before/after 机器核验 | 无 | **否**。= Provenance + envelope store |
| **L2 Handoff Summary**（交班摘要） | 交接导航卡 | **SUPPORTED**：`EMH_HANDOFF_SNAPSHOT_V1`（pointer-only，NAVIGATION_ONLY，`canonical_source=false`）；receipt 八段内容（facts/decisions/next_actions/…）；approve 后 TASK_CLOSEOUT → `memory_type=SUMMARY` 进入 canonical | 无（唯一纪律：pointer-only 不得进 CURRENT——已由 AGENTS.md 强制） | **否** |
| **L3 Canonical Facts** | 裁定后的事实 | **SUPPORTED**：schema v0.1 八实体 + append-only Journal + checkpoint + `journal:<digest>` revision + Snapshot（as_of） | 无 | 已有 |

**四层模型 verdict：无需新增任何实体。** L0 由 Provenance(CHAT_RECORD) + envelope 承担，L1 由 Provenance + envelope/receipt 承担，L2 由 Handoff Snapshot + SUMMARY Memory 承担，L3 是既有 Canonical Core。四层之间的关系全部用 Relation 组合：`DERIVED_FROM`（L3 ← L1/L2）、`MOTIVATED_BY`（Decision ← evidence）、`VALIDATES`（verification → claim）。

关键不变式（贯穿四层）：**L0/L1/L2 都只是证据或导航，只有 L3 是事实；任何层都不得绕过 L3 的 approve 门槛直接成为「当前答案」。**

---

## 3. Q3：Git 思想映射复核

| Git 概念 | EMH 对应 | 支持度 | 说明 |
|---|---|---|---|
| Conversation ≈ Issue Discussion | 无 canonical 对话实体；「线程」由 **receipt 序列 + goal_id 分组** + CHAT_RECORD provenance 承担 | **PARTIAL（按设计）** | 不做聊天存档系统（见 §8）。issue thread 的工程价值 = 讨论**产出**（facts/decisions/unresolved），全部落在 receipt 各段；原始讨论留在 L0/L1 证据层 |
| Evidence ≈ Diff / Artifact | envelope exact bytes + SHA-256；GIT_COMMIT / GIT_FILE provenance（SOURCE / OPERATIONAL_PRIMARY / VERIFIED）；receipt `git.before/after` 机器核验 | **SUPPORTED** | 字节身份 + replay 已实现；Git 证据经 `_verify_git` 机械核对（HEAD 不匹配 → CONFLICT） |
| Receipt ≈ Commit | `ENGINEERING_FACT_RECEIPT_V1`：内容寻址（EFR-`<digest>`）、不可变、baseline（≈parent）、resulting_state、幂等重放、audit INTENT→OUTCOME | **SUPPORTED** | commit 的四个要素（内容摘要 / 父指针 / 消息 / 作者）receipt 全有：digest / baseline.revision / 八段内容 / actor+actor_role |
| Canonical Journal ≈ Commit History | append-only hash chain、deterministic sequence、checkpoint、`canonical_revision=journal:<digest>`、deterministic replay、`committed_history_rewrite: FORBIDDEN` | **SUPPORTED** | 契约 17 章明确 Event Journal = commit-history 语义；SQLite/FTS/ReadModel 全部是派生物，可删重建 |

**四项能力检查：**

- **保留演化过程**：✅ append-only + 生命周期状态（ACTIVE→SUPERSEDED→ARCHIVED）+ Snapshot 定格；历史永不改写。
- **支持追溯**：✅ provenance 链（claim → PROV → envelope bytes / git sha）+ `legacy_ids` + `source_revision` + TIMELINE intent + as_of 求值（契约 5.2：站在 2026-06-10 回答当时有效规则）。
- **支持 supersedes**：✅ Relation `SUPERSEDES`（new→old）是唯一正式事实源，反向 `superseded_by` 读端派生；validator 拒绝矛盾对与自引用（S6/S13）。
- **支持为什么变化**：✅ Decision.rationale / alternatives_considered + Relation `MOTIVATED_BY`/`TRIGGERED_BY`/`RESOLVES` + `emh_explain`（WHY 只认显式因果 Relation，缺证据返回 `EVIDENCE_GAP`，禁止文本脑补）。

**Git 映射 verdict：成立，且比 Git 更严格**——Git 的 commit message 是自由文本，EMH 的「为什么」必须是显式 Relation + 可解析 provenance，缺了就 `EVIDENCE_GAP`。

---

## 4. Q4：交班卡定位

```text
ChatGPT窗口
    |
    +---- Evidence Material（→ 证据材料：facts/verification/git/机器输出）
    |
    +---- Handoff Card（→ 交班卡）
```

**裁决：D + B 组合 —— 交班卡是「临时恢复材料」，其内容形态是「Evidence/指针索引卡」。**

| 选项 | 裁决 |
|---|---|
| A. Canonical 事实 | ❌ 若交班卡本身成为事实，它就是第二 CURRENT 源——直接违反 AGENTS.md：`Handoff Snapshot 只能保存 pointer/context，不得进入 CURRENT 或成为第二事实源` |
| B. Evidence 索引 | ✅ 交班卡的**内容** = 指向 receipt/candidate/provenance/canonical revision 的索引指针 |
| C. 独立实体 | ❌ 无必要——它是临时导航物，生命周期结束即弃；进 Schema 会让「临时恢复材料」获得 Canonical 权威，污染权威分层 |
| D. 临时恢复材料 | ✅ 交班卡的**性质** = 为新窗口/新 agent 恢复上下文用的导航材料，不是事实 |

**已实现：** `EMH_HANDOFF_SNAPSHOT_V1`（HOF-*）正是该裁决的落地——`canonical_source=false`、`current_projection_source=false`、`authority=NAVIGATION_ONLY`，只存 `receipt_ref / candidate_ref / current_goal_ref / current_revision_ref / next_action_ref` 等 JSON Pointer。

**未来 ChatGPT Handoff Card 的形态**：窗口结束时把（facts/decisions/unresolved/next_actions/constraints + 机器证据）编成一份 receipt 提交 → Gateway 自动产出 Handoff Snapshot + REVIEW_REQUIRED Candidate → 新窗口执行 EMH_BOOTSTRAP_V1 读链（CURRENT_CONTEXT 来自 canonical，交班卡只作导航入口）。**交班卡的持久化归宿：经人工 approve 后成为 canonical SUMMARY/Decision；未 approve 前只是指针，窗口关了就只剩导航价值。**

---

## 5. Q5：ChatGPT Memory 迁移入口（Conversation → Evidence → Canonical 边界）

```text
ChatGPT conversation（L0，原始字节）
  │
  ▼ ① sanitized extraction（敏感/secret gate，见 ingestion SensitivityClassifier + AGENTS.md 第 8 条）
  │     exact bytes 入 envelope store，SHA-256 定身份（L1，永不进 canonical）
  │     内容按 claim domain 分裂，禁止混合：
  │       ├─ 机器可验事实（git/test/powershell 输出）→ 原文照抄，RUNTIME domain
  │       ├─ 人类裁定 → USER_RULING，POLICY domain（仅当真的是人裁定）
  │       ├─ AI 解释/推测 → AGENT_REPORT / CHAT_RECORD，INTERPRETATION，UNVERIFIED
  │       └─ 未决/分歧 → unresolved / EVIDENCE_GAP，绝不折叠成事实
  │
  ▼ ② ENGINEERING_FACT_RECEIPT_V1（goal_id / task_id；八段内容按语义分槽）
  │     Receipt Gateway：project→Room 唯一解析、baseline/Git 机器核验、
  │     幂等重放、policy、audit → REVIEW_REQUIRED（≠ 写入 CURRENT）
  │
  ▼ ③ Candidate → 人工 digest-bound approve（唯一晋升门）
  │
  ▼ ④ Canonical：PROVENANCE + MEMORY（FACT/POLICY/EVENT/SUMMARY），走既有 IngestionPipeline
```

**反污染硬规则（对应三个「如何避免」）：**

1. **避免二次压缩信息丢失**：L1 是唯一无损层。任何 canonical claim 必须经 provenance 指回 envelope 的 `content_hash`；**禁止「摘要的摘要」**——每次提炼只增加一层索引，永不替代原始字节。candidate JSONL 只存 source ref/hash、不复制 payload（已实现）。
2. **避免 ChatGPT 自我叙述污染事实**：AI 叙述默认 `INTERPRETATION / UNVERIFIED`；**人工 approve 也不把来源伪装成机器事实**（ENGINEERING_FACT_RECEIPT_V1 明令）。机器事实必须原文引证且可在 operational truth 复验（Git HEAD 已机械核验）。
3. **避免历史讨论变成错误事实**：讨论内容只能以 Candidate 形态进入 review；晋升必经人工 approve；分歧表达为 `CONTRADICTS` / `DISPUTED + HUMAN_RULING_REQUIRED`；无证据的因果返回 `EVIDENCE_GAP`。**一条讨论 ≠ 一条 Memory；一条 approve 的 claim + 可解析 provenance = 一条 Memory。**

**边界口诀：Conversation 只能生产 Evidence；Evidence 只能经 Receipt 进 Candidate；只有人工 approve 后的 Candidate 才能成为 Canonical。三层之间只有单向流动，无捷径。**

---

## 6. Q6：Schema 影响评估

```yaml
schema_change_required: NO
```

**为什么现有模型足够（逐问组合）：**

| 工程历史问题 | 组合方式（全部已有） |
|---|---|
| 当前是什么 | Memory(claim/status/freshness/valid 区间) + current-answer eligibility（契约 22 章） |
| 为什么这样决定 | Decision(decision/rationale/alternatives_considered) + Relation MOTIVATED_BY/TRIGGERED_BY + emh_explain(WHY) |
| 怎么变成现在这样的 | Relation SUPERSEDES 链（new→old）+ 生命周期迁移 + valid/effective 区间 + as_of 求值 |
| 基于什么证据 | Provenance（claim_domain + authority 四元组 + content_hash）→ envelope 字节 / git sha |
| 当时读到的是哪一版 | Snapshot（canonical_revision + room_states + source_revisions）+ TIMELINE intent |
| Goal 分组 | receipt.goal_id + topics `goal:<id>` + Handoff Snapshot current_goal_ref + 派生 Goal View（读模型投影） |
| 失败/事故 | Incident（root_cause 可 null → EVIDENCE_GAP）+ Relation RESOLVES/TRIGGERED_BY |

**若将来真要新实体，必须先满足三问**（本次全部不满足）：① 是否存在无法由既有实体确定性派生的状态？② 新增实体是否会成为第二事实源（split-brain）？③ 该状态是否必须拥有 canonical 生命周期与 authority？——ENGINEERING_GOAL 对三问的回答是：①否（状态全派生）②是（会）③否（生命周期由 receipt 序列派生）。故否决。

**Schema v0.1 冻结边界不变**：本裁决不触碰 `schema/v0.1/`、不触碰 `runtime/`、不新增任何 journal 实体类型。

---

## 7. 最终输出

```yaml
EMH_ENGINEERING_HISTORY_MODEL:
  goal_entity:
    required: NO
    reason: >-
      Goal 的当前状态与历史完全可由 Decision + Receipt + Evidence + Relation
      确定性聚合派生；新增 ENGINEERING_GOAL 实体会制造必须与 receipt/decision
      手工同步的第二事实源（split-brain），违反契约的 authority 纪律。Goal
      升为一级 keying 概念（receipt.goal_id 稳定字段 + topics goal:<id> 标签
      + 派生 Goal View 读模型），但绝不成为 Canonical 实体。

  four_layer_model:
    status: SUPPORTED_NO_NEW_ENTITY
    layer0_conversation_evidence: PARTIAL_BY_DESIGN   # CHAT_RECORD provenance + envelope 字节；raw chat 明令不进 canonical
    layer1_evidence_archive: SUPPORTED               # envelope store + SHA-256 + EFR 内容寻址 + content_hash
    layer2_handoff_summary: SUPPORTED                # EMH_HANDOFF_SNAPSHOT_V1 pointer-only + SUMMARY memory
    layer3_canonical_facts: SUPPORTED                # schema v0.1 八实体 + Journal + checkpoint + Snapshot

  conversation_evidence:
    status: EVIDENCE_ONLY_NOT_CANONICAL
    rule: >-
      Conversation 只能生产 Evidence（经 sanitized extraction + exact bytes 归档），
      只能经 Receipt 进 Candidate，只有人工 digest-bound approve 后成为 Canonical。
      三层单向流动，无捷径。

  handoff_model:
    status: D_PLUS_B
    verdict: >-
      交班卡 = 临时恢复材料（D），内容 = Evidence/指针索引卡（B）。
      非 Canonical 事实（A 会成第二 CURRENT 源），非独立实体（C 无必要）。
      已落地为 EMH_HANDOFF_SNAPSHOT_V1（NAVIGATION_ONLY）。

  git_alignment:
    status: SUPPORTED
    conversation_as_issue: PARTIAL_BY_DESIGN         # 无对话实体；线程 = receipt 序列 + goal_id 分组
    evidence_as_diff: SUPPORTED                      # envelope 字节 + git.before/after + content_hash
    receipt_as_commit: SUPPORTED                     # EFR 内容寻址 + baseline + audit + 幂等重放
    journal_as_history: SUPPORTED                    # append-only hash chain + journal:<digest> + replay
    preserve_evolution: true
    traceability: true
    supersedes: true                                 # Relation SUPERSEDES 唯一事实源
    why_changed: true                                # rationale + MOTIVATED_BY/TRIGGERED_BY + emh_explain；缺证据 = EVIDENCE_GAP

  schema_change_required: NO
  design_status: COMPLETE
  current_architecture_alignment: PASS
  implemented_support:
    conversation_extraction_protocol: a25d2600f05bdd02a6810c9c162dd67ad5f84acb
    goal_ledger_phase_b: dde76424b3635ee49bd15439a91dcbfae6068124
  not_implemented_by_design:
    topics_goal_keying: true
    goal_projection_phase_c: true
    goal_view: true
  migration_design_package_status: READY
  bounded_evidence_archive:
    status: COMPLETE
    scope: MAT-011-SANITIZED / EV-012-SANITIZED ONLY
    ingestion_id: ING-01M0KX4081MRNMKD4M93B7BZ7E
  remaining_full_pilot_execution: NOT_EXECUTED_BY_DESIGN
  candidate_or_canonical_effect: NONE

  recommended_architecture: >-
    L0 对话证据（CHAT_RECORD/AGENT_REPORT，INTERPRETATION/UNVERIFIED）
      → L1 字节档案（envelope + EFR receipt + Provenance content_hash）
      → L2 交班导航（EMH_HANDOFF_SNAPSHOT_V1 pointer-only + SUMMARY memory）
      → L3 Canonical 事实（Memory/Decision/Incident + Relation + Provenance + Snapshot）
    Goal = 聚合视图（goal_id keying + 派生 Goal View 读模型），非实体。
    因果一律显式 Relation；无证据一律 EVIDENCE_GAP；晋升一律人工 approve。

  closeout_disposition: >-
    本设计工作流已完成。Conversation Extraction 与 Goal Ledger Phase B 已落地；
    topics goal keying、Goal Projection/Goal View 未实现并以 NOT_EXECUTED_BY_DESIGN 收口；
    历史迁移试点除设计包外，曾在独立用户授权下完成且仅完成
    MAT-011-SANITIZED / EV-012-SANITIZED 的 Evidence Archive intake；
    未创建 Receipt/Candidate，未改变 Canonical。其余 full-pilot scope 在
    Stage-4 明确为 NOT_EXECUTED_BY_DESIGN。本文不创建下一路线或后续 Goal。
```

---

## 8. 额外要求守卫：不把 EMH 做成 Obsidian / 知识库 / 聊天存档

| 反模式 | 本裁决的防线 |
|---|---|
| Obsidian / 自由笔记库 | 无自由笔记实体；Memory 是带强制 provenance 的 bounded claim；`additionalProperties:false`，自定义字段只能进 extensions 且不参与权威裁决 |
| 普通知识库（全文当事实） | FTS 只是 discovery signal；资格判定必须读 canonical 实体按 lifecycle/authority/temporal 独立裁决（recall 文档头明令） |
| 聊天存档系统 | raw chat 永不进 canonical 与 ChatGPT-facing projection（契约 16 章）；conversation 只作证据生产者，归档仅为字节身份审计，不做聊天检索 |
| 「当前是什么」靠最新文件 | `latest wins` 明令禁止（契约 7 章）；current-answer 由 9 条 eligibility 联合裁决 |
| 历史靠人工改写 | append-only + `committed_history_rewrite: FORBIDDEN`；演化只能通过 SUPERSEDES / 生命周期迁移 / valid_to 收尾 |

**EMH 保持两件事：工程事实系统（L3，权威分层 + 裁决矩阵）+ 演化历史系统（Journal + Relation 链 + Snapshot as_of）。其余全是证据与导航。**

---

## 9. 边界声明

- 本 Goal 为设计裁决：零代码变更、零 Schema 变更、零 Canonical 写入、零 Runtime 变更。
- `schema/v0.1/`、`runtime/`、Journal、冻结核心均未触碰。
- 用户 / ChatGPT 已在 `GOAL-EMH-HISTORICAL-WORKSTREAM-RECOVERY-CLOSEOUT-1` Stage-4 裁定本文件的核心规则；本文件仍是文档级 `DESIGN_DECISION`，不是 Canonical 写入或迁移授权。

STOP:
  GOAL_EMH_ENGINEERING_HISTORY_MODEL_DESIGN_1_COMPLETE
