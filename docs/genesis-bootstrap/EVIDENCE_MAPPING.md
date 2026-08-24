# EMH Genesis Bootstrap Evidence Mapping

Status: `CANDIDATE_ONLY / AWAITING_HUMAN_REVIEW`

This mapping uses only the repository evidence classes authorized by `GOAL-EMH-GENESIS-BOOTSTRAP-1`: EMH README, `AGENTS.md`, contracts, GOAL-EMH final reports, Landing Acceptance, and Bootstrap documentation. ChatGPT Memory, unexported chat history, runtime secrets, and agent recollection are excluded.

## Claim mapping

| Claim ID | Candidate claim | Evidence | Evidence status |
|---|---|---|---|
| `EMH-ROOM-1` | `project:engineering-memory` needs a PROJECT/ACTIVE Room candidate whose real Room identity remains unassigned. | `README.md:1-13`; `docs/contracts/PROJECT_REGISTRY_V1.md:3-19` | Documented contract; Room creation pending approval |
| `EMH-IDENTITY-1` | EMH preserves, validates, and makes long-lived engineering facts traceable/readable. | `README.md:1-13`; `docs/CANONICAL_MEMORY_CONTRACT_V0_1.md:3-35` | Documented |
| `EMH-MISSION-FACT-1` | The mainline is a structured receipt/evidence/review/Canonical/readback chain. | `README.md:3-24`; `AGENTS.md:8-17` | Documented |
| `EMH-MISSION-RULING-1` | EMH should replace short-term AI memory as the primary engineering brain. | No qualifying repository evidence | `USER_RULING_REQUIRED`; not Canonical-eligible |
| `EMH-PRINCIPLE-1` | Agent is not the Canonical writer. | `AGENTS.md:13`; `README.md:11` | Documented |
| `EMH-PRINCIPLE-2` | Receipt is not Canonical memory. | `AGENTS.md:14`; `docs/contracts/ENGINEERING_FACT_RECEIPT_V1.md:3-5,42-47` | Documented |
| `EMH-PRINCIPLE-3` | Machine fact outranks agent self-report. | `AGENTS.md:15`; `docs/contracts/ENGINEERING_FACT_RECEIPT_V1.md:36-40` | Documented |
| `EMH-PRINCIPLE-4` | Evidence-first and explicit evidence gaps are required. | `README.md:28-35`; `docs/CANONICAL_MEMORY_CONTRACT_V0_1.md:295-306,348-357` | Documented |
| `EMH-EVOLUTION-1` | Runtime Capture is retired. | `README.md:41-45`; `AGENTS.md:46-50` | Documented current route boundary |
| `EMH-EVOLUTION-2` | Post-hoc material processing remains only as legacy import/recovery fallback. | `README.md:24-26` | Documented current route boundary |
| `EMH-EVOLUTION-3` | Receipt-first is the current mainline. | `README.md:5-24`; `AGENTS.md:3-16,25-34` | Documented current route boundary |
| `EMH-EVOLUTION-4` | ChatGPT read connection landed, with a separate tunnel security gap. | `docs/GOAL_EMH_CHATGPT_BRAIN_CONNECTION_LANDING_1_ACCEPTANCE.md:10-21,48-84` | Read path PASS; tunnel FAIL |
| `EMH-CURRENT-STATE-1` | Documented baseline is sequence 49 at revision `journal:9b194e8e763d15f1954ead974f7227dfa42f33479ce34241eaf7db886c49eb00`. | `docs/GOAL_EMH_10_REAL_DAILY_USE_TRIAL_REPORT.md:31-39`; Landing Acceptance `:48-52` | Documented baseline; not a live project-context verification |
| `EMH-MIGRATION-1` | Memory migration is pending. | Landing Acceptance `:10-21` | Explicit FAIL/not-ready boundary |
| `EMH-SUPERSEDES-1` | `SUPERSEDES` must be an explicit new-to-old Relation and fixtures remain untouched. | `docs/CANONICAL_MEMORY_CONTRACT_V0_1.md:266-283` | Contract documented |
| `EMH-SUPERSEDES-2` | The target legacy Memory may be correct but has unresolvable provenance and needs evidence-bound replacement. | User task card; target ID is absent from the allowed repository evidence set | `USER_RULING_PENDING_APPROVAL`; endpoint verification required |
| `EMH-INCIDENT-1` | Landing-1 found a tunnel runtime-key/ACL security acceptance gap. | Landing Acceptance `:10-21,88-119` | FAIL evidence |
| `EMH-INCIDENT-2` | Earlier component hardening passed, but it does not close the later active/legacy profile findings. | GOAL-EMH-11 report `:180-200,218-246,311-316`; Landing Acceptance `:137-147` | Partial resolution evidence; user confirmation required |

## Evidence gaps preserved

- `project:engineering-memory` does not yet resolve to a Canonical ACTIVE Project Room; this is why the package is offline and candidate-only.
- The allowed repository evidence set does not contain `MEM-01KZQ1B2R31K26YPHCB02N770Y`; its endpoint identity and provenance condition come from the user task card and require review before any Relation commit.
- The documented revision/sequence is not presented as a fresh live context for `project:engineering-memory`.
- `resolved_at`, active-profile ACL remediation, legacy-profile disposal, and the final secret-storage policy remain unconfirmed.

## Zero-effect boundary

- No Canonical Journal append.
- No real Room or Project Registry mutation.
- No Candidate approval.
- No GLOBAL Memory or existing Memory mutation.
- No schema, tunnel, fixture, credential, commit, or push operation.
