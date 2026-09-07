# Journal-bound state commitment: isolated architecture trial

Task: `GPT6-HIGH-JOURNAL-BOUND-STATE-COMMITMENT-FIELD-TRIAL-1`.
Parent: `d74593b7821552735a177a8c14f1bb36f80bd837`.
Authorization: `EFR-C03672EB96C8FB127F6E20A747BE7A75`.

This document describes an opt-in experiment, not a production activation or
permission to migrate a live store. The formal CLI/MCP entrypoints remain off.
Journal is the sole authority. Checkpoint and SQLite agreement is insufficient.

## Persisted format change (explicit)

The existing `events.jsonl` digest chain can carry a `STATE_COMMITMENT` control
event with `event_schema_version: "0.2"`. Domain events remain version `0.1` and
the seven frozen entity schemas do not change. Mixed streams are supported by
the descendant reader. Engine-created checkpoints covering a mixed stream label
their event schema version `0.2`; the checkpoint record shape is unchanged.

The closed proof payload contains `proof_version: 1`, `prefix_sequence`,
`prefix_event_digest`, `genesis_event_digest`, `state_digest` and `scope_digest`.
The prefix must end immediately before the control event. Digests cover the
complete aggregate state and all Room entities, including project identities.
The event is part of the ordinary sequence/digest chain; it contributes no
entity, relation, decision, or domain transition. Technical event counts and
checkpoint-derived revision identities advance when a proof is published.
Receipt acceptance and `CANONICAL_COMMITTED` rules are unchanged.

An old store remains readable and writable by the new reader without migration.
Missing proof selects Full Replay. An explicit isolated bootstrap can later
append a proof and checkpoint without changing or dropping any domain entity.
Old binaries cannot read a stream containing the new event and fail closed;
this is backward data compatibility, not forward binary compatibility. No
automatic downgrade, deletion, journal rewrite, or live migration is provided.

The credential is discardable as an acceleration input: disable the fastpath
and reconstruct the same domain facts by Full Replay, or remove/rebuild SQLite.
It is not safe to delete bytes out of an append-only digest chain. A physically
torn committed Journal record is corruption and fails closed. Missing proofs in
legacy stores are distinct from destructive deletion of committed Journal bytes.

## Creation and independent provenance

Only the existing JournalEngine writer, holding the existing OS writer lock,
publishes proofs. Normal `append_event` rejects caller-supplied proof events.
The first proof scans fresh Journal bytes and independently replays all domain
events. Neither current `_state`, checkpoint state digest, nor SQLite establishes
that proof. Before append, complete caller state (including embedded entity
digests) must equal the independently proven state.

Later write sessions can retain an untrusted, in-memory serialized prefix
snapshot. It is neither a persisted cache nor a second authority. Before every
use the publisher scans fresh Journal bytes, checks the corresponding proof's
prefix/genesis binding, validates embedded entity digests, and matches aggregate
and Room digests to that Journal proof. It then semantically replays the actual
Journal suffix. If the snapshot fails, proof generation falls back to independent
Full Replay. Corrupting both the live state and snapshot cannot create a valid
credential while Journal remains unchanged. This implements Proof -> Commitment
-> Reuse; copying an unchecked state never qualifies.

Projection, FTS and ReadModel builders cannot independently publish this record.
SQLite applies it as a state-checked no-op while advancing metadata in the same
FULL-sync transaction. The existing pipeline already supplies the full missing
Journal event segment to downstream projection. No public tool/schema, auth,
confirmation, database, daemon, signing key, or alternative writer is added.

## Restore and failures

A restorable SQLite snapshot must bind a checkpoint whose Journal tip is a
supported proof event. That checkpoint's state digest must match the proof,
and SQLite's verified contents must match the same Journal-bound state. Behind
snapshots restore their proven base and semantically replay the verified tail.
Room scope remains independently checked against Journal Room events.

- Joint checkpoint + SQLite poisoning with unchanged Journal: reject.
- Checkpoint-only poisoning: reject or Full Replay rejection.
- Projection-only poisoning: Full Replay restores correct facts.
- Missing proof: normal Full Replay, including old stores.
- Unknown versions, bad prefix/head/genesis, ahead or committed corruption:
  fail closed. Wrong revision/scope/foreign projection cannot establish a base.
- Missing/corrupt disposable projection: Full Replay; rebuilding is explicit.
- Uncommitted partial proof: reads fail safe; existing writer recovery may
  truncate only that uncheckpointed partial tail and regenerate the proof.

Publication enlarges the existing append-to-checkpoint interval. If an enabled
read sees an uncheckpointed tail and final state mismatch, it may poll checkpoint
identity five times at 50 ms intervals. It rescans only after observing a newer
durable checkpoint, with at most two rescans. No read acquires a writer lock,
changes store bytes, resubmits a Receipt, or repairs history. Stable corruption,
abandoned writes and continuously moving generations still fail closed.

## Durability and bounds

Proof append uses the existing complete-line flush/fsync and atomic head update.
Checkpoint publication and SQLite WAL/FULL transactions retain their existing
durability. Process death releases the existing OS lock. An unchanged proof tip
is idempotent under repeated publication; duplicate receipt retry remains governed
by the existing Gateway. Windows power-loss durability remains best effort and
is not newly proven by process-death tests.

This threat model covers derived writer bugs with unchanged Journal, corruption,
wrong stores, partial writes and crashes. It does not claim resistance to a local
principal able to maliciously rewrite authoritative Journal bytes.

Journal chain scans remain O(history), with aggregate/snapshot checks proportional
to restored state size. Proof creation on legacy stores performs Full Replay.
Routine restores avoid historical semantic replay; routine proof publication
reuses a Journal-verified prefix and replays its suffix. There is no offset index,
epoch, bounded history claim, single-flight, partitioning or constant-time claim.

## Reproducible evidence

Use the existing project Python explicitly. Formal regression is
`tools/run_tests.ps1 -Python <existing-python> -Suite full` from this worktree.
`tests/console/test_state_commitment.py` and `test_projection_restore.py` cover
joint poisoning, generator and snapshot poisoning, semantic proof validation,
old/new/off/on, stale tails, project/store identity, read refresh, multiprocess
generation boundaries, real Receipt/FTS/ReadModel chains, and process-death cuts.

`tools/authority_bound_trial.py --lab <new-directory-under-worktree-sandbox>`
archives the exact parent source and runs three isolated worlds: parent Full
Replay, parent fastpath, and descendant authority-bound fastpath. W1/W2/W4 have
three samples each in rotated order. Growth uses 828/4140/8280 domain events,
three kernel samples per world/scale, plus growth Receipt observations. Every
sample clones an immutable seed; first-proof setup is separately timed. Each
accepted run is compared to its own independent Full Replay and checks Gateway
idempotency, SQLite, FTS and ReadModel. Independent worlds legitimately receive
different generated IDs, revisions and proof events; raw cross-world revisions
are not falsely claimed equal.

The report includes Variant A/B/C and five fresh-process publication cuts:
after replay, during proof append, after proof before checkpoint, after checkpoint
before projection, and after projection before response. Every cut verifies
restart and duplicate retry. Detailed results and final candidate identity are
recorded in the task's formal engineering receipt after validation.

## Measured field-trial result (2026-09-07)

All 60 completed samples passed their applicable full-Journal oracle and chain
checks: 27 W1/W2/W4 observations, 27 restore-kernel observations, and six extra
growth Receipt observations. Frozen seed manifests remained byte-identical.
The result is `MATERIAL_GAIN_RETAINED` for these isolated synthetic histories.

Times below are seconds, with three samples per cell and median aggregation.
W rows are the existing harness's whole-group wall time, including readiness,
queueing and completion waits; they are not a claim about a hosted client's SLO.

| Workload | Parent Full Replay | Parent fastpath | Authority-bound | Reduction vs Full Replay | Cost vs parent fastpath |
|---|---:|---:|---:|---:|---:|
| W1 | 17.086 | 2.037 | 2.393 | 85.99% | +17.47% |
| W2 | 21.896 | 3.024 | 3.674 | 83.22% | +21.51% |
| W4 | 50.587 | 6.769 | 8.970 | 82.27% | +32.51% |

| Restore kernel / domain events | Parent Full Replay | Parent fastpath | Authority-bound |
|---|---:|---:|---:|
| 1x / 828 | 4.377 | 0.216 | 0.247 |
| 5x / 4140 | 27.924 | 1.053 | 1.206 |
| 10x / 8280 | 60.811 | 2.165 | 2.457 |

Initial proof bootstrap (existing open + independent replay/publication +
checkpoint/projection binding) took 6.326 / 32.819 / 66.530 seconds. Those setup
times are separate from routine restore samples. A bound seed adds one proof
event to the stated domain-event count; active writes add further proof events.

Extra W1 growth observations (one per cell, not medians) were:
5x = 167.616 / 13.888 / 17.836 seconds and
10x = 188.469 / 20.541 / 24.937 seconds in the same world order.
Raw variation is retained. For example, W4 baseline ranged 31.698-51.723 seconds
and 10x baseline kernels ranged 33.447-65.199 seconds. Three samples with this
observed variation do not justify a constant-time or production latency guarantee.
The growth fixture primarily models a legacy-history migration; it is not a
measurement of years of densely accumulated proof records.

The first 5x baseline observation returned ACCEPTED but its post-validation
exceeded the experimental 240-second outer wait. That failed store and log were
preserved. One continuation used a fresh exact seed clone with 900-second outer
and 600-second worker wait caps. This changes only the harness wait budget, not
the selected parent source or measured product work. Completed samples were not
rerun or selected by speed. Baseline kernel timing is itself Full Replay; the
accelerated kernels additionally compare against their own independent replay.

Evidence is in the worktree's ignored `sandbox/authority-bound-field-trial-1/`:
`report.json` SHA-256:
`0e8e75b25cf8254d9de8fdf48422820defa98e53f2059edf65b3dc33bd8719ea`.
It includes initial Variant A/B/C, five publication cuts, an additional stronger
Variant C retaining checkpoint binding, exact parent archive hash, final runtime
source hashes, all successful raw observations, and the original harness friction.
The stronger C restores correct Journal state by `PROJECTION_INTEGRITY_MISMATCH`
fallback, with unchanged Journal bytes. Final targeted proof tests: 30 passed.

Final formal full regression exited 0: unittest groups 53 / 245 / 271 passed;
the targeted pytest stage passed 9; the full Console/MCP stage passed 569 with
two existing dependency warnings. Schema v0.1, Goal0, ReadModel release validation
and CLI entrypoint checks passed. Logs are under
`sandbox/authority-bound-validation/`; no dependency was installed or changed.
