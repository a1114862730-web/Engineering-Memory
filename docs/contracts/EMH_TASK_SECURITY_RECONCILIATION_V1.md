# Task security reconciliation and existing pending recovery

This contract supplements the per-user installation lifecycle. It does not grant
production maintenance authority, change the V1 installation record, or authorize
security-policy changes. Construction and isolated acceptance are distinct from
reviewed artifact deployment and Controller-authorized production recovery.

## Security and concurrency boundary

All cooperating product select, resume, abort, start, stop and uninstall entry
points use the same installation operation lock and pending protocol. Scheduler
backend operations are internal primitives invoked under that coordinator lock;
they are not independent authorized name-only maintenance commands.

During maintenance, trusted current-user/administrator maintainers must avoid
noncooperating writes to the same Task. The product does not promise atomic
compare-and-set against an authorized external writer bypassing this protocol.
Having Task update/delete access does not automatically authorize security-policy
changes. Unintended low-privilege write/control access on the Task, Scheduler
folder or physical ancestry is a security conflict, not a trusted-writer exception.

Folder child-creation rights are distinct from replacement/delete-child and
WRITE_DAC/WRITE_OWNER. Object-inheritable untrusted Task-write grants are rejected.
Unknown descriptor/ancestry observations are not PASS. No global folder security
is modified, and no automatic elevation, privileged service or driver is used.

## Reconciliation gate

Within the installation lock, bind the persisted operation/selection, artifact
digests and protected closure, roots, Task name, action and arguments (including
control root and selection), working directory, principal/run level/logon type,
triggers and restart/settings to the original pending target's full identity.
The regenerated plan must equal the persisted target; never rewrite its hash.

`definition_identity` is a read-only projection of the actual definition under
the planned descriptor. It can recognize an interrupted registration, but is
NEVER sufficient for activation or a replacement for the actual full identity.

Security mismatch recovery is limited to a transfer of an existing installation
or explicitly authorized legacy owner, a disabled/quiescent target, and the
recognized inherited-registration descriptor profiles: current-user or
Administrators creator/owner, inherited Scheduler BA/SYSTEM rights, inherited
creator full access and the principal read ACE. Recognition uses the existing
semantic comparator, not raw SDDL equality. Other weak/missing/extra permissions
or owner patterns fail closed. This is deliberately not a general ACL healer.

The original planned policy remains current-user owner and full-access ACEs for
SYSTEM, Administrators and that user. No owner/ACE requirement is removed and
no change is made to the existing installation identity comparator.

Apply the planned descriptor through the official Scheduler security method,
then reopen the Task and verify full identity plus disabled/quiescent state.
Only an exact full identity can proceed to activation. A matching identity after
an earlier interruption is observed as complete without another descriptor write.

If a noncooperating replacement happens after the last pre-write check, the
path-bound Windows operation can affect the replacement. Detection after writing
is NOT prevention of that side effect. A failed readback or mismatch returns:

```yaml
reason_code: POST_WRITE_IDENTITY_CONFLICT # or POST_WRITE_IDENTITY_UNKNOWN
activation_allowed: false
security_side_effect: POSSIBLE_OR_OBSERVED
automatic_restore_descriptor: false
```

Setter failure with an uncertain outcome similarly preserves pending and reports
possible side effects. Permission denial is explicitly reported at registration
or descriptor application; no fallback relaxes the target or automatically retries.

## V1 recovery compatibility

Read the existing `EMH_INSTALLATION_SELECTION_V1` shape unchanged, including an
old coordinator's `transfer/selected` record. Preserve operation ID, selection ID,
target descriptor identity, artifact/roots and authorization semantics. No schema
upgrade, new operation, target rewrite, delete/recreate, or persistent repair flag
is needed. `resume --operation-id` optionally binds a caller to the exact pending
operation; ordinary request-to-resume continuation passes this expected ID too.

An old target artifact can remain selected while a reviewed newer coordinator
performs the repair. This is not a software upgrade of the target or proof that
the old target contains the repair. The acceptance driver loads the exact old
artifact coordinator/backend to produce its pending failure, then resumes it
with the new artifact coordinator, preserving the old selected target.

After descriptor success followed by interruption before progress, resume
reobserves full identity and skips the write. Partial/unrecognized security or
unreadable state blocks. Enable/start/readiness failures leave the same pending
operation available for explicit factual recovery; no automatic ACL restoration.

## Evidence ceiling

Task LeastPrivilege run level is not proof of a non-elevated configuring process.
Report fresh non-elevated installation, inherited Task update and permission
requirements separately. Current elevated-user success must not be extrapolated
to a standard user. When no suitable non-elevated carrier is available, retain
NOT_PROVEN; do not create accounts, request passwords, or manipulate saved VMs.

Candidate acceptance includes Windows disposable tests, old-format pending and
fault injection, unchanged security negatives, related regression, reproducible
private-runtime builds and artifact-only recovery. Production restoration still
requires independent review and a subsequent explicit Controller authorization.
