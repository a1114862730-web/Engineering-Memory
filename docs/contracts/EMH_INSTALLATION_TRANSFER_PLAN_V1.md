# Proposed transfer plan and existing operation recovery

`installation plan-transfer` is a read-only proposal for externally approved
artifact bytes. `installation plan [--operation-id ID]` retains the existing
pending-recovery contract and `NO_PENDING_OPERATION` result. Proposed artifact
arguments on recovery `plan` are rejected explicitly; they are never ignored.

## Inputs and authority

Use the existing archive, external archive/manifest SHA-256, predecessor
`--replaces`, release order, layout, data/run/config roots, port and
projection-restore arguments. The current installation control root remains
the only installation record authority. Python callers may also supply the
existing test-specific task name and locator path to both proposed planning and
Select. CLI discovery is `python -m console_runtime.installation --help` or
`emh installation --help`.

`plan-transfer` and `select` share `_transfer_eligibility`. Archive trust and
closure verification is owned by `artifact_verification.verified_archive`;
neither planning nor qualification executes proposed target code. Materialization
uses the same verifier and rechecks member bytes through the verified open input.
Current artifact integrity, stores, Task/security/process/listener/locator
correlation, predecessor, release floor, persistent routes and protocol are checked
before target materialization. Select repeats qualification inside its existing
operation lock, and reobserves before persisting intent after materialization.

The optional `--expected-current` is an optimistic source compare condition from
the plan. It binds the observed control record and source runtime identity. It
does not grant authority, replace fresh qualification, or carry a cached Plan into
execution. A changed snapshot fails `PROPOSED_SOURCE_CHANGED`. External artifact
digests remain independently required at execution. Task or artifact corruption
fails its owning identity/trust gate even without a fingerprint.

## Output and evidence limits

- `source` and `proposed_target` bind the current installation and proposed bytes.
- `checked_now` reports completed trust, compatibility and current checks.
- `execution_preconditions` includes Owner authorization, client quiescence,
  entry pause/drain and fresh qualification under the operation lock. Running
  Gateway or Tunnel alone is not a planning failure. The planner does not operate
  Tunnel or clients, and does not claim their quiescence has been proved.
- `planned_changes` includes materialization, fresh intent, graceful source stop,
  target registration/security reconciliation, activation and commit.
- `later_verification_gates` explicitly defers materialized ACL, released source
  ownership, target security/incarnation/readiness and business readback.
- `prohibited_changes` excludes persistent data moves, credential/authority
  changes, legacy maintenance retirement and forced source termination.
- `operation_id` and `target_selection_id` are null. No pending is created.
- `plan_is_authorization=false` and `installation_mutation=false`.

Same artifact with consistent anchors and preserved routing returns `NO_CHANGE`;
Select creates no empty operation and does not advance the release floor. Existing
pending blocks a different proposal without replacing it. Untrusted or incompatible
targets and unknown owners return BLOCKED with no mutation steps. No-current fresh
installation can be described as `INITIAL_INSTALLATION`; an unmanaged legacy Task
is not silently adopted by this proposed-transfer entry.

Normal transfer allocates a new operation ID and target selection ID only during
Select. Install/resource roots change with artifact identity. Data/config/runtime
routes and their authority remain unchanged. Existing pending schema, legacy
recovery authorization, security policy and recovery decision semantics remain
unchanged.

## Side effects and interruption

| Boundary | State and recovery |
| --- | --- |
| Plan | No extraction, selection, Task, descriptor, locator, credential or lock metadata writes |
| Select lock | Existing operation lock may update its metadata; this is execution, not Plan |
| Materialized, no intent | Source remains selected; an unselected verified artifact may remain; inspect before another authorized selection |
| Intent persisted | Existing recovery Plan/Resume bind the new operation and original source incarnation |
| Source exited | Source exit and runtime-owner release are reobserved; no force fallback |
| Task registered, selection write absent | Exact target definition/security determines supported reconciliation or explicit block |
| Selected, not ready | Pending remains; recovery reobserves Task, listener and incarnation |
| Target ready, commit absent | Recovery verifies exact target and commits without blind restart |
| Commit result lost | Inspect shows no pending and exact running target; do not replay the completed transfer |

An artifact retained after a failed materialization/selection is not an automatic
rollback or progress record. Unknown ownership or failed target readiness remains
blocked for forward repair; no automatic rollback is promised.

## Verification

`tests/console/test_installation_consistency.py` covers shared qualification,
zero-mutation spies, snapshots, stale source/target/Task/pending, routing rejection,
same-artifact no-op and existing recovery behavior. Windows tests use disposable
Task names only. `scripts/r6_installation_acceptance.py --normal-transfer` uses
the exact old artifact's coordinator to establish synthetic source intent/setup,
the candidate coordinator to activate it, and then the candidate to plan and
transfer to its own artifact. Source and target Gateways run in their own private
artifact Python. Authenticated synthetic Actor/project/health readback and authority
file hashes prove unchanged business facts; no production credential is used.

The coordinator is materialized outside the installation's artifact directory;
the proposed target directory must be absent before Plan. The default normal
acceptance performs one uninterrupted Select/Resume. With
`--interrupt-normal-transfer`, the driver injects interruptions at materialization, intent,
graceful exit, Task registration, selected persistence, readiness and final commit.
It uses real Task/process/port transitions, retains source artifact bytes and tests
target graceful stop/start. Existing `--layout legacy --old-target-*` mode remains
the separate compatibility fixture for original pending/security reconciliation.
Neither fixture grants production deployment or non-elevated-user acceptance.
# Deployment profile inheritance

The versioned LOCAL_CORE contract is defined in EMH_DEPLOYMENT_READINESS_V1.md.
Deployment and personal/team governance are separate. A transfer or later
upgrade inherits the persisted source deployment; caller flags and missing
Tunnel material cannot silently choose a weaker mode. Existing host V1 retains
FULL semantics. Unsupported mode changes fail closed rather than create a
second Installation writer or repair control JSON.

NORMAL local migration uses the explicit local card and existing retirement,
reserve/bind, first-request and recovery machinery. New deployment contracts
need a newly qualified runtime; frozen e821/76a/d9 retain their exact contracts.

## Selected Setup local-write lifecycle

The exact `guard.local_write` subtype uses its original V1 same-process runtime
identity under V2 control. It does not imply a controller-child generation or a
persisted LOCAL_CORE deployment contract. The amended start/stop connection is
specified in `EMH_SETUP_FIRST_WRITE_CONTRACT_V1.md`.

Only existing start/stop pending and REQUEST/STOP/RESUME intents are used. An
immutable RAW source proof, bound by the existing operation ID, preserves the
original local authority while the ordinary old-reader-compatible V2 guard is
WRITE_BLOCKED. Sole-writer, lifetime lock, store locks, RAW CAS, selected artifact,
Owner/root and data evidence remain required. No general transfer, uninstall,
new generation, flattening or Owner authority is granted to this subtype.

The formal management entry is the qualified private runtime's actual
`console/emh.py installation stop --control-root <exact-root>` (and the existing
status/plan/resume/start actions). It uses its original Installation API and
private COM cache scope. A reviewed successor manager may retire an exactly
verified old same-process runtime without pretending that its own code is the
old selected application. The management artifact and the selected application
remain distinct, with exact member manifests and loading identity independently
checked. New bytes are not applied to an existing Task/control before their
required artifact qualification.

An existing frozen application must actually accept the pending and its
operation-bound graceful request. This format check is separate from Native
retirement. Neither disabling a Task nor a format-only test proves process exit.
After a qualified normal retirement, the old artifact and complete data/history
remain. Restart of the amended local subtype requires a qualified runtime that
implements this contract; do not silently restart an old interpreter as if it
had acquired that capability.

For installed ordinary CLI routing, the explicit `EMH_CONTROL_ROOT` is carried
into the original selected-root verifier. Empty, relative or nonexistent values
fail closed; absence preserves default discovery. Existing artifact/Owner/root,
pending and migration-read-only checks are retained. Cache scope binding uses
the existing qualified-root API, not a HOME alias, ACL bypass or shared cache.
