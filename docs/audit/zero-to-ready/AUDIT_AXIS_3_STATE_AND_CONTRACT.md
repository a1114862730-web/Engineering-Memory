# Axis 3 — Composite State Model & Candidate Contract Audit

Audit identity: `TASK-EMH-ZERO-TO-READY-READ-ONLY-AUDIT-1`
Baseline: `master @ a05407147c83f229a6fb6c09e66f1d4cc2fa7f32`
Phase boundary: every recipe below is a design candidate. Phase 1 performed no remediation, installer action, runtime reload, host mutation, or EMH write.

## Executive finding

The existing product already reports separate Canonical, SQLite, FTS, Read Model, Candidate, Project, Actor, and transport facts. That makes a composite state model structurally compatible with the code. It is not implemented as one authoritative state contract today, and the existing labels cannot be copied directly into the proposed model.

Two facts prevent a stronger claim:

1. Bootstrap readiness presently requires current SQLite, current FTS, and an OK Read Model in addition to project/revision consistency (`console/console_runtime/bootstrap.py:290`, `console/console_runtime/bootstrap.py:305`, `console/console_runtime/bootstrap.py:312`). It therefore describes a broad local materialized-product readiness gate, not a narrow immutable Core lifecycle.
2. Resident recovery uses the loopback HTTP health endpoint as its gate and starts a Scheduled Task when that endpoint is unhealthy (`console/console_runtime/resident.py:36`, `console/console_runtime/resident.py:41`, `console/console_runtime/resident.py:80`, `console/console_runtime/resident.py:128`). Transport availability and runtime lifecycle are coupled in this operational carrier even though the Journal Engine itself can open read-only without a listener (`runtime/engine.py:61`, `runtime/engine.py:69`, `runtime/engine.py:77`).

The strongest architecture conclusion is therefore **partial decoupling**: code-level Core reads can run without Gateway transport, but current Bootstrap and Resident readiness semantics aggregate derived state and transport lifecycle.

## 1. Current Check Inventory

`blocks` below describes current behavior, not a proposed future policy. `YES` means the cited caller actually refuses readiness or takes recovery action; `NO` means the check is reported separately or absent from that caller; `CONTEXTUAL` means the result depends on the selected entrypoint.

| check_id | Current code location | Current semantics | Candidate state domain | blocks | blocking_for_core | blocking_for_deployment | blocking_for_integration | confidence |
|---|---|---|---|---|---:|---:|---:|---|
| `PROJECT_CONTEXT_RESOLVED` | `console/console_runtime/bootstrap.py:233`, `console/console_runtime/bootstrap.py:239` | Project lookup must return `OK` | Preflight / Core context | Bootstrap | Contextual | No | Contextual | High |
| `CURRENT_CONTEXT_RECALLABLE` | `console/console_runtime/bootstrap.py:246`, `console/console_runtime/bootstrap.py:255` | CURRENT_CONTEXT recall must return `OK` | Core context | Bootstrap | Contextual | No | Contextual | High |
| `PROJECT_ID_CONSISTENT` | `console/console_runtime/bootstrap.py:273`, `console/console_runtime/bootstrap.py:283` | All three Bootstrap responses must bind to the requested project | Core context / Integration actor-project binding | Bootstrap | Contextual | No | Yes for project-scoped use | High |
| `CANONICAL_REVISION_CONSISTENT` | `console/console_runtime/bootstrap.py:290`, `console/console_runtime/bootstrap.py:298` | Project, recall, and inspect revisions must agree | Core | Bootstrap | Yes for Bootstrap | No | Yes for Bootstrap consumer | High |
| `SQLITE_PROJECTION_CURRENT` | `console/console_runtime/bootstrap.py:305`, `runtime/sqlite_projection.py:559` | Bootstrap demands `CURRENT_AT_CHECKPOINT`; runtime defines seven projection states | Core derived state | Bootstrap | Yes for current Bootstrap | No | Contextual | High |
| `FTS_CURRENT` | `console/console_runtime/bootstrap.py:307`, `runtime/fts5_discovery.py:805` | Bootstrap demands `CURRENT_AT_PROJECTION`; runtime defines five FTS states | Capability / Core derived state | Bootstrap | Yes for current Bootstrap | No | Contextual | High |
| `READ_MODEL_OK` | `console/console_runtime/bootstrap.py:308`, `console/console_runtime/health.py:158` | Read Model must be valid/current for Bootstrap | Capability / Core derived state | Bootstrap | Yes for current Bootstrap | No | Contextual | High |
| `CANONICAL_READABLE` | `console/console_runtime/health.py:46`, `console/console_runtime/health.py:57` | Health opens a Canonical session and reports canonical facts | Core | HTTP health and resident | Yes in those entrypoints | Contextual | Contextual | High |
| `CANDIDATE_HEALTH` | `console/console_runtime/health.py:81`, `console/console_runtime/health.py:112` | Candidate counts/status are a separate report dimension | Core workflow capability | Health report only | No | No | No | High |
| `ACTOR_AUTHENTICATED` | `console/console_runtime/mcp_server.py:1724`, `console/console_runtime/mcp_server.py:1735` | MCP request passes through actor authentication and project resolution | Integration | MCP operation | No | No | Yes | High |
| `PROJECT_BOUND` | `console/console_runtime/mcp_server.py:1728`, `console/console_runtime/mcp_server.py:1740` | Requested project is resolved per authenticated actor | Integration | MCP operation | No | No | Yes | High |
| `LOOPBACK_BINDING` | `console/console_runtime/security.py:175`, `console/console_runtime/server.py:74`, `console/console_runtime/mcp_server.py:1905` | Console and MCP servers reject non-loopback binding | Deployment security | Server startup | No | Yes for local HTTP profiles | Yes for local MCP HTTP | High |
| `PORT_BINDABLE` | `console/console_runtime/server.py:111`, `console/console_runtime/mcp_server.py:1942` | Uvicorn owns bind failure; there is no separate deterministic preflight probe | Deployment | Server startup | No | Yes for selected HTTP profile | Yes for MCP HTTP | High |
| `HTTP_HEALTH_REACHABLE` | `console/console_runtime/resident.py:41`, `console/console_runtime/resident.py:47` | Watchdog treats any HTTP/read/decode exception as unhealthy | Deployment | Resident recovery | No at engine level | Yes for resident-managed profile | Contextual | High |
| `RUNTIME_RECOVERY_BACKOFF` | `console/console_runtime/resident.py:121`, `console/console_runtime/resident.py:128`, `console/console_runtime/resident.py:140` | Failed health triggers bounded Task restart and persisted backoff state | Deployment | Resident lifecycle | No at engine level | Yes for resident-managed profile | Contextual | High |
| `WRITE_TOKEN_PRESENT` | `console/console_runtime/security.py:112`, `console/console_runtime/security.py:126` | Local write token is loaded or created and ACL-hardening is attempted | Deployment / write integration | Write-capable HTTP surface | No | Contextual | Yes for write clients | High |
| `TUNNEL_PROFILE_AVAILABLE` | `console/install_emh_gateway_tunnel.ps1:139`, `console/install_emh_gateway_tunnel.ps1:141` | Tunnel registration is optional under `-GatewayOnly`; otherwise an external client path is required | Deployment / Integration | Tunnel installer only | No | No for gateway-only | Yes for remote tunnel | High |

### Inventory interpretation

- The Core Engine has a genuine no-writer-lock read-only mode (`runtime/engine.py:61`, `runtime/engine.py:64`, `runtime/engine.py:69`). That is the clearest evidence that Core truth does not intrinsically require a port or Gateway.
- The composed `CanonicalSession` weakens that purity by calling `SQLiteProjection.create()` even after opening the Journal Engine read-only (`console/console_runtime/canonical.py:40`, `console/console_runtime/canonical.py:42`, `console/console_runtime/canonical.py:44`). Projection open explicitly creates missing directories/files and applies PRAGMAs (`runtime/sqlite_projection.py:118`, `runtime/sqlite_projection.py:126`, `runtime/sqlite_projection.py:128`, `runtime/sqlite_projection.py:134`).
- FTS health likewise calls projection `create()` and opens its own index (`runtime/fts5_discovery.py:805`, `runtime/fts5_discovery.py:815`, `runtime/fts5_discovery.py:822`). A future pure Preflight cannot call these methods unchanged.
- `health.py` describes itself as read-only (`console/console_runtime/health.py:49`), but that statement is contradicted by its composed callees. This is a material semantic mismatch, not a Canonical integrity defect: the observed side effects concern EMH-owned derived/operational files, not event-journal writes.

## 2. Composite State Mapping

The following is a Phase 1 candidate mapping, not an implemented schema:

```yaml
preflight:
  status: BLOCKED | DEGRADED | SATISFIED | ERROR
  evidence:
    - interpreter_compatibility
    - resource_presence
    - data_root_access
    - external_binary_capabilities
    - deployment_profile_port_check
core:
  status: UNINITIALIZED | INITIALIZING | READY | FAILED
  canonical:
    revision: <journal revision or null>
    readable: <boolean>
  projections:
    sqlite: EMPTY | CURRENT_AT_CHECKPOINT | CURRENT_UNCHECKPOINTED | LAGGING | REBUILD_REQUIRED | CORRUPTED | UNSUPPORTED_SCHEMA
    fts: EMPTY | CURRENT_AT_PROJECTION | LAGGING | REBUILD_REQUIRED | UNAVAILABLE
    read_model: <existing health result>
deployments:
  - profile_id: <profile selected by caller>
    status: UNCONFIGURED | BLOCKED | STARTING | READY | FAILED | UNKNOWN
    transport: LOCAL_STDIO | LOCAL_STREAMABLE_HTTP | REMOTE_STREAMABLE_HTTP | REMOTE_TUNNEL | OTHER
integrations:
  - profile_id: <client/platform-specific identifier>
    status: UNCONFIGURED | GENERATED | USER_ACTION_REQUIRED | VERIFIED | EXTERNAL_WAIT | UNSUPPORTED | UNKNOWN
    actor_status: <separate authentication/binding fact>
```

### What code confirms

- Projection and FTS already have explicit multi-state health enums rather than booleans (`runtime/sqlite_projection.py:56`, `runtime/sqlite_projection.py:63`, `runtime/fts5_discovery.py:73`, `runtime/fts5_discovery.py:78`).
- Health returns separate top-level dimensions instead of collapsing everything into a single `READY` (`console/console_runtime/health.py:57`, `console/console_runtime/health.py:65`, `console/console_runtime/health.py:70`, `console/console_runtime/health.py:73`, `console/console_runtime/health.py:81`).
- Gateway host/port and tunnel registration are carrier concerns (`console/console_runtime/server.py:61`, `console/console_runtime/mcp_server.py:1889`, `console/install_emh_gateway_tunnel.ps1:139`).
- Actor authentication and project binding are request/integration gates rather than Journal initialization states (`console/console_runtime/mcp_server.py:1724`, `console/console_runtime/mcp_server.py:1740`).

### Architecture gaps

1. **No authoritative composite schema.** The current product exposes several dictionaries/enums, but no versioned aggregate with the proposed Preflight/Core/Deployment/Integration ownership boundaries.
2. **Bootstrap scope is broader than Core.** It makes current projections and Read Model mandatory (`console/console_runtime/bootstrap.py:305`, `console/console_runtime/bootstrap.py:309`). A later design must choose whether `CORE.READY` includes all materialized views or whether Bootstrap is renamed/re-scoped.
3. **No side-effect-free Preflight implementation.** Current projection/FTS health may create files (`runtime/sqlite_projection.py:119`, `runtime/fts5_discovery.py:815`).
4. **No profile-scoped blocking contract.** Host/port/tunnel requirements are encoded in entrypoints/installers, not expressed as `blocking_for` data.
5. **Operational recovery conflates HTTP health with runtime liveness.** The watchdog restarts the local runtime after any health-fetch failure (`console/console_runtime/resident.py:47`, `console/console_runtime/resident.py:128`).
6. **Core status candidates are not all evidenced.** `UNINITIALIZED`, `READY`, and failure conditions are inferable; a durable `MIGRATING` state is not established by the inspected code and must not be frozen from the task-card example.

## 3. State Coupling Findings

### Finding S1 — Core and transport are not intrinsically inseparable

`JournalEngine.open(read_only=True)` does not acquire the writer lock and reads the checkpoint/journal directly (`runtime/engine.py:61`, `runtime/engine.py:69`, `runtime/engine.py:77`). CLI Bootstrap constructs and calls the Gateway object in-process; its fixed chain is project context → recall → inspect, not an HTTP request (`console/console_runtime/bootstrap.py:227`, `console/console_runtime/bootstrap.py:234`, `console/console_runtime/bootstrap.py:247`, `console/console_runtime/bootstrap.py:262`). This supports a separate Core domain.

### Finding S2 — Current product readiness still couples Core-derived state

Bootstrap rejects the context unless SQLite is `CURRENT_AT_CHECKPOINT`, FTS is `CURRENT_AT_PROJECTION`, and Read Model is `OK` (`console/console_runtime/bootstrap.py:305`, `console/console_runtime/bootstrap.py:312`). Calling that result `CORE.READY` without design work would hide the distinction between authoritative journal state and rebuildable projections.

### Finding S3 — Resident deployment couples port/HTTP health to recovery

The Resident uses a fixed loopback URL, requires HTTP 200 plus readable Canonical sequence and non-error SQLite/FTS strings, and calls `schtasks.exe /Run` after an HTTP, parse, or partial-payload health failure (`console/console_runtime/resident.py:36`, `console/console_runtime/resident.py:48`, `console/console_runtime/resident.py:50`, `console/console_runtime/resident.py:52`, `console/console_runtime/resident.py:95`). A port/listener failure therefore blocks and mutates the **resident-managed deployment**, but it does not prove Canonical Core failure. A zero return code proves only that the Scheduled Task recovery request was accepted; the code returns `restarted` without proving a fresh PID, restored Runtime, or Core `READY` through a new health readback (`console/console_runtime/resident.py:128`, `console/console_runtime/resident.py:132`, `console/console_runtime/resident.py:141`).

### Finding S4 — GatewayOnly skips specific later Tunnel behavior, but its prerequisites are not fully isolated

The installer computes `$RegisterTunnel = -not $GatewayOnly` and therefore skips Tunnel task registration, `TunnelClientPath`, profile validation, doctor, and registered Tunnel runtime-status behavior when `-GatewayOnly` is selected (`console/install_emh_gateway_tunnel.ps1:139`, `console/install_emh_gateway_tunnel.ps1:141`, `console/install_emh_gateway_tunnel.ps1:151`, `console/install_emh_gateway_tunnel.ps1:194`, `console/install_emh_gateway_tunnel.ps1:211`). However, it first normalizes the existing Tunnel `RuntimeKeyFile`, requires that it equal the fixed existing key path, and opens it as a regular file (`console/install_emh_gateway_tunnel.ps1:96`, `console/install_emh_gateway_tunnel.ps1:103`, `console/install_emh_gateway_tunnel.ps1:106`). On a clean user environment without that key, execution can terminate before reaching the GatewayOnly branch. Gateway-only installation prerequisites are therefore not fully profile-isolated.

**Verdict:** `PARTIALLY_CONFIRMED`. Core/transport separation is feasible and partly present, but current readiness and resident recovery contracts still combine layers.

## 4. Raw Command Authority Audit

### Machine paths that are structurally bounded today

- Git probes use an argv list with `subprocess.run`, a fixed program name, no shell, bounded timeout, and captured output (`console/console_runtime/receipt_producer.py:234`, `console/console_runtime/receipt_producer.py:236`, `console/console_runtime/receipt_producer.py:242`, `console/console_runtime/receipt_producer.py:250`).
- Resident recovery uses `subprocess.run(["schtasks.exe", "/Run", "/TN", ...])`, not a shell command string (`console/console_runtime/resident.py:95`, `console/console_runtime/resident.py:96`). Its exit status is recovery-request evidence, not fresh-PID or restored-health evidence.
- ACL hardening uses fixed tuple argv and `subprocess.run` (`console/console_runtime/security.py:91`, `console/console_runtime/security.py:102`).
- Runtime Receipt ingestion explicitly consumes already-existing evidence and declares that it is not a shell/test/deployment execution engine (`ingestion/adapters/runtime_receipt.py:3`, `ingestion/adapters/runtime_receipt.py:6`, `ingestion/adapters/runtime_receipt.py:8`).

These patterns support a future structured execution contract. They do not constitute that contract.

### Display-like raw strings

- Discovery response metadata publishes `emh discover --json` as `cli_command` (`console/console_runtime/mcp_server.py:562`, `console/console_runtime/mcp_server.py:569`).
- Relation confirmation returns a human-facing local command string (`console/console_runtime/mcp_server.py:1120`, `console/console_runtime/mcp_server.py:1124`).
- Git collection records descriptive command text alongside the machine result (`console/console_runtime/receipt_producer.py:356`, `console/console_runtime/receipt_producer.py:420`).

These are acceptable only as `DISPLAY_ONLY`/provenance candidates. A future parser must not elevate them into executable authority.

### Executable strings outside a machine contract

The PowerShell installers build Scheduled Task XML with executable paths, module/script arguments, and WorkingDirectory, then register the XML. The Console task runs `pythonw.exe -m console_runtime.server` with Console WorkingDirectory (`console/install_emh_autostart.ps1:104`, `console/install_emh_autostart.ps1:147`, `console/install_emh_autostart.ps1:150`, `console/install_emh_autostart.ps1:151`); the Gateway task runs `pythonw.exe -m console_runtime.mcp_server` with the same WorkingDirectory model (`console/install_emh_gateway_tunnel.ps1:94`, `console/install_emh_gateway_tunnel.ps1:112`, `console/install_emh_gateway_tunnel.ps1:132`); and the watchdog arguments carry the absolute `resident.py` script path (`console/install_emh_autostart.ps1:108`, `console/install_emh_autostart.ps1:113`). This is existing installer code, not a recipe contract. Copying those strings into a generic Candidate payload would create an architecture risk.

**Finding:** no tracked generic Recipe Engine or raw-shell machine-authority field was found. `MACHINE_EXECUTION_AUTHORITY_RAW_STRING: NOT_FOUND_IN_CURRENT_SCOPE`. The risk is prospective and localized to any future remediation abstraction.

## 5. EMH_SELF Audit

No tracked `EMH_SELF` resolver or installed executable entrypoint exists.

- Source CLI wrappers call a repository-relative Python script rather than an installed `emh` binary (`tools/produce_emh_receipt.ps1:27`, `tools/submit_emh_receipt.ps1:26`).
- Console install resolves a concrete `pythonw.exe` and registers the module carrier `console_runtime.server`, not `console/emh.py`; its task XML includes the Console WorkingDirectory (`console/install_emh_autostart.ps1:104`, `console/install_emh_autostart.ps1:147`, `console/install_emh_autostart.ps1:150`, `console/install_emh_autostart.ps1:151`).
- Gateway install resolves a concrete `pythonw.exe` and registers the distinct module carrier `console_runtime.mcp_server` (`console/install_emh_gateway_tunnel.ps1:94`, `console/install_emh_gateway_tunnel.ps1:112`, `console/install_emh_gateway_tunnel.ps1:132`).
- The watchdog is a third carrier: `pythonw.exe` receives the absolute `console/console_runtime/resident.py` script path (`console/install_emh_autostart.ps1:108`, `console/install_emh_autostart.ps1:113`).
- Discovery is separate from all three installed task actions: its locator defaults `cli_entry` to the absolute `console/emh.py` script (`console/console_runtime/mcp_server.py:1148`, `console/console_runtime/mcp_server.py:1149`, `console/console_runtime/mcp_server.py:1157`).
- Manual startup still invokes bare `python` (`console/start_emh_console.ps1:39`, `console/start_emh_console.ps1:41`), and the watchdog wrapper invokes bare `python` (`console/emh_runtime_watchdog.ps1:13`). Those are host-PATH escape risks for Release mode.
- Human documentation uses the friendly bare `emh` spelling, e.g. `docs/EMH_EXECUTOR_FRONTDOOR_V1.md:70`; this is suitable for display but has no current executable resolution contract.

**Verdict:** `EMH_SELF` is necessary for a Release-grade machine contract. Feasibility is `PARTIALLY_CONFIRMED`: existing installers already distinguish module execution from an absolute watchdog script, while discovery publishes a different CLI script. There is no distribution-root resolver, launcher identity, or release-mode implementation that reconciles these carriers.

```yaml
EXECUTION_CARRIERS:
  CONSOLE_TASK:
    module: console_runtime.server
  GATEWAY_TASK:
    module: console_runtime.mcp_server
  WATCHDOG:
    script: resident.py
  DISCOVERY_CLI_ENTRY:
    script: console/emh.py
```

## 6. Candidate Recipe Inventory

The recipes below mechanically translate existing bounded behaviors. They are not official commands, were not executed in Phase 1, and must not be accepted by a machine until a future versioned schema and sandbox verification exist.

### `ZTR-CANDIDATE-GIT-HEAD-PROBE-1`

```yaml
recipe_id: ZTR-CANDIDATE-GIT-HEAD-PROBE-1
recipe_version: 0-candidate
recipe_class: CANDIDATE
applies_to:
  os: ANY_WITH_GIT
  arch: ANY
execution:
  kind: EXTERNAL_PROBE
  executable_ref: EXTERNAL_GIT
  program: null
  shell: false
  argv: ["-C", "<registered_project_root>", "rev-parse", "HEAD"]
authorization:
  user_confirmation_required: false
  elevation: NEVER
verification_status: NOT_YET_VERIFIED
postcondition:
  verification_id: GIT_HEAD_CAPTURED_OR_TYPED_UNAVAILABLE
provenance:
  source_file: console/console_runtime/receipt_producer.py
  source_line: 234
```

The current implementation does not make Git a Core gate, but its outcomes are semantically distinct: an attempted probe can fail with `GIT_FACT_UNAVAILABLE`, which is a capability failure/evidence gap (`console/console_runtime/receipt_producer.py:234`, `console/console_runtime/receipt_producer.py:240`, `console/console_runtime/receipt_producer.py:242`), while an explicit `NOT_APPLICABLE` mode validly returns no Git evidence because it was not requested (`console/console_runtime/receipt_producer.py:252`, `console/console_runtime/receipt_producer.py:254`). They are not the same successful degradation.

### `ZTR-CANDIDATE-RESIDENT-RESTART-1`

```yaml
recipe_id: ZTR-CANDIDATE-RESIDENT-RESTART-1
recipe_version: 0-candidate
recipe_class: CANDIDATE
applies_to:
  os: WINDOWS
  arch: ANY
execution:
  kind: EXISTING_REGISTERED_TASK_ACTION
  executable_ref: WINDOWS_SCHTASKS
  program: null
  shell: false
  argv: ["/Run", "/TN", "<registered_emh_task_name>"]
authorization:
  user_confirmation_required: true
  elevation: UNKNOWN
verification_status: NOT_YET_VERIFIED
postcondition:
  verification_id: RECOVERY_REQUEST_ACCEPTED_THEN_FRESH_RESIDENT_HEALTH_READBACK
provenance:
  source_file: console/console_runtime/resident.py
  source_line: 95
```

The existing watchdog performs this automatically under its installed policy and backoff (`console/console_runtime/resident.py:103`, `console/console_runtime/resident.py:123`, `console/console_runtime/resident.py:128`). Its current `restarted` result records `schtasks` return code zero, which proves only that the recovery request was accepted; this Candidate's postcondition would still need to prove a fresh PID, Runtime restoration, and Core readiness through subsequent machine readback (`console/console_runtime/resident.py:132`, `console/console_runtime/resident.py:141`). A general AI-facing remediation executor would require an explicit authorization boundary; Phase 1 did not validate one.

### `ZTR-CANDIDATE-GATEWAY-ONLY-REGISTRATION-1`

```yaml
recipe_id: ZTR-CANDIDATE-GATEWAY-ONLY-REGISTRATION-1
recipe_version: 0-candidate
recipe_class: CANDIDATE
applies_to:
  os: WINDOWS
  arch: X86_64_CURRENTLY_EVIDENCED
execution:
  kind: EXISTING_INSTALL_SCRIPT
  executable_ref: POWERSHELL_HOST
  program: null
  shell: false
  argv:
    - -NoProfile
    - -ExecutionPolicy
    - Bypass
    - -File
    - <installation_root>/console/install_emh_gateway_tunnel.ps1
    - -RuntimePythonExe
    - <private_runtime_python>
    - -GatewayOnly
authorization:
  user_confirmation_required: true
  elevation: UNKNOWN
verification_status: NOT_YET_VERIFIED
postcondition:
  verification_id: LOCAL_MCP_GATEWAY_PROFILE_READBACK
provenance:
  source_file: console/install_emh_gateway_tunnel.ps1
  source_line: 12
```

This is only a candidate translation of the present script parameters and task registration behavior (`console/install_emh_gateway_tunnel.ps1:12`, `console/install_emh_gateway_tunnel.ps1:14`, `console/install_emh_gateway_tunnel.ps1:208`). It is not a verified Release recipe and still depends on host PowerShell, a not-yet-defined private runtime layout, and an existing Tunnel key at the installer's fixed path. The key is opened before `$RegisterTunnel = -not $GatewayOnly`, so `-GatewayOnly` does not currently remove that prerequisite (`console/install_emh_gateway_tunnel.ps1:96`, `console/install_emh_gateway_tunnel.ps1:103`, `console/install_emh_gateway_tunnel.ps1:139`).

Summary:

```yaml
candidate_recipe_count: 3
verified_recipe_count: 0
all_verification_status: NOT_YET_VERIFIED
```

## 7. Owner vs Remediation Executor Findings

| Condition | Current factual owner | Possible executor | Evidence-backed limit |
|---|---|---|---|
| Canonical/projection corruption | EMH | EMH under an explicit repair contract | Health has typed states, but Phase 1 did not execute rebuild (`runtime/sqlite_projection.py:559`, `runtime/fts5_discovery.py:805`) |
| Local EMH port bind failure | Host environment / selected deployment | User or EMH configuration workflow | Server delegates actual bind to Uvicorn; no safe automatic port-selection contract exists (`console/console_runtime/server.py:111`) |
| Registered EMH runtime stopped | EMH deployment | Existing watchdog policy | Watchdog may request the registered task, not kill another process; request acceptance does not prove a fresh PID or restored health (`console/console_runtime/resident.py:80`, `console/console_runtime/resident.py:95`, `console/console_runtime/resident.py:132`) |
| External Git missing | Host environment | User | Git evidence can be typed unavailable; Core continues (`console/console_runtime/receipt_producer.py:234`, `console/console_runtime/receipt_producer.py:252`) |
| Tunnel credential/profile unavailable | External integration / user environment | User or external platform | Installer consumes an existing key before the GatewayOnly branch; later Tunnel client/profile checks are skipped only for GatewayOnly. It does not own identity issuance (`console/install_emh_gateway_tunnel.ps1:96`, `console/install_emh_gateway_tunnel.ps1:103`, `console/install_emh_gateway_tunnel.ps1:139`, `console/install_emh_gateway_tunnel.ps1:141`) |
| MCP actor/project mismatch | Integration identity/binding | User/EMH bounded binding workflow | Request fails closed at authentication/project resolution (`console/console_runtime/mcp_server.py:1724`, `console/console_runtime/mcp_server.py:1740`) |

No current generic owner/executor enum is authoritative; the table is a candidate model derived from the cited behavior.

## 8. Phase 2 Verification Requirements

1. Define a versioned composite-state schema without changing Canonical authority.
2. Build a truly side-effect-free probe path and prove zero filesystem/database/registry/service/network mutation in an isolated environment.
3. Decide which existing derived states are part of `CORE.READY` versus capability health, then test transition truth tables.
4. Test port conflict under an explicit deployment profile and prove it does not mislabel Canonical Core.
5. Test actor/project/auth failures independently from transport and Core health.
6. Define an executable-reference registry (`EMH_SELF`, `EXTERNAL_GIT`, `WINDOWS_SCHTASKS`, etc.) with exact argv, `shell: false`, allowlists, and provenance. Its `EMH_SELF` design must preserve the current distinctions among Console/Gateway modules, the watchdog script, and the discovery CLI script, including installation-root and WorkingDirectory contracts.
7. Sandbox every Candidate Recipe; verify postconditions, idempotency, elevation, cancellation, rollback, and audit evidence. Until then all remain `NOT_YET_VERIFIED`.
8. Prove display strings cannot flow into machine execution fields.

## 9. Self-attack results

- **Gateway naming trap:** the in-process Bootstrap does not require an HTTP Gateway, so “Gateway method” does not imply transport dependency (`console/console_runtime/bootstrap.py:227`, `console/console_runtime/bootstrap.py:262`).
- **Read-only naming trap:** `health.py` says read-only but its composed projection/FTS methods can create files (`console/console_runtime/health.py:49`, `console/console_runtime/canonical.py:44`, `runtime/fts5_discovery.py:815`).
- **Optionality reversal:** GatewayOnly skips later Tunnel task/client/profile behavior, but the installer still requires the existing Tunnel key before reaching that branch (`console/install_emh_gateway_tunnel.ps1:96`, `console/install_emh_gateway_tunnel.ps1:103`, `console/install_emh_gateway_tunnel.ps1:139`). FTS is separately mandatory for Bootstrap (`console/console_runtime/bootstrap.py:307`) even though it is architecturally derived.
- **State inflation attack:** no code evidence was found for freezing every task-card example state, especially `MIGRATING`; it remains a design question.
- **Recipe authority attack:** existing strings are descriptions, UI guidance, or bounded installer code. Treating them as a generic machine contract would create new authority that the repository does not currently grant.

## Axis 3 verdict

```yaml
status: COMPLETE
composite_state_model: PARTIALLY_CONFIRMED
transport_core_decoupling: PARTIALLY_CONFIRMED
pure_preflight_currently_available: CONTRADICTED_BY_CODE
machine_authority_raw_shell_string: NOT_FOUND_IN_CURRENT_SCOPE
emh_self_necessity: PARTIALLY_CONFIRMED
candidate_recipe_count: 3
verified_recipe_count: 0
architecture_gaps:
  - NO_VERSIONED_COMPOSITE_STATE_CONTRACT
  - BOOTSTRAP_AGGREGATES_DERIVED_STATE
  - HEALTH_PROBES_NOT_SIDE_EFFECT_FREE
  - NO_PROFILE_SCOPED_BLOCKING_MODEL
  - GATEWAY_ONLY_EXISTING_TUNNEL_KEY_COUPLING
  - NO_EMH_SELF_RESOLVER
```
