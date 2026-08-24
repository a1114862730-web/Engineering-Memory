# EMH History Migration Pilot — Evidence Inventory

状态：`INVENTORY_COMPLETE / HASH_VERIFIED / BOUNDED_ARCHIVE_COMPLETE / REMAINDER_NOT_EXECUTED_BY_DESIGN / NO_CANONICAL_EFFECT`

本清单只登记第一次试点所需的有界来源。Git 来源的 SHA-256 以解析后的 Git object bytes 为基准，不能用 checkout file bytes 代替；Worktree 来源以 capture 时 current bytes 为基准并声明 `NON_GIT_FACT`。当前 material scope 为 `MAT-002`～`MAT-010`、`MAT-011-SANITIZED`、`MAT-012`～`MAT-016`，对应 evidence scope 为 `EV-001`～`EV-011`、`EV-012-SANITIZED`、`EV-013`～`EV-015`；`MAT-001` 与 `EV-016` 保持排除，raw `MAT-011 / EV-012` 保持 `SECRET_BLOCKED / PRESERVED` 并从 Evidence Intake 排除。所有 `repo-worktree://` 来源已在 `MIGRATION_MANIFEST.yaml` 以 `content-ref:sha256:<digest>`、`hash_basis: WORKTREE_BYTES`、captured time、revision/source revision 和 locator 绑定当前内容快照；路径相同但 digest 改变时必须追加新 material revision，不得覆盖旧 identity。

Stage-4 closeout 追加两项事实：`MAT-003/EV-002` 与 `MAT-008/EV-009` 的 capture-time worktree bytes 已由 Stage-3 commit `e4d0ee121b398ab7dacf9145b533baaef905083d` 原样归档，本轮文档后继版本不覆盖这些旧 identity；`MAT-011-SANITIZED / EV-012-SANITIZED` 已在独立用户授权下完成单材料 Evidence Archive intake，archive locator 为 `canonical-main/ingestion/ingestion/envelopes/ING-01M0KX4081MRNMKD4M93B7BZ7E.json`。其余 full-pilot scope 未执行。

Preflight 与 EXPORT-1-A 任务卡都只授权各自的文档设计，不属于本试点 Claim Evidence。它们没有 sanitized exact-bytes `CHAT_RECORD`，因此不进入 material scope 或 Claim mapping；任何未来 Conversation material 必须先执行 `Chat Window → Sanitized Export → CHAT_RECORD → Evidence`。

### Mechanical locator and evidence-role registry

`evidence_role` 只允许 `historical_revision_evidence`、`current_state_evidence`、`decision_rationale_evidence`。历史 revision 若未同时显式列出 `current_state_evidence`，不得据此声称当前状态。`source_type` 只描述来源；Git exact object 来源统一为 `GIT_OBJECT`，不得用 `GIT_HISTORICAL_OBJECT` 表示历史用途。每个 `locator` 的 `path/start_line/end_line` 是机械定位主键；`evidence_extent` 说明这些行是完整 source 还是证据窗口。`WINDOW` 不改变完整 source bytes 的 `immutable_hash`。表中的 `#L...` 或 Markdown anchor 只用于人类阅读。

```yaml
evidence_bindings:
  EV-001:
    evidence_role: [historical_revision_evidence, decision_rationale_evidence]
    evidence_extent: WINDOW
    locator:
      - {path: "git-object://42a0cc3a689d050de1ffa9ac9526cedb6d10f556/docs/GOAL_EMH_11_CHATGPT_ORCHESTRATOR_GATEWAY_REPORT.md", start_line: 68, end_line: 112}
      - {path: "git-object://42a0cc3a689d050de1ffa9ac9526cedb6d10f556/docs/GOAL_EMH_11_CHATGPT_ORCHESTRATOR_GATEWAY_REPORT.md", start_line: 180, end_line: 246}
      - {path: "git-object://42a0cc3a689d050de1ffa9ac9526cedb6d10f556/docs/GOAL_EMH_11_CHATGPT_ORCHESTRATOR_GATEWAY_REPORT.md", start_line: 300, end_line: 386}
  EV-002:
    evidence_role: [historical_revision_evidence, decision_rationale_evidence]
    evidence_extent: WINDOW
    locator:
      - {path: "git-object://e4d0ee121b398ab7dacf9145b533baaef905083d/docs/GOAL_EMH_CHATGPT_BRAIN_CONNECTION_LANDING_1_ACCEPTANCE.md", start_line: 7, end_line: 30}
      - {path: "git-object://e4d0ee121b398ab7dacf9145b533baaef905083d/docs/GOAL_EMH_CHATGPT_BRAIN_CONNECTION_LANDING_1_ACCEPTANCE.md", start_line: 32, end_line: 147}
  EV-003:
    evidence_role: [historical_revision_evidence]
    evidence_extent: WINDOW
    locator:
      - {path: "git-object://d8e70802052949f38d9056dac678aaeacc611dfc/docs/RUNTIME_EVENT_PROTOCOL_V0_1.md", start_line: 1, end_line: 18}
  EV-004:
    evidence_role: [historical_revision_evidence]
    evidence_extent: WINDOW
    locator:
      - {path: "git-object://73f0229c6b0cb2a93adf879896934299273f109a/docs/RUNTIME_CAPTURE_BRIDGE_V0_1.md", start_line: 7, end_line: 19}
    markdown_anchor: section-1-architecture
  EV-005:
    evidence_role: [historical_revision_evidence, decision_rationale_evidence]
    evidence_extent: WINDOW
    locator:
      - {path: "git-object://fbe06fb7e75d45f725b34e86a54d04cce844d7fa/docs/RUNTIME_EVENT_PROTOCOL_V0_1.md", start_line: 1, end_line: 30}
  EV-006:
    evidence_role: [historical_revision_evidence, decision_rationale_evidence]
    evidence_extent: WINDOW
    locator:
      - {path: "git-object://fbe06fb7e75d45f725b34e86a54d04cce844d7fa/docs/RUNTIME_CAPTURE_BRIDGE_V0_1.md", start_line: 1, end_line: 24}
  EV-007:
    evidence_role: [historical_revision_evidence, decision_rationale_evidence]
    evidence_extent: WINDOW
    locator:
      - {path: "git-object://fbe06fb7e75d45f725b34e86a54d04cce844d7fa/docs/POST_HOC_MEMORY_MAINLINE_V1.md", start_line: 1, end_line: 16}
      - {path: "git-object://fbe06fb7e75d45f725b34e86a54d04cce844d7fa/docs/POST_HOC_MEMORY_MAINLINE_V1.md", start_line: 18, end_line: 55}
      - {path: "git-object://fbe06fb7e75d45f725b34e86a54d04cce844d7fa/docs/POST_HOC_MEMORY_MAINLINE_V1.md", start_line: 65, end_line: 69}
  EV-008:
    evidence_role: [decision_rationale_evidence]
    evidence_extent: WINDOW
    locator:
      - {path: "git-object://a25d2600f05bdd02a6810c9c162dd67ad5f84acb/docs/EMH_CONVERSATION_EXTRACTION_PROTOCOL_V1.md", start_line: 1, end_line: 14}
      - {path: "git-object://a25d2600f05bdd02a6810c9c162dd67ad5f84acb/docs/EMH_CONVERSATION_EXTRACTION_PROTOCOL_V1.md", start_line: 22, end_line: 42}
      - {path: "git-object://a25d2600f05bdd02a6810c9c162dd67ad5f84acb/docs/EMH_CONVERSATION_EXTRACTION_PROTOCOL_V1.md", start_line: 53, end_line: 64}
      - {path: "git-object://a25d2600f05bdd02a6810c9c162dd67ad5f84acb/docs/EMH_CONVERSATION_EXTRACTION_PROTOCOL_V1.md", start_line: 94, end_line: 114}
  EV-009:
    evidence_role: [historical_revision_evidence, decision_rationale_evidence]
    evidence_extent: WINDOW
    locator:
      - {path: "git-object://e4d0ee121b398ab7dacf9145b533baaef905083d/docs/EMH_ENGINEERING_HISTORY_MODEL_V1.md", start_line: 23, end_line: 77}
      - {path: "git-object://e4d0ee121b398ab7dacf9145b533baaef905083d/docs/EMH_ENGINEERING_HISTORY_MODEL_V1.md", start_line: 81, end_line: 97}
      - {path: "git-object://e4d0ee121b398ab7dacf9145b533baaef905083d/docs/EMH_ENGINEERING_HISTORY_MODEL_V1.md", start_line: 126, end_line: 154}
      - {path: "git-object://e4d0ee121b398ab7dacf9145b533baaef905083d/docs/EMH_ENGINEERING_HISTORY_MODEL_V1.md", start_line: 200, end_line: 249}
      - {path: "git-object://e4d0ee121b398ab7dacf9145b533baaef905083d/docs/EMH_ENGINEERING_HISTORY_MODEL_V1.md", start_line: 254, end_line: 263}
  EV-010:
    evidence_role: [decision_rationale_evidence]
    evidence_extent: WINDOW
    locator:
      - {path: "git-object://d12ab550f6e248c5bd762883b0ce0a727a763839/docs/EMH_ROUTINE_CAPTURE_PIPELINE_V1.md", start_line: 20, end_line: 64}
      - {path: "git-object://d12ab550f6e248c5bd762883b0ce0a727a763839/docs/EMH_ROUTINE_CAPTURE_PIPELINE_V1.md", start_line: 68, end_line: 144}
      - {path: "git-object://d12ab550f6e248c5bd762883b0ce0a727a763839/docs/EMH_ROUTINE_CAPTURE_PIPELINE_V1.md", start_line: 146, end_line: 246}
      - {path: "git-object://d12ab550f6e248c5bd762883b0ce0a727a763839/docs/EMH_ROUTINE_CAPTURE_PIPELINE_V1.md", start_line: 287, end_line: 399}
  EV-011:
    evidence_role: [historical_revision_evidence, decision_rationale_evidence]
    evidence_extent: FULL_DOCUMENT
    locator:
      - {path: "repo-worktree://docs/genesis-bootstrap/EVIDENCE_MAPPING.md", start_line: 1, end_line: 43}
  EV-012-SANITIZED:
    material_id: MAT-011-SANITIZED
    evidence_role: [decision_rationale_evidence]
    evidence_extent: FULL_DOCUMENT
    derived_from: MAT-011
    parent: EV-012
    sanitization_record: MAT011_SANITIZATION_RECORD.yaml
    status: EVIDENCE_ARCHIVE_INTAKE_COMPLETE
    locator:
      - {path: "repo-worktree://docs/migration-pilot/materials/MAT-011-SANITIZED.md", start_line: 1, end_line: 19}
  EV-013:
    evidence_role: [decision_rationale_evidence]
    evidence_extent: WINDOW
    locator:
      - {path: "git-object://42a0cc3a689d050de1ffa9ac9526cedb6d10f556/docs/CANONICAL_MEMORY_CONTRACT_V0_1.md", start_line: 45, end_line: 53}
      - {path: "git-object://42a0cc3a689d050de1ffa9ac9526cedb6d10f556/docs/CANONICAL_MEMORY_CONTRACT_V0_1.md", start_line: 232, end_line: 249}
      - {path: "git-object://42a0cc3a689d050de1ffa9ac9526cedb6d10f556/docs/CANONICAL_MEMORY_CONTRACT_V0_1.md", start_line: 295, end_line: 306}
      - {path: "git-object://42a0cc3a689d050de1ffa9ac9526cedb6d10f556/docs/CANONICAL_MEMORY_CONTRACT_V0_1.md", start_line: 340, end_line: 357}
  EV-014:
    evidence_role: [historical_revision_evidence, decision_rationale_evidence]
    evidence_extent: WINDOW
    locator:
      - {path: "git-object://42a0cc3a689d050de1ffa9ac9526cedb6d10f556/docs/GOAL0_TO_CANONICAL_V0_1_MAPPING.md", start_line: 100, end_line: 109}
  EV-015:
    evidence_role: [current_state_evidence, decision_rationale_evidence]
    evidence_extent: WINDOW
    locator:
      - {path: "repo-worktree://docs/EMH_BOOTSTRAP_V1.md", start_line: 1, end_line: 22}
      - {path: "repo-worktree://docs/EMH_BOOTSTRAP_V1.md", start_line: 39, end_line: 73}
      - {path: "repo-worktree://docs/EMH_BOOTSTRAP_V1.md", start_line: 75, end_line: 117}
```

## 1. Source inventory

| Evidence ID | Source time | Source type | Locator (auxiliary display) | Hash / immutable identity | State | Purpose and gap |
|---|---|---|---|---|---|---|
| `EV-001` | 2026-08-11 | `GIT_OBJECT / ENGINEERING_REPORT` | `repo://docs/GOAL_EMH_11_CHATGPT_ORCHESTRATOR_GATEWAY_REPORT.md#L68-L112,L180-L246,L300-L386` | `sha256:b01b279f5825094930a8547ead03e0936cf1fbdce589e73010fbbc42ea4a90ee` | tracked; introduced at `42a0cc3a689d050de1ffa9ac9526cedb6d10f556` | MCP Actor/Policy、local E2E、初始 ACL 问题与组件级修复；报告也明确 Gateway 并非功能受限的 read-only variant。 |
| `EV-002` | 2026-08-22 | `WORKTREE_CAPTURE / ARCHIVED_GIT_OBJECT` | `git-object://e4d0ee121b398ab7dacf9145b533baaef905083d/docs/GOAL_EMH_CHATGPT_BRAIN_CONNECTION_LANDING_1_ACCEPTANCE.md#L7-L30,L32-L147` | captured bytes `sha256:0e91bed07a945bd0de7d9d43483713cf138aaed37ccf25e4d8100aa141c6c4ab`; blob `git-sha1:7fd826241fc00e6e9775eae04623b4070bef2143` | capture-time `NON_GIT_FACT`; identical bytes later archived at `e4d0ee1`; Stage-4 successor excluded from this identity | Fresh-window read PASS；active/legacy profile 与 ACL 检查 FAIL 是原始时点事实，不证明 Stage-4 当前状态。 |
| `EV-003` | 2026-08-12 | `GIT_OBJECT` | `git-object://d8e70802052949f38d9056dac678aaeacc611dfc/docs/RUNTIME_EVENT_PROTOCOL_V0_1.md#L1-L18` | `sha256:b4997f137fbf82a8fa8ddfe16094169bbee8cd49063ede3a4a65b4eba1ac0e75`; blob `git-sha1:1bf96287bb09af1d5bcf1d168bb8d75a9b6bcddf` | included as `MAT-015`; workflow state `AUTHORIZATION_REQUESTED`, intake false | 初始 emitter → collector → Candidate 路线；不是当前路线。 |
| `EV-004` | 2026-08-13 | `GIT_OBJECT` | `git-object://73f0229c6b0cb2a93adf879896934299273f109a/docs/RUNTIME_CAPTURE_BRIDGE_V0_1.md#section-1-architecture` | `sha256:e3deb22e7ac9d558a9e2a6a1209e4817fe4ea3bf384a16ae264bfe9f4dca27a4`; blob `git-sha1:ff2029271a75fd39487b5cd1cc7ece711729e773` | included as `MAT-016`; workflow state `AUTHORIZATION_REQUESTED`, intake false | 初始 durable outbox/submitter/bridge 路线及其复杂度；不是当前路线。 |
| `EV-005` | 2026-08-14 | `GIT_OBJECT` | `repo://docs/RUNTIME_EVENT_PROTOCOL_V0_1.md#L1-L30` | `sha256:a94f9e86e764346e3795077276b69f664d039cb26e427e76a785c25d2c7580ab` | tracked at `fbe06fb7e75d45f725b34e86a54d04cce844d7fa` | 明确 `RETIRED`，列出保留的不变量与退役 surface。 |
| `EV-006` | 2026-08-14 | `GIT_OBJECT` | `repo://docs/RUNTIME_CAPTURE_BRIDGE_V0_1.md#L1-L24` | `sha256:292225d5076b7e89040f2fed2b64e0e2a0310e69009bda4a8a05c446ededd434` | tracked at `fbe06fb7e75d45f725b34e86a54d04cce844d7fa` | 明确 bridge 不再激活，保留 atomic persistence、receipt-before-delete、sanitized diagnostics 等。 |
| `EV-007` | 2026-08-14 | `GIT_OBJECT / ARCHITECTURE_DECISION` | `repo://docs/POST_HOC_MEMORY_MAINLINE_V1.md#L1-L16,L18-L55,L65-L69` | `sha256:390e3ecdc5b8e8de525dbad0037444bdeac16799e4b7ddf9a395054915ec21fb` | tracked at `fbe06fb7e75d45f725b34e86a54d04cce844d7fa` | 事后材料链、显式 WHY、冲突/gap 与唯一 publish path；后来降为 legacy/recovery fallback 的历史阶段材料。 |
| `EV-008` | 2026-08-22 | `GIT_OBJECT / ARCHITECTURE_DECISION` | `repo://docs/EMH_CONVERSATION_EXTRACTION_PROTOCOL_V1.md#L1-L14,L22-L42,L53-L64,L94-L114` | `sha256:d357be23a6f2cf0b1ad9638fe55e47fe45cc6688900ba714f5623540d44c7230` | tracked at `a25d2600f05bdd02a6810c9c162dd67ad5f84acb` | `Conversation != Memory`、bounded/exact-bytes/locator、Evidence > Summary、禁止 ChatGPT Memory 全量导入。 |
| `EV-009` | 2026-08-22 | `WORKTREE_CAPTURE / ARCHIVED_GIT_OBJECT / ARCHITECTURE_DECISION` | `git-object://e4d0ee121b398ab7dacf9145b533baaef905083d/docs/EMH_ENGINEERING_HISTORY_MODEL_V1.md#L23-L77,L81-L97,L126-L154,L200-L249,L254-L263` | captured bytes `sha256:128f7f2bbf83e5eb14229c9d3e9862fd26515f0e33cc2121a6e9bf3519632867`; blob `git-sha1:c41f60f75beca414b745f7ea2fa552b1f905cf3b` | capture-time `NON_GIT_FACT`; identical bytes later archived at `e4d0ee1`; Stage-4 final ruling excluded from this identity | 保存当时待裁决的“不新增 Goal Entity、四层模型、Git 映射、Conversation→Evidence 边界”设计快照。 |
| `EV-010` | 2026-08-22 | `GIT_OBJECT / ARCHITECTURE_DECISION` | `repo://docs/EMH_ROUTINE_CAPTURE_PIPELINE_V1.md#L20-L64,L68-L144,L146-L246,L287-L399` | Git object exact bytes `sha256:7a988582dbdbbe0ee0eab60eff2c5b71f150d702c4040bc5806db29bdad041e5` | tracked at `d12ab550f6e248c5bd762883b0ce0a727a763839` | Genesis/Routine、Evidence Package、Claim 分类、四层保留、Git 映射、Manifest 与 Review 合同。 |
| `EV-011` | 2026-08-22 | `EVIDENCE_MAPPING` | `repo-worktree://docs/genesis-bootstrap/EVIDENCE_MAPPING.md#L1-L43` | `sha256:cd62db5f6d8e885426cc98768c057a2fb965cb2b803b92f33c536720239482e8` | inherited untracked; content identity bound at `2026-08-22T10:36:42+08:00` | 项目自注册、Receipt-first、ChatGPT read 与 tunnel gap 的已有映射；明确排除 ChatGPT Memory/未导出聊天。部分旧 gap 已可能随 Canonical revision 演化，须按时点理解。 |
| `EV-012` | 2026-08-16 | `GIT_OBJECT / CONTRACT` | `repo://docs/contracts/PROJECT_REGISTRY_V1.md#L1-L19` | `sha256:130b2decc82d910e15e7fd0875c3caa084c45a6447c2a59eaef42f78f9e6a97e` | `SECRET_BLOCKED / PRESERVED`; excluded from Evidence Intake | Raw parent retained for provenance only; its bytes and identity remain unchanged. |
| `EV-012-SANITIZED` | 2026-08-22 | `WORKTREE_FILE / CONTRACT` | `repo-worktree://docs/migration-pilot/materials/MAT-011-SANITIZED.md#L1-L19` | `sha256:4e7ce4726056ca372464d6aa7bb60433ec6b94e203943672262c823d98b8c904`; `WORKTREE_BYTES / NON_GIT_FACT` | `EVIDENCE_ARCHIVE_INTAKE_COMPLETE`; archive `ING-01M0KX4081MRNMKD4M93B7BZ7E` | Registry semantics and raw parent preserved；bounded archive completed with no Receipt, Candidate or Canonical effect. |
| `EV-013` | 2026-08-11 baseline | `GIT_OBJECT / CONTRACT` | `repo://docs/CANONICAL_MEMORY_CONTRACT_V0_1.md#L45-L53,L232-L249,L295-L306,L340-L357` | Git object exact bytes `sha256:250281d19fe8c2031899533e65bd4b10495e2df5b22b687e143be7d9084f42cc` | tracked at `42a0cc3a689d050de1ffa9ac9526cedb6d10f556` | GLOBAL/PROJECT Room、authority partial order、exact-byte hash、fixture provenance、Relation/EVIDENCE_GAP 与 human review。 |
| `EV-014` | 2026-08-11 baseline | `GIT_OBJECT / MAPPING` | `repo://docs/GOAL0_TO_CANONICAL_V0_1_MAPPING.md#L100-L109` | Git object exact bytes `sha256:85bc4927dee4e1313ef8fd58d4caf744e32de47525c3048213b100357d218ca1` | tracked at `42a0cc3a689d050de1ffa9ac9526cedb6d10f556` | fixture provenance 必须保持 `SYNTHETIC_FIXTURE / SYNTHETIC`，不得升级为 operational authority。 |
| `EV-015` | 2026-08-22 | `ENGINEERING_PROTOCOL` | `repo-worktree://docs/EMH_BOOTSTRAP_V1.md#L1-L22,L39-L73,L75-L117` | `sha256:9d20affbe65837bb5a599abc30b543309b43aca5d7993963529388d49e7f221f` | inherited untracked; content identity bound at `2026-08-22T10:36:42+08:00` | 新窗口必须从外部 read chain 恢复；文件背景不能替代工程状态事实；read-only 且不授予写权限。 |
| `EV-016` | 2026-08-22 | `USER_TASK_CARD / AUTHORIZATION_BOUNDARY` | `conversation://current-task/GOAL-EMH-HISTORY-MIGRATION-PILOT-PREFLIGHT-1` | `NOT_A_CHAT_RECORD` | `EXCLUDED_FROM_EVIDENCE`; reserved audit row | 只记录为何该项被移出 Claim Evidence：任务卡授权 preflight，但没有 sanitized exact bytes、SHA-256 和 source metadata，不能替代 Conversation Evidence；EXPORT-1-A 任务卡同样不进入 Evidence。 |

## 2. Final authorization scope binding

`EV-003/EV-004` 采用方案 A 纳入，因为 `Claim-002` 需要原始历史 revision 证明路线演化；后续退休文档不能替代初始路线。该决定只完善授权请求，不执行 intake。

| Material scope | Evidence binding | Decision |
|---|---|---|
| `MAT-002`～`MAT-010`, `MAT-012`～`MAT-014` | `EV-001`, `EV-002`, `EV-005`～`EV-011`, `EV-013`～`EV-015` | Included exactly as identity-bound in the manifest |
| `MAT-011-SANITIZED` | `EV-012-SANITIZED` | Bounded Evidence Archive intake complete as `ING-01M0KX4081MRNMKD4M93B7BZ7E`; provenance remains bound to raw parent and sanitization record |
| `MAT-011` | `EV-012` | `SECRET_BLOCKED / PRESERVED`; excluded from Evidence Intake and retained as raw parent |
| `MAT-015` | `EV-003` | `OPTION_A_INCLUDE`; commit/path/blob/SHA-256 bound |
| `MAT-016` | `EV-004` | `OPTION_A_INCLUDE`; commit/path/blob/SHA-256 bound |
| `MAT-001` | Git range navigation row | Excluded; no accepted exported-bytes SHA-256 |
| none | `EV-016` | Excluded authorization-boundary audit row; not a `CHAT_RECORD` |

Scope invariant: `INTAKE_AUTHORIZATION.yaml.material_scope.material_ids` and `MIGRATION_MANIFEST.yaml.authorized_material_scope.material_ids` must both equal exactly `MAT-002`～`MAT-010`, `MAT-011-SANITIZED`, `MAT-012`～`MAT-016`; the evidence lists must both equal exactly `EV-001`～`EV-011`, `EV-012-SANITIZED`, `EV-013`～`EV-015`. Raw `MAT-011 / EV-012` remains preserved provenance and is not an intake candidate.

## 3. Immutable Git evolution chain excerpt for Claim-002

| Time | Commit | Observation | Claim use |
|---|---|---|---|
| 2026-08-12 | `d8e70802052949f38d9056dac678aaeacc611dfc` | harden runtime event foundation | Claim-002 initial route |
| 2026-08-13 | `73f0229c6b0cb2a93adf879896934299273f109a` | add runtime capture bridge | Claim-002 expanded route |
| 2026-08-14 | `fbe06fb7e75d45f725b34e86a54d04cce844d7fa` | establish post-hoc engineering memory mainline | Claim-002 correction and retirement |
| 2026-08-16 | `9508aaccdff11c3bd16936306b10ae809864b9f2` | establish receipt-first memory factory | Claim-002 current mainline boundary |
| 2026-08-21 | `2de1c0e3cef78a0034193616409b2a4e8c742662` | preserve bounded legacy synthesis recovery path | Claim-002 preserves fallback rather than deleting history |
| 2026-08-22 | `a25d2600f05bdd02a6810c9c162dd67ad5f84acb` | add conversation extraction protocol | Claims 001/005 evidence boundary |

Commit subjects are navigation evidence, not sufficient WHY evidence by themselves. WHY must come from the exact source locators above or remain an `EVIDENCE_GAP`.

## 4. Per-claim inventory

### Claim-001 — DECISION

Candidate wording: `EMH 不采用 ChatGPT Memory 作为工程事实源；Conversation 只能作为有界 Evidence Source。`

- Sources: `EV-008`, `EV-009`, `EV-010`, `EV-011`.
- Preserved alternative: direct/full ChatGPT Memory import.
- Evidence gap: the stronger historical WHY cannot be attributed to a specific prior human ruling until a separately authorized bounded Conversation export exists.
- Eligibility: `DRAFT_ONLY / HUMAN_RULING_REQUIRED`.

### Claim-002 — DECISION

Candidate wording: `Runtime Event / Runtime Capture 路线退役；正常工程主线改为 Receipt-first，post-hoc synthesis 仅保留为 legacy/recovery fallback。`

- Sources: `EV-003` through `EV-010`, plus the immutable Git evolution chain.
- Failure/history preserved: emitter/collector route, durable outbox/bridge route, added operational complexity, later retirement, retained fallback.
- Retained invariants: exact bytes/hash, secret zero-footprint, provenance/authority discipline, atomic persistence, sanitized diagnostics, receipt-before-delete, human review/digest binding.
- Evidence gap: no Canonical Decision ID for the retirement ruling is identified in this design package; a future `SUPERSEDES` endpoint must not be invented.
- Eligibility: `REVIEWABLE_WITH_GAP`.

### Claim-003 — DECISION

Candidate wording: `ChatGPT 的工程上下文恢复与本历史试点采用 read-only MCP 入口；任何写动作仍由独立授权和既有 policy/approval 边界控制。`

- Sources: `EV-001`, `EV-002`, `EV-013`, `EV-015`.
- Actor boundary: fixed `WEB_CHATGPT / ENGINEERING_ORCHESTRATOR`; high-impact MCP self-confirmation denied.
- Security boundary: loopback MCP, explicit project resolution, provenance-preserving recall, no write tools called by Bootstrap.
- Conflict preserved: `EV-001` says the Gateway is capability-complete and exposes controlled write tools. Therefore “Read-only MCP” cannot mean the server has no write surface; it is scoped to Bootstrap/pilot use.
- Eligibility: `HUMAN_SCOPE_RULING_REQUIRED`.

### Claim-004 — INCIDENT

Candidate wording: `Tunnel Security Hardening incident: earlier token/credential components were hardened, but the 2026-08-22 active and legacy tunnel profiles failed the pilot security acceptance and remain unresolved in this evidence set.`

- Detection: `EV-002#L7-L21,L86-L119`.
- Impact: `memory_migration_ready: FAIL`; profile material could be readable beyond the intended identity.
- Root cause evidence: nonempty literal runtime-key fields in active and legacy profiles; active profile ACL grants `CodexSandboxUsers` read/execute.
- Fix history: `EV-001#L218-L246,L311-L316` records earlier ACL/identity/logging hardening and Credential Manager-backed handling.
- Verification: earlier component tests and protected token-file ACL passed, but later active/legacy profile inspection failed. This is partial mitigation, not closure.
- Evidence gap: no authorized remediation receipt, post-fix ACL probe, legacy-profile disposition, `resolved_at`, or verified final secret-storage policy.
- Eligibility: `INCIDENT_OPEN / DO_NOT_MARK_RESOLVED`.

### Claim-005 — LESSON

Candidate wording: `窗口上下文是临时工作材料，不能作为长期工程事实源；跨窗口恢复必须依赖可验证的 external readback、provenance 与 immutable revision。`

- Sources: `EV-002#L32-L84`, `EV-008`, `EV-009`, `EV-015`.
- Preserved WHY: a fresh task received no prior session context or revision, yet recovered a bounded Context Pack through the read chain; Bootstrap forbids backfilling gaps from old-window text.
- Evidence gap: the fresh-window task transcript itself is not exported as exact bytes; the acceptance report is the available documented evidence.
- Eligibility: `REVIEWABLE_WITH_DOCUMENTED_EVIDENCE`.

## 5. Topic coverage outside the five-claim budget

- **EMH Self Registration** is supporting design evidence, not a sixth Claim: `EV-011`–`EV-014` preserve why `project:engineering-memory` requires a PROJECT Room, why GLOBAL/PROJECT are separate, and why fixture provenance stays synthetic. This package creates no Room and performs no registration.
- **Engineering History Model** is supporting architecture evidence, not a sixth Claim: `EV-009` says Goal remains a keying/aggregation concept rather than a new Canonical entity and binds L0–L3 to existing types.
- **Routine Capture Pipeline** supports Claims 001/002/005 and the package format; no Routine execution occurs.

## 6. MAT-011 sanitized revision binding

`MAT-011` / `EV-012` remains the immutable raw Git source and remains `SECRET_BLOCKED`; its Git object bytes and `sha256:130b2decc82d910e15e7fd0875c3caa084c45a6447c2a59eaef42f78f9e6a97e` are not modified or replaced. `MAT-011-SANITIZED` / `EV-012-SANITIZED` is an appended, non-Git derived revision whose only content change replaces the contract example path with `<PROJECT_ROOT>`.

| Evidence ID | Material ID | Source identity | Hash basis | Role | Intake state |
|---|---|---|---|---|---|
| `EV-012` | `MAT-011` | Git object at `9508aaccdff11c3bd16936306b10ae809864b9f2`; `sha256:130b2decc82d910e15e7fd0875c3caa084c45a6447c2a59eaef42f78f9e6a97e` | `GIT_OBJECT_BYTES` | blocked raw historical source | `SECRET_BLOCKED / PRESERVED` |
| `EV-012-SANITIZED` | `MAT-011-SANITIZED` | `content-ref:sha256:4e7ce4726056ca372464d6aa7bb60433ec6b94e203943672262c823d98b8c904`; `repo-worktree://docs/migration-pilot/materials/MAT-011-SANITIZED.md#L1-L19` | `WORKTREE_BYTES / NON_GIT_FACT` | `engineering_history`, `historical_revision_evidence` | `EVIDENCE_ARCHIVE_INTAKE_COMPLETE / ING-01M0KX4081MRNMKD4M93B7BZ7E` |

The derivation remains `EV-012-SANITIZED DERIVED_FROM EV-012` with `SANITIZED_REVISION` semantics. The bounded Evidence Archive intake created only archive record `ING-01M0KX4081MRNMKD4M93B7BZ7E`; it created no Relation entity, Claim approval, Receipt, Candidate or Canonical effect. The remaining full-pilot scope is `NOT_EXECUTED_BY_DESIGN` and has no active resume step.

## 7. Inventory verdict

```yaml
evidence_inventory: PASS
package_status: COMPLETE
historical_full_scope_state: AUTHORIZATION_REQUESTED
full_scope_authorization_active: false
material_scope_consistency: PASS_DESIGN_VALIDATION_REQUIRED_BEFORE_INTAKE
exact_hash_coverage:
  repository_files: PASS_GIT_OBJECT_BYTES
  immutable_git_snapshots: PASS_COMMIT_PATH_BLOB_SHA256_AND_HASH_BASIS_BOUND
  worktree_files: PASS_CURRENT_BYTES_NON_GIT_FACT
  current_task_conversation: EXCLUDED_FROM_EVIDENCE
untracked_source_identity: PASS_CONTENT_BOUND_NOT_GIT_FACT
conversation_exact_bytes_rule: PASS
secret_material_collected: false
bounded_evidence_archive:
  status: COMPLETE
  scope: MAT-011-SANITIZED / EV-012-SANITIZED ONLY
  ingestion_id: ING-01M0KX4081MRNMKD4M93B7BZ7E
remaining_scope_execution: NOT_EXECUTED_BY_DESIGN
evidence_archive_exported: true
evidence_intake_allowed: false
canonical_write: false
```
