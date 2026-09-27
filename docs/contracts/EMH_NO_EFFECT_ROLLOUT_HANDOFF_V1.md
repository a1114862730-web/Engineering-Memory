# No-effect rollout handoff V1

Authority: Owner development ruling
`EMH-RESIDENT-PREFLIGHT-AND-NO-EFFECT-ROLLOUT-HANDOFF-REPAIR-1`.
This development contract is not a production cutover approval or Canonical fact.

## Scope and entry

`emh installation launch-rollout-handoff --control-root ROOT --execution-card CARD`
is the source launcher. The exact clean, registered source worktree and its
existing `.venv` interpreter launch the exact, qualified, unselected embedded
interpreter with `-I -B`. The child uses `no-effect-rollout-handoff` with the
SHA-256 of the card bytes. Both qualification and the control CAS are repeated
in the child. This entry cannot submit business Receipts or approve Candidates.

The card has the closed schema `EMH_NO_EFFECT_ROLLOUT_HANDOFF_CARD_V1`: `carrier`
(the existing eight-field source/archive/manifest/descriptor binding),
`project_id`, `authorization_ref`, `old_control_sha256`, `old_revision`,
`old_operation_id`, `old_receipt`, `new_receipt`, `new_operation_id`, and
`canonical_revision`. A reference does not create Human HIGH authority.

Only an active V2 rollout at `first_write_admission_open` with an unused exact
permit is eligible. The new operation, request and artifact are distinct.
Source/target artifact identities are fixed by the card and qualification; the
old operation target is never edited into a different artifact.

## Durable transitions

Lock order is request lifetime lease → installation control → CandidateStore
admission lock → read-only Canonical. Task retirement occurs without holding
the control or CandidateStore lock. The lifetime lease is retained throughout.

1. `V2_NO_EFFECT_HANDOFF_FENCE`: recompute stable absence of effects, require the
   exact original raw control hash, preserve old selection/guard/pending/proof
   in versioned `rollout_handoff`, change the old pending stage to containment
   and the mode to `WRITE_BLOCKED`. Nothing clears pending.
2. Disable and stop only exact owned task instances. Reuse control recovery to
   prove process/listener/runtime-owner retirement and retire exact runtime
   records. Any unrecognized residue fails closed.
3. `V2_NO_EFFECT_HANDOFF_PREPARE`: repeat the absence proof under locks, verify
   same boot and absence of writers, derive a fresh generation contract for
   the qualified target, and prepare a distinct `cold_recovered` rollout with
   no first-write permission. Current application remains the old selection.
   The marker becomes `PREPARED`; mode remains `WRITE_BLOCKED`.

Both new writer intents require raw-byte CAS and a retained, execution-bound
proof scope. Neither accepts a caller-supplied boolean as evidence. Existing
control writer and atomic replacement are used; there is no other state store.

The proof binds old operation, current selection, generation, boot, full request
fingerprint/Receipt ID, before-store token including physical identity, exact
current store, absence of a matching Candidate, verified Canonical journal and
checkpoint, and audit prefix digest. Known pre-submit rejection audits are
retained. An audit intent, bound attempt, Candidate, changed store, corresponding
Canonical effect, unknown audit, or checkpoint drift excludes this narrow path.

## Recovery and revocation

Before fence persistence, the original permit is unchanged. After fence
persistence, writes are blocked even if the process dies or task retirement
fails. An exact card may resume the fenced operation; changed cards are refused.
After prepare persistence, exact replay is a no-op. It never re-enables writes,
including after later containment. A selected carrier cannot re-enter the
unselected carrier entry; that refusal also has no mutation.

Old request fingerprint/Receipt ID are rejected at the Gateway attempt boundary
even after the replacement operation finalizes. Cached old product readers
fail closed on the new versioned record member. Late finally is bound to its
own rollout operation and cannot close another operation. Old finalize cannot
complete a distinct pending operation.

The replacement follows the existing migrate-task → activate → generation
convergence → admit exact first request → real Canonical effect → finalize
path. An exact disabled predecessor Console/Tunnel task may be replaced only
when bound by this marker and the new pending operation. Source/target task
identities and all generation checks remain mandatory.

## Evidence limits

Unit tests with OS/manifest fixtures prove only their declared boundaries.
Production readiness additionally requires the task card's qualified management
carrier and packaged resident MCP end-to-end experiment, official full tests,
exact build qualification and independent delta review. No test result or this
document authorizes production activation or an additional machine reboot.

## Ended-boot no-effect extension V2

Forward development authority:
`EMH-LAUNCHER-AND-FORCED-REBOOT-NO-EFFECT-HANDOFF-CORRECTION-1`.
This adds an ended-boot case to the existing two transitions, not another writer
or a success state. Same-boot handoffs retain V1. Cross-boot handoffs persist
`EMH_NO_EFFECT_ROLLOUT_HANDOFF_V2` in the existing control record. The proof adds
`old_boot`, `termination=OLD_BOOT_ENDED_WITH_NO_EFFECT`, and `runtime_records`.
The last member binds the three runtime-record digests (or explicit absence)
using the existing host-contract encoding, preserving integer FILETIME values.

Both boot identities must be complete Windows CIM timestamps; the observed boot
must be strictly later. Unknown, equal-on-the-cross-boot-path or reversed times
do not establish termination. No reported reboot reason participates in admission.
The runtime-owner lock is held under the control lock through FENCE and PREPARE,
before CandidateStore admission. An active owner, current gateway task instance
or listener refuses FENCE. A stale runtime set must be internally consistent,
bound to the old control/selection/artifacts, exact owner and executable paths,
with both process creation times inside the ended boot interval. No old PID is
used to stop or claim a current process; this prevents PID reuse confusion.

All original durable absence checks still run under the request lifetime and
store locks. Boot change does not substitute for the unused permit, physical
store token, absent Candidate, unchanged Canonical/checkpoint or safe audit.
The proof is recomputed by the official control writer before each transition.
Task retirement and control recovery still use their existing identity checks.

After FENCE, control recovery may remove only runtime records matching the sealed
set. An interrupted partial removal can resume with matching surviving records;
new or changed records refuse. A second boot during this operation refuses the
existing card. PREPARED does not grant permission, alter the old operation history
or reuse its request. Once PREPARED, the ended-boot exception cannot be borrowed
for later control recovery of the replacement operation. Old permit, request,
finally and finalization evidence remain revoked by the existing operation gates.

The source launcher retains real host environment entries but obtains its narrow
system PATH from the native Windows system-directory API. Environment key casing
and caller-supplied SystemRoot values cannot choose a trusted system location.
Dependency-file guard setup exceptions remain guard failures; caller exceptions
after successful guard entry propagate unchanged while the file handle closes.

## Management Windows image admission V1

Forward Owner authority: `EMH-MANAGEMENT-CARRIER-SYSTEM-IMAGE-ADMISSION-AND-E2E-COMPLETION-1`.
Only the verified no-effect management entry opts into
`EMH_HANDOFF_WINDOWS_X64_IMAGES_V1`. Existing selected-artifact recovery callers
retain their original loader gate; no request field or environment selects a
profile. The private interpreter isolation, exact module origin, manifest and
artifact closure remain prerequisites.

The internal dependency description separates Python/Win32 support, Scheduler
COM, host/network/security observations, WMI observations and native Windows
signature verification. Each admitted module requires all of: its described
purpose; an API-derived native x64 system location; no reparse or unsafe ACL;
the final path and file identity observed through a retained read-only handle;
AMD64 PE bytes; and successful native Windows Authenticode trust with a verified
Microsoft Windows leaf signer. Only the five named WMI components use the exact
`wbem` subdirectory. Other Windows paths and other signed Microsoft products do
not qualify. Names alone never authorize an image.

Signature verification consumes the pinned file handle. WinVerifyTrust success
is exactly zero. When no embedded signature is available, native catalog lookup
and member verification use that same handle and SHA256/SHA1 catalog algorithms;
a failed or unknown verification is not replaced with a trust default. A bad
embedded signature cannot fall through to catalog acceptance. There is no
cross-operation signature cache, host trust store change or installed service.

The admission scope pins OS file/ancestry handles until management ends. A
bounded census fixed point includes the verifier's own native dependencies.
Before every control write in that scope, repeat the complete image census,
application closure verification and retained OS identity checks. Unknown new
images fail before the atomic control writer. These are operation-admission
checks after loading; they do not claim that rejected code never executed.

Measured dependency provenance belongs to the execution evidence: actual import
stages, PE import/delay-import edges, COM/WMI dynamic observation, exact file
identities and native trust results. OS file hashes describe one host observation
and are not added to the application's immutable manifest.

## Host compatibility and pre-FENCE qualification

Forward development authority:
`EMH-MANAGEMENT-HOST-COMPATIBILITY-ADMISSION-AND-PREFLIGHT-1`.
The `EMH_HANDOFF_WINDOWS_X64_IMAGES_V2` management-only profile includes the native x64 `apphelp.dll` helper for
Windows host application-compatibility startup. Evidence observed this helper
before EMH imports at both materialized and isolated locations, with pinned
system identity and Windows native trust. This is a bounded supported-host
role, not proof of one historical shim trigger. No shim engines, custom SDB
payloads, all-Microsoft rule or caller-selectable profile are admitted. The
original system-path, ACL, physical identity, AMD64 and Windows signer gates
apply unchanged. Compatibility settings are neither changed nor bypassed.

`launch-rollout-handoff-preflight` uses the same clean source launcher,
qualified unselected interpreter, `-I -B`, constrained PATH and exact card as
execution. Its child `no-effect-rollout-handoff-preflight` exercises real
Scheduler, WMI, process and listener observations, then the shared carrier and
image checks. The image census includes trust-provider loads and reaches the
same bounded fixed point as execution. All observed refused images are reported
together; failures never auto-enrol a dependency or disappear upon unloading.
Exception diagnostics contain bounded type/code chains, not raw input messages.

Preflight has no path to `execute`, FENCE, PREPARE, task mutation or a control
writer. It compares raw control, full CandidateStore token and permit snapshots
before/after; concurrent change refuses. A PASS describes that process only and
does not prove locked zero-effect or grant a reusable permit. Actual handoff
repeats qualification and admission, then retains all existing lifetime, lock,
raw CAS, zero-effect and per-control-write image checks. New modules or changed
identities invalidate admission even following a successful preflight.

The source launcher captures and forwards structured child results. Malformed
output fails closed with an output-error code and stderr digest; it does not
print arbitrary stderr that might contain private caller input. Diagnostic
stages distinguish pre-FENCE qualification from entered handoff execution.
Reports are operational observations, never Canonical facts or approval tokens.

## Optional task directory identity and a successor of an existing FENCE

Forward development authority:
`EMH-TASK-IDENTITY-AND-FENCED-HANDOFF-RESUME-CORRECTION-1`.

Scheduler identity V2 represents an unconfigured WorkingDirectory as null.
Missing XML and native COM empty values have this same configuration meaning.
Explicit absolute directories retain their normalized value. Relative, drive
relative, whitespace and environment expressions refuse; executable and other
required paths do not acquire optional semantics. The global path key is unchanged.

`EMH_TASK_IDENTITY_COMPATIBILITY_V1` is a narrow witness bound to installation,
old operation, original FENCE card, full legacy task digest and stable task
digest. Its normalization context is recovered from a pinned successful host
prepare execution event in its original protected log, never a legacy_cwd
request field. The reviewed card pins the event bytes and provenance location.
That event is provenance only: the native task definition and security descriptor
must reproduce the entire frozen legacy digest using the old algorithm and the
recorded context. Reproduction uses explicit values, never chdir/hash search.
Enabled/state/instances are checked separately; they cannot substitute for
configuration identity. Unknown provenance formats refuse. This is a bounded
legacy migration adapter, not an API for accepting agent-reported task facts.

The existing source launch and child commands accept the explicit versioned
`EMH_FENCED_ROLLOUT_SUCCESSOR_CARD_V1`. It includes the original card and pinned
original file, fresh FENCED raw control digest/revision, compatibility witnesses,
a new operation/request and explicit target. V1 supports a target identical to
the separately qualified management carrier; a different target refuses. No old
card bytes are modified and no new artifact inherits an earlier activation grant.

The sole new intent `V2_FENCED_HANDOFF_SUCCESSOR` only changes the handoff marker
and increments guard revision. Its source remains WRITE_BLOCKED/containment.
`EMH_FENCED_ROLLOUT_SUCCESSOR_V1` preserves the entire old marker, proof, reserved
operation, original target, original card digest and the FENCED control digest.
Only V1/V2 predecessor markers qualify; nested successors are not accepted.
The original operation stays pending until ordinary handoff PREPARE creates the
new blocked operation. There is never a pending-null/writable intermediate state.

Both edges retain request lifetime exclusion, installation and store locks, raw
CAS, current zero-effect proof and management image checks. Recovery task checks
cover all generation/legacy/suppressed tasks, including absence expectations.
Legacy identities are rederived at use; only the new generation and suppressed
task bindings receive stable identities. The original frozen fields are retained.
Old reserved requests are revoked alongside the original first request. Exact
successor replay resumes; conflicting cards or successors refuse. PREPARED replay
does not perform another mutation or reopen a later containment.

Read-only preflight works on FENCED state using the same successor binding and
task checks. It provides no lease or reusable permission. Execution and every
successor control commit repeat current task, store, permit and identity checks.
Path/image/security admission remains unchanged. Actual live execution requires
a separately approved exact successor card after candidate delta review.
