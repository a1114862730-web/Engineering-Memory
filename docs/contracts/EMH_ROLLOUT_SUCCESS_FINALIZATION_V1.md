# Rollout success finalization V1

Authority: Owner ruling `EFR-CD90F8335A874B0929F9E68F802A8175`.
Scope: one forward exit from the existing V2 first-write rollout. No production
activation is authorized by this development contract.

## State and command

`first_write_admission_open -> first_write_attempt_bound -> WRITE_BLOCKED`
retains the original exact request permission and `block_writes` cleanup.
`installation finalize-rollout --operation-id ... --expected-revision ...
--expected-control-sha256 ...` verifies the selected controller carrier, boot,
runtime ownership/convergence, CandidateStore physical identity and suffix, exact audit INTENT,
Receipt bytes, approval-bound ingestion result, and committed journal/checkpoint
provenance. It then uses `Installation.save` with the sole new intent
`V2_ROLLOUT_SUCCESS_FINALIZE` and raw-byte CAS.

The commit simultaneously sets `pending=null`, sets `guard.mode=V2_WRITABLE`,
advances the guard revision once, and persists `rollout_completion` with version
`EMH_ROLLOUT_COMPLETION_V1`. The extension binds installation, project, rollout,
selection, controller, generation, production roots, boot, audit attempt, Receipt,
request fingerprint, Candidate, Canonical references and the exact source control
digest/revision. Old records without the extension retain their reader contract.
Unknown extension shapes fail closed. Existing intents cannot mint completion.

The first Receipt's checkpoint is verified as historical membership of the
current journal; it need not remain the latest checkpoint. Finalization consumes
already committed evidence and does not submit a prerequisite Receipt. The
executor records the result normally after the control commit.

## Locks, replay and interruption

Lock order is request lifetime (`control/first-write-scope`) -> installation
control -> CandidateStore -> read-only Canonical. The scope lock is an OS lock
using the existing WriterLock primitive, not another authority or data store.
It encloses the entire original request context, including cleanup. Finalization
attempts that lock without waiting before taking the control lock. Therefore it
cannot overtake an active or delayed finally, or deadlock waiting under control.
The control writer also requires the actual retained lifetime and store locks.

Pre-commit failure leaves WRITE_BLOCKED; post-commit response loss is recovered
from the versioned completion in the same atomic record. Exact duplicate completion
returns ALREADY_FINALIZED with **no write**. Later containment can block writes
normally; replay reports the present blocked mode and cannot reopen it. Binding
changes refuse replay. This is not a force-writable or generic clear-pending API.

Receipt ingress performs generation preflight before the first attempt is bound.
Only the exact `first_write_admission_open` production path can reach that
read-only preflight without ordinary mutation admission. Candidate mutations
still require the existing execution-bound attempt and request fingerprint.
All other callers retain ordinary admission. No HIGH or authentication rule changes.

## Verification and limits

Tests exercise real Receipt, approval, Candidate and Canonical paths in isolated
Windows worlds. Synthetic boot/task/carrier observations are explicitly test
fixtures, not proof of a host cold boot or live deployment. The external worker
also runs from packaged Python and performs two distinct follow-up Receipts;
a second OS process proves restart persistence. No mocked APPROVED result or
direct writable fixture mutation substitutes for the successful transition.
Crash tests terminate an actual worker before and after the atomic control save;
a new process must release/reacquire the OS locks and complete or replay exactly.

The new runtime must receive independent delta review and a new exact activation
binding. Historical review of `4aa5c328...` remains historical; it does not approve
new bytes. This change does not introduce a maintenance plane, alter Canonical
formats, close P6, change MAINLINE_NAVIGATION, or consume a cold reboot.
