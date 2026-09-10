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
