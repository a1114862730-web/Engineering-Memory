# TASKS_READY diagnostic successor V1

Development contract frozen before implementation, 2026-09-28.
Owner card SHA256: 27d67706cd5053071307752ffe23107ff281f39b2727e6752c56e5e1425eaedc.
Base 45574863a687cdc85005be3c67cf1c9451f305ff; cumulative review base
6d511956e2f0fae47a0333eaaa84284ae3f75306. No production activation authority.

## Exact implementation set

- console/console_runtime/upgrade_successor.py: dedicated versioned card,
  no-effect proof, retirement bridge, two writer intents, management entry.
- console/console_runtime/committed_upgrade.py: successor card validation,
  retained predecessor proof and versioned completion; reuse normal resume.
- console/console_runtime/installation.py: closed intent registration, writer
  proof dispatch, CLI dispatch, bounded run-failure diagnostic dispatch.
- console/console_runtime/native_startup_diagnostics.py: protected bounded
  diagnostic destination and sanitized task/process/operation context.
- runtime/private_runtime_manifest.json: include the two application modules.
- tests/console/test_upgrade_successor.py and
  tests/console/test_native_run_failure_diagnostics.py: affected contracts.
- tests/fixtures/c4/tasks-ready-successor-forward-taxonomy-v1.json and
  tests/fixtures/c4/MANIFEST.sha256: additive taxonomy evidence.
- This contract. Any additional directly affected path must be documented here
  before editing, with its actual call-graph reason.

Directly affected taxonomy consumers also in the exact write set:
tests/console/test_committed_v2_upgrade.py,
tests/console/test_b4a_restart_policy.py,
tests/console/test_c2b_c4_phase_b_overlay_conformance.py,
tests/console/test_c2b_write_intent_transition_policy.py,
tests/console/test_selected_artifact_recovery_policy.py. They currently compare
the complete runtime set to the previous 63-member tail. Preserve that exact
prefix and add the two-member successor overlay; do not change old fixtures.

tests/console/test_private_runtime_distribution.py is also directly affected:
the manifest closure grows from 103 to 105 members for the two dedicated
modules. Update that exact count and assert both new paths; preserve all
capability rejection assertions. First full failure is retained in evidence.

Measured production predecessor compact JSON is 112289 bytes. Retaining it
produces approximately 174418 bytes before the new proof. The existing 128 KiB
reader would refuse its own successor. That initial delivery permitted 256 KiB
for the exact new successor control version; this is historical capacity evidence.
The current host/R6 integration uses the shared finite 1 MiB limit for successor
and correction records, including the real control writer. Legacy/unknown records
and runtime side records keep their previous limits. Plan and frozen preflight
use the freshly observed proof to size the actual reservation and target, requiring
the source-readable bridge to fit and retaining 64 KiB of target completion space.
An oversized image is refused before retirement; saving independently enforces
the same format-specific limit before any durable write.

Canonical, Candidate and journal schemas/writers, general policy/identity/ACL
and loader contracts, dependencies, D1 helper, production and other worktrees
are excluded. Existing diagnostic candidate and first failures remain history.

## Scope and durable identities

Only one original EMH_COMMITTED_V2_UPGRADE_V1, TASKS_READY, WRITE_BLOCKED,
no attempt, no first_write, no completion, no restart policy, no guard operation.
The complete original record, card and first-request identities are embedded in
the new card. A different target and distinct first request are mandatory.
The new operation is control_digest(entire new card)[:32]. It never impersonates
the original operation. The old files are not edited. A second successor from
this version is outside support, rather than an unrestricted target switch.

The new card binds exact source bytes, owner/control root, clean registered
source commit/tree, archive/descriptor/manifest, release order, authorization,
store physical token, canonical revision, audit bytes/hash and boot identity.
Plan may observe a template with null proof; apply requires the complete frozen
proof. Preflight issues no permit and performs no persistent writes.

## Frozen transition table

| Intent / entry | Before | After / allowed differences | Physical proof |
| --- | --- | --- | --- |
| successor-plan/preflight | exact source | none | task identity and inactivity, no runtime records/listener, request/store/journal lock probes, Candidate + Canonical + audit + physical store proof, carrier qualification |
| V2_UPGRADE_SUCCESSOR_RESERVE | exact TASKS_READY source | original upgrade stage REVOKED; pending old-readable stop with new operation commitment; revision +1, WRITE_BLOCKED retained | qualified unselected manager; lifetime, runtime-owner, control, Store and journal leases; fresh proof; disable exact old tasks and prove no active/queued instances or writer cohort |
| V2_UPGRADE_SUCCESSOR_BIND | exact reservation derived from frozen card, no extra revision | new versioned upgrade record/card/operation/target/generation, TARGET_BOUND; revision +1 | same leases and proof; old tasks disabled, no instances/queued retries, no old readers/writers before new shape |
| existing V2_UPGRADE_TASKS_READY | successor TARGET_BOUND | TASKS_READY, revision +1 | exact old/new task definitions, disabled and inactive; partial migration is resumable |
| existing upgrade lifecycle | successor TASKS_READY onward | existing spawn/readiness/admission/bind/close/finalize | existing runtime, first-write and Canonical contracts, with retained predecessor history |

No write admission exists during either successor transition. The bridge is
accepted by the unmodified 6d51195 reader; the new card/version is rejected.
Reservation commits revocation of the old permit. Old resume cannot reopen a
REVOKED upgrade, and old-finally operation checks cannot affect the successor.
Containment/revocation or any revision drift invalidates the exact bridge.
The old first Receipt/fingerprint is rejected at the existing Gateway attempt
scope even after successor completion; this is a local successor dependency,
not a change to Receipt/Candidate or Canonical format.

## Lock and crash discipline

Acquire first-write lifetime, runtime-owner lease, control, Store, then journal;
never await the lifetime lease while holding control. Preflight only probes
existing locks without creating them. Apply re-observes all proof inside the
leases. Disable actions can be retried only against the exact frozen task
identities; no task process is killed. No new control shape is published until
retirement is proven. A crash before reservation leaves the old blocked source
with possibly disabled tasks. A crash after reservation resumes only that exact
card commitment. A crash after bind resumes the persisted new operation through
the normal public lifecycle. External containment always wins.

## Diagnostic ceiling

Coverage begins after Python/module/parser initialization, at the supported run
entry's caught exception. It does not reconstruct historical errors or capture
pre-interpreter crashes. Destination is the validated selected installation's
protected runtime-owner directory; caller-supplied arbitrary paths are refused.
At most 32 exclusive fixed slots, at most 8192 bytes per event, no overwrite or
rotation. Once full, fail closed for logging while preserving the original run
exit/cleanup. No exception messages, argv, environments, locals or user payload.
Creation identity and operation are recorded only from verified machine facts;
Scheduler instance identity may be unavailable and must remain explicit.

## Acceptance and claims

Unit fixtures do not replace unmodified ff7fd441 generating TASKS_READY through
its public entry. Native Scheduler success and known-failure experiments are
separate. Final full/build/qualification bind the final clean commit. The final
artifact may be materialized UNSELECTED and read-only preflighted at its final
location. Production successor/resume/enrol remains unauthorized. Historical
production startup reason stays UNKNOWN unless independent causal evidence is
obtained. Deferred EMH recording is explicit while the production Gateway is down.
