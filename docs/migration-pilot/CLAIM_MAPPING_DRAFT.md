# EMH History Migration Pilot — Claim Mapping (Finalized Design Package)

状态：`PACKAGE_COMPLETE / READY / BOUNDED_ARCHIVE_COMPLETE / REMAINDER_NOT_EXECUTED_BY_DESIGN / NO_CANONICAL_EFFECT`

本文件中的 Claim、Provenance 与 Relation 都是 review 结构，不是实体创建请求。不存在真实 `MEM-*`、`DEC-*`、`INC-*`、`PROV-*` 或 `REL-*` ID；任何 endpoint 在后续得到独立授权并经过 review 前都不得补造。

## Evidence role binding

`historical_revision_evidence` 只证明对应 revision 的历史内容；它不能单独支持“当前状态”措辞。`current_state_evidence` 支持有明确 observation/capture 时点的当前状态，`decision_rationale_evidence` 支持设计理由但不自动成为 Human Ruling。

```yaml
claim_evidence_roles:
  Claim-001:
    evidence_role:
      historical_revision_evidence: [EV-011]
      current_state_evidence: []
      decision_rationale_evidence: [EV-008, EV-009, EV-010, EV-011]
  Claim-002:
    evidence_role:
      historical_revision_evidence: [EV-003, EV-004, EV-005, EV-006, EV-007]
      current_state_evidence: []
      decision_rationale_evidence: [EV-005, EV-006, EV-007, EV-008, EV-009, EV-010]
    current_state_evidence_gap: >-
      Historical revisions establish evolution and retirement rationale but are
      not, by themselves, a current-state observation.
  Claim-003:
    evidence_role:
      historical_revision_evidence: [EV-001]
      current_state_evidence: [EV-002, EV-015]
      decision_rationale_evidence: [EV-001, EV-013, EV-015]
  Claim-004:
    evidence_role:
      historical_revision_evidence: [EV-001]
      current_state_evidence: [EV-002]
      decision_rationale_evidence: []
  Claim-005:
    evidence_role:
      historical_revision_evidence: []
      current_state_evidence: [EV-002, EV-015]
      decision_rationale_evidence: [EV-008, EV-009, EV-015]
```

## Claim-001 — ChatGPT Memory 不是工程事实源

```text
Claim-001 [DECISION, DRAFT]
 |
 +-- Evidence
 |    +-- EV-008 Conversation != Memory; bounded/exact-bytes/locator contract
 |    +-- EV-009 Conversation -> Evidence -> Candidate -> human approval
 |    +-- EV-010 Genesis/Routine evidence and review contract
 |    +-- EV-011 prior evidence mapping excludes ChatGPT Memory/unexported chat
 |
 +-- Provenance draft
 |    +-- document sources: SOURCE / DOCUMENTED / SHA-256-bound
 |    +-- no task-card evidence: authorization boundary is not Claim Evidence
 |
 +-- Relation draft
 |    +-- MOTIVATED_BY -> bounded Conversation Evidence [target entity unresolved]
 |    +-- RELATES_TO -> Claim-005 [only after both endpoints exist]
 |
 +-- Risk
      +-- HIGH: do not turn a protocol summary into a historical human ruling
      +-- EVIDENCE_GAP: no accepted exact-byte Conversation export for the original decision
```

WHY preserved for review: ChatGPT Memory/window text lacks the required stable source locator, exact accepted bytes, provenance/authority classification and digest-bound human review. The rejected alternative—direct or full ChatGPT Memory import—remains visible and is not rewritten as if it never existed.

## Claim-002 — Runtime Capture retired; Receipt-first mainline

```text
Claim-002 [DECISION, DRAFT]
 |
 +-- Evidence
 |    +-- EV-003 / MAT-015 initial Runtime Event emitter/collector route
 |    +-- EV-004 / MAT-016 expanded durable outbox/bridge route
 |    +-- EV-005/EV-006 explicit retirement records
 |    +-- EV-007 post-hoc material mainline stage
 |    +-- EV-010 Genesis -> Routine fixed pipeline
 |    +-- immutable Git evolution chain excerpt for Claim-002, 2026-08-12..2026-08-21
 |
 +-- Provenance draft
 |    +-- immutable GIT_OBJECT evidence bound to commit/path/blob/SHA-256
 |    +-- documented architecture evidence for retained invariants
 |
 +-- Relation draft
 |    +-- SUPERSEDES -> prior Runtime Capture Decision [CONDITIONAL; endpoint unresolved]
 |    +-- MOTIVATED_BY -> complexity/failure evidence [target entity unresolved]
 |    +-- RETAINS -> not a Canonical relation type; express as rationale, not a new relation
 |
 +-- Risk
      +-- MEDIUM: current route is documented, but original retirement Decision ID is absent
      +-- do not delete or overwrite old route evidence
```

Initial route preserved: event envelope → emitter → collector → Candidate, later extended with outbox/submitter/bridge. Problems preserved: realtime wiring, activation/process lineage, queue/state handling and cross-repo hooks created operational coupling. Correction preserved: normal engineering produces bounded Receipt/Evidence; Gateway, review and unique Canonical path remain. Retained invariants are listed explicitly rather than lost with the retired product shell.

Authorization decision: `EV-003` and `EV-004` use option A and enter the proposed scope only through `MAT-015` and `MAT-016`. Both material identities bind Git object bytes SHA-256 (`hash_basis: GIT_OBJECT_BYTES`) in addition to commit, path and native Git blob identity. The proposed full scope's historical state was `AUTHORIZATION_REQUESTED`; that request is now closed without grant and these two materials were not intaken. The separate bounded authorization covered only `MAT-011-SANITIZED / EV-012-SANITIZED` and is no longer active.

## Claim-003 — Bootstrap/pilot uses read-only MCP

```text
Claim-003 [DECISION, DRAFT]
 |
 +-- Evidence
 |    +-- EV-001 fixed Actor, policy, audit, local protocol and controlled write surface
 |    +-- EV-002 fresh-window read-only acceptance
 |    +-- EV-013 authority/provenance and EVIDENCE_GAP contract
 |    +-- EV-015 exact Bootstrap read chain and no-write boundary
 |
 +-- Provenance draft
 |    +-- runtime/acceptance observations: RUNTIME, VERIFIED/PARTIAL by scope
 |    +-- policy text: POLICY, requires human scope ruling
 |
 +-- Relation draft
 |    +-- MOTIVATED_BY -> Actor/Security Boundary [target entity unresolved]
 |    +-- RELATES_TO -> Claim-001 [only after both endpoints exist]
 |
 +-- Risk
      +-- HIGH: literal wording conflicts with capability-complete Gateway evidence
      +-- required scope: engineering-context Bootstrap and this pilot, not whole server surface
```

Why read before write: current context and revision must be recovered and verified before any higher-impact path is even considered; the read chain cannot self-approve, create a Room, submit a Receipt, or mutate Canonical. The Gateway's separately controlled write capabilities remain historical architecture facts and are not erased.

## Claim-004 — Tunnel Security Hardening incident

```text
Claim-004 [INCIDENT, DRAFT, OPEN]
 |
 +-- Evidence
 |    +-- Detection: EV-002 L7-L21 and L86-L119
 |    +-- Impact: EV-002 memory_migration_ready=FAIL
 |    +-- Root Cause: literal key fields + broad active-profile read ACL + legacy profile
 |    +-- Earlier Fix: EV-001 L232-L246
 |    +-- Verification: EV-001 component PASS contrasted with EV-002 profile FAIL
 |
 +-- Provenance draft
 |    +-- sanitized acceptance report; no secret bytes retained
 |    +-- earlier test/report evidence; scope-limited verification
 |
 +-- Relation draft
 |    +-- TRIGGERED_BY -> security acceptance finding [target entity unresolved]
 |    +-- RESOLVES <- future remediation Decision [NOT PRESENT]
 |    +-- VALIDATED_BY <- future post-fix machine evidence [NOT PRESENT]
 |
 +-- Risk
      +-- HIGH: security claim and secret zero-footprint boundary
      +-- incident must remain OPEN; no resolved_at may be invented
```

```text
Detection
  ↓
2026-08-22 sanitized profile/ACL inspection failed
  ↓
Impact
  ↓
memory_migration_ready=FAIL; intended identity boundary not proven
  ↓
Root Cause
  ↓
literal runtime-key fields + active ACL readable by CodexSandboxUsers + legacy profile remains
  ↓
Fix
  ↓
earlier component hardening exists; later profile remediation is NOT EXECUTED in this evidence set
  ↓
Verification
  ↓
component tests/token-file ACL PASS; active/legacy profile security acceptance FAIL
```

## Claim-005 — Window context is not durable engineering truth

```text
Claim-005 [LESSON, DRAFT]
 |
 +-- Evidence
 |    +-- EV-002 fresh task with prior context forbidden
 |    +-- EV-008 Evidence > Summary and no causal backfill
 |    +-- EV-009 four-layer model and navigation-only handoff
 |    +-- EV-015 CURRENT_CONTEXT + projection consistency contract
 |
 +-- Provenance draft
 |    +-- documented fresh-window acceptance
 |    +-- protocol/architecture sources bound by SHA-256
 |
 +-- Relation draft
 |    +-- DERIVED_FROM -> fresh-window acceptance [target entity unresolved]
 |    +-- RELATES_TO -> Claim-001 [only after both endpoints exist]
 |
 +-- Risk
      +-- MEDIUM: fresh-window transcript exact bytes are not exported
      +-- do not universalize beyond the evidenced engineering-context use case
```

WHY preserved for review: a fresh task had no prior session context, supplied revision or supplied current state, yet recovered a revision-bound Context Pack. Bootstrap also requires gaps to remain gaps rather than being filled from repository prose or old-window recollection. Therefore window context is useful working material but not the durable fact authority.

## Cross-cutting safeguards

| Validation | Draft result | Evidence |
|---|---|---|
| Detail retained | PASS | Each Claim includes rationale, alternatives/failures, locators and gaps. |
| Failure retained | PASS | Runtime routes and Tunnel FAIL are preserved beside later/current state. |
| Compression | PASS_AT_PREFLIGHT | Five bounded Claims remain indexes over exact source identities; no L1 Evidence Archive export is claimed. |
| Git alignment | PASS | Git object bytes hash basis, immutable commits, no checkout-byte identity substitution, no overwrite, explicit review and unresolved endpoints. |
| Intake authorization | PASS_AT_CONTRACT | Complete authorization record is required; current preflight does not grant it. |
| Material scope consistency | PASS_AT_SCOPE_SWAP | `MAT-002`～`MAT-010`, `MAT-011-SANITIZED`, `MAT-012`～`MAT-016` / `EV-001`～`EV-011`, `EV-012-SANITIZED`, `EV-013`～`EV-015`; raw `MAT-011 / EV-012` remains preserved and excluded from intake. `EV-003/EV-004` are explicit option-A bindings, not implicit Git evidence. |
| Conversation exact bytes | PASS_AT_CONTRACT | Task card is excluded from Claim Evidence; future Conversation intake requires sanitized exact bytes `CHAT_RECORD`. |
| Ownership separation | PASS | DeepSeek=`evidence_review`; User=`human_authority`; ChatGPT=`orchestration`. |
| Schema impact | NONE | Goal remains aggregation/keying; no new entity or relation type proposed. |
| Canonical effect | NONE | All entity/relation identifiers remain symbolic. |

## MAT-011 sanitized revision binding

```yaml
scope_binding:
  material: MAT-011-SANITIZED
  evidence:
    - EV-012-SANITIZED
  derived_from: MAT-011
  parent: EV-012
  sanitization_record: MAT011_SANITIZATION_RECORD.yaml
  raw_material_status: [SECRET_BLOCKED, PRESERVED]
  sanitized_material_status: EVIDENCE_ARCHIVE_INTAKE_COMPLETE
```

- Raw parent: `MAT-011 / EV-012`, immutable Git object, remains preserved and `SECRET_BLOCKED`.
- Derived revision: `MAT-011-SANITIZED / EV-012-SANITIZED`, content-addressed worktree bytes with `NON_GIT_FACT`.
- Symbolic provenance only: `EV-012-SANITIZED DERIVED_FROM EV-012` plus `SANITIZED_REVISION`; no real Relation endpoint or entity ID is created.
- Claim effect: none. Both records remain supporting evidence for the EMH Self Registration topic outside the five-claim budget; the sanitized revision does not create, approve or rewrite a Claim.
- Closeout boundary: the design scope selects only the sanitized revision and preserves the raw parent. A separately authorized bounded Evidence Archive intake completed for `MAT-011-SANITIZED / EV-012-SANITIZED` as `ING-01M0KX4081MRNMKD4M93B7BZ7E`; it created no Receipt, Candidate or Canonical effect. The remaining full-pilot scope was not executed and no authorization remains active. Any future reopening requires a fresh read-only review and a new explicit user authorization; this completed package is not an executable permit.

```yaml
CLAIM_MAPPING_CLOSEOUT:
  mapping_status: COMPLETE
  technical_readiness: READY
  relation_effect: SYMBOLIC_ONLY
  authorization_request_active: false
  bounded_archive_intake:
    status: COMPLETE
    scope: MAT-011-SANITIZED / EV-012-SANITIZED ONLY
    ingestion_id: ING-01M0KX4081MRNMKD4M93B7BZ7E
  remaining_scope_execution: NOT_EXECUTED_BY_DESIGN
  candidate_created: false
  canonical_effect: NONE
  unresolved_workstream: false
```
