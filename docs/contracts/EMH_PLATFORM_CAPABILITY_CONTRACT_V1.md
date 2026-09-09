# EMH Platform Capability Contract V1

Status: Foundation validation contract

Schema: `EMH_PLATFORM_EVIDENCE_BUNDLE_V1`

Reference platform: Windows real implementation, not product definition

## Purpose and boundary

This contract freezes the semantics used to observe deployability-relevant platform
capabilities. It does not define a future product Provider API, choose an installer,
or claim Linux/macOS support. Platform implementations may change locations,
permission mechanisms, service managers, executable discovery, credential carriers,
and native-runtime distribution. They must not change the meaning of Project, Goal,
Task, Receipt, Engineering Fact, Evidence, Candidate, Canonical, Relation, Decision,
Friction, Recall, or Explain.

The Foundation flow is:

`real environment -> platform probe -> capability conformance -> evidence bundle -> engineering fact`

## Evidence ladder

| Level | Meaning | Claim ceiling |
|---|---|---|
| `L0_STATIC` | Source/code assumption audit | No runtime or support claim |
| `L1_REFERENCE_NATIVE` | Current real Windows reference platform | Windows reference observation only |
| `L2_COMPATIBILITY_ENVIRONMENT` | Target OS semantics under WSL2/container/compatibility host | Not native product acceptance |
| `L3_NATIVE_HOSTED` | Independent GitHub-hosted native environment | Not clean-machine or product readiness |
| `L4_CLEAN_MACHINE_REAL_USER` | Clean-machine, real-user full lifecycle | Only the explicitly observed lifecycle |

Hard claim rules:

- L2 PASS does not mean Linux is supported.
- L3 PASS does not mean clean-machine readiness.
- L3 macOS PASS does not mean macOS product readiness.
- A workflow file or queued job is not L3 evidence; a completed native job and its
  bound evidence bundle are required.

## Capability statuses

| Status | Meaning |
|---|---|
| `SATISFIED` | The bounded probe directly observed the capability working. |
| `UNAVAILABLE` | The capability/provider is absent, or a known platform, policy, or permission limitation prevents use in this environment; this is not automatically a harness failure. |
| `NOT_APPLICABLE` | An explicit target/profile contract excludes the capability. Absence or failed discovery is insufficient. |
| `BROKEN` | The provider/capability path is present or expected, but execution fails unexpectedly, inconsistently, or with an unclassified result. |
| `UNKNOWN` | The available observation cannot decide the capability state. |

Conformance completion is distinct from capability satisfaction. Exit `0` means
the observation completed and the bundle obeyed this contract. A capability may be
`UNAVAILABLE` or `UNKNOWN` in an exit-0 bundle. Nonzero means harness execution or
contract validation failed.

## Capability set

This version intentionally keeps a small closed set. It is evidence vocabulary, not
a speculative provider class hierarchy.

| Capability | Validation semantics |
|---|---|
| `PLATFORM_IDENTITY` | OS family and release can be observed without user identity. |
| `ARCHITECTURE` | Process/runtime architecture can be observed. |
| `USER_HOME` | A user-home concept can be classified; the real path is not retained. |
| `USER_CONFIG_LOCATION` | A per-user config-location concept can be classified. |
| `TEMP_LOCATION` | A system temporary-location concept can be classified. |
| `PATH_SEMANTICS` | Native path and path-list separators can be observed. |
| `FILESYSTEM_CASE_SENSITIVITY` | Alternate-case lookup is tested in system Temp. |
| `FILE_PERMISSION_MODEL` | The active file-permission model can be classified and stat-observed. |
| `TEMP_READ_WRITE` | Create/write/read is tested in system Temp. |
| `ATOMIC_REPLACE` | Same-directory `os.replace` behavior is tested; power-loss durability is not implied. |
| `PROCESS_SPAWN` | A safe child Python process runs with argv and `shell=False`. |
| `EXECUTABLE_DISCOVERY` | Current interpreter identity can be observed without exposing its real path. |
| `GIT_CAPABILITY` | Git executable, version, and repository relationship are independently classified. |
| `SQLITE_CAPABILITY` | Optional stdlib SQLite availability, version, and a basic in-memory query are observed. A missing module is `UNAVAILABLE`; a present module whose query path fails is `BROKEN`. FTS closure is out of scope. |
| `SERVICE_MANAGER_CAPABILITY` | A known service manager is observed without starting/stopping services. |
| `SYMLINK_CAPABILITY` | A Temp symlink is attempted. Known unsupported (`ENOTSUP`, `EOPNOTSUPP`, `ENOSYS`) and permission/privilege denial (`EPERM`, `EACCES`, or a native equivalent) are `UNAVAILABLE`; unexpected I/O such as `EIO` is `BROKEN`. |

Adding a capability requires an identified EMH deployability, validation, or recovery
need. Generic host inventory fields are out of scope.

## Git classification

Git capability and repository state are separate axes:

| Executable/version | Capability | Repository state |
|---|---|---|
| No executable discovered | `UNAVAILABLE` | `UNKNOWN` |
| Executable discovered but version invocation fails | `BROKEN` | `UNKNOWN` |
| Git works; cwd is not a repository | `SATISFIED` | `NOT_REPOSITORY` |
| Git works; cwd is a worktree | `SATISFIED` | `INSIDE_WORK_TREE` |
| Git works; cwd is a bare repository | `SATISFIED` | `BARE_REPOSITORY` |

`NOT_REPOSITORY` requires an explicit Git diagnostic that the cwd is outside a
repository. A `rev-parse` timeout, configuration failure, execution failure, or
unrecognized nonzero result is `BROKEN` / `UNKNOWN`; successful `git --version`
alone never proves repository classification.

`NOT_APPLICABLE` requires an external target/profile rule and is never inferred from
missing Git. The Foundation probe therefore never emits Git `NOT_APPLICABLE`.

All Git commands are read-only: executable discovery, `git --version`, and
`git -C <cwd> rev-parse`. Global config writes, safe-directory writes, checkout,
clean, and reset are forbidden.

## Evidence Bundle contract

`schemas/EMH_PLATFORM_EVIDENCE_BUNDLE_V1.schema.json` is the structural contract.
The required sections are:

- observation identity and UTC time;
- evidence level;
- OS/release/version/architecture and Python runtime identity;
- sanitized environment locations and path separator;
- the exact 16-capability list with status, provider, observed value, bounded
  evidence/error codes, and optional structured `reason_code` / `errno_class`;
- Git availability and repository state;
- filesystem case/symlink/temp-write observations plus explicit scratch cleanup
  status and a safe cleanup reason code on failure;
- observed service manager;
- limitations and warnings.

An evidence bundle is an observation, not Canonical authority and not a support
declaration. Promotion to an Engineering Fact remains subject to the existing Receipt
and machine-contract chain.

## Sensitive-data boundary

The probe and conformance runner must not retain or print:

- username or identifying home-path segments;
- real Home, Temp, Workspace, or system absolute paths;
- tokens, passwords, credentials, SSH material, repository secrets, or environment
  dumps;
- raw exception messages that may contain paths or sensitive values.

Locations use `<HOME>`, `<TEMP>`, `<WORKSPACE>`, `<SYSTEM>`,
`<EXTERNAL>`, or `<EXTERNAL_EXECUTABLE>`. The serialization boundary sanitizes every
free-form string, not only path collector output, and recognizes Windows user paths,
UNC user paths, Linux `/home/<identity>`, and macOS `/Users/<identity>` regardless of
the current host OS. Safe relative evidence may remain below a placeholder; identity
segments become `<USER>`. External executable basenames are retained only from a
small non-identifying allowlist. Credential-, token-, secret-, password-, and
SSH-like values become a closed redaction marker or are rejected by conformance.
Errors are closed type/reason/errno-class codes; raw exception text and tracebacks are
never serialized. Only presence of `XDG_CONFIG_HOME` may affect provider
classification; its value is not recorded. No credential-related environment
variable is read.

The V1 bundle does not treat arbitrary text as version or diagnostic evidence.
Platform release/version, Python version, and Git version accept only bounded machine
version syntax: numeric version identifiers, the explicit Windows/Linux/Darwin or
`git version` prefix forms, and the structured Linux kernel build form used by the L2
lane. Non-conforming producer metadata becomes `REDACTED_METADATA`; an unsanitized
external bundle is rejected. Provider, evidence, error, reason, errno, limitation,
and warning values are uppercase machine codes. This structural
boundary prevents a foreign free-form identity from being reclassified as evidence
without attempting to guess every possible username. SSH URI, `user@host`, and
`user@host:path` forms always redact or reject the user component.

## Probe and conformance constraints

Both `scripts/platform_probe.py` and `scripts/platform_conformance.py` use the Python
standard library only, import no EMH product module, use no network, need no admin,
and install nothing. Scratch objects are created only through the system temporary
directory. Cleanup is attempted without an ignore-errors mode; a failure remains
visible in `filesystem.cleanup` and `warnings` without retaining the scratch path.
The caller-selected output path must already have a parent directory; the tools do
not mutate arbitrary directory trees.

The conformance runner is the stdlib-only machine validator for this exact V1 schema.
It enforces exact keys and value types, non-empty evidence codes, capability order and
enums, strict path placeholders, cleanup structure, Git semantics,
`NOT_APPLICABLE` provenance, sensitive-value rejection, and consistency between the
duplicated Git, platform-identity, and architecture facts. Schema-invalid or
cross-field-contradictory input returns nonzero and no conformed output is written.
Repository tests differentially exercise required/schema/type negative cases against
both Draft 2020-12 validation and the stdlib validator; hosted lanes install no JSON
Schema package.

## Deferred provider architecture

No `WindowsPlatformProvider`, `LinuxPlatformProvider`, or `MacPlatformProvider` is
defined by this contract. Audit findings and L2/L3/L4 evidence must first reveal the
real seams. Product refactors remain separate reviewed tasks.
