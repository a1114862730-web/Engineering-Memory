# EMH History Migration Pilot — Review Packet（Finalized Design Package）

```yaml
packet_version: EMH_HISTORY_MIGRATION_PILOT_EXPORT_AUTHORIZATION_REVIEW_V1
goal_id: GOAL-EMH-HISTORY-MIGRATION-PILOT-EXPORT-1-A
authorization_goal_id: GOAL-EMH-HISTORY-MIGRATION-PILOT-EXPORT-1
project_id: project:engineering-memory
history_window: 2026-08-11T00:00:00+08:00/2026-08-22T23:59:59+08:00
mode: GENESIS_PILOT
review_owner:
  actor: DeepSeek
  role: evidence_review
approval_owner:
  actor: USER
  role: human_authority
orchestration_owner:
  actor: ChatGPT
  role: orchestration
review_mode: READ_ONLY
claim_count: 5
evidence_package_digest: NOT_CREATED_DESIGN_ONLY
candidate_digest: NOT_CREATED
review_digest_binding: NOT_APPLICABLE_UNTIL_EXPORT
canonical_write: false
package_status: PACKAGE_COMPLETE
technical_capability: READY
full_scope_authorization_active: false
full_scope_execution: NOT_EXECUTED_BY_DESIGN
bounded_evidence_archive:
  scope: [MAT-011-SANITIZED, EV-012-SANITIZED]
  authorization: HUMAN_USER_GRANTED_AND_CONSUMED
  result: EXPORT_1B_EVIDENCE_INTAKE_COMPLETE
  ingestion_id: ING-01M0KX4081MRNMKD4M93B7BZ7E
  evidence_intake: true
  candidate_created: false
  receipt_created: false
  canonical_write: false
material_scope: MAT-002..MAT-010, MAT-011-SANITIZED, MAT-012..MAT-016
evidence_scope: EV-001..EV-011, EV-012-SANITIZED, EV-013..EV-015
sanitized_scope_swap:
  material_id: MAT-011-SANITIZED
  evidence:
    - EV-012-SANITIZED
  derived_from: MAT-011
  parent: EV-012
  sanitization_record: MAT011_SANITIZATION_RECORD.yaml
  raw_material_status: [SECRET_BLOCKED, PRESERVED]
  sanitized_material_status: EVIDENCE_ARCHIVE_INTAKE_COMPLETE
  evidence_intake: true
historical_git_evidence_decision: OPTION_A_INCLUDE_EV-003_EV-004
state_machine:
  - DESIGN_COMPLETE
  - AUTHORIZATION_REQUESTED
  - AUTHORIZATION_APPROVED
  - INTAKE_ALLOWED
  - INTAKE_COMPLETE
  - REVIEW_COMPLETE
  - CANONICAL_ELIGIBLE
state_semantics:
  PASS: REVIEW_RESULT_ONLY
  APPROVED: HUMAN_AUTHORITY_ONLY
  READY: TECHNICAL_CAPABILITY_ONLY
hardening_review: PASS_WITH_NOTES
```

## 1. Review objective

本轮只审核历史迁移试点的最终状态与边界是否闭合，不执行也不授权任何新增 intake。Reviewer 应核对 material/evidence scope、逐 material identity、`EV-003/EV-004` 方案 A 的 commit/path/blob/Git-object-bytes SHA-256 绑定、机械 locator、`evidence_extent`、evidence role、owner 分离，以及已完成的单 material Evidence Archive intake 与未执行的其余范围是否严格分离；不得把本 Packet 当作 Receipt、Candidate、Human Ruling 或 approve 载体。

## 2. Package files

- `MIGRATION_MANIFEST.yaml`：有界窗口、以 `MAT-011-SANITIZED / EV-012-SANITIZED` 替换 active scope 中的 raw pair、raw provenance 保留、五条 claim budget、HIGH risk、零效果边界。
- `INTAKE_AUTHORIZATION.yaml`：保留完整 proposed scope、prohibited effects、来源 identity 合同与 owner；历史 full-scope 请求已关闭且未获授权，另有一次仅限 `MAT-011-SANITIZED / EV-012-SANITIZED` 的用户授权已被消费并完成 Evidence Archive intake。
- `EVIDENCE_INVENTORY.md`：逐来源 mechanical locator/evidence extent/hash basis/evidence role、Claim-002 Git 演化链片段、逐 Claim evidence gap。
- `CLAIM_MAPPING_DRAFT.md`：Claim → Evidence → Provenance → Relation → Risk。
- `REVIEW_PACKET_DRAFT.md`：人工/独立评审入口，不进入 Canonical。
- `../contracts/EMH_HISTORY_MIGRATION_INTAKE_PREFLIGHT_V1.md`：四项 blocker 的唯一 preflight 合同。

## 3. Claim review matrix

| Claim | Proposed type | Core assertion | Evidence posture | Required reviewer disposition |
|---|---|---|---|---|
| `Claim-001` | `DECISION` | ChatGPT Memory 不是工程事实源；Conversation 只能先成为 Evidence | Protocol/architecture evidence exists; current task card is excluded from Claim Evidence | Confirm wording and require separate exact Conversation/User Ruling evidence before promotion |
| `Claim-002` | `DECISION` | Runtime Capture retired；Receipt-first 为主线，legacy synthesis 只作 fallback | `EV-003/MAT-015` and `EV-004/MAT-016` preserve historical routes; later materials preserve retirement/current route | Verify both historical identities, WHY and retained invariants; do not invent prior Decision endpoint |
| `Claim-003` | `DECISION` | Bootstrap/本试点采用 read-only MCP | Fresh-window PASS and Bootstrap contract; Gateway has controlled write surface | Require explicit scope ruling; reject any wording that says the whole Gateway is read-only |
| `Claim-004` | `INCIDENT` | Tunnel profile/ACL acceptance gap | Pilot evidence preserves the detection/root-cause and capture-time OPEN state; current Stage-4 Landing reconciliation separately records post-fix machine evidence | Preserve the historical OPEN-at-source-time assertion; do not promote it as current state and do not rewrite the source evidence |
| `Claim-005` | `LESSON` | Window context cannot be durable engineering fact authority | Fresh-window acceptance report plus architecture/protocol | Check that lesson remains scoped and does not rely on missing transcript bytes for unsupported details |

## 4. Mandatory red-team questions

### V1 — Detail / WHY

- Can each Decision answer “why” using a `path/start_line/end_line` mechanical locator with explicit `evidence_extent` rather than narrative continuity or a sole Markdown anchor?
- Does every `FULL_DOCUMENT` locator cover the complete source, and does every `WINDOW` locator remain a fragment while its `immutable_hash` binds complete source bytes?
- Does Claim-001 distinguish ChatGPT Memory, raw Conversation, Evidence Archive and Canonical?
- Does Claim-003 preserve Actor/policy/security boundaries and the Gateway capability conflict?
- If WHY is unsupported by exact evidence, is it marked `EVIDENCE_GAP`?

### V2 — Failure preservation

- Are the initial Runtime Event and Runtime Capture Bridge routes still visible?
- Are complexity and rejected alternatives preserved instead of replaced by the final architecture?
- Does Claim-004 retain both earlier component hardening and the later profile/ACL FAIL?
- Does the pilot evidence preserve the capture-time OPEN state while the current Landing document separately carries later machine-verified closure, without rewriting history?

### V3 — Compression quality

- Is this five-claim budget an index over evidence rather than a substitute for evidence?
- Does every `immutable_hash` identify its declared `GIT_OBJECT_BYTES`, `WORKTREE_BYTES` or `SANITIZED_EXPORT_BYTES` basis?
- Are source hashes, mechanical locators and declared extents sufficient to retrieve details without confusing a window with the full document?
- Is the current task card excluded from Claim Evidence until a sanitized exact-bytes `CHAT_RECORD` exists?
- Are inherited untracked documents content-bound without being misrepresented as Git facts?
- Has the package avoided message-by-message conversion and full ChatGPT Memory import?

### V4 — Git alignment

- Are mutable worktree documents distinguished from immutable Git objects?
- Do Git sources use `source_type: GIT_OBJECT`, while historical purpose is represented only by `evidence_role: historical_revision_evidence`?
- Are `EV-003/MAT-015` and `EV-004/MAT-016` each bound to the stated commit, path, blob identity and Git-object-bytes SHA-256?
- Has the review verified Git SHA-256 from object bytes rather than checkout bytes, including under `core.autocrlf`?
- Do Worktree sources declare `WORKTREE_BYTES` plus `NON_GIT_FACT`, and do Conversation sources require `SANITIZED_EXPORT_BYTES`?
- Do evidence roles prevent a historical revision from being presented as current state?
- Do Authorization, Manifest, Inventory and Claim Mapping all agree on option A without implicitly admitting `MAT-001` or `EV-016`?
- Does the package preserve append-only evolution rather than overwrite history?
- Are corrections expressed as future explicit lifecycle/Relation work rather than history rewrite?
- Are review and future digest binding separate from this design Draft?

## 5. Preserved conflicts and rejected routes

1. **Direct/full ChatGPT Memory import** — rejected by design; original human-ruling exact bytes remain a gap.
2. **Runtime Event/Runtime Capture as normal control plane** — historical route retained, current activation rejected.
3. **Post-hoc synthesis as Routine primary pipeline** — retained only as bounded legacy/recovery fallback.
4. **Gateway-is-read-only interpretation** — rejected; only Bootstrap/pilot usage is read-only.
5. **Retroactively rewriting the tunnel incident as resolved** — rejected；pilot evidence preserves the original FAIL/OPEN snapshot. Stage-4 current-state reconciliation is a separate successor record based on later machine evidence and does not alter that historical assertion.
6. **New Goal Entity** — rejected; Goal stays structured keying/aggregation over existing entities/read model.
7. **Automatic Room registration or GLOBAL promotion** — rejected; exactly-one Project Room and separate human review remain required.
8. **Fixture as operational truth** — rejected; fixture provenance remains synthetic.

## 6. Final authorization and execution boundary acceptance

Preflight 合同已在设计阶段通过。本轮 DeepSeek 必须检查最终状态是否精确区分已消费的 bounded authorization 与未获授权的其余 proposed scope；这里的 PASS 只是历史包 closeout review，不产生新的 intake authorization、Candidate approval 或 Canonical authorization：

| Blocker | Required evidence | Expected result |
|---|---|---|
| `INTAKE_NOT_AUTHORIZED` | 历史 full-scope 请求已 `CLOSED_WITHOUT_GRANT`；另有一次用户授权仅覆盖 `MAT-011-SANITIZED / EV-012-SANITIZED`，已消费且停止于 Evidence Archive；当前无 active authorization | `intake_authorization_boundary: PASS` |
| `MATERIAL_SCOPE_UNBOUND` | Authorization/Manifest 均为 `MAT-002`～`MAT-010`、`MAT-011-SANITIZED`、`MAT-012`～`MAT-016` 与 `EV-001`～`EV-011`、`EV-012-SANITIZED`、`EV-013`～`EV-015`；raw `MAT-011/EV-012` 为 `SECRET_BLOCKED / PRESERVED` 且从 intake 排除；`MAT-001/EV-016` 排除 | `material_scope_consistency: PASS` |
| `HISTORICAL_GIT_EVIDENCE_UNBOUND` | `EV-003/MAT-015`、`EV-004/MAT-016` 的 `source_type: GIT_OBJECT`、`evidence_role: historical_revision_evidence`、commit/path/blob/Git-object-bytes SHA-256、hash basis 与 revision | `historical_git_identity: PASS` |
| `UNTRACKED_SOURCE_IDENTITY_UNBOUND` | mechanical locator + Worktree bytes SHA-256 + `NON_GIT_FACT` + captured time + content source ref/revision | `source_identity_contract: PASS` |
| `LOCATOR_NOT_MECHANICAL` | 核心 Evidence 均有 `path/start_line/end_line/evidence_extent`；`FULL_DOCUMENT` 与 `WINDOW` 语义正确，且 window 不改变完整 source hash；anchor 仅辅助 | `evidence_locator_integrity: PASS`、`locator_extent: PASS` |
| `EVIDENCE_ROLE_AMBIGUOUS` | historical/current/rationale role 显式绑定，历史 revision 不冒充当前状态 | `evidence_role_integrity: PASS` |
| `TASK_CARD_EXACT_BYTES_MISSING` | 交班卡=L2；Conversation Evidence=L1 sanitized exact bytes `CHAT_RECORD`；当前任务卡从 Claim Evidence 移除 | `conversation_exact_bytes_rule: PASS` |
| `HUMAN_APPROVAL_OWNER_UNASSIGNED` | DeepSeek=`evidence_review`；ChatGPT=`orchestration`；User=`human_authority` | `review_approval_ownership: PASS` |

固定最终状态解释：

```yaml
technical_capability: READY
full_scope_authorization: CLOSED_WITHOUT_GRANT
full_scope_execution: NOT_EXECUTED_BY_DESIGN
bounded_authorization:
  scope: [MAT-011-SANITIZED, EV-012-SANITIZED]
  status: CONSUMED
  result: EXPORT_1B_EVIDENCE_INTAKE_COMPLETE
  ingestion_id: ING-01M0KX4081MRNMKD4M93B7BZ7E
canonical_write: false
memory_write: false
candidate_submit: false
```

历史 `AUTHORIZATION_REQUESTED` 只描述当时的 full-scope request，现已关闭且不再 active。`READY` 仅表示 technical capability；bounded scope 的 `APPROVED` 来自用户并已消费；`PASS` 仅表示 review result。三者不可互换，任何新增 intake 仍需新的精确用户授权。

## 7. Topic coverage

| Required topic | Coverage | Notes |
|---|---|---|
| A. EMH-11 ChatGPT Brain Connection | COVERED | Claims 001/003; read need, MCP boundary, no direct Memory write. |
| B. Tunnel Security Hardening | COVERED_HISTORICAL_GAP_PRESERVED | Claim 004 保留 capture-time OPEN/FAIL；Stage-4 Landing 以独立当前机器证据完成 reconciliation，不回写历史来源。 |
| C. EMH Self Registration | COVERED_AS_SUPPORTING_EVIDENCE | Project/Room and GLOBAL/PROJECT separation plus fixture provenance; no sixth Claim, no Room creation. |
| D. Engineering History Model | COVERED_AS_SUPPORTING_EVIDENCE | No Goal Entity, L0–L3, Git mapping. |
| E. Routine Capture Pipeline | COVERED | Claims 002/005 and package controls; no pipeline execution. |

## 8. Expected canonical effects if a future, separately authorized migration succeeds

The following are design expectations only:

- up to three reviewed Decisions (`Claim-001` to `Claim-003`);
- one Incident that remains OPEN unless separate remediation evidence proves closure (`Claim-004`);
- one LESSON Memory (`Claim-005`);
- provenance bound to accepted exact bytes;
- only relations whose endpoints and evidence are reviewable and digest-bound.

除已经完成并被验证的单 material Evidence Archive intake 外，原迁移设计/执行 Goal 明确禁止新增效果：

- no Memory, Decision, Incident, Provenance, Relation, Room or Promotion creation;
- no Receipt submission, Candidate creation or approval;
- no Canonical Journal/checkpoint/read-model mutation;
- no additional Evidence Archive export and no full-scope pilot intake；已完成的 `MAT-011-SANITIZED / EV-012-SANITIZED` archive 只作为历史事实记录；
- no schema/runtime/tunnel/profile/ACL/credential modification;
- no Git add, commit, push, rebase or closeout.

## 9. Reviewer output contract

DeepSeek should return a read-only verdict with one disposition per Claim:

```yaml
DEEPSEEK_READONLY_REVIEW:
  package_scope: PASS | FAIL
  intake_authorization_boundary: PASS | FAIL
  material_scope_consistency: PASS | FAIL
  historical_git_evidence_decision: PASS | FAIL
  historical_git_identity: PASS | FAIL
  hash_basis: PASS | FAIL
  source_identity_contract: PASS | FAIL
  conversation_exact_bytes_rule: PASS | FAIL
  review_approval_ownership: PASS | FAIL
  immutable_identity: PASS | FAIL
  no_overwrite: PASS | FAIL
  provenance: PASS | FAIL
  review_separation: PASS | FAIL
  genesis_once_routine_fixed: PASS | FAIL
  evidence_locator_integrity: PASS | WARN | FAIL
  locator_extent: PASS | FAIL
  evidence_role_integrity: PASS | FAIL
  state_machine_integrity: PASS | FAIL
  why_preservation: PASS | WARN | FAIL
  failure_preservation: PASS | WARN | FAIL
  claim_001: ACCEPT_DRAFT | RETURN_WITH_FINDINGS | REJECT
  claim_002: ACCEPT_DRAFT | RETURN_WITH_FINDINGS | REJECT
  claim_003: ACCEPT_DRAFT | RETURN_WITH_FINDINGS | REJECT
  claim_004: ACCEPT_DRAFT | RETURN_WITH_FINDINGS | REJECT
  claim_005: ACCEPT_DRAFT | RETURN_WITH_FINDINGS | REJECT
  canonical_write_observed: false
  findings: []
  next_step: CLOSE_WORKSTREAM | RETURN_WITH_FINDINGS
```

`ACCEPT_DRAFT` 只表示设计包与历史执行边界可关闭，不是 Candidate approval、Canonical authorization 或新的 intake authorization。

## 10. Finalized package verdict

```yaml
EMH_HISTORY_MIGRATION_PILOT_DESIGN:
  manifest: PASS
  intake_authorization_contract: PASS
  package_status: PACKAGE_COMPLETE
  technical_capability: READY
  material_scope_consistency: PASS
  historical_git_evidence_decision: OPTION_A_INCLUDE
  historical_git_identity: PASS
  hash_basis: PASS
  source_identity_contract: PASS
  conversation_exact_bytes_rule: PASS
  review_approval_ownership: PASS
  evidence_inventory: PASS
  claim_mapping: PASS
  review_packet: PASS
  immutable_identity: PASS
  no_overwrite: PASS
  provenance: PASS
  evidence_locator_integrity: PASS
  locator_extent: PASS
  evidence_role_integrity: PASS
  state_machine_integrity: PASS
  genesis_once_routine_fixed: PASS
  compression_quality: PASS_AT_PREFLIGHT
  history_preservation: PASS
  full_scope_authorization: CLOSED_WITHOUT_GRANT
  full_scope_execution: NOT_EXECUTED_BY_DESIGN
  bounded_evidence_archive:
    scope: [MAT-011-SANITIZED, EV-012-SANITIZED]
    authorization: HUMAN_USER_GRANTED_AND_CONSUMED
    result: EXPORT_1B_EVIDENCE_INTAKE_COMPLETE
    ingestion_id: ING-01M0KX4081MRNMKD4M93B7BZ7E
  canonical_write: false
  memory_write: false
  candidate_submit: false
  result: PACKAGE_COMPLETE_WITH_BOUNDED_ARCHIVE_FACT
  execution_status: REMAINDER_NOT_EXECUTED_BY_DESIGN
  active_authorization: false
  stage4_post_construction_review: PASS_WITH_NOTES
  git_closeout_allowed: true
  next_step: NONE_REVIEW_GATE_COMPLETE
```

`compression_quality: PASS_AT_PREFLIGHT` 只证明五条 Claim 是有 locator/hash 的 evidence index，且 Genesis 的复杂盘点不会复制到 Routine。`MAT-011-SANITIZED` 已按独立 sanitization record 完成一次 exact-scope Evidence Archive intake；其余 proposed materials 没有执行 intake，且没有 Receipt、Candidate、Canonical 或真实 Conversation exact-bytes intake。因此该 PASS 不是端到端或 full-scope migration 实证。

## 11. Stage-4 independent read-only review

```yaml
STAGE4_DEEPSEEK_READONLY_REVIEW:
  result: PASS_WITH_NOTES
  reviewed_scope: CURRENT_10_FILE_DIFF
  allowlist_integrity: PASS
  historical_assets_resolved: true
  unresolved_workstream: false
  bounded_archive_fact: PASS
  remaining_scope_boundary: PASS
  canonical_or_genesis_write_observed: false
  candidate_or_receipt_effect_observed: false
  new_goal_or_capability_observed: false
  mat011_exact_bytes: PASS
  archived_git_identities: PASS
  git_closeout_allowed: true
  notes:
    - Root AUTHORIZATION_REQUESTED fields preserve the historical proposed full-scope record; adjacent closeout fields make that request inactive and CLOSED_WITHOUT_GRANT.
    - git_closeout false inside migration effects describes the historical migration execution, not the separately authorized Recovery Goal closeout.
  next_step: NONE_REVIEW_GATE_COMPLETE
```

本复核只确认文档、历史事实与边界可关闭，不产生新的 migration intake、Receipt、Candidate、Canonical 或能力授权。Recovery Goal 的精确 Git closeout 由当前 Stage-4 任务卡单独授权。
