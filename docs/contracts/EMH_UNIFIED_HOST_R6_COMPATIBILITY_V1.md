# Host and R6 compatibility contract

This integration retains the committed host upgrade, successor, unbound-request
correction and restart capabilities, together with the R6 setup-write and lock
handoff corrections. It does not equate host qualification with Guest acceptance.

The historical 67 intent names retain their exact order. The four existing R6
setup intents follow them, giving 71 members (68 production, one bootstrap, two
reserved-denied). Historical taxonomy fixtures and their pinned digests remain
historical evidence. The pre-setup reader test pins its immutable predecessor;
moving HEAD is not a historical implementation.

## Completed upgrade as a later source

The existing committed-upgrade card and intents accept either the previous
completed rollout or a physically proven completed upgrade. The source must be
writable with no pending operation or migration. An enrolled restart policy must
match that source and have no unfinished attempt. An active, revoked, malformed
or mismatched source remains outside support. The next request must differ from
every retained predecessor request by both receipt ID and fingerprint.

Reservation preserves the old-readable stop shape and deterministically revokes
the old restart policy through its existing revocation semantics. The old owner
retires its own child. Target binding requires the same card, retired source
Tasks, absent runtime owner, physical historical receipt proof and the existing
store/journal locks. The exact original source, including its policy and upgrade
history, remains inside the next card. The old policy is removed from the active
root only in this exact binding transition: it cannot authorize the new selection.
After the new first request and completion, restart uses the existing explicit
enrol action with fresh control digest, runtime convergence and terminal proof.

No new writer, card field, state machine, approval identity or intent is created.
The inspected policy projection includes the deterministic predecessor-policy
revocation/removal; it does not permit arbitrary policy edits.

## Bounded record capacity

Legacy/unknown control records remain limited to 128 KiB. Existing successor and
unbound-request records, and a committed upgrade retaining
a completed predecessor upgrade, have a finite 1 MiB limit. Runtime side records
remain at 128 KiB. Parsing capacity is not structural validation or authority.

Read, save and Windows atomic replacement observation share compatible limits.
Preflight computes the actual reservation and target binding before source
retirement, requires the bridge to fit its source format and reserves 64 KiB in
the target for completion/restart metadata. Oversize records are rejected; history
is not truncated or rewritten. This is a bounded integration measure, not a claim
that recursively retained history can grow without limit. Successor/correction
plan fills the observed proof before sizing; a null-proof template is not the
actual target. Source construction, parsing and a passing full test suite alone
do not prove that the real writer can persist the target.

## Upfront switch statement

Before activation, the execution package must disclose these facts together.
This section exposes existing responsibilities; it grants no additional authority.

| Item | Required statement and evidence |
| --- | --- |
| Identity | Exact host/Guest, control root, source record digest, source commit, target artifact/manifest and operation. Host acceptance never implies R6 acceptance. |
| Effects | Identity-matched old roles retire; the new roles start; control records change through the sole writer. Bounded service interruption is expected. Git integration and Guest deployment are separate results. |
| Owner action | The existing unbound correction requires a real local Owner terminal to type the exact operation before the fence. No password is part of that confirmation. A preflight result is not permission. |
| Capacity | Both actual images must fit their format. Completion headroom is checked before retirement. The writer independently uses the same limit; history is never truncated to fit. |
| Success | Correct selected artifact, real first Receipt/Candidate/Canonical full readback, formal completion, ordinary named writes and bounded RUNNING plus CONVERGED observations. Window closure and Task Running alone are insufficient. |
| Recovery | Before a durable fence, failure grants no retirement. After the exact fence, the same operation resumes from fresh effect evidence without repeating its Owner confirmation. Unknown effects require readback, never a new request key. |
| Wait limits | Existing correction control-lock waits are 10 seconds, old Gateway retirement wait is 40 seconds, and quiescence retry budget is 45 seconds. These are individual bounds, not a guaranteed total deadline: synchronous Windows COM calls are not preempted by these timers. |
| Stop boundary | Changed card/source/target, unknown durable effects, revoked authority or unsafe recovery stops the affected action. No forced kill, lock deletion, credential/ACL changes or selected-artifact hot patch. |

Qualification must include a structurally valid record larger than the old
256 KiB threshold traversing real isolated save/bind. Correction coverage must
also traverse first write, full readback, finalization and two ordinary writes.
OS process/Task observations and local-Owner fixtures must be marked synthetic;
they are not proof of native Scheduler acceptance. Oversize and insufficient
completion headroom must be refused in preflight without changing the source.

## Evidence required

The combined regression exercises two real isolated Receipt/Canonical upgrade
completions, predecessor preservation, exact policy revocation, re-enrolment and
an ordinary follow-up write. OS, Task and artifact preparation are disclosed
synthetic fixtures. Negative cases cover active/revoked/mismatched sources,
replayed requests, changed history, policy deletion and capacity exhaustion.

Before host activation: official full, immutable source/build identities, exact
current host readback and original-reader bridge compatibility, fresh formal
upgrade preflight, and bound first-request identity. Host activation and Guest
deployment remain distinct. New source is not evidence that R6 already runs it.
# Completed history after ordinary compaction

The live first-write finalizer still requires the exact admitted physical file.
Completed upgrade history instead proves the original approved Candidate, immutable
receipt bytes, ingestion approval, bound checkpoint, journal events and Canonical
provenance against the retained completion. It also rejects a file replacement during
that read. This matches the existing completed-rollout proof responsibility: ordinary
CandidateStore compaction may atomically replace a file while preserving every fact.

The host preflight observed a different inode under both original and new private
Python 3.11.9 readers. The actual historical replacement cause remains unproven.
A real isolated ordinary write with a bounded compaction threshold proves the product
counterexample; it does not retroactively attribute the host replacement to compaction.
No in-flight check, historical record, authority field or Canonical writer is changed.
