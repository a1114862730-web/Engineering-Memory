# Committed V2 upgrade — forward implementation contract

## NORMAL V2 direct-source development increment

Owner authorized `EMH-PHASE1-NORMAL-UPGRADE-VERTICAL-SLICE-01` for isolated
source/contract/targeted tests at `cc88b8a31220a45334fa1762d5e1b50c6655ce38`.
N1 validates genuine steady local_write, physical source/root/Owner and all old
approved business. The exact external NORMAL card retains complete old authority,
stable history, actual present/absent source roles and explicit target Tunnel config.
N2 uses separate NORMAL reserve/bind intents in Installation.save with its existing
lock/raw-CAS/closed-policy/physical-proof gates. It consumes local_write atomically,
publishes only the old readable six-member stop pending, and remains WRITE_BLOCKED.
N3 requires complete old Task/process/reader/writer retirement, with no force stop.
Stopped-but-enabled is not retired. Old d9 consuming and clearing pending invalidates
continuation: never rebuild pending, switch operation ID or restore old authority.
N4 binds only the target generation and exact Task BEFORE/TARGET effects, then reuses
the Upgrade first-write, terminal, revocation and explicit recovery lifecycle.
N5 verifies all original approved Candidate/source/ingestion/provenance and stable
Checkpoint/Journal-prefix history after ordinary append and legitimate compaction;
physical CandidateStore admission tokens are current-state evidence, not history.
This minimal source domain requires every existing Candidate to be APPROVED.
Rejected, pending or other non-APPROVED histories are refused before reservation;
their broader NORMAL admission semantics remain outside this qualified slice.
No rollout/FULL history or source generation is fabricated. New requests exclude
all original business IDs/fingerprints and source setup-operation identities.
The shared source classifier is consumed by plan and apply. Existing qualified
unselected management-carrier origin checks stay intact. Ordinary no-Git release
trust remains a separate publisher/source/artifact/module-origin/revocation gap.
The uniform development interface is upgrade-plan/apply/status/resume/verify;
upgrade-preflight uses the same source proof and upgrade-finalize closes the actual
committed first request. Verify is read-only and never issues write authority.
An ordinary release carrier must provide publisher authorization, exact archive
and manifest digests, actual executable/launcher/module-origin observations,
native dependency/image admission and revocation ownership bound to the same
Owner/root/card/operation. The existing private qualifier requires clean Git and
its source environment. These proposed equivalent-origin inputs are not accepted
by that qualifier: absent publisher or origin proof stays blocked. No loader,
security or build contract is changed by this development increment.
Synthetic OS/Scheduler/carrier layers in isolated tests are not Native field PASS.
No Git commit/push, formal build, activation, production effects or R6 is authorized.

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

### Bounded upgrade-verify result semantics

Verification keeps historical truth separate from current usability. It is a
read-only observation, without starting/registering roles, creating business
effects, changing control/permissions, clearing pending or attempting repair.

- `history.status=HISTORY_VERIFIED` preserves the physically verified completion,
  predecessor history, committed Receipt/Candidate/Canonical and installation binding.
- `artifact.status=CURRENT_ARTIFACT_VERIFIED` verifies the current selected
  artifact against that binding. Existing artifact/history safety errors propagate;
  a damaged target or journal is not converted to a healthy result.
- `runtime.status=CURRENT_RUNTIME_CONVERGED` requires the existing
  `observe_v2` and `production_generation_status` predicates to prove RUNNING,
  every required Task/role/generation and no observation error. Definite stopped,
  conflicting or non-converged evidence gives `CURRENT_RUNTIME_NOT_CONVERGED`.
  Observer exceptions, timeouts or missing evidence give `UNKNOWN`; diagnostics
  carry exception type/reason code and omit raw exception message text.
- `write_surface.status=CURRENT_WRITE_READY` observes actual V2_WRITABLE,
  no pending/guard operation and no disabled policy. Otherwise it reports
  `CURRENT_WRITE_BLOCKED` or `CURRENT_WRITE_NOT_READY`. This result never
  grants a write permit or replaces any admission guard.
- `snapshot.status=STABLE` requires matching raw control digests and two
  matching observations of runtime/launch/tunnel files, Tasks, process identities
  and generations. Control or runtime changes report CHANGED, never a composite
  success. An unobservable ABA change between finite observations is not excluded.

Only the conjunction of history, artifact, runtime, write surface and stable
observation produces `verified_ok=true` and `status=UPGRADE_VERIFIED`.
The scope is `CURRENT_OBSERVATION` and its measured window; this is not a promise
of continuous health, Native qualification, publication or phase completion.
Stable current unavailability yields `UPGRADE_CURRENT_UNAVAILABLE` with
`verified_ok=false`, while retaining historical completion.
Inconsistent/unknown observation yields `UPGRADE_VERIFICATION_UNKNOWN`, also
with `verified_ok=false` and `verification_scope=HISTORY_AND_ARTIFACT_ONLY`.
The existing `completion`, `operation_id`, `current_write_mode` and
`mutation_performed=false` fields remain available.

Raw-byte input identity is independent of LF-normalized content and Git blob
identity. This correction is tested against an explicit read-only base archive
plus the original exact thirteen-file overlay, then a separate post-correction
manifest; no old source/manifest or external evidence is rewritten.
NORMAL reserve/bind positive controls must hit the actual
`Installation.save → authorize_control_write → normal_transition` callpath
on each exact intent. An unhit poison is CODE_NOT_REACHED; hit+exit97 proves
call dependency, not automatic safety qualification or authorization bypass.

## Fixed e821 NORMAL compatibility handoff (isolated construction only)

`EMH_NORMAL_FIXED_TARGET_LAB_CARD_V1` separates `management_carrier` from
`target_artifact`. Management is an exact source-manifest-bound LAB module,
not a released private runtime. Target is the unchanged cc88/e821 archive,
descriptor and manifest fixed by this task. Legacy `card.carrier` semantics
do not change. An explicitly named internal NORMAL planning projection supplies
the target to existing primitives; its nonce commits the entire new card.
No new card is accepted by the ordinary production upgrade entrances or by
`emh normal-target-handoff`. They return a production-authority refusal.

The LAB API is confined to this task's synthetic root, synthetic Owner and
project. This fence is not an Owner issuer or a transferable production permit.
It verifies management modules/files, exact target archive and installed files,
then reuses NORMAL source evidence, the old-readable stop reservation, retained
locks and RAW CAS. Exact source bytes and card are persisted before reservation.
The source has no historical generation/completion. Neither is invented.

The additional `V2_NORMAL_COMPAT_BIND` intent is a closed local transition in
the unique `Installation.save` writer. The historical 73 intents remain intact.
The intent requires the current same-execution private LAB context, retained
source/card, exact reservation, source retirement, history and selected target.
It constructs a **new**, initially blocked rollout consumer operation with the
true source in `pending.before`, the true old artifact and currently observed
boot in retirement, and the newly computed target generation. It does not
create an `EMH_NORMAL_V2_UPGRADE_V1` record and rename it, or call the V1-only
prepare/Setup FULL entry. It does not claim that an earlier rollout occurred.

The fixed target requires a PURE_LEGACY CandidateStore snapshot for first-write
admission. Existing maintenance flatten/replace is used under the retained
store and Journal locks; before/after bytes are committed in the card. This is
a physical representation change, not a Canonical rewrite. Before/after semantic
history and Source/Candidate/Canonical identities must match. A response lost
after flattening is classified by the exact expected bytes, never guessed.

Unmodified e821 must itself execute its cold-boundary check, Task migration,
controller activation, request-specific first-write admission and finalization.
The authorized caller supplies the card-bound first-request fingerprint at the
existing e821 admission interface; the old target does not parse this new card.
This construction therefore does not qualify an unattended production manager
or a new production permit consumer. Target completion is a genuine newly
generated completion, not copied source history. Replays use the original
finalization revision/RAW arguments. The e821 finalizer retains its existing
release-floor behavior; this adapter does not claim the newer NORMAL finalizer's
floor-advance semantics. Any additional production requirement needs review.

The LAB harness substitutes Windows process, boot, Scheduler, ACL and private
interpreter observations; real e821 reader, writer, controller, generation
evaluator, Receipt pipeline and Canonical engine are retained. Synthetic boot
change does not prove a Native reboot. No R6, real Task, service or credential
effects are authorized. Historical d9 can consume the old-readable reservation;
that loss of identity remains blocked, with no authority restoration or A2 replay.

After an ambiguous bind response, `lab_inspect` only observes the same retained
operation and fixed target; it grants no retry or completion authority. A repeated
bind after target handoff is rejected. Unknown bytes/state remain blocked.
Formal carrier, production Owner/Host qualification and R6 effects are separate.


## NORMAL fixed-e821 management and Owner production admission (MCA01)

The separate `EMH_NORMAL_E821_OWNER_REQUEST_V1` envelope is a proposal, not a
permit. It does not extend A2 lost-operation recovery or V1 maintenance grants.
The existing LAB implementation and all production refusals remain in force.
`validate_normal_production_intent` checks a closed shape and returns a deep copy;
`issue_production_permit`, `verify_production_permit`,
`consume_production_permit` and `inspect_production_permit` are explicitly closed
interfaces. LAB claims fail `LAB_QUALIFIED_PERMIT_NOT_PRODUCTION_AUTHORITY`;
well-shaped self-declared production claims fail `V2_OWNER_ISSUER_NOT_QUALIFIED`.
No registered producer, trust key, durable usage store or production adapter is
installed by this package. These interfaces never return an executable ticket.

The envelope binds Owner and approval reference, installation path and physical
identity, source RAW and artifact, new operation and explicit effect set, exact
fixed target/order, management archive/manifest/descriptor/commit/tree, verifier
reference, validity interval and first-request identity. None of these caller
fields authenticate their own origin. A2 requires blocked/lost-operation facts;
NORMAL here requires V2_WRITABLE, no pending and no predecessor operation.

A future qualified implementation must obtain Owner identity from an authenticated
local confirmation channel in the qualified carrier, independently verify its
issuer provenance and current revocation, and atomically bind durable grant use
to the existing operation and control writer. No environment variable, public
CLI flag, self-signed JSON, callback or process ContextVar supplies this trust.
Before the first permitted persistent effect, re-read physical roots, RAW source,
artifact identities, time, revocation and old cohort safety under existing locks.
Retirement requirements are effect-specific: reservation must safely fence live
old writers; target binding requires proven retirement. UNKNOWN stays blocked.
A durable ledger and atomic use/operation binding are REQUIRED BUT NOT IMPLEMENTED.
After response loss, inspect the same durable operation; never consume a second
grant or infer no effect from a missing response. No V2 floor advance is added.

`inspect_management_source` verifies loaded management paths and pinned source
members separately from the frozen target tree. Its result explicitly says
PRODUCTION_UNQUALIFIED. This is source assembly evidence, not a signed artifact.
Formal qualification must reuse the private-carrier archive/descriptor/source,
loaded-origin and embedded-interpreter checks, with separate qualified Host
observations. The existing recovery carrier gate is not silently widened to admit
this NORMAL operation. A separately reviewed producer/consumer integration and
formal management build/qualification remain necessary before field admission.

Fixed e821 remains unchanged and does not parse the new management card. Production
orchestration must enforce the authorization binding and supply only the approved
first request to the existing target consumer. Target processes must use its own
frozen embedded interpreter and members. No Native or field effect follows from
source verification, envelope validation, LAB tests or Receipt approval.

The NORMAL-specific `verify_normal_lab_admission` now exercises the same issuer
witness protocol as the accepted A2 LAB mechanism, with a separate NORMAL current
source observer. It checks two issuer snapshots and two full current snapshots,
including management and first-request bindings, fenced writers, history,
containment and effect certainty. It does not change A2's blocked-source domain.
Only LAB adapters are accepted; its output never authorizes production or writes.

The targeted integration fixture supplies a SQLite issuance/use transaction in
the isolated run root. Verification and consumption occur within BEGIN IMMEDIATE;
response loss after COMMIT is resolved by reopening the same operation/grant and
INSPECT, never by reissuing. This builds and tests the required interface while
the actual production trust and storage integration remain unqualified. The
fixture's synthetic Owner confirmation and durable row are not a product issuer,
control transaction, Canonical write or replacement permission system. Source
retirement and target lifecycle are inherited engineering, not rerun here.
# MCA02 isolated durable Owner-use integration

This increment is a LAB-only implementation candidate, not a production issuer,
carrier qualification, or permission to operate R6. The fixed e821 target remains
unchanged. The original NORMAL/Committed authority, lock, RAW CAS and transition
rules remain authoritative; no intent is added by MCA02.

`lab_owner_reserve` binds the NORMAL request to the retained compatibility card,
physical installation root, source RAW/artifact, fixed target, operation, first
request and management-source manifest. It delegates to the existing reservation
path. The sole `Installation.save` calls `prepare_owner_control_commit` only after
its existing policy, source proof and structure checks, before its atomic write.
Without the private admission context the old writer path is unchanged. Context
identity alone does not authorize a write or bypass any existing guard.

`NormalLabOperationLedger` is confined to MCA02 synthetic runs. Its SQLite FULL
synchronous transaction registers one immutable request/image binding per grant
and operation. The independent LAB issuer witness and current observation are
checked inside registration and rechecked before control publication. This ledger
does not sign a grant and is not a second control writer. Issuance provenance and
use registration are separate responsibilities; a use row is not evidence that
Installation committed control. Production entry points remain closed with
`V2_OWNER_ISSUER_NOT_QUALIFIED` or the LAB-not-production reason.

There is deliberately no distributed-transaction claim between SQLite and the
control file. Registration commits first. A later refusal, deadline, crash or lost
response never deletes the use row. Recovery is inspection only, using the actual
control lock and stable RAW observation through `lab_owner_inspect`:

| Durable use and observed control | Classification | Write permission |
| --- | --- | --- |
| No use, exact original RAW | NO_EFFECT_PROVEN | None from inspection |
| Use exists, exact original RAW | NO_EFFECT_PROVEN; use remains consumed | No automatic replay |
| Exact bound use, exact intended reservation RAW | KNOWN_COMMITTED for this reservation only | No second reservation |
| Changed binding, later/changed state, unstable or missing observation | UNKNOWN | No retry |

An original grant cannot be reused even after a proven no-control-effect gap.
Resolving a burned use or a later state is outside this increment; the caller
must not invent a new operation or grant automatically. No classification claims
upgrade completion, target health or a business/Canonical effect.

Interface tests may supply synthetic observation bytes. Their KNOWN_COMMITTED
result tests the classifier and is not evidence of an Installation commit.
Real-writer integration requires unchanged Host path guards. If Host ACL admission
fails, retain that required positive test as failed, continue independent tests,
and report product-control integration as unverified. Neither an ACL replacement
nor a SQLite-only test can satisfy that requirement.


## MCA03 personal-local delegated installation tasks

This version separates a personal-local installation from enterprise/team policy.
The personal principal is the OS-authenticated account and its explicitly delegated
local executor. It does not claim fresh human presence, non-repudiation against a
fully compromised same account, or enterprise IAM. An enterprise policy refuses;
a request flag cannot downgrade it. Existing V1 HIGH/Relation authority is not reused.

The real Installation CLI now exposes owner-policy-init (one new isolated policy),
owner-task-approve, owner-task-continue, owner-task-inspect, owner-task-revoke and
owner-task-forward. These entries require an explicit physical control root under
the frozen MCA03 runs boundary. They cannot configure a real installation or issue
a production grant. The policy binds mode, actual OS SID, physical root and isolated
deployment. It is setup state, not a per-request permission switch. No credentials,
keys, signing service, external issuer callback or new daemon is introduced.

An approved task persists the exact versioned PERSONAL card, source RAW/history,
fixed e821 and management manifest, operation identity, effect set, policy digest,
actual account and initiating process. issuer.kind is OS_ACCOUNT_DELEGATED_LOCAL_EXECUTOR;
fresh_human_click_claimed is false. Passing an owner string is never identity.
Only RESERVE_SOURCE and BIND_TARGET are implemented by this increment. Later target
Task/controller/first-write lifecycle capabilities are inherited, not independently
requalified here, and arbitrary requested effects do not become delegated.

The account/delegation store does not replace control. Its native file fence is
ordered before existing Installation control locks and stays held across source
checks, use registration, the sole writer's unchanged authorization/RAW CAS, actual
atomic publication and readback. Revocation takes the same fence. Thus revocation
before effect admission prevents that effect; a revocation ordered after an effect
does not undo it. No callback or ContextVar alone grants authority; the writer
rechecks the persisted task, policy, execution context and exact image binding.

SQLite FULL use registration commits before control publication. It is not a
distributed atomic transaction. A consumed reservation with exact preimage is
NO_EFFECT_PROVEN for control only, with the use permanently consumed. Exact
registered postimage is KNOWN_COMMITTED only for that effect. A changed/unstable
or later control is UNKNOWN. A bind attempt may already have changed synthetic
Task/store state before control publication; a start without conclusive postimage
therefore stays UNKNOWN and is never automatically retried. Immutable operation
preparation files and transient lock metadata are not business effects.

The initial grant has an explicit 1..3600 second first-use window. Repeating approve
for the same identity returns the original task without renewing that window.
Once reservation is durably committed, an unrevoked exact operation can perform
its already-delegated BIND_TARGET in a fresh process after that first-use window.
Its authority is the durable task, not the old process or an in-memory LAB flag.
No new effects, target or installation can be inherited. There is no silent TTL
extension and no requirement for the vanished original executor to attend.

An exact already committed effect returns readback without repeating the writer.
A burned use never grants replay. If the original task explicitly delegates
no-effect forward disposition, owner-task-forward is a separate explicit local
command: it requires proven burned reservation/no control effect, no bind attempt,
the same scope/source/history/first request, and a new nonce/operation. In one
local task-store transaction it persists a traceable child authorization and revokes
the parent; old grant/use and old immutable operation files stay intact. It does
not automatically run the new operation. UNKNOWN or an undelegated forward request
refuses. This is scoped personal forward authorization, not A2 lost-d9 authority.

The fixed e821 does not parse the new authorization. BIND_TARGET is the explicit
handoff/revocation cutoff: the approved manager binds the exact retained first
request and delegates the inherited rollout consumer operation. Local revocation
after this admitted handoff cannot claim to stop an already delegated e821 internal
effect. That boundary and the target's original one-shot first-write contract must
be carried into later field authorization. No target modification, floor advance,
instantaneous retrospective revocation or full two-hop acceptance is claimed.

Acceptance includes a positive real OS-account CLI chain, persistent restart/
expiry continuation, explicit forward disposition, scope/mode/target/owner
negatives, native authority-fence ordering and changed-path legacy regressions.
OS Scheduler/process/carrier fixtures remain disclosed. The Owner issuer is real
for the declared isolated personal-account trust model; it is not a synthetic
LAB verifier, formal management carrier, Native or R6 production qualification.
Routine engineering Receipts do not consume this upgrade delegation.
<!-- MCA03-R1: initialization publication clarification; no authority expansion. -->

### MCA03-R1: recoverable personal-local initialization

The policy file is the ready-publication boundary, not an initialization intent.
Under the existing personal authority fence, prepare a policy-digest-named SQLite
file; establish the three existing task/use/start tables and a policy-binding
metadata row in one FULL-synchronous transaction. Validate schema and integrity,
close it, move it to the final database path without replacing an existing store,
then publish policy.json through the existing fsync/atomic WRITE_THROUGH primitive.
No installation control, business operation or Owner authority is created by this
preparation metadata. It is not an additional approval or recovery state machine.

Matching initialization may resume an empty, explicitly bound preparation or
confirm an already ready policy/store. A process stop before SQLite connection,
during its schema transaction, between database and policy publication, or after
policy publication may be retried by the same authenticated local account.
An unfinished different mode/physical-root binding is refused. Corruption or
unexpected schema is diagnostic failure, never a reason to delete or reset.

A published policy with a missing database cannot prove that no grants or burned
uses existed: return PERSONAL_OWNER_STORE_MISSING_DIAGNOSTIC_REQUIRED. Similarly,
an unpublished nonempty store is not silently adopted, and an arbitrary empty
final database is not assumed to be a fresh initialization. In particular, old
policy-only MCA03 residues cannot safely be distinguished from lost history by
this increment; preserve them for explicit diagnostic recovery. New ordering
prevents the reproduced policy-before-database crash gap.

Existing complete three-table stores with a matching published policy remain
usable without metadata migration or history rewrite. Matching ready retries
leave their tasks, uses, starts, revocations, policy and database bytes unchanged.
LocalAuthority checks schema/readiness before exposing the locked store. This is
process-crash recovery, not machine power-loss qualification or production
activation. Enterprise, fixed e821, release floor and all original effect gates
are unchanged.
<!-- MCA03 carrier source connection; no activation authority. -->

### Qualified personal management source entry

`EMH_NORMAL_FIXED_TARGET_PRIVATE_PERSONAL_CARD_V1` with
`PERSONAL_LOCAL_QUALIFIED_MANAGEMENT` is separate from source-only and LAB cards.
It binds an eight-field private management carrier and the independently fixed
e821 target. `management_carrier` is an exact source commit/tree, archive,
descriptor and runtime-manifest binding; it is never substituted as the selected
target. The existing `qualify_carrier` and management image Admission must actually
pass. A caller-supplied source list, environment flag, qualification string or
mode is not a substitute. The existing clean-source reference requirement stays.

All formal personal CLI calls supply the immutable execution card as well as the
explicit control root. A verified, execution-bound management context permits the
personal installation domain and `PERSONAL_PRIVATE_MANAGEMENT_V1` policy. It does
not change the OS-account trust model, accept enterprise identity, or silently
promote an existing isolated policy. The same stored task and card can be used
after a client restart, without another human-presence ceremony. The first-use
window, revocation, burned use, explicit forward and UNKNOWN rules are unchanged.

NORMAL writer qualification accepts the separate management identity only from
the full stored task, active execution, exact normal projection and verified
management context. It calls the original private verifier again at the writer;
ordinary NORMAL/Committed qualification keeps its old interpretation. The target
is separately verified as frozen e821. That target does not parse these grants;
bind remains the explicit authority handoff boundary.

Policy initialization, approval, inspection, revocation and local forward-store
actions use an explicit constructor without Scheduler/COM/cache initialization.
Initialization and approval do write their declared local policy/task store;
inspection may acquire native lock metadata. They are not all filesystem-read-only.
An explicit qualified effect may lazily bind Scheduler and its control-root COM
cache only after stored scope/expiry/card checks. Actual Host/cache/ACL/Task effects
still require their deployment authorization. Source-only CLI effects require an
explicit isolated Scheduler fixture and cannot initialize real Host dependencies.

R1 preparation/atomic policy publication, locks, RAW CAS and sole writer remain.
The LAB-only ledger is not promoted. Generic LAB and self-asserted production
permits stay refused. This source increment has no new artifact/commit/build or
Host/R6 acceptance. Actual private loading, complete two-hop and field effects
remain pending their bounded later evidence and exact permissions.


### Personal management operation lifetime and source-test boundary

The personal management entry keeps the existing `management_system_images.Admission`
open from successful private qualification through operation completion. Its carrier
root is the management archive under the explicit installation, and its manifest is
that archive's bound manifest, rather than the final target. The existing
`rollout_handoff._IMAGES` context carries that same Admission to the original
`Installation.save` final `verify_execution_images` hook. Refusal, operation errors
and normal returns close its pins and restore both prior contexts; nested operations
restore the outer binding. No new image guard, writer or authority is introduced.
Local inspect/permit-store actions still do not initialize Scheduler, COM or a shared
cache. They retain their separately declared local policy/task/lock writes.

Portable source unit tests carry their structural cards and modeled pin lifetimes
in the allowed test files. The 109-member baseline is committed as a canonical digest
and the exact three-entry increment is checked without a historical checkout.
Qualification-precondition and native-handle models test lifetime/control flow only;
they do not establish actual private-carrier admission or Host qualification.
The four fixed-e821 issuer integration cases retain explicit artifact/source-manifest
prerequisites and fail visibly when absent; they are not skipped or converted to unit
qualification passes. Their previous real isolated evidence remains separately bound.
# Versioned local deployment continuation

`EMH_NORMAL_V2_UPGRADE_LOCAL_CARD_V2` is a separate closed card. It has the
ordinary NORMAL fields plus the mandatory `deployment_profile: LOCAL_CORE`;
its source `tunnel` is null. The unchanged NORMAL V1 and Committed cards do not
acquire this meaning through missing fields. The reserve/bind intents, sole
Installation writer, locks, RAW CAS, source history and first-request effect
proof stay the same. Optional source Tasks must be identified and retired;
absence alone is not inferred from a missing provider configuration.

The local target persists host V2 (see EMH_DEPLOYMENT_READINESS_V1.md). Its
controller starts only the persisted required roles. Later ordinary upgrades
inherit that source profile. `upgrade-verify` evaluates current health for
those roles and explicitly reports remote/FULL NOT_ENABLED. It retains
HISTORY_VERIFIED independently when the current local runtime is unavailable.

The old fixed-e821 management handoff is unchanged; e821 cannot consume the
new host V2 by assertion. A newly qualified target artifact is required.
Turning a LOCAL installation into FULL requires a separately qualified explicit
operation and its complete material; the new contract provides no hot-switch
shortcut and never treats pending/UNKNOWN effects as permission.

## Version-bound observation of an existing Gateway launcher

The observer's version is not the version that produced an already-running
child's command. The producer is the controller bound by `guard.controller`,
its immutable artifact and the runtime controller identity. It need not be
the current application artifact. The application selection still supplies
the complete interpreter/path, roots, selection, incarnation and argument
payload; none of those checks is replaced by a template match.

For this fixed launcher contract, observation verifies the producer's complete
artifact closure and application identity, then reads only its fixed member
`console/console_runtime/installation.py`. The member must be declared in the
application identity, match its manifest bytes, have no alternate stream and
remain read-pinned. Only one top-level, static string assignment to
`CHILD_ENTRY` is accepted. Duplicate/rebound/imported names, expressions,
missing declarations or invalid encoding refuse. The source bound is 2 MiB
and the UTF-8 template bound is 16 KiB. Member and manifest identities are
rechecked before returning the data. Historical code is never imported,
executed or selected by an input-provided module/expression.

The independently derived producer template is used to compare both the
stored launch intent and the actual process's full argv. Agreement between
those two observations alone grants nothing. Task definition/EnginePID,
controller and child PID/creation/executable/SID, parent relationship,
listener and legacy runtime identity remain mandatory. A changed control
preimage or same-revision RAW change during observation cannot return
`RUNNING`. Missing producer evidence fails closed; application evidence
cannot stand in for a different controller's evidence.

New launches continue to use the current `CHILD_ENTRY` and its
`read_lifecycle_record` behavior. Compatibility does not replace that fix,
rewrite old launch/runtime records, add a writer/intent/schema, authorize a
restart or turn a source observation into an upgrade permit. The result is
an observation within its actual window, not a perpetual health guarantee.
Synthetic process/Task/ACL fixtures and explicit successor templates qualify
the read predicate only; they are not Native or complete two-hop acceptance.

## Read-only upgrade-status action hints

After the existing card, operation and control validation, a legal COMPLETE or
REVOKED record returns next_action=null. Its operation_id, current_write_mode,
first_write_effect and mutation_performed=false remain descriptive evidence.
A null action neither establishes current runtime health nor restores authority;
use the bounded verify observation for its existing, separate responsibility.
Invalid card/operation/completion evidence continues to fail its original check,
before a terminal hint can be returned.

Valid nonterminal mappings remain: SOURCE_RETIREMENT_RESERVED suggests the
existing same-operation upgrade-resume; ATTEMPT_BOUND_PRODUCT_EFFECT suggests
upgrade-finalize; other supported active stages retain their existing resume
hint. Missing/replaced NORMAL reservation identity still returns
INDEPENDENT_EFFECT_RECONCILIATION. A hint is never an execution permit.

An explicit, still-authorized recovery from a stopped completed installation
remains subject to the existing resume implementation and fresh preconditions.
Status does not start roles, modify Tasks/control, retry business or create such
permission. No state, transition, writer or recovery support domain is added.
