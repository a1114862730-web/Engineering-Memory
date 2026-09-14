# Bootstrap verified read reuse candidate

Authorization: `EFR-44C257A54B642556B944DD5F1FCABFD8`.
Source baseline: `e1a1374d91ca44390078c5c6d0aa0f5cde967776`, tree
`fd3dc86d1f5af1d16043aa070f60657683d31e4b`.
This package does not authorize production activation, master integration or push.

## Entry policy and ownership

Only formal CLI `bootstrap` opts into the existing `restore_mode(True)` context.
The previous default was false; the MCP generation switch retains its configured
meaning, including explicit disabled/full replay behavior. Other Canonical
consumers keep their existing policy. Restore eligibility, Journal proof,
checkpoint binding, state/room/schema checks, legal tail handling and fallback
remain in the existing adapter and frozen runtime. No JCS or validator changes.

An authenticated MCP Bootstrap creates its read scope after Actor authentication
and before the existing project membership check. That check still runs on every
request. CLI owns the scope around its normal composition. Nested composition
borrows the same verified Canonical session; a new authenticated request always
gets a new scope, even for the same Actor and project. Different roots, threads
or asyncio tasks cannot borrow it. Exiting or cancelling the owner closes all
handles and clears the ContextVar, including exceptional paths and retained
context copies. The existing FIFO and cancellation/join behavior are unchanged.

Only the request's derived state-digest scalar is reused. CandidateStore.all(),
detach_json_snapshot, entity JSON detachment and returned Bootstrap objects are
unchanged. No process cache, global digest cache or deferred loading is added.

Source fingerprints bracket the entire owning read request. They include Journal
and head content, checkpoint file generations, DB/WAL generations, the atomically
published Candidate file identity/size/timestamps, project registry and readmodel
manifest/catalog. They are invalidation
witnesses, not evidence that authorizes restoration. Only the existing verified
open establishes authority. A changed source prevents READY; equal revision
labels are never manufactured. SHM reader-table writes and absent/empty WAL files
are normalized without accepting committed WAL changes.

The restore adapter also reuses the existing runtime read-only snapshot helper.
Plain SQLite `mode=ro` could create transient WAL/SHM files for a quiet store;
the existing helper already binds quiet/live classification to a pinned database
generation. Its algorithm is unchanged. If an admission check has already failed,
an additional end-of-request drift keeps that first NOT_READY diagnostic and adds
an explicit CANONICAL_REVISION_MISMATCH warning; it never upgrades a result to READY.

## Health and diagnostics

`build_projection_health` contains the original Canonical, SQLite, FTS and
readmodel checks. Public `build_health` uses it and still computes all Candidate
queue and Receipt audit fields. Projection inspection consumes that exact subset
without computing discarded operational/history fields.

CLI `bootstrap --diagnostics` keeps the normal JSON on stdout and writes only
bounded timings to stderr. MCP logs one summary with the same correlation ID as
handler START/END. Queue wait, worker dispatch and service execution have separate
monotonic clocks. `request_total_ms`, `service_ms` and `bootstrap_ms` are inclusive
parents, never additive with child stages. Serialization is measured for CLI;
unavailable MCP/hosted segments are `NOT_MEASURED`. Restore telemetry keeps null
for phases not measured, and splits tail event work from final state validation.
The adjacent Receipt telemetry sum propagates unknown timings without changing
Receipt submission behavior.

## Frozen performance goals and evidence discipline

Before source edits the goals were CLI and MCP service medians <= 8000 ms,
at least 50% reduction from existing verified restore, one verified Canonical
open/Journal load/checkpoint validation per request, one Candidate all() and no
discarded Health Receipt audit. Generation checks still perform bounded file
fingerprints and metadata enumeration; they are not extra Journal replay or
checkpoint deserialization and must be disclosed separately in work counters.
The original plan predicted one checkpoint directory scan. The drift guard also
enumerates checkpoint metadata at both request boundaries, so the literal total
enumeration target is not met: the intended one full checkpoint JSON validation
is distinct from those two additional metadata enumerations. The original target
is preserved in PRE_EDIT_PLAN.json; this distinction must remain in the handoff.

The comparison input is protected snapshot C at revision
`journal:4be366505d3d9871e682438c4763e865c7622acb0c6fed3d37251dc83b47f89b`,
1683 Journal events and 1416 entities. The earlier phase-1 epochs are historical
evidence only. Source baseline and installed production source `19de936f...` are
separately bound. Timings use the same interpreter and complete data, sequential
bounded ordinary runs; counters are separate probes. A fresh process does not
mean OS cold cache. No percentiles are inferred from two samples.

The first scratch snapshot omitted nested Receipt envelopes. Its READY responses
contained navigation DATA_MISSING and all its timing samples are explicitly
INVALID_FOR_ACCEPTANCE. Originals are retained. The corrected snapshot includes
only exact Candidate-referenced envelopes and passed complete JSON equivalence
against the live admission readback before acceptance measurements restarted.
This was an executor fixture error, not a product performance result.

## Verification and review handoff

Direct tests cover full semantic equivalence and work counts; valid restore;
missing commitment/full replay; corrupt, missing, unbound or stale projections;
legal tail; real concurrent revision publication; Actor/project isolation;
retained/thread/task contexts; exception/cancellation cleanup; FIFO queue timing;
and intact CLI JSON. Existing restore, gateway responsiveness, public health,
Receipt and MCP protocol regressions remain required, followed by one official
full invocation. An inherited CAND-COPY failure must remain nonzero and is outside
this repair's scope.

The official full exposed the quiet-restore transient-file issue and an earlier
projection failure being replaced by the final drift diagnostic. Both are repaired
inside this write set and checked with the unchanged setup tests plus direct
regressions. The original full log remains 3 failed / 1178 passed / 10 skipped;
subsequent targeted results must be reported separately. The pre-full source and
measurements remain archived, and final measurements use release-candidate labels.

The review evidence directory is `D:\emh-bootstrap-investigation\repair-20260914`.
It retains original reports, plan/addenda, complete snapshot manifests, every
sample and probe, test logs, exact candidate commit/tree and local A/B artifact
verification in the final machine report. Artifact-only CLI testing uses a
scratch control-record fixture; the real selection/owner/artifact checks execute,
but no Scheduled Task is registered or started. Isolated HTTP MCP uses the
artifact interpreter and artifact module origins.

The real hosted Connector remains routed to the unchanged production artifact.
Its baseline is a separate observation; candidate hosted acceptance awaits an
explicit activation/routing gate. Isolated MCP must not be reported as hosted
acceptance. DeepSeek's replay-attribution/watchdog addendum and independent
candidate review remain Controller-owned gates; this patch does not resolve or
modify watchdog, /api/health semantics, JCS or scheduling.
