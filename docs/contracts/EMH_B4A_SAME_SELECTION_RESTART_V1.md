# B4-A same-selection restart contract V1

Authority: original GOVERNANCE-APPLICATION-AND-B4A-IMPLEMENTATION-1 plus ENTRY-WRITESET-ADDENDUM-AND-CONTINUATION-1. This is a forward development contract; it does not enrol or deploy production policy. Source base 1b95912a9e74f58b47a2a67273793297bee144db, product parent7c11833. Existing42 sealed member identities remain ordered and unchanged; exactly7 appended, total49/production46/bootstrap1/reserved2. Full names and digest: tests/fixtures/c4/b4a-restart-forward-taxonomy-v1.json. Historical45 was a report inaccuracy; historical overlays remain immutable.

## Persistent shape and authority

Optional top-level restart_policy, version EMH_SAME_SELECTION_RESTART_V1; closed fields policy_id/enabled/epoch/binding/causes/max_attempts/used_attempts/attempt/revocation_reason. Binding contains owner_sid, current selection digest, controller digest, production digest, generation digest, completion digest and installation root. No PID, boot or incarnation in stable binding; raw control SHA is each write's CAS only. Causes LOGON and SAME_SELECTION_PROCESS_EXIT, max3, continuous stable reset600 monotonic seconds. Policy absence is denial. Only formal local enrol may introduce policy; controller cannot enrol. Existing owner/carrier/store and terminal-history proof required. Configure is never public MCP approval.

Attempt closed fields id/epoch/number/cause/stage/incarnation/failure. Stages PREPARED→RESIDUE_RETIRED→SPAWN_RESERVED→CHILD_READ_READY→COMPLETE, or FAILED. Own pending uses the existing start shape with id matching attempt, before=target=current, retirement empty and stage intent. Other pending is read-only classified; never cleared or converted. Same attempt resumes before spawn; a durable spawn reservation with no matching surviving child is failed, not silently replayed. Subsequent permitted attempts consume another budget unit. Known child/responses are reconciled before any new spawn. Unknown process/listener or reused identity denies without killing it.

## Exact transition table

All writes use existing Installation.save under retained installation lock and fresh raw control CAS, revision+1, no second writer. Structural validation covers both sides. Unlisted fields frozen. Every new edge is checked by exact reconstructed proposed record, then physical writer proof. Failure codes are closed RESTART_* codes, control CAS retains CONTROL_DIGEST_CONFLICT.

|Intent|Before→after|Only permitted projection and machine proof|Crash/rejection|
|---|---|---|---|
|V2_RESTART_POLICY_ENROL|V2_WRITABLE, no pending/op/migration, real completed rollout → same mode with enabled policy|restart_policy, guard.revision; selected exact carrier, original Owner, enabled exact tasks, fresh full generation, real historical Candidate/Canonical proof; explicit expected SHA|No policy before commit; same stable binding after. RESTART_ENROL_PRECONDITION / RESTART_TERMINAL_*|
|V2_RESTART_POLICY_REVOKE|existing policy → disabled, epoch+1, WRITE_BLOCKED|policy enabled/epoch/revocation_reason; guard.mode/revision; only own pending may clear and own attempt fail; other pending unchanged|Late workers reject old epoch, no reopen. RESTART_REVOKED|
|V2_RESTART_BEGIN|enabled policy, no pending/op, writable or own failed blocked, used<3 → PREPARED/start pending/blocked|policy.used_attempts+1/attempt, pending, guard.mode/revision; stable binding, enabled tasks, retained runtime-owner and exact controller; LOGON or observed child exit|Budget before spawn; repeat pending same id observes same attempt. RESTART_BUDGET_EXHAUSTED / RESTART_OTHER_PENDING|
|V2_RESTART_ADVANCE|own active attempt → next adjacent stage|policy.attempt.stage, guard.revision only; stable epoch/id, owner/task, residue proof or exact runtime/read-ready for stage|Same op/id retained; no same reservation second spawn. RESTART_STAGE_CONFLICT / RESTART_IDENTITY_CONFLICT|
|V2_RESTART_ACCEPT|CHILD_READ_READY/blocked/own pending → COMPLETE/writable/no pending|policy.attempt.stage, pending, guard.mode/revision; fresh full generation under writer lock and exact runtime incarnation|Lost response reads COMPLETE, no Receipt replay. RESTART_GENERATION_NOT_READY|
|V2_RESTART_FAIL|own active attempt/blocked, or COMPLETE/no pending with exact child death → FAILED/blocked/no pending|attempt.stage/failure, pending, guard.mode/revision; owner/epoch proof, only own matching pending; COMPLETE arm additionally proves the exact recorded child dead|Budget retained across boot/login; diagnostics not force-writable. RESTART_ATTEMPT_CONFLICT|
|V2_RESTART_STABLE_RESET|COMPLETE/writable/no pending → used0/attempt null|policy.used_attempts/attempt, guard.revision;600 continuous monotonic seconds in same live controller and exact runtime, full generation rechecked|No wall-clock/boot-derived reset. RESTART_STABILITY_NOT_PROVEN|

Existing sanctioned transitions retain their old exact branch authority. With policy present, a legacy mutation composes a deterministic disabled policy/epoch+1 in the same transaction; old authority is evaluated on records with only the new optional policy removed. It cannot add, edit or re-enable policy. Existing unknown/reserved intents remain denied. Explicit stop during own recovery uses narrow revoke and owned child cleanup; no business pending is repurposed. Selection, maintenance, containment and migration cannot retain a live stale permit.

## Acyclic startup dependencies

1. Controller: retained runtime-owner → exact selected controller/task/Owner and stable policy → BEGIN, reserve budget, guard blocked. Every authority boundary rechecks epoch/id; no control lock held while waiting on other roles.
2. Gateway: exact new private child + durable launch intent/runtime identity → existing local read-ready while ordinary writes remain blocked.
3. Console: formal server entry proves selected artifact, roots, own task/process and current attempt/epoch; waits at most60s for Gateway local read-ready (not final generation). Existing valid token read with original security.read_token; missing/invalid fails before create/log/PID/service. Revocation rechecked at entry side effects; no recovery-to-initialization fallback.
4. Tunnel: original wrapper proves same binding/task/process and Gateway ready plus Console task identity; waits at most60s, then original dependency/credential/child contract. Does not wait for itself or full CONVERGED. Public network readiness independent.
5. Only after all original Gateway+Console+Tunnel generation checks pass does RESTART_ACCEPT open normal writes. Entry processes never open control or consume separate budgets.

Original explicit initial rollout remains separately admitted through its exact pending lifecycle; a rejected recovery never falls back to it. Source/development Console initial configuration retains prior independent behavior. Packaged installed mode cannot opt out by caller flags/environment. Explicit wrong control/root rejected. No credential bytes enter logs or Canonical.

## Historical completion

No pending/op/migration or current containment at enrol. Validate untouched marker/completion formats, marker successor operation/fingerprint/target links and predecessor; completion revision chain and controller/production/generation digests. Current selection may differ only in selection_id after legal same-artifact select_application/resume; actual completed launch/runtime proves that current selection at enrol. Recheck approved Candidate, exact canonical_refs, ingestion report approval, source.bin digest, checkpoint membership, committed event ids and memory/provenance/project bindings read-only. No historical marker deletion, old first-write reuse or finalize replay. Malformed/missing/contradictory proof denies.

## Exact implementation paths

Product: console/console_runtime/{installation.py,restart_policy.py,same_selection_recovery.py,server.py,tunnel_resident.py}; console/emh.py only if needed beyond existing installation dispatch; generation_convergence.py/mcp_server.py/receipt_gateway.py only the original-card directly needed admission adaptation.

Contracts/packaging: this file docs/contracts/EMH_B4A_SAME_SELECTION_RESTART_V1.md; runtime/private_runtime_manifest.json; tests/fixtures/c4/b4a-restart-forward-taxonomy-v1.json; tests/fixtures/c4/MANIFEST.sha256.

Tests: tests/console/test_b4a_restart_policy.py; test_b4a_restart_entries.py; test_b4a_same_selection_recovery.py; test_c2b_write_intent_transition_policy.py; test_c2b_c4_phase_b_overlay_conformance.py; directly affected existing packaging identity count fixtures under original allowed test paths (record exact discovered paths before editing). External lab/evidence scripts remain under the existing b4a-implementation evidence directory.

Discovered exact packaging count dependency: `tests/console/test_private_runtime_distribution.py` pins100 application files; the two declared recovery modules require102. Only that exact count is adjusted, under the original packaging-test authorization.

Official full on baa6e74 discovered a second historical taxonomy census in `tests/console/test_selected_artifact_recovery_policy.py`. Its original recovery-member and23 legacy-fence checks remain; the current census is49/46 and the seven new restart intents have their exact new refusal code checked separately from the preserved old-member refusal codes. No frozen historical fixture or selected-artifact recovery implementation changes.

## Verification and limits

Deterministic wrong bindings/no-policy/revocation/concurrent stop/late worker/budget/stable reset/crash+response-loss/owner try-lock/PID reuse cases; actual entry token positive and negative controls; historical PREPARED+completion real chain; real private artifact/MCP ordinary Receipt+Canonical twice, disclosed synthetic Scheduler/boot. Clean commit official full, official builder/identity closure, UNSELECTED materialization and final-location read-only preflight. No production enrol, control/task/service changes, reboot, push, master product integration, parent P6 or repeated B1 closeout. Independent implementation review follows candidate delivery.

## Verified entry-order correction

# B4-A entry-order refinement

The actual admit_entry loop on a31cd7a rejects a Console login trigger that precedes BEGIN: RESTART_ENTRY_CONTEXT_CHANGED after one stopped observation. This is an implementation defect in the already authorized multiple-trigger-order contract, not additional recovery authority.

Precise repair in same_selection_recovery.py and direct tests only: while waiting without protected side effects, validate stable selection/controller/generation/root policy binding and captured epoch, exact role task/process, and own-recovery-or-no-pending. Do not freeze an old/nonexistent attempt during that observation window. Once Gateway read-ready is physically established, acquire the existing short installation lock; reread all bindings; validate launch/runtime coherence; seal exact operation and incarnation. After sealing, every protected entry effect retains strict operation/epoch/incarnation checking and never rebinds. Initial rollout's original operation binding stays separate. No wait under the installation lock; timeout remains60 seconds; other pending, revoke, selection/generation change and role identity change deny. Failed/unknown runtime cannot be sealed.

No persisted shape, WriteIntent member, budget, credential creation, writer admission or authority change. New exact tests: Console/Tunnel before BEGIN, completed old instance before new BEGIN, interrupted old attempt before next allowed attempt, runtime readiness drift at seal, revoke/binding/task change during wait, timeouts, and late operation/incarnation changes after seal. Existing real entry credential positive/negative tests remain.

Related exact code inspection: the initial rollout controller was already monitoring its child when local enrol occurs. Its existing child-exit arm still raises UNEXPECTED_CHILD_EXIT_NO_RESTART. Add the necessary narrow bridge in installation.run_controller: after that retained child's actual death, fresh enabled same-selection policy plus no pending allows the same retained controller to enter the new runner with SAME_SELECTION_PROCESS_EXIT. Close only its own old Job/child first; the new runner re-proves all policy/death/task/owner bindings and uses existing BEGIN budget. New-runner failures never fall through to the legacy recovery publisher. Explicit revoked policy with no pending ends the old monitor and closes its own Job while preserving the control fence. Existing explicit stop/transfer pending remains on the original path; other pending is never reclassified. This realizes the already authorized process-exit cause for an initially enrolled installation, not only an instance previously launched by B4-A.

First failure is preserved in entry-order-first-result.json. Official full2 and its source identity will be preserved; final full/build must bind the corrected commit. No production action.

# Real artifact entry observation correction

Candidate f05e227 / artifact405b73ad reached actual Console and Tunnel main entries under private pythonw processes in isolated b4ac1. Both failed because `Installation.observe_v2(..., launch_readiness=True)` requires the controller's retained runtime-owner, which role entry processes intentionally do not own. Source tests had mocked that wrapper and did not expose the contract violation. Original raw Console traceback, Tunnel sanitized error and failed activation result are preserved.

Exact repair: only the EntryPermit/admit_entry calls use the public `Installation.observe_v2(record)` path and explicitly require LAUNCH_COMPLETE when sealing. The controller's internal waits continue to use its owned launch-readiness path. Existing run_controller publishes LAUNCH_COMPLETE before its G3 waiting stage; the new runner publishes it before CHILD_READ_READY and before waiting on full generation. Consequently Gateway public read-ready → Console → Tunnel → full generation stays acyclic. No role receives a runtime-owner lease, no private ownership check is weakened, and no credential or generation requirement is bypassed.

Tests retain the real Installation.observe_v2 wrapper and replace only its OS-backed observation implementation, so using the controller-only flag again fails with missing owner instead of being hidden by a broad mock. Exact valid launch intent status is LAUNCH_COMPLETE. Corrected source needs a new clean commit, official full, official build/qualification, and actual entry rerun; no PASS is inherited from f05e227.

The isolated failure cleanup committed WRITE_BLOCKED/containment. The cleanup CLI returned a PermissionError and is preserved as a failed stop command. Subsequent OS enumeration proved all four known isolated real processes absent and runtime records removed; no successful stop response is invented. Production control hash remains unchanged.

# B4-A bounded control-lock wait

Actual d82b8cb/1e68e93 isolated entries proved public readiness and two real process-exit recoveries, each followed by a distinct approved Canonical receipt. They also exposed a separate startup race: Tunnel's guarded spawn and Console's recovery seal used the control lock with its default zero timeout. Console-first login failed at EntryPermit.seal while the controller held the legitimate lock. First errors and the unchanged exact artifact are preserved.

Within the existing helper only, all B4-A recovery/entry control critical sections use the existing Installation.locked(timeout=5) interface. This waits for normal lock release for at most five seconds. It does not break locks, change the legacy lock implementation, grant another runtime-owner, retry a partially committed transition, or reuse stale authority. Every critical section rereads control and applies the existing epoch/operation/instance checks after acquisition. Waiting for other processes/generation remains outside the control lock. Configure CLI retains exact caller CAS and its current lock behavior.

Tests must use the real Installation.locked and WriterLock to hold the exact control lock in another execution context, then prove (1) release permits a valid sealed entry, (2) revocation before release prevents the effect, and (3) timeout leaves no effect. Existing controller and entry deterministic tests remain required. New source requires a new clean commit and exact full/build/qualification. Real fresh artifact login and recovery checks must pass; d82b8cb success does not count as acceptance of changed bytes.

Separate fixture correction: the test ProcessHandle adapter now exposes the actual native handle for real processes. The unmodified Tunnel attestation writer legitimately accesses this interface. Dead fixture task processes are checked with native wait handles before querying image identity. These are isolated test-carrier corrections, not product identity bypasses; synthetic Task/boot/credential observations remain explicitly disclosed.

# B4-A measured lock admission budget refinement

The first five-second finite wait remains fail-closed but is insufficient for ordinary simultaneous role startup. Exact packaged 37b17a45/dfc60eee Console-first LOGON failed at role seal, with no additional write admission. A second bounded, instrumented LOGON observed real controller lock spans of 3.047, 2.922, 2.984 and 2.719 seconds followed by Tunnel spans of 3.937 and 1.906 seconds. Consecutive legitimate critical sections can starve another role beyond five seconds. Instrumentation forwarded the original physical lock acquisition/release and did not change authority or payloads. Raw timing and first failures are preserved.

Set one explicit CONTROL_LOCK_WAIT_SECONDS=30 for the new B4-A helper's control-lock calls. This is a per-acquisition maximum; it grants no retry after a committed edge and no right to break locks. Existing entry readiness remains bounded at60 seconds, controller read-ready at30 seconds and final generation at60 seconds, with control unlocked throughout dependency waiting. Reread and existing epoch/operation/instance validation remain after acquisition. Revocation denies after waiting. The real lock timeout test must exercise the thirty-second bound. No legacy lock implementation or old lifecycle contract changes.

This refines a new execution timeout using measured contention; it does not change policy schema, exact49-member taxonomy, budget, stable reset, write authority, credential loading, or product phase. Corrected bytes require clean commit, exact full, build/qualification and fresh actual entry/login tests.
