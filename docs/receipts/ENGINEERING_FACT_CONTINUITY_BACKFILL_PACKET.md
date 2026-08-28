# Engineering Fact Continuity Backfill Packet

```text
NON_WIRE_RECONSTRUCTION_PACKET
NOT_ENGINEERING_FACT_RECEIPT
NOT_CANONICAL_AUTHORITY
NOT_SUBMISSION_AUTHORIZATION
```

本文件是历史工程事实恢复、证据定位、合同归一和正式提交前的持久化 Review Packet。它不是新的 Machine Contract，也不授权 Backfill、Candidate action、Relation mutation 或 Canonical mutation。正式提交者必须重新读取 live `EMH_WRITE_FRONTDOOR_CONTRACT_V1 / emh_write_contract`，按当时合同生成新的 Wire Receipt；未来 MCP transport identity 固定为 `actor=WEB_CHATGPT`、`actor_role=ORCHESTRATOR`，下文 `historical_actor` 仅描述历史执行语义。

## Snapshot 与证据边界

```yaml
goal_id: GOAL-EMH-ENGINEERING-FACT-CONTINUITY-1
task_id: MAIN-LARGE-GOAL-UNIFIED-REPAIR-CLOSEOUT
review_baseline:
  comprehensive_review_receipt: EFR-7C579C8F164DB09CC5443A3695C21CEB
  disposition_clarification_receipt: EFR-AF955402E83ABA6A120B84E03CCF887E
  canonical_sequence: 172
  canonical_revision: journal:6bb12d3b960b748283ff54689d6d90b37e3f9769fbc25c62916b0c41f76bed33
candidate_snapshot:
  store: console/run/candidates.jsonl
  current_ready_for_review: 22
  snapshot_drift: false
formal_actions_performed:
  emh_write: 0
  candidate_mutation: 0
  canonical_write: 0
  relation_mutation: 0
  runtime_write: 0
```

Evidence locator 只定位事实，不自动授予 authority。Git commit 只作为 historical evidence/source revision；未来 `git.after.head` 仍是 submission-time HEAD guard。Review-only 历史是否使用 `git.before=null`、`git.after=null` 必须由 live contract 决定。

### Fail-closed 固定项

```yaml
commit_9e3e54f:
  ownership: UNKNOWN
  backfill: FORBIDDEN
  inference: FORBIDDEN
GOAL-EMH-RECORD-PIPELINE-DEGATING-1-A:
  evidence: ZERO
  status: NO_BACKFILL_ZERO_EVIDENCE
  inference: FORBIDDEN
```

## 18-row Material Manifest

`planned_receipt_type` 与 `planned_outcome` 是本 Packet 的下一步规划，不是已提交 Wire。`planned_outcome` 仅使用当前合同稳定枚举；正式提交仍须以 live contract 为准。

```yaml
materials:
  - material_id: P01
    area: PROJECTION_DECOUPLING
    historical_goal_id: GOAL-EMH-GOAL-PROJECTION-CLOSEOUT-DECOUPLING-1
    historical_task_or_stage: EXTERNAL_READ_ONLY_REVIEW
    historical_actor: DEEPSEEK
    machine_evidence:
      - "external review artifact sha256:56B646D5CAEDB8DDB0A12EF6AB50239018CA24A135F23784AB530A9440B6A92F"
      - "review_target_commit:007b77d43466124e5cc50338dcbd78a389732c47; verdict PASS; targeted 46/46; full 783/783"
      - "canonical-main/events.jsonl sequence_number:148,150,152"
    planned_receipt_type: READ_ONLY_REVIEW
    planned_outcome: PASS
    observation_requirement: "recommended; bind review to git:007b77d; do not derive observed_at from commit time"
    goal_node_handling: "OMIT unless live structured Receipt evidence proves an existing node binding; no inferred parentage"
    historical_git_evidence: "commit 007b77d; tree bd6e5f9136cfb9b4fa5ee17c67bd687ab161bba0"
    disposition: SUBMIT_AFTER_NORMALIZATION
    causal_predecessors: ["Canonical seq 148 construction", "Canonical seq 150 investigation", "Canonical seq 152 verification", "Git commit 007b77d"]
    evidence_gap: "Artifact is external to the repository; preserve its digest and verify exact bytes before formal submission"
    submission_note: "Record the historical independent review only; actor identity remains historical source semantics"

  - material_id: P02
    area: PROJECTION_DECOUPLING
    historical_goal_id: GOAL-EMH-GOAL-PROJECTION-CLOSEOUT-DECOUPLING-1
    historical_task_or_stage: POST_COMMIT_RUNTIME_READBACK
    historical_actor: CODEX
    machine_evidence:
      - "git commit 007b77d"
      - "console/run/mcp-gateway.log:3186-3195; pid 35116 start 2026-08-27T15:19:09.329+08:00 and subsequent calls"
      - "fresh readback: FIX-A CLOSED/PASS/FIX; structure_errors=[]; evidence_gaps=[]"
    planned_receipt_type: RUNTIME_ACCEPTANCE
    planned_outcome: PASS
    observation_requirement: {observed_at: "2026-08-27T15:19:09.329+08:00", target: "EMH-MCP-Gateway pid 35116", target_revision: "git:007b77d43466124e5cc50338dcbd78a389732c47"}
    goal_node_handling: "OMIT; this readback does not create parentage"
    historical_git_evidence: "commit 007b77d is source revision only"
    disposition: SUBMIT_AFTER_NORMALIZATION
    causal_predecessors: ["P01 is not required to have occurred first", "Git commit 007b77d", "runtime activation"]
    evidence_gap: null
    submission_note: "Do not reuse commit 007b77d as future git.after.head"

  - material_id: P03
    area: PROJECTION_DECOUPLING
    historical_goal_id: GOAL-EMH-GOAL-PROJECTION-CLOSEOUT-DECOUPLING-1
    historical_task_or_stage: GOAL_CLOSEOUT
    historical_actor: WEB_CHATGPT_ORCHESTRATION
    machine_evidence:
      - "Canonical seq 160 records missing final GOAL_CLOSEOUT and stale pre-commit blocker"
      - "EFR-AF955402E83ABA6A120B84E03CCF887E distinguishes causal deferment from non-occurrence"
    planned_receipt_type: GOAL_CLOSEOUT
    planned_outcome: PASS
    observation_requirement: "not mandatory for ordinary GOAL_CLOSEOUT; live contract controls"
    goal_node_handling: "Preserve existing structured Goal identity; do not add or infer parent/root edges"
    historical_git_evidence: "commit 007b77d proves closeout precondition only"
    disposition: DEFER_UNTIL_PREDECESSOR_RECORDED
    causal_predecessors: [P01, P02]
    evidence_gap: "P01 and P02 are not yet formal durable records"
    submission_note: "No causal bypass; append-only correction must not rewrite seq 148 blocker"

  - material_id: S01
    area: SEMANTIC_PIPELINE_HARDENING
    historical_goal_id: GOAL-EMH-SEMANTIC-PIPELINE-HARDENING-1
    historical_task_or_stage: CONSTRUCTION
    historical_actor: CODEX
    machine_evidence:
      - "commit 26950c9b6bc3b509fa3d5fc74edf845974e089cf; 9 files; 959 insertions; 35 deletions"
      - "structured semantic acceptance later observed against the content-equivalent runtime tree"
    planned_receipt_type: CONSTRUCTION
    planned_outcome: PASS
    observation_requirement: "not mandatory for ordinary CONSTRUCTION"
    goal_node_handling: "OMIT; Canonical seq 160 states parentage is NOT_RECORDED"
    historical_git_evidence: "commit 26950c9; tree 4f282354286397b3c3f1927536f217faa03a15ec"
    disposition: SUBMIT_AFTER_NORMALIZATION
    causal_predecessors: []
    evidence_gap: null
    submission_note: "Keep historical Git evidence out of future submission-time Git guard"

  - material_id: S02
    area: SEMANTIC_PIPELINE_HARDENING
    historical_goal_id: GOAL-EMH-SEMANTIC-PIPELINE-HARDENING-1
    historical_task_or_stage: INDEPENDENT_REVIEW
    historical_actor: DEEPSEEK
    machine_evidence:
      - "Canonical seq 170 comprehensive review confirms the exact historical review body is unavailable"
    planned_receipt_type: READ_ONLY_REVIEW
    planned_outcome: EVIDENCE_GAP
    observation_requirement: "recommended only if a target-bound review source is recovered; no timestamp assigned"
    goal_node_handling: "OMIT; no inferred parentage"
    historical_git_evidence: "review target would be the semantic pipeline tree/commit, but exact review bytes are missing"
    disposition: EVIDENCE_GAP_KEEP_OR_MERGE
    causal_predecessors: [S01]
    evidence_gap: "EXACT_REVIEW_BODY_MISSING"
    submission_note: "Do not manufacture a review body; merge only machine-verifiable facts if live review permits"

  - material_id: S03
    area: SEMANTIC_PIPELINE_HARDENING
    historical_goal_id: GOAL-EMH-SEMANTIC-PIPELINE-HARDENING-1
    historical_task_or_stage: RUNTIME_ACTIVATION
    historical_actor: CODEX
    machine_evidence:
      - "console/run/mcp-gateway.log:3671-3672; pid 27120 start 2026-08-28T00:28:38.426+08:00"
      - "content later committed as tree 4f282354286397b3c3f1927536f217faa03a15ec"
    planned_receipt_type: RUNTIME_ACCEPTANCE
    planned_outcome: PASS
    observation_requirement: {observed_at: "2026-08-28T00:28:38.426+08:00", target: "EMH-MCP-Gateway pid 27120", target_revision: "git-tree:4f282354286397b3c3f1927536f217faa03a15ec; commit 26950c9 did not yet exist at observed_at"}
    goal_node_handling: "OMIT; no inferred parentage"
    historical_git_evidence: "commit 26950c9 is later content identity, not occurrence time and not future git.after.head"
    disposition: SUBMIT_AFTER_NORMALIZATION
    causal_predecessors: [S01]
    evidence_gap: null
    submission_note: "State reviewed dirty-tree activation truthfully; S02 review-body gap does not erase the independently machine-observed runtime fact"

  - material_id: S04
    area: SEMANTIC_PIPELINE_HARDENING
    historical_goal_id: GOAL-EMH-SEMANTIC-PIPELINE-HARDENING-1
    historical_task_or_stage: EXTERNAL_VERIFICATION
    historical_actor: WEB_CHATGPT
    machine_evidence:
      - "console/run/mcp-gateway.log:3673-3694; first post-activation tool traffic begins 2026-08-28T00:29:35.371+08:00"
      - "live surface exposed structured receipt profiles and structured INCIDENT/HISTORY acceptance"
    planned_receipt_type: VERIFICATION
    planned_outcome: PASS
    observation_requirement: {observed_at: "2026-08-28T00:29:35.371+08:00", target: "EMH-MCP-Gateway pid 27120", target_revision: "git-tree:4f282354286397b3c3f1927536f217faa03a15ec"}
    goal_node_handling: "OMIT; verification is not structural authority"
    historical_git_evidence: "commit 26950c9 is historical content locator only"
    disposition: SUBMIT_AFTER_NORMALIZATION
    causal_predecessors: [S03]
    evidence_gap: null
    submission_note: "Gateway traffic timestamp is machine observation time"

  - material_id: S05
    area: SEMANTIC_PIPELINE_HARDENING
    historical_goal_id: GOAL-EMH-SEMANTIC-PIPELINE-HARDENING-1
    historical_task_or_stage: GOAL_CLOSEOUT
    historical_actor: NONE
    machine_evidence:
      - "Canonical seq 160 and seq 170: historical GOAL_CLOSEOUT did not occur"
    planned_receipt_type: NONE
    planned_outcome: NO_CHANGE
    observation_requirement: "not applicable; no historical event"
    goal_node_handling: "NONE"
    historical_git_evidence: "commit 26950c9 does not prove Goal closeout"
    disposition: HISTORICALLY_DID_NOT_OCCUR_NO_BACKFILL
    causal_predecessors: []
    evidence_gap: null
    submission_note: "Do not invent phase completeness"

  - material_id: O01
    area: OBSERVATION_BINDING_LITE
    historical_goal_id: GOAL-EMH-OBSERVATION-BINDING-LITE-1-B
    historical_task_or_stage: CONSTRUCTION_AND_REVIEW
    historical_actor: CODEX_AND_DEEPSEEK
    machine_evidence:
      - "commit 4d30e25 content: 8 files; 659 insertions; 32 deletions"
      - "source last edit 2026-08-28T02:25:29+08:00 on write_loop.py and test_receipt_gateway.py"
      - "reviewed patch scope and regression evidence preserved by comprehensive review seq 170"
    planned_receipt_type: CONSTRUCTION
    planned_outcome: PASS
    observation_requirement: "not mandatory for CONSTRUCTION; source edit time is evidence, not Receipt observed_at unless live contract requires it"
    goal_node_handling: "OMIT; Canonical seq 160 says parentage NOT_RECORDED"
    historical_git_evidence: "commit 4d30e25; tree 39130d8313e1bbb5e06545e3a12f9ce8ae73d7bc"
    disposition: SUBMIT_AFTER_NORMALIZATION
    causal_predecessors: []
    evidence_gap: null
    submission_note: "Preserve construction and review as source semantics; do not invent a separate review body"

  - material_id: O02
    area: OBSERVATION_BINDING_LITE
    historical_goal_id: GOAL-EMH-OBSERVATION-BINDING-LITE-1-B
    historical_task_or_stage: RETRY_DEAD_BRANCH_AND_FIX_A
    historical_actor: CODEX
    machine_evidence:
      - "reachable retry defect: missing load_receipt import"
      - "focused retry test 1 passed; related suite 110 passed, 1 warning"
      - "fix content is included in commit 4d30e25"
    planned_receipt_type: FIX
    planned_outcome: PASS
    observation_requirement: "not mandatory for ordinary FIX"
    goal_node_handling: "OMIT; FIX label is not parentage evidence"
    historical_git_evidence: "commit 4d30e25 contains FIX-A"
    disposition: SUBMIT_AFTER_NORMALIZATION
    causal_predecessors: [O01]
    evidence_gap: null
    submission_note: "Record the reachable retry repair, not the dead branch as runtime success"

  - material_id: O03
    area: OBSERVATION_BINDING_LITE
    historical_goal_id: GOAL-EMH-OBSERVATION-BINDING-LITE-1-B
    historical_task_or_stage: MICRO_REVIEW
    historical_actor: DEEPSEEK
    machine_evidence:
      - "Canonical seq 170 identifies review normalization but no exact micro-review body is persisted"
    planned_receipt_type: READ_ONLY_REVIEW
    planned_outcome: EVIDENCE_GAP
    observation_requirement: "recommended only if exact target-bound source is recovered; no timestamp assigned"
    goal_node_handling: "OMIT; no inferred parentage"
    historical_git_evidence: "reviewed tree later committed as 4d30e25, but commit time is not observation time"
    disposition: EVIDENCE_GAP_KEEP_OR_MERGE
    causal_predecessors: [O02]
    evidence_gap: "EXACT_MICRO_REVIEW_BODY_MISSING"
    submission_note: "Do not fabricate micro-review prose"

  - material_id: O04
    area: OBSERVATION_BINDING_LITE
    historical_goal_id: GOAL-EMH-OBSERVATION-BINDING-LITE-1-B
    historical_task_or_stage: RUNTIME_ACTIVATION
    historical_actor: CODEX
    machine_evidence:
      - "console/run/mcp-gateway.log:3774-3775; pid 37036 start 2026-08-28T02:37:41.187+08:00"
      - "source last edit 02:25:29 precedes runtime activation"
      - "runtime content later committed as tree 39130d8313e1bbb5e06545e3a12f9ce8ae73d7bc"
    planned_receipt_type: RUNTIME_ACCEPTANCE
    planned_outcome: PASS
    observation_requirement: {observed_at: "2026-08-28T02:37:41.187+08:00", target: "EMH-MCP-Gateway pid 37036", target_revision: "git-tree:39130d8313e1bbb5e06545e3a12f9ce8ae73d7bc; commit 4d30e25 did not yet exist at observed_at"}
    goal_node_handling: "OMIT; no inferred parentage"
    historical_git_evidence: "commit 4d30e25 is content-equivalence evidence only"
    disposition: SUBMIT_AFTER_NORMALIZATION
    causal_predecessors: [O01, O02]
    evidence_gap: null
    submission_note: "Required order: source edit -> activation on reviewed dirty tree -> later commit; O03 may remain a review-body gap without erasing O04"

  - material_id: O05
    area: OBSERVATION_BINDING_LITE
    historical_goal_id: GOAL-EMH-OBSERVATION-BINDING-LITE-1-B
    historical_task_or_stage: EXTERNAL_VERIFICATION_GIT_CLOSEOUT_READBACK
    historical_actor: CODEX_AND_WEB_CHATGPT
    machine_evidence:
      - "commit 4d30e25 created 2026-08-28T02:43:21+08:00"
      - "console/run/mcp-gateway.log:3794-3807; post-commit traffic begins 2026-08-28T02:44:16.315+08:00"
      - "post-closeout tracked/staged clean; four inherited untracked preserved; no push"
    planned_receipt_type: VERIFICATION
    planned_outcome: PASS
    observation_requirement: {observed_at: "2026-08-28T02:44:16.315+08:00", target: "EMH-MCP-Gateway pid 37036", target_revision: "git:4d30e25fe56d9c7f7c2862d5f3d666d46c39c190"}
    goal_node_handling: "OMIT; verification/readback is not structural authority"
    historical_git_evidence: "commit 4d30e25; post-commit readback follows commit"
    disposition: SUBMIT_AFTER_NORMALIZATION
    causal_predecessors: [O04, "Git commit 4d30e25"]
    evidence_gap: null
    submission_note: "Do not state that all external verification completed before Git closeout; traffic spans the commit boundary"

  - material_id: C01
    area: CONNECTOR_RECOVERY
    historical_goal_id: GOAL-EMH-CONNECTOR-CAPABILITY-DRIFT-RECOVERY-1
    historical_task_or_stage: STAGE_1_7_OF_11_DISCOVERY
    historical_actor: WEB_CHATGPT
    machine_evidence:
      - "canonical-main/events.jsonl sequence_number:154"
      - "Receipt EFR-FD35CC97EDD9469FD9584E2F7A32C0C0"
    planned_receipt_type: NONE
    planned_outcome: NO_CHANGE
    observation_requirement: "historical Canonical record predates current binding requirement; do not rewrite"
    goal_node_handling: "NOT_RECORDED in existing Canonical; no resubmit and no retroactive rewrite"
    historical_git_evidence: null
    disposition: ALREADY_CANONICAL_NO_RESUBMIT
    causal_predecessors: []
    evidence_gap: "goal_node is NOT_RECORDED, preserved as historical truth"
    submission_note: "Stage 1 must not be submitted again"

  - material_id: C02
    area: CONNECTOR_RECOVERY
    historical_goal_id: GOAL-EMH-CONNECTOR-CAPABILITY-DRIFT-RECOVERY-1
    historical_task_or_stage: STAGE_2_SERVER_DISCOVER_400_DIAGNOSTIC
    historical_actor: CODEX_AND_WEB_CHATGPT
    machine_evidence:
      - "console/run/mcp-gateway.log:3221-3315; server/discover validation failure at 2026-08-27T18:48:28.191+08:00"
      - "standard MCP fallback later succeeded; 400 alone did not prove a protocol defect"
    planned_receipt_type: INCIDENT_HISTORY
    planned_outcome: PARTIAL
    observation_requirement: {observed_at: "2026-08-27T18:48:28.191+08:00", target: "Connector-to-EMH Gateway discovery request", target_revision: null}
    goal_node_handling: "OMIT; root is handled once by STRUCTURAL_RECONCILIATION_PLAN"
    historical_git_evidence: null
    disposition: SUBMIT_AFTER_NORMALIZATION
    causal_predecessors: [C01]
    evidence_gap: "root cause remained unknown at Stage 2"
    submission_note: "Do not back-propagate later recovery as Stage 2 root cause"

  - material_id: C03
    area: CONNECTOR_RECOVERY
    historical_goal_id: GOAL-EMH-CONNECTOR-CAPABILITY-DRIFT-RECOVERY-1
    historical_task_or_stage: STAGE_3_PKTMON
    historical_actor: CODEX
    machine_evidence:
      - "PktMon ran once, stopped, filters removed, EventsLost=0"
      - "capture contained no HTTP payload; external capture locator is not durable in this repository"
    planned_receipt_type: INCIDENT_HISTORY
    planned_outcome: EVIDENCE_GAP
    observation_requirement: "required; exact durable observed_at/target binding is unresolved, so no value is assigned"
    goal_node_handling: "OMIT; root is handled once by STRUCTURAL_RECONCILIATION_PLAN"
    historical_git_evidence: null
    disposition: EVIDENCE_GAP_KEEP_OR_MERGE
    causal_predecessors: [C02]
    evidence_gap: "PKTMON_HTTP_PAYLOAD_NOT_CAPTURED_AND_DURABLE_CAPTURE_LOCATOR_MISSING"
    submission_note: "Preserve the evidence gap; do not infer packet contents"

  - material_id: C04
    area: CONNECTOR_RECOVERY
    historical_goal_id: GOAL-EMH-CONNECTOR-CAPABILITY-DRIFT-RECOVERY-1
    historical_task_or_stage: STAGE_4_7_TO_11_RESTORATION
    historical_actor: WEB_CHATGPT
    machine_evidence:
      - "console/run/mcp-gateway.log:3316-3322; standard discovery/ListTools traffic through 2026-08-27T18:52:16.185+08:00"
      - "controlled Connector refresh exposed all 11 tools; no repository/runtime/tunnel permission change"
    planned_receipt_type: VERIFICATION
    planned_outcome: PASS
    observation_requirement: {observed_at: "2026-08-27T18:52:16.185+08:00", target: "refreshed ChatGPT Connector session", target_revision: null}
    goal_node_handling: "OMIT; root is handled once by STRUCTURAL_RECONCILIATION_PLAN"
    historical_git_evidence: null
    disposition: SUBMIT_AFTER_NORMALIZATION
    causal_predecessors: [C02]
    evidence_gap: "restoration observed; root cause still unknown"
    submission_note: "Record restoration only, not a claimed root cause; C03 remains a separate historical evidence gap"

  - material_id: C05
    area: CONNECTOR_RECOVERY
    historical_goal_id: GOAL-EMH-CONNECTOR-CAPABILITY-DRIFT-RECOVERY-1
    historical_task_or_stage: STAGE_5_FRESH_CHAT_11_TOOL_ACCEPTANCE
    historical_actor: WEB_CHATGPT
    machine_evidence:
      - "console/run/mcp-gateway.log:3357-3360; fresh ListTools request at 2026-08-27T19:44:57.205+08:00"
      - "fresh-chat inventory contained the expected 11-tool surface"
    planned_receipt_type: VERIFICATION
    planned_outcome: PASS
    observation_requirement: {observed_at: "2026-08-27T19:44:57.205+08:00", target: "fresh ChatGPT Connector chat", target_revision: null}
    goal_node_handling: "OMIT; root is handled once by STRUCTURAL_RECONCILIATION_PLAN"
    historical_git_evidence: null
    disposition: SUBMIT_AFTER_NORMALIZATION
    causal_predecessors: [C04]
    evidence_gap: null
    submission_note: "Proves fresh-chat 11-tool acceptance only; no Receipt/Candidate/Canonical success implied"
```

### Derived disposition counts

以下数字由上面 18 行逐行反算：

```yaml
SUBMIT_AFTER_NORMALIZATION: 12
EVIDENCE_GAP_KEEP_OR_MERGE: 3
ALREADY_CANONICAL_NO_RESUBMIT: 1
HISTORICALLY_DID_NOT_OCCUR_NO_BACKFILL: 1
DEFER_UNTIL_PREDECESSOR_RECORDED: 1
TOTAL: 18
```

## Connector Structural Reconciliation Plan

该结构计划不属于 18 条 Material，也不授权提交：

```yaml
STRUCTURAL_RECONCILIATION_PLAN:
  root_goal_id: GOAL-EMH-CONNECTOR-CAPABILITY-DRIFT-RECOVERY-1
  root_expression: ONCE_ONLY
  stage_1_goal_node: NOT_RECORDED
  stage_2_to_5_goal_node: OMIT
  inferred_parentage: FORBIDDEN
  future_action: "ChatGPT reads live contract and separately decides whether one GOAL_TREE_RECONCILIATION is valid"
```

## Pending Candidate Disposition Plan

Snapshot source is the current operational store. `canonical_representation` is a locator/comparison result, not a mutation instruction. `user_ruling_required=false` never grants automatic mutation; every later Candidate action still needs separate authorization.

| candidate_id | current_status | claim_summary | evidence_locator | canonical_representation | proposed_disposition | user_ruling_required | reason |
|---|---|---|---|---|---|---:|---|
| CAND-01M009MK1HSBZHQ5R5W4803EJP | READY_FOR_REVIEW | Quant P2 final E2E handoff has conflicting attributed sources and 66 omitted alternatives | `console/run/candidates.jsonl:8`; evidence `sha256:25f6c114...8478ad` | NONE_SAFE_TO_ASSERT | KEEP_PENDING_EVIDENCE_GAP | false | Conflicting source attribution prevents a safe factual ruling |
| CAND-01M0YV6VHZK50XCTXANW0EW99S | READY_FOR_REVIEW | First real usage loop friction 001-003 fact-record draft | `console/run/candidates.jsonl:15`; evidence `sha256:0d03771d...c08ec7` | Canonical seq 107 / EFR-0470D37EBE4BA5D1550B04E32B670705 | REPRESENTED_BY_NEWER_CANONICAL | false | Newer GoalTree reconciliation records the same friction set and pending-review state |
| CAND-01M0YYRG5EPJP6M9MA4EZNGH73 | READY_FOR_REVIEW | Project ID Discovery closeout | `console/run/candidates.jsonl:16`; evidence `sha256:0f48d090...fefd9` | Canonical seq 83 / EFR-B0F1C31AAA3B5B11E73D28E2ABED4ED3 | REPRESENTED_BY_NEWER_CANONICAL | false | Reconciliation records CLOSED_PASS_DIRECT_CANDIDATE |
| CAND-01M0Z1T34PENE0AHRBSSWZV4VW | READY_FOR_REVIEW | Early EMH semi-automatic operating-design ruling | `console/run/candidates.jsonl:17`; evidence `sha256:9d34bfcb...29bd7` | Canonical seq 156 and 164 / EFR-70B4... and EFR-C80B... | PROPOSE_HUMAN_REJECT_DUPLICATE | true | Later Canonical policy receipts supersede the operating-design summary; destructive cleanup remains forbidden |
| CAND-01M0Z2BB2NVXM5DMFAJQGF5VQ0 | READY_FOR_REVIEW | Natural-language confirmation 1-A contract audit | `console/run/candidates.jsonl:18`; evidence `sha256:071706a1...0c15b` | Canonical seq 87 / EFR-4BEE29F9F266798CD3A2AC4E937F36D3 | REPRESENTED_BY_NEWER_CANONICAL | false | Same audit verdict is structurally reconciled |
| CAND-01M0Z2SX1Z9XPDP95EMA97P6TT | READY_FOR_REVIEW | Natural-language confirmation 1-B trust-origin stop | `console/run/candidates.jsonl:19`; evidence `sha256:c17e42ab...f890` | Canonical seq 89 / EFR-FB7048D5F64496B1F69D8470138439B1 | REPRESENTED_BY_NEWER_CANONICAL | false | Same TRUST_ORIGIN_GAP and continuation are reconciled |
| CAND-01M0Z4S2821JFAW73QSKZNJ3CY | READY_FOR_REVIEW | Host-attested user-ruling capability audit | `console/run/candidates.jsonl:20`; evidence `sha256:cdfe0d91...063b` | Canonical seq 91 / EFR-DA3B101442C4E93E174B15E9F26D8465 | REPRESENTED_BY_NEWER_CANONICAL | false | Same BLOCKED_EXTERNAL state is reconciled |
| CAND-01M0Z58P46X4Y380VPYJ1E3BEQ | READY_FOR_REVIEW | Goal Family architecture audit with two evidence gaps | `console/run/candidates.jsonl:21`; evidence `sha256:93be3b68...4679` | Canonical seq 95 / EFR-A0BD1B7A46BC787A104B0CCE432B00ED | REPRESENTED_BY_NEWER_CANONICAL | false | Reconciliation preserves the two gaps rather than erasing them |
| CAND-01M0Z5VYX76NCM4FCNY6X003XD | READY_FOR_REVIEW | Goal Family evidence closeout | `console/run/candidates.jsonl:22`; evidence `sha256:dec44e33...96bc` | Canonical seq 97 / EFR-77ED87EE46506514BE068F4960A31560 | REPRESENTED_BY_NEWER_CANONICAL | false | Canonical reconciliation records both gaps closed and construction readiness |
| CAND-01M0Z8JFMRK15XX20354MN7JAV | READY_FOR_REVIEW | Goal Family 1-B construction awaiting independent review | `console/run/candidates.jsonl:23`; evidence `sha256:7d542d0b...545e` | Canonical seq 99 and 101 / EFR-3E77... and EFR-33ED... | REPRESENTED_BY_NEWER_CANONICAL | false | Construction and independent PASS review are durably represented |
| CAND-01M0ZA2GSXY43DWT3R0A59129M | READY_FOR_REVIEW | Goal Family milestone and Batch 1 reconciliation | `console/run/candidates.jsonl:35`; evidence `sha256:de9697a2...b461` | Canonical seq 93-103 / EFR-2A4C... through EFR-CF8D... | REPRESENTED_BY_NEWER_CANONICAL | false | Root, children, review and Batch 1 construction are represented by the later Receipt chain |
| CAND-01M0ZA8GZV8T4WNBZC52EGXFAQ | READY_FOR_REVIEW | Batch 1 exact Git closeout at 1a71a73 | `console/run/candidates.jsonl:36`; evidence `sha256:161b73a6...1805` | Canonical seq 103 / EFR-CF8DCD4A8C28C4F7D8A3482739B8651B | REPRESENTED_BY_NEWER_CANONICAL | false | Batch 1 construction receipt records the bounded reconciliation package; Git remains evidence |
| CAND-01M0ZBHQSF2V8XAFBNBZSRV38E | READY_FOR_REVIEW | Batch 2 reconciliation WARN with conservative independent roots | `console/run/candidates.jsonl:41`; evidence `sha256:0ab03d33...5a57` | Canonical seq 105,107,109,111 / EFR-C919..., EFR-0470..., EFR-784B..., EFR-E381... | REPRESENTED_BY_NEWER_CANONICAL | false | Four append-only reconciliation receipts represent the Batch 2 outcome |
| CAND-01M0ZBSJV3WMBSPS4VAPBC90RT | READY_FOR_REVIEW | Batch 2 exact Git closeout at c66dad3 | `console/run/candidates.jsonl:42`; evidence `sha256:fd630c63...6a82` | Canonical seq 105-113 / Batch 2 reconciliations plus EFR-E7F0... | REPRESENTED_BY_NEWER_CANONICAL | false | Later Canonical chain records Batch 2 and the Goal Family closeout; Git commit is historical evidence |
| CAND-01M0ZC1TA10PY5Y65XK385HV37 | READY_FOR_REVIEW | Dirty-worktree live activation preflight stopped with unresolved import-impact boundary | `console/run/candidates.jsonl:43`; evidence `sha256:c217b283...ab67` | NO_COMPLETE_CANONICAL_EQUIVALENT | KEEP_PENDING_EVIDENCE_GAP | false | The stop was safe, but the claimed runtime import impact was intentionally not fully resolved in this Candidate |
| CAND-01M0ZCSD85ZN0E6J760EH5CHSX | READY_FOR_REVIEW | Isolated activation preflight proved code-root/data-root separation | `console/run/candidates.jsonl:44`; evidence `sha256:15e75915...0878` | RELATED_CANONICAL_EXISTS_BUT_SAGA_DISPOSITION_UNRESOLVED | ACTIVATION_SAGA_REQUIRES_USER_RULING | true | Machine evidence is complete; user must choose approve-as-history or reject-as-archived/superseded |
| CAND-01M0ZD5MYCWR8G4FPKDKC9ZJCB | READY_FOR_REVIEW | Isolated activation stopped on Git-blob versus SHA-256 task-card mismatch | `console/run/candidates.jsonl:45`; evidence `sha256:badd18c9...6a74` | RELATED_CANONICAL_EXISTS_BUT_SAGA_DISPOSITION_UNRESOLVED | ACTIVATION_SAGA_REQUIRES_USER_RULING | true | Complete stop evidence is historically useful but may be archived as superseded by FIX-A |
| CAND-01M0ZDRS2NSABDXXH59Y1QRC6T | READY_FOR_REVIEW | Isolated live activation FIX-A PASS on pid 23724 | `console/run/candidates.jsonl:46`; evidence `sha256:019cb8b4...6bc6` | RELATED_CANONICAL_EXISTS_BUT_SAGA_DISPOSITION_UNRESOLVED | ACTIVATION_SAGA_REQUIRES_USER_RULING | true | User must decide whether to retain the activation saga as history or archive it as superseded |
| CAND-01M0ZE1HTBZC0Y6P64ZTYH0PFW | READY_FOR_REVIEW | Decision to pause approval-deadlock redesign and seek multi-model review | `console/run/candidates.jsonl:47`; evidence `sha256:ab417e91...066c` | NONE; historical decision chain remains pending | PROPOSE_HUMAN_APPROVE | true | Durable route decision explains why local redesign paused |
| CAND-01M0ZFCYYZ8VCSB502PG0FXJZ3 | READY_FOR_REVIEW | AI Joint Review consensus for bounded grant/policy scope | `console/run/candidates.jsonl:48`; evidence `sha256:415e14ee...333` | NONE; historical decision chain remains pending | PROPOSE_HUMAN_APPROVE | true | Durable design decision informs later de-gating work |
| CAND-01M0ZFJKYRK74WW6WCFA7YHCZB | READY_FOR_REVIEW | Product-direction correction: memory ledger, not transaction approval system | `console/run/candidates.jsonl:49`; evidence `sha256:92062129...cf1` | NONE; historical decision chain remains pending | PROPOSE_HUMAN_APPROVE | true | First-principles product correction is materially important history |
| CAND-01M0ZFTZ36HAPDB8WQTQP3XZFD | READY_FOR_REVIEW | Governance correction against recurring over-gating | `console/run/candidates.jsonl:50`; evidence `sha256:2db5fbdd...e48` | NONE; historical decision chain remains pending | PROPOSE_HUMAN_APPROVE | true | Durable governance decision explains the permissive routine-recording direction |

### Derived Candidate counts

```yaml
represented_by_newer_canonical: 12
propose_human_approve: 4
propose_human_reject_duplicate: 1
activation_saga_requires_user_ruling: 3
keep_pending_evidence_gap: 2
total: 22
review_snapshot_total: 22
current_store_total: 22
snapshot_drift: false
mutations_performed: 0
```

## Packet self-check

```yaml
MATERIAL_TOTAL: 18
MATERIAL_IDS_UNIQUE: true
EACH_MATERIAL_EXACTLY_ONE_DISPOSITION: true
PSEUDO_OUTCOME_IN_WIRE_PLAN: 0
OBSERVED_AT_FROM_COMMIT_TIME: 0
FABRICATED_REVIEW_BODY: 0
INFERRED_PARENTAGE: 0
DUPLICATE_CONNECTOR_ROOT: 0
CONNECTOR_STAGE1_RESUBMIT: false
SEMANTIC_FAKE_GOAL_CLOSEOUT: false
PROJECTION_CLOSEOUT_CAUSAL_BYPASS: false
CANDIDATE_MUTATION: 0
EMH_WRITE: 0
CANONICAL_WRITE: 0
RUNTIME_WRITE: 0
```

停止边界：本 Packet 完成后只交回用户 + ChatGPT 审阅；不继续正式 Backfill、Candidate approve/reject/revise/attach_evidence/prepare/ingest、Goal closeout、Engineering Map refresh 或其他写动作。
