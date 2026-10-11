# EMH Setup Contract V0

Status: Phase III candidate contract. This document is a product contract; it
is not Canonical memory, a second authority, an installer implementation, or a
permission to initialize user state.

## 1. Runtime and state ownership

- `RUNTIME_NOT_USER_STATE = true`.
- Setup reuses the existing five-root Distribution model: Install, Resource,
  Data, Runtime, and Config.
- Setup MUST NOT introduce a parallel root family or place user Engineering
  Memory, registries, credentials, or identity state inside a replaceable
  Runtime artifact.
- A repeated Setup MUST NOT destructively reinitialize a completed instance.

## 2. Base Setup boundary

Base Setup MUST NOT require AUTH-3, a tunnel, a Scheduled Task, Git, a source
checkout, the repository virtual environment, or a system Python installation.
Those capabilities may be optional adapters only. UI, State Genesis, Project
registration, Actor setup, credential delivery, and Gateway lifecycle are
outside Package 1.

## 3. Read-surface invariant

`status`, `bootstrap`, and `health` are observations. Whether they succeed,
return not-ready/degraded, or fail closed, they MUST NOT mutate the observed
filesystem.

For read intent, all of the following are forbidden:

- directory, lock, database, registry, Candidate, PID, log, or locator creation;
- lock acquisition or lock metadata refresh;
- database DDL, schema initialization, projection rebuild, FTS sync, or FTS
  rebuild;
- SQLite journal-mode mutation;
- creation of rollback journals, WAL, or SHM sidecars;
- content, size, relevant modification-time, or path-set changes;
- cleanup or restoration that merely hides a mutation after it occurred.

Access time is not part of the comparison. Existing sidecars owned by a live,
legitimate SQLite writer are not reader-created artifacts. A reader may use
SQLite's existing coordination state only when it preserves the committed WAL,
does not replace the existing SHM, and returns the latest committed state.

## 4. Observation truth

- `POST_CLOSE_ZERO_DELTA_IS_NOT_SUFFICIENT = true`.
- `TRANSIENT_MUTATION_IS_MUTATION = true`.
- `CURRENT_READ_MUST_NOT_IGNORE_COMMITTED_WAL_STATE = true`.
- `UNSAFE_CONSISTENT_READ_MUST_FAIL_CLOSED = true`.

An unconditional SQLite `immutable=1` open is forbidden for a database with a
live WAL because it can ignore committed WAL frames and return a stale main
database while claiming current readiness. A quiet database with no WAL or SHM
may use `immutable=1`: absence of WAL frames is the mechanical precondition;
any live WAL+SHM pair must use SQLite's WAL-aware read-only path instead.

If a WAL or rollback-journal state cannot be read consistently without the
reader creating recovery/coordination state, the read surface MUST return an
explicit `READ_SNAPSHOT_UNAVAILABLE` or existing equivalent not-ready result.
It MUST NOT create sidecars, ignore committed data, rebuild a derived store, or
claim `CURRENT`/`READY` from a stale snapshot.

## 5. Component lifecycle

### Candidate Store

A read-only Candidate Store MUST NOT create its parent, acquire WriterLock, or
refresh lock metadata. It accepts only a complete atomic-replace generation;
malformed, duplicate, or partial JSONL fails closed. Mutation methods on a
read-only instance fail closed. A write-capable instance retains the existing
WriterLock and atomic replace semantics.

### SQLite Projection

A read-only Projection opens only an existing database. It performs no mkdir,
database creation, journal-mode PRAGMA, DDL, or metadata initialization.
Mutation methods on a read-only Projection fail closed. The existing
write-capable `open/create/apply/bind/rebuild` behavior remains the only derived
projection writer path.

### FTS Discovery

A read-only FTS index opens only an existing database and does not call
Projection `create`. It performs no schema creation, sync, rebuild, or
journal-mode mutation. Mutation methods on a read-only FTS instance fail
closed. Existing write-capable FTS synchronization and rebuild semantics remain
unchanged.

### Canonical Session and Gateway

CanonicalSession opens JournalEngine read-only and composes only read-only
Projection and FTS instances. It never initializes a missing derived store.
A read-intended Gateway does not eagerly construct WriteLoop or a write-capable
Candidate Store. Write intent resolves the existing WriteLoop and existing
authority path; no SecondGateway, second Canonical reader authority, parallel
writer, or Setup-specific Canonical is introduced.

## 6. Authority preservation

- `NEW_CANONICAL_WRITER = false`.
- `DIRECT_CANONICAL_EDIT = false`.
- `NEW_AUTHORITY_STATE = false`.
- Existing Journal/WriteLoop writer ownership and WriterLock semantics remain
  unchanged.
- A read-only change MUST NOT weaken duplicate-writer protection or make a
  read-only flag usable for Receipt, Candidate, Projection, FTS, Relation, or
  Canonical mutation.

## 7. Verification contract

Package 1 evidence requires both:

1. a final recursive snapshot of relative paths, types, sizes, SHA-256 content,
   and relevant modification times; and
2. live-session observation for transient WAL, SHM, rollback journals, writer
   locks, directories, PID/locator files, and temporary state under the
   observed root.

Absent, empty, and recognized synthetic state MUST each show zero
reader-created transient mutation and zero final delta. A live-WAL test MUST
prove the reader sees the latest committed state without changing WAL content
or recreating SHM. An unsafe unpaired WAL/SHM state MUST fail closed before a
reader connection can create recovery state.

The inverse regression is mandatory: Receipt to Candidate to Canonical commit
must remain available through the existing authority path, with WriterLock and
duplicate-writer protection preserved.

## 8. Package 2 root routing

`STATE_ROOT` is only a Setup parent locator. It derives the existing `DATA_ROOT`,
`CONFIG_ROOT`, and `RUNTIME_ROOT` (shown to users as Run Root); it is not a
sixth Distribution root. Install and Resource remain replaceable product roots.

Future Setup uses one explicit, deterministic `ResolvedEmhRoots` value. It does
not consult the current directory, source checkout, current user's Production
state, or legacy files. Its ownership is:

- Canonical, Projection/FTS/Read Model, Candidate, Goal ledger, Audit, Relation,
  and Handoff persistent stores: Data Root;
- Project Registry, Actor Registry including credential verifiers,
  Actor-to-Project bindings, and Transport Principal bindings: Config Root;
- operational WriterLock files, PID/listener metadata, retry/backoff, and
  ephemeral diagnostics/logs: Run Root;
- the Canonical Journal's own writer lock remains within Canonical Root under
  the existing frozen single-writer authority contract.

Owners receive persistent store paths and operational lock roots separately.
The existing `WriterLock` interface remains unchanged. The legacy source and
Production path is retained only when callers omit the explicit root-routing
object; there is no new-to-old fallback, merge, or priority rule inside Setup.
Package 2 performs no Production migration, copy, repair, deletion, or instance
binding creation. If persistent files exist in Run Root, or both product and
state ownership are mixed, Setup fails closed.

## 9. Package 2 state classifier

`emh setup status` requires explicit State, Install, and Resource roots; Data,
Config, and Run may be explicitly supplied or mechanically derived below State.
It only resolves and classifies paths, emits JSON, and returns a blocked exit
status for fail-closed classes. It never initializes, resumes, repairs, starts,
migrates, registers, binds, or generates identity or credentials.

The closed classification set is:

- `ABSENT` and `EMPTY`: `OK`, initialization may be allowed by a later package;
- `RECOGNIZED_COMPLETE_EMH`: `OK`, safe no-op/status candidate;
- `RECOGNIZED_PARTIAL_EMH`: `OK`, bounded resume candidate only;
- `UNKNOWN_CONTENT`, `MIXED_RUNTIME_AND_STATE`, `INVALID_REGISTRY`, and
  `CONFLICTING_CANONICAL_IDENTITY`: `BLOCKED`, fail closed.

Every existing recognized Registry is parsed before missing Registry files are
treated as Partial. Invalid JSON, wrong top-level shape, unsupported version,
and unreadable Registry state are never converted to an empty mapping. Identity
or binding contradictions are a conflicting-authority result. No automatic
repair is permitted.

The complete minimum authority set is a valid, non-empty Canonical Journal with
a matching committed Checkpoint, plus valid Project, Actor, and
Actor-to-Project registries. Transport Principal bindings are validated when
present but are optional. Run artifacts, Projection, FTS, and Read Model are
not required because they are ephemeral or rebuildable rather than the minimum
persistent authority.

Root comparison uses resolved absolute paths, platform case semantics, ancestor
checks, and existing filesystem identity. Product/State overlap returns
`ROOT_OVERLAP`; aliased Data/Config/Run roots return
`ROOT_ALIAS_AMBIGUOUS`. Unknown or unreadable identity fails closed.

## 10. Package 2 verification

Verification uses disposable System Temp worlds for Absent, Empty, Complete,
Partial, Unknown, mixed runtime/state, invalid Registry JSON, invalid Registry
shape, conflicting identity, root overlap, and root alias. Each classification
is exact and is observed for both transient and final filesystem delta. Package
1 read-surface tests and Phase II Distribution/Preflight tests remain mandatory.
The shipped private Runtime manifest includes the classifier, and Artifact-only
probing must use the Artifact's Python and CLI from a foreign working directory
without a source checkout or repository virtual environment.

## 11. Package 3 State Genesis admission

`emh setup init` is the only Package 3 orchestration entry. It accepts explicit
State, Install, Resource, Project, Actor, and Actor role inputs. Data, Config,
and Run may be explicit or derived through the same `ResolvedEmhRoots` used by
`setup status`. It never consults the current directory, a Production Registry,
or source-tree state to infer an identity.

Only `ABSENT` and `EMPTY` are initial-write admissions. A completed instance is
revalidated and returns a no-authority-change result. A Partial instance may be
resumed only when the existing initial Canonical event mechanically binds the
same explicit Project and Actor and every present Registry object is consistent
with them. An arbitrary Partial returns
`STATE_GENESIS_INSTANCE_BINDING_CONTRACT_REQUIRED`; Setup does not create a
transaction or instance marker in Package 3.

Before every durable step, Setup repeats root/admission classification. Unknown
content, changed aliases, mixed roots, invalid Registries, or identity conflicts
fail closed before that step. No automatic repair, rename, overwrite, identity
replacement, or Canonical reset is permitted.

## 12. Owner-supplied Actor credential contract

The Actor ID is normalized by the Actor Registry authority and MUST match
`[A-Z][A-Z0-9_]{1,63}` after trimming and uppercasing. The resulting ID is 2 to
64 characters long, starts with an uppercase ASCII letter, and otherwise uses
only uppercase ASCII letters, digits, or underscore. Hyphens, spaces, periods,
email-address punctuation, and one-character IDs are invalid. Setup applies
this same Registry validator before any durable mutation; it does not maintain
a second CLI or product regex.

State Genesis credentials are `OWNER_SUPPLIED_ONLY`. State Genesis never
generates, rotates, reconstructs, or reissues an Actor credential. The only
authorized carriers are:

- hidden interactive TTY input; and
- explicit `--credential-stdin` mode for non-interactive execution and Artifact
  acceptance.

Command-line credential values, environment variables, stdout, stderr, JSON
results, logs, files, Receipts, Candidates, and Canonical are forbidden secret
carriers. The machine-readable result reports only
`credential_delivery=COMPLETED_REDACTED` or a redacted failure state.
The existing Actor Registry authority requires an Owner credential of at least
16 characters. A malformed credential is rejected as `INVALID_INPUT` before a
durable step; it is distinct from a well-formed credential that does not match
an existing verifier.

The Actor Registry persists only the existing random salt and verifier fields.
When the Actor already exists, the supplied credential is checked against the
stored verifier. A match permits monotonic continuation without a write; a
mismatch returns `ACTOR_CREDENTIAL_CONFLICT` with zero mutation. Automatic
rotation and verifier overwrite are forbidden.

Because the Owner possesses the credential before Genesis starts, a crash after
verifier persistence is recoverable by supplying the same credential again.
The raw value is never needed from persistent state or from a prior process.

## 13. State Genesis authority sequence

Package 3 composes existing authority owners in this order:

1. repeat admission and root identity checks;
2. use `JournalEngine` under its existing writer lock to create the initial
   explicit Project Room event and committed Checkpoint;
3. use the Project Registry owner to atomically register the explicit Project;
4. use the Actor Registry owner to persist or revalidate the Owner-supplied
   credential verifier;
5. use the Actor-to-Project binding owner to establish membership;
6. re-read the classifier and require `RECOGNIZED_COMPLETE_EMH`;
7. rebuild the disposable SQLite Projection, FTS index, and Read Model through
   their existing owner APIs when missing or stale; and
8. require health and Bootstrap readback readiness.

The initial Canonical event's existing Project identity, `SYSTEM` producer, and
Actor field form the bounded Partial-resume proof. This is not a second
Canonical writer or a new instance marker. A Partial that cannot supply that
proof is not resumed.

Crashes injected after Canonical, Project Registry, Actor Registry, or binding
must either resume monotonically or fail closed. Rerun never creates a second
Canonical genesis, changes Project or Actor identity, rotates a
credential, overwrites a verifier, or clears a Registry.

## 14. Completion and idempotency

The minimum persistent authority set remains the Package 2 definition:
committed Canonical Journal plus Project, Actor, and Actor-to-Project
Registries. Projection, FTS, Read Model, locks, PIDs, and logs do not become
Genesis authority.

Five repeated `setup init` calls against a completed instance with the same
Project, Actor, and credential must preserve Canonical revision, Registry bytes,
binding bytes, verifier, and final filesystem snapshot. A different Project,
Actor, or credential fails closed with zero mutation. Run Root may contain only
operational lock state created by existing owners; persistent authority files
remain routed to Data or Config Root.

## 15. Package 4 Setup Product Orchestrator

`emh setup run` is the single product-level Setup path. It composes the existing
root classifier, State Genesis, Project Registry, Actor Registry,
Actor-to-Project binding, Health, Bootstrap, and MCP Gateway start primitive. It
does not implement a second classifier, Genesis path, Registry writer, root
resolver, Health evaluator, Bootstrap, Canonical writer, or resident lifecycle.

State Root is required. Install and Resource default only to the artifact that
is executing the command; explicit values remain available for a non-artifact
carrier. Data, Config, and Run may be explicit or mechanically derived below
State Root. Environment variables and the current working directory never
override these roots. The project input is exactly one of an explicit
`project_id` or a working directory already bound to one stable Project in the
target Project Registry. A working directory is not converted into a guessed or
new Project identity.

The product action matrix is closed:

- `ABSENT` and `EMPTY` use `INITIALIZE`;
- `RECOGNIZED_PARTIAL_EMH` uses `BOUNDED_RESUME` only after the existing State
  Genesis identity proof passes;
- `RECOGNIZED_COMPLETE_EMH` uses `VERIFY_AND_NO_OP` at the authority layer;
- `UNKNOWN_CONTENT`, `MIXED_RUNTIME_AND_STATE`, `INVALID_REGISTRY`, and
  `CONFLICTING_CANONICAL_IDENTITY` fail closed before product mutation.

An exact completed and healthy rerun preserves the entire State Root snapshot:
Canonical, Registries, credential verifier, binding, derived products, and Run
artifacts do not change. If a prior Setup was interrupted after authority became
complete but before the existing Genesis-derived materialization and acceptance
step, the existing Genesis contract may finish that non-authority step; it may
not recreate authority or rotate/reissue the credential. Product output reports
`credential_delivery=NOT_REISSUED` for a completed rerun.

Registry operations remain individually durable; cross-Registry ACID is not
claimed. If a Registry owner reports a failure after atomic replace, the product
layer reclassifies authoritative state before deciding. It may continue only
when re-read proves the complete desired authority; otherwise it returns a
structured, rerunnable partial outcome and never blindly repeats a credential
mutation.

`DURABLE_STEP_OUTCOME_AMBIGUOUS` is reserved for a durable step whose atomic
replace may have committed but whose postcondition/readback did not establish
the outcome. Registry exception type alone is not sufficient. Classification
uses the reason code, the entered durable-step stage, and an authoritative state
re-read. Invalid Actor IDs, malformed credentials, invalid Project inputs,
identity conflicts, and Registry unavailability observed before a durable
writer starts are not durable ambiguity. `safe_rerun` answers whether repeating
the command with the same inputs is both safe and meaningful: it is false for
invalid input, a mismatched existing credential, or an identity conflict, and
true for a valid interrupted Partial or genuine post-commit ambiguity only
because the next run authoritatively re-reads before mutation.

The product result is `EMH_READY` only when the final state is
`RECOGNIZED_COMPLETE_EMH`, Project/Actor/binding authority revalidates, Health is
OK, Bootstrap returns `ENGINEERING_CONTEXT_READY`, and the shipped loopback MCP
Gateway start surface is mechanically verified. Before the first persistent
Setup mutation, the artifact's own `python.exe` imports
`console_runtime.mcp_server` and constructs the actual ASGI application through
`build_mcp_application`. Manifest dependency names and selected member hashes
remain necessary identity gates but are not startability evidence by
themselves. The probe neither uses repository/system Python nor falls back to a
source checkout, starts a listener, or writes persistent state. Setup verifies
Gateway startability but does not start or manage a resident process. It writes no
Scheduled Task, service, tunnel, startup registration, ChatGPT Connector, or
Trae configuration. AUTH-3 is not required for Base Setup.

Expected product failures are structured and bounded as `INVALID_INPUT`,
`ROOT_CONFLICT`, `UNKNOWN_STATE`, `INVALID_REGISTRY`, `IDENTITY_CONFLICT`,
`PARTIAL_STATE_UNSAFE_TO_RESUME`, `CREDENTIAL_SETUP_FAILED`,
`GATEWAY_START_OR_STARTABILITY_FAILED`, `HEALTH_NOT_READY`, or
`BOOTSTRAP_NOT_READY`. A genuinely unresolved post-replace Registry outcome
returns the additional `DURABLE_STEP_OUTCOME_AMBIGUOUS` class with bounded
stage, re-read, and safe-rerun evidence. Expected failures emit no internal
stack trace and no raw credential. Setup does not auto-delete, reset Canonical,
rewrite a conflicting Registry, silently rebind identity, rotate credentials,
rebuild source, or make Health green outside an existing Genesis/Resume
contract.

## Selected installation first-write increment

The explicit operation-bound Setup write admission and its current-state,
control CAS, recovery and FULL conversion boundaries are specified in
[EMH_SETUP_FIRST_WRITE_CONTRACT_V1](EMH_SETUP_FIRST_WRITE_CONTRACT_V1.md).
This is a development candidate; Setup read readiness alone does not establish
that write admission or prove production activation.
