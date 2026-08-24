# EMH History Migration Pilot — Review Packet Draft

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
workflow_state: AUTHORIZATION_REQUESTED
technical_capability: READY
evidence_intake_allowed: false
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
  sanitized_material_status: SANITIZED_READY
  evidence_intake: false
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
hardening_review: AWAITING_DEEPSEEK_READONLY_REVIEW
```

## 1. Review objective

本轮只审核真实 Evidence intake 前的最终授权边界是否闭合，不执行也不授权 intake。Reviewer 应核对 material/evidence scope、逐 material identity、`EV-003/EV-004` 方案 A 的 commit/path/blob/Git-object-bytes SHA-256 绑定、机械 locator、`evidence_extent`、evidence role、owner 分离与 `EVIDENCE_ARCHIVE_ONLY` 边界；不得把本 Draft 当作 Receipt、Candidate、Human Ruling 或 approve 载体。

## 2. Package files

- `MIGRATION_MANIFEST.yaml`：有界窗口、以 `MAT-011-SANITIZED / EV-012-SANITIZED` 替换 active scope 中的 raw pair、raw provenance 保留、五条 claim budget、HIGH risk、零效果边界。
- `INTAKE_AUTHORIZATION.yaml`：正式 `AUTHORIZATION_REQUESTED` 状态、完整 prohibited effects、来源 identity 合同与 owner；当前明确 `NOT_AUTHORIZED_TO_INTAKE`。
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
| `Claim-004` | `INCIDENT` | Tunnel profile/ACL acceptance gap | Detection/root-cause evidence strong; remediation closure absent | Keep OPEN; reject `RESOLVED`/`resolved_at` until post-fix machine evidence exists |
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
- Is the incident still OPEN with no invented remediation or `resolved_at`?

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
5. **Tunnel incident resolved interpretation** — rejected; later active/legacy profile evidence remains FAIL.
6. **New Goal Entity** — rejected; Goal stays structured keying/aggregation over existing entities/read model.
7. **Automatic Room registration or GLOBAL promotion** — rejected; exactly-one Project Room and separate human review remain required.
8. **Fixture as operational truth** — rejected; fixture provenance remains synthetic.

## 6. Final authorization boundary acceptance

Preflight 四项合同已由上一步通过。本轮 DeepSeek 必须逐项检查这些合同是否已绑定到真实最终 scope；这里的 PASS 只表示授权请求可交给用户裁决，不是 intake authorization、Candidate approval 或 Canonical authorization：

| Blocker | Required evidence | Expected result |
|---|---|---|
| `INTAKE_NOT_AUTHORIZED` | `workflow_state=AUTHORIZATION_REQUESTED`、完整 `prohibited_effects`、`stop_at=EVIDENCE_ARCHIVE_ONLY`、User approval owner；当前 execution 仍为 false | `intake_authorization_boundary: PASS` |
| `MATERIAL_SCOPE_UNBOUND` | Authorization/Manifest 均为 `MAT-002`～`MAT-010`、`MAT-011-SANITIZED`、`MAT-012`～`MAT-016` 与 `EV-001`～`EV-011`、`EV-012-SANITIZED`、`EV-013`～`EV-015`；raw `MAT-011/EV-012` 为 `SECRET_BLOCKED / PRESERVED` 且从 intake 排除；`MAT-001/EV-016` 排除 | `material_scope_consistency: PASS` |
| `HISTORICAL_GIT_EVIDENCE_UNBOUND` | `EV-003/MAT-015`、`EV-004/MAT-016` 的 `source_type: GIT_OBJECT`、`evidence_role: historical_revision_evidence`、commit/path/blob/Git-object-bytes SHA-256、hash basis 与 revision | `historical_git_identity: PASS` |
| `UNTRACKED_SOURCE_IDENTITY_UNBOUND` | mechanical locator + Worktree bytes SHA-256 + `NON_GIT_FACT` + captured time + content source ref/revision | `source_identity_contract: PASS` |
| `LOCATOR_NOT_MECHANICAL` | 核心 Evidence 均有 `path/start_line/end_line/evidence_extent`；`FULL_DOCUMENT` 与 `WINDOW` 语义正确，且 window 不改变完整 source hash；anchor 仅辅助 | `evidence_locator_integrity: PASS`、`locator_extent: PASS` |
| `EVIDENCE_ROLE_AMBIGUOUS` | historical/current/rationale role 显式绑定，历史 revision 不冒充当前状态 | `evidence_role_integrity: PASS` |
| `TASK_CARD_EXACT_BYTES_MISSING` | 交班卡=L2；Conversation Evidence=L1 sanitized exact bytes `CHAT_RECORD`；当前任务卡从 Claim Evidence 移除 | `conversation_exact_bytes_rule: PASS` |
| `HUMAN_APPROVAL_OWNER_UNASSIGNED` | DeepSeek=`evidence_review`；ChatGPT=`orchestration`；User=`human_authority` | `review_approval_ownership: PASS` |

固定状态解释：

```yaml
workflow_state: AUTHORIZATION_REQUESTED
technical_capability: READY
user_authorization: NOT_GRANTED
evidence_intake_allowed: false
canonical_write: false
memory_write: false
candidate_submit: false
```

`AUTHORIZATION_REQUESTED` 是唯一当前 workflow state。`READY` 仅表示 technical capability，`PASS` 仅表示 review result，`APPROVED` 仅表示 human authority；三者不可互换，也不能跳过 `AUTHORIZATION_APPROVED → INTAKE_ALLOWED`。

## 7. Topic coverage

| Required topic | Coverage | Notes |
|---|---|---|
| A. EMH-11 ChatGPT Brain Connection | COVERED | Claims 001/003; read need, MCP boundary, no direct Memory write. |
| B. Tunnel Security Hardening | COVERED_WITH_OPEN_GAP | Claim 004; detection through partial verification, no false closure. |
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

Explicitly forbidden effects in this Goal:

- no Memory, Decision, Incident, Provenance, Relation, Room or Promotion creation;
- no Receipt submission, Candidate creation or approval;
- no Canonical Journal/checkpoint/read-model mutation;
- no Evidence Archive export;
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
  next_step: EXPORT_1B_EVIDENCE_INTAKE_RESUME | REVISE_SCOPE_SWAP
```

`ACCEPT_DRAFT` 只表示设计可进入下一次用户裁决，不是 Candidate approval 或 Canonical authorization。

## 10. Draft verdict

```yaml
EMH_HISTORY_MIGRATION_PILOT_DESIGN:
  manifest: PASS
  intake_authorization_contract: PASS
  workflow_state: AUTHORIZATION_REQUESTED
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
  evidence_intake_allowed: false
  canonical_write: false
  memory_write: false
  candidate_submit: false
  result: AUTHORIZATION_DESIGN_HARDENED
  execution_status: NOT_AUTHORIZED_TO_INTAKE
  next_step: DEEPSEEK_READONLY_REVIEW_THEN_EXPORT_1B_EVIDENCE_INTAKE_RESUME
```

`compression_quality: PASS_AT_PREFLIGHT` 只证明五条 Claim 是有 locator/hash 的 evidence index，且 Genesis 的复杂盘点不会复制到 Routine。`MAT-011-SANITIZED` 已有独立 sanitization record，当前仅完成 scope swap；没有执行 Evidence Intake、Evidence Archive export 或真实 Conversation exact-bytes intake，因此该 PASS 不是端到端迁移实证。
