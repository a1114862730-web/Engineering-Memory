# Committed V2 upgrade — forward implementation contract

Status: DEVELOPMENT; independent implementation review and production authority pending.
Base: `5a28711a4baa45a7bb7cceb69932a9830a8a770e`.
Owner card: `f2a2cb9afd281d51844df6a0159504c1ce21cbcee7bc998d2af7123c056e5abf`.

## Scope and authority

One installation, Owner SID, data/run/config roots, endpoint, credentials and Tunnel identity.
Source: committed V2, verified terminal history, no business pending, no restart policy.
Target: exact qualified private artifact, compatible state readers and frozen source identity.
The card is an external Owner authorization binding; a CLI boolean never issues authority.
Lab authority must be explicitly synthetic. This development card never activates production.
No downgrade, rollback, journal/store format change, credential initialization or automatic enrol.

The implementation uses the existing control writer and raw-byte CAS exclusively.
Old rollout completion and PREPARED history remain byte-equivalent JSON values.
The new terminal links the complete source binding and verifies a different actual committed receipt.

## Frozen transition design

| Edge | Source → target | Required evidence and effects | Resume |
|---|---|---|---|
| plan/preflight | committed source → unchanged | Shared target/source qualification, task identity, source terminal, roots and compatibility; proposal does not authorize | Read-only, repeatable |
| begin | committed source → stop reservation | Exact card/raw source CAS, new operation/request, source success; old-readable `pending.kind=stop` with original process/incarnation retirement only; operation ID is first 128 bits of versioned lossless control-JSON commitment; guard blocked | Same card only; old controller still reads old schema; full card is external frozen input |
| retire/bind | stop reservation → upgrade TARGET_BOUND | Old runtime owner and processes retired, exact tasks disabled, writer cohort empty, Candidate and journal locks drained; only then introduce new control subrecord and bind target controller/application/generation | Each task effect is BEFORE/TARGET/UNKNOWN; UNKNOWN stays blocked |
| migrate tasks | TARGET_BOUND → TASKS_READY | Exact planned XML, original account/security preserved, all task definitions at target and inactive | Target match skips duplicate registration |
| reserve/start | TASKS_READY → SPAWN_RESERVED | Retained controller owner, fresh operation/card binding, durable incarnation before native child side effect | Exact dead predecessor proof; same operation, new attempt incarnation |
| read-ready | SPAWN_RESERVED → READ_READY | Exact child/read readiness, Gateway before Console before Tunnel, existing credentials only | Bounded waits outside control lock; reread identity after waiting |
| admit | READ_READY → ADMISSION_OPEN | Full G3, exact new receipt fingerprint and physical before-store token | No unrelated receipt or ordinary write admitted |
| bind attempt | ADMISSION_OPEN → ATTEMPT_BOUND | Receipt Gateway actual audit ID; existing first-write lifetime and store admission capability | Classify exact effects; committed lost response consumes no second writer |
| finally | ATTEMPT_BOUND → ATTEMPT_BOUND blocked | Same operation only; scope lock retained through finally | Late scope cannot overwrite later stop/terminal |
| finalize | ATTEMPT_BOUND blocked → COMPLETE | Real APPROVED Candidate, verified Canonical commit/provenance; exact current controller/generation/tasks and new instance | Exact completion replay is read-only; never clears containment |
| ordinary write | COMPLETE → unchanged lifecycle | Existing authenticated MCP, normal generation ingress | Separate actual receipt/readback |
| enrol | COMPLETE → existing B4-A policy | Separate exact authority and CAS; new terminal physically validated | Original B4-A budget/revocation rules |

Entry points are `upgrade-plan`, `upgrade-preflight`, `upgrade-apply`,
`upgrade-resume`, `upgrade-status`, `upgrade-finalize`, with source-to-private
carrier dispatch published in CLI help. Source calls take `--control-root` and
`--execution-card`; the official launcher supplies the exact byte digest to its
private child. Supplying that digest directly does not bypass private carrier
qualification or system-image admission.

The closed taxonomy is 49 preserved members plus 14 upgrade members = 63.
`tests/fixtures/c4/committed-v2-upgrade-forward-taxonomy-v1.json` lists every
identity in order and pins the predecessor fixture. `committed_upgrade.PROJECTIONS`
defines each intent's inspectable projection; `transition` reconstructs its exact
allowed successor, and the sole writer independently obtains physical proof.

After an instance cut, explicit same-card resume preserves a bound first attempt;
it never resubmits an already committed receipt. A physically proven zero-effect
attempt can reopen only the same receipt. Partial or unknown effects remain closed.
COMPLETE before enrol can be resumed explicitly only while its writable authority
has not been superseded. Existing policies use B4-A instead. No background retry is
created by the upgrade card. Stop revokes the upgrade and uses an old-style stop
pending for cooperative retirement; stale request cleanup cannot undo revocation.

## Locks and interruption semantics

Management/readiness waits never hold control while waiting for a child requiring control.
First-write lifetime → control → Candidate admission → read-only Canonical proof.
Retirement control → Candidate admission → journal writer lock; release before launching.
Runtime owner is retained for the controller lifetime. A new manager cannot claim it
while the old controller owns it. Native Job and process handle identity bind child cleanup.
Every side effect is preceded by durable intent. Known effects resume the same operation;
unknown process, task, request or journal effects keep writes closed.
Explicit stop/containment supersedes continuation and late workers. Forward resume is
the supported failure route; copying old JSON is not a supported rollback.

Reader correction during source inspection: structural validation alone permits a retirement
dictionary, but the old physical reader closes its members. No upgrade metadata may be
inserted there. The old-readable operation ID binds the complete versioned control-JSON card commitment (including
source raw digest, target and new receipt); the full card digest is additionally persisted
after retirement. A cleared/replaced stop reservation cannot be reclaimed as an upgrade.

## Exact product write set

Initially planned: `console/console_runtime/committed_upgrade.py` (new),
`installation.py`, `rollout_finalization.py`, `restart_policy.py`,
`same_selection_recovery.py`, `runtime/private_runtime_manifest.json`, this contract,
direct tests in `tests/console` and a new `tests/fixtures/c4` taxonomy amendment.
Any additional card-listed path must have a direct transition reason. Additional unlisted
entry dependencies require path, symbol, base hash and call graph evidence before editing.
Frozen: security/loader/ACL/authentication/HIGH/data kernels, production, main checkout,
historic fixtures, other worktrees and user governance. No merge, rebase, amend or push.

## Acceptance

Unmodified old 42acea32 artifact must actually create committed V2 historical
PREPARED/completion/lawful successor state in one isolated ledger. The final new
artifact must perform public upgrade, new committed first receipt, terminal, ordinary
receipt, enrol, real instance recovery, synthetic login recovery, and distinct authenticated
MCP receipts/readbacks. Native processes, locks, CAS, private launcher and MCP are real;
Scheduler/boot adapters must be disclosed. All interruption points above require resumed
positive evidence as well as refusal evidence. Official full/build/qualification bind final
clean bytes. Production preflight is read-only; production enrol/login/reboot remain unperformed.


### Native historical identifier commitment

The real old artifact retains Windows file indices outside the JCS safe integer
domain. Upgrade card and predecessor commitments use `control_digest`: compact
sorted JSON, ASCII escaping, finite numbers only, then JCS SHA-256 of
`{"format":"EMH_UPGRADE_CONTROL_JSON_V1","json":<that JSON string>}`.
This lossless versioned encoding distinguishes an integer from a decimal string
and preserves every source-history field. Raw source-control and card-file SHA-256
checks remain separate. Existing receipt, selection, generation and terminal JCS
commitments and the public JCS implementation are unchanged.

### Old-reader retirement authority boundary

The original controller performs exactly one suppression publication before its
graceful exit, and removes its launch/runtime records before releasing its owner.
The bridge permits only the reservation revision and that single publication.
Any further revision is superseding authority and is refused. If the extra
publication exists but runtime residue remains after controller exit, its cause
cannot be distinguished from external containment after a crash: report
`UPGRADE_SOURCE_AUTHORITY_AMBIGUOUS` and retain closure. A known controller crash
before that publication can resume with exact dead-process proof. This boundary
preserves containment while keeping the physically distinguishable paths resumable.
Independent management processes have no retained controller identity; they must
prove the recorded controller is dead instead of assuming that attribute exists.
