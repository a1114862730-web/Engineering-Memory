# Unconsumed first-request correction and compatible delivery V1

Status: isolated development candidate. This contract grants no production authority.

Owner scope: `EMH_UNBOUND_FIRST_REQUEST_CORRECTION_AND_COMPATIBLE_DELIVERY_SCOPE_DRAFT_1.md`,
16017 bytes, SHA-256 `f5a4a6a28fcc9e61931c881ef3d8f15ab0a0e8ec73a9617e902c32b35ad22e02`.
Development base: `4b6c0da34079d91af7f6263e43a6d03a13f01174`.

## Domain and historical meaning

The source is an existing V2 control record with a committed-upgrade or
TASKS_READY-successor operation at `ADMISSION_OPEN`, converged live generation,
`V2_WRITABLE`, a runtime attempt, and an unbound first-write permit. There is no
completion, migration, guard operation or restart policy. This capability does
not apply to an attempted request, unknown persistent effect, a competing
operation, revocation, containment or a changed source.

The original request, card, operation, refusal history, rollout completion and
applied runtime facts retain their values. The new correction card embeds the
complete source record and its raw control SHA-256. It does not reinterpret an
old assistant statement as Owner approval. A distinct operation, computed from
the entire new card, owns the forward correction. `permit_revision=1` denotes
the first permit of that distinct operation; `predecessor_binding_digest` binds
the old first-request identity. Repeated corrections of correction operations
are outside this version's domain.

`request` is the normalized Receipt object. Its canonical UTF-8 encoding is
bound by `first_request.request_fingerprint`; the receipt ID also changes.
The sender actor and generation attestation are part of the card. A complete
observation is required. Semantic preparation and submission share the native
Receipt Gateway rules; preparation checks current project/actor binding,
baseline, Git applicability, sensitivity, size and promotion policy. It issues
no permission and does not authenticate a network session. Generation ingress
is checked separately using the existing artifact contract and attestation.
Actual submission retains all original authentication and Gateway checks.

## Public entry and actual permission

The formal CLI is `emh installation upgrade-unbound-{plan,preflight,apply,resume,status}`
with `--control-root` and `--execution-card`. The existing management launcher
checks the registered clean source commit/tree, qualified private artifact,
card bytes, Owner SID, host observations and system-image admission, and starts
the new artifact child while the old artifact is still selected. No generic
loader, system-image trust, ACL, Actor or credential contract is relaxed.
Ordinary `upgrade-apply` cannot apply a correction card.

Plan accepts null proof/validation fields and returns observed values with
`authority_issued=false`. A final card freezes those observations. Preflight
remains read-only. Neither plan nor `authorization_ref` grants permission.

Before the fence write, apply requires a local interactive console whose SID
is the installation Owner and whose stdin/stderr are terminals. The operator
types `APPROVE <exact correction operation ID>`. The private transient context
binds root, operation, execution identity and a 300-second deadline. The sole
control writer checks this context under the actual locks. Public booleans,
Actor names, copied text and old cards cannot create it. This is a narrow
installation lifecycle confirmation, not a new generic Human HIGH system.
The launcher inherits the interactive input/error terminal for these two
actions; noninteractive callers fail closed.

## Compatible transition and lock order

| Durable point | Shape, write authority and permitted next step |
| --- | --- |
| Source | Exact old `ADMISSION_OPEN / ATTEMPT_NOT_BOUND`; no authority inferred from the snapshot. |
| Fence | `V2_UNBOUND_REQUEST_FENCE` publishes old-readable `REVOKED`, `WRITE_BLOCKED` and an existing `stop/intent` pending record. Pending ID binds the entire new card. Old card/operation/attempt/first-write fields remain unchanged. |
| Retirement | Disable only identity-matched old task definitions. The old controller observes its own `REVOKED` state and retires its owned child through the original graceful path. After its exact task instance exits, the existing `_quiesce_successor_carriers` contract retires identity-bound Console/Tunnel instances. Disabling a definition alone is insufficient. No force fallback or artificial rollback is permitted. |
| New binding | `V2_UNBOUND_REQUEST_BIND`, after old tasks, listener, runtime records, process cohort and runtime-owner lease are proven absent, publishes the versioned new card/operation/selection/generation at `TARGET_BOUND`, with writes blocked. |
| New runtime | Existing committed-upgrade resume establishes the new task bindings, process incarnation, readiness and first-request admission. `TASKS_READY` belongs to this new operation and does not rewrite or replay the old upgrade. |
| First write and completion | Existing one-shot attempt binding, Receipt Gateway, Candidate/Canonical proof and finalize consume the new request identity. Completion retains the old source history. Existing ordinary-write and restart-policy enrol paths follow completion. |

Fence lock order: request lifetime (including finally) -> control -> selected
CandidateStore -> Canonical journal writer lock. The old runtime-owner lease
continues to belong to the live old controller. Bind lock order: request
lifetime -> retired runtime-owner -> control -> CandidateStore -> Canonical
journal writer lock. These are actual OS leases, bound to execution identity;
the existing `Installation.save` is the sole persistence path with raw-byte CAS,
closed intent reconstruction, target validation and exact readback. No second
permission database or journal writer is introduced.

Joint no-effect proof covers physical Store identity/content token, both request
identities in Candidate records and Canonical source events, current/historical
evidence directories, ingestion Receipt/envelope and append-only registry residues, the digest-verified
matching Gateway audit rows, boot and original successful history. Malformed
or unknown matching effects fail closed. The proof and semantic validation are
rechecked inside the sole writer. A concurrent first-write lifetime prevents
the fence; an already bound attempt prevents source reconstruction.

Old readers see only the fence shape. New shape publication waits until old
roles cannot consume it. Compatible delivery therefore requires new process
instances and a bounded service interruption in the isolated laboratory.
No computer reboot or logout is part of this route.

## Crash, replay and priority

Before fence persistence, no retirement is authorized. After the fence, its
exact pending ID and complete supplied card permit forward continuation without
asking for the same confirmation again. A different card cannot consume that
fence. Retirement timeout leaves the fence blocked and resumable; it does not
force a task or delete lock metadata. All tasks are observed again before bind.

Before bind persistence, old-readable fence evidence remains authoritative.
After bind persistence, the new operation's ordinary resume/status path owns
continuation. Lost responses are handled by exact control readback, never by a
new operation ID. OS process death releases leases; no stale-lock deletion is
allowed. Competing correction cards have at most one fence winner.

Any changed bridge, later revocation or containment prevents the old correction
from unblocking. A late original request finally is operation-scoped and cannot
block the successor. Old request ID or fingerprint is rejected even after the
new operation has completed. Finalization verifies the new physical committed
receipt and Canonical references and is replay-safe without lifting containment.

## Version and validation boundary

Record/card versions are `EMH_UNBOUND_FIRST_REQUEST_CORRECTION_V1` and
`EMH_UNBOUND_FIRST_REQUEST_CORRECTION_CARD_V1`. The initial delivery used a
256 KiB bound. In the host/R6 integration, successor and correction records use
the same finite 1 MiB `installation.control_record_limit` in image construction,
reading, real saving and replacement observation. Legacy/unknown formats and
runtime side records retain their existing limits. Both plan and frozen preflight
construct the target with freshly observed proof/validation, require the retirement
image to fit its source format, and reserve 64 KiB for completion/restart metadata
before any retirement. Capacity is never write authority. The first 65 WriteIntent members
and historical taxonomy overlay remain intact; the two new production intents
extend the total to 67 (64 production, 1 bootstrap, 2 reserved-denied).
`tests/fixtures/c4/unbound-first-request-forward-taxonomy-v1.json` binds this
increment and its predecessor digest. The private-runtime manifest adds exactly
the new application module; dependency identities remain frozen.

Source tests use real control writes, native file locks, Receipt Gateway,
CandidateStore and Canonical proof. Their OS/carrier/local-input substitutions
are explicitly synthetic. They do not prove private-artifact qualification,
native Scheduler convergence or authenticated MCP acceptance. Those require
the official full/build/probe and the approved original standard-user VM matrix.
Any absent evidence remains NOT_PROVEN; local green is not production approval.

## Frozen and deferred surfaces

Canonical/Candidate/EvidenceStore generic formats, generic Human HIGH,
Actor/authentication/credential lifecycle, Registry/ACL/Defender/system-image
contracts and D1 remain frozen. Production requests/cards/history/tasks,
credentials, Tunnel identity, first write, correction, finalize, ordinary writes
and enrol are outside this authorization. B4-A, B4, P6 and the Parent Goal remain
open. Development lifecycle evidence is held in the external deferred package;
it must not manufacture a production Receipt to unlock development.

Future production continuation requires fresh source observations, the exact
independently reviewed candidate/artifact, a newly bound request/sender, the
complete service-impact plan and new Owner authorization. This candidate and
the chat development approval are not that future permit.
