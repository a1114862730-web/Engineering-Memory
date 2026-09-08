# Zero-to-Ready Product Boundary & Distribution — Executive Audit Summary

```yaml
audit_id: TASK-EMH-ZERO-TO-READY-READ-ONLY-AUDIT-1
goal_id: GOAL-EMH-ZERO-TO-SELF-SERVICE-DEPLOYMENT-1
project_id: project:engineering-memory
baseline:
  branch: master
  head: a05407147c83f229a6fb6c09e66f1d4cc2fa7f32
result: PASS_CANDIDATE
phase: PHASE_1_FACTUAL_AUDIT
production_route_selected: false
verified_recipe_count: 0
```

`PASS_CANDIDATE` means the four required audits and registers are complete enough for independent review. It does **not** mean that a Release, recipe, installer, idempotency claim, or clean-machine deployment has been verified.

## Answer-first conclusions

1. The current asset is a validated Python Core deployed from a source/venv layout, not a hermetic Release. Host/venv Python selection and explicit `site-packages` injection are current facts (`console/install_emh_gateway_tunnel.ps1:43`, `console/install_emh_gateway_tunnel.ps1:47`, `console/console_runtime/mcp_server.py:22`, `console/console_runtime/mcp_server.py:39`).
2. Nothing found requires a Go/Rust rewrite. Existing explicit-interpreter hooks support a bounded private-runtime spike, but do not prove it will succeed (`console/install_emh_autostart.ps1:13`, `console/install_emh_autostart.ps1:27`).
3. The primary Distribution Layer gap is source/data/resource identity: schemas and UI are source-relative, mutable roots default into the checkout, and discovery exports an absolute Python script (`runtime/schema_gate.py:24`, `console/console_runtime/server.py:96`, `console/console_runtime/paths.py:35`, `console/console_runtime/paths.py:41`, `console/console_runtime/mcp_server.py:1157`).
4. Git is a capability dependency for Git evidence/project correlation, not a Canonical Core hard dependency. `GIT_FACT_UNAVAILABLE` is a capability failure/evidence gap, while explicit `NOT_APPLICABLE` is a distinct valid branch where Git evidence was not requested; they are not one successful degradation (`console/console_runtime/receipt_producer.py:234`, `console/console_runtime/receipt_producer.py:242`, `console/console_runtime/receipt_producer.py:252`, `console/console_runtime/receipt_producer.py:254`).
5. Core and transport are partially separable: the Journal Engine opens read-only without a listener, but the resident deployment uses HTTP/parsed-payload health failure to trigger a Scheduled Task recovery request. `schtasks` return code zero proves only request acceptance, not a fresh PID, restored Runtime, or Core `READY` (`runtime/engine.py:61`, `runtime/engine.py:69`; `console/console_runtime/resident.py:41`, `console/console_runtime/resident.py:50`, `console/console_runtime/resident.py:128`, `console/console_runtime/resident.py:132`).
6. Current health/Bootstrap code cannot be relabelled as a pure side-effect-free Preflight. `CanonicalSession.open()` invokes projection creation, FTS health opens derived state, and Candidate/Relation/Goal-projection read paths take locks whose implementation writes owner metadata (`console/console_runtime/canonical.py:40`, `console/console_runtime/canonical.py:44`; `runtime/fts5_discovery.py:815`, `runtime/fts5_discovery.py:822`; `console/console_runtime/candidate_store.py:268`; `console/console_runtime/relation_work.py:497`; `console/console_runtime/orchestrator.py:572`, `console/console_runtime/goal_ledger.py:204`, `console/console_runtime/goal_ledger.py:206`; `runtime/writer_lock.py:64`).
7. No tracked code was found that directly modifies Cursor, Claude, VS Code, ChatGPT, DeepSeek, K3, Trae, Qoder, or WorkBuddy configuration files. EMH does write its own per-user discovery locator (`console/console_runtime/mcp_server.py:1127`, `console/console_runtime/mcp_server.py:1138`). This is compatible with Export-over-Mutate, but an Integration Profile generator does not yet exist.
8. Existing machine subprocess paths mostly use argv arrays with `shell: false` semantics, while raw command strings are used for display/provenance. This supports, but does not implement, a future structured machine contract (`console/console_runtime/receipt_producer.py:236`, `console/console_runtime/resident.py:95`, `console/console_runtime/security.py:102`, `ingestion/adapters/runtime_receipt.py:6`).
9. Dependency boundaries differ by layer. The Journal/Schema/Canonical and foundational projection implementation directly needs `jsonschema`/`referencing`, but the current `console/emh.py` product CLI unconditionally imports `mcp_server` before dispatch, which imports MCP and transport-auth/Pydantic. Therefore MCP/Pydantic are current CLI import-hard dependencies even though Journal Core itself needs no MCP listener (`console/emh.py:31`, `console/console_runtime/mcp_server.py:48`, `console/console_runtime/mcp_server.py:65`, `console/console_runtime/transport_auth.py:15`, `console/console_runtime/transport_auth.py:16`). Future split feasibility remains a Phase 2 question.

## Deliverables

| Path | Status | Purpose |
|---|---|---|
| `docs/audit/zero-to-ready/AUDIT_AXIS_1_DEPENDENCIES.md` | COMPLETE | Source/Release dependencies, Python, SQLite/FTS/JSON, native extensions, external binaries |
| `docs/audit/zero-to-ready/AUDIT_AXIS_2_MUTATION_SURFACE.md` | COMPLETE | Full write-surface matrix, ownership/lifecycle, indirect read-path mutations, third-party configuration audit |
| `docs/audit/zero-to-ready/AUDIT_AXIS_3_STATE_AND_CONTRACT.md` | COMPLETE | Check inventory, composite-state mapping, coupling, raw-command audit, `EMH_SELF`, Candidate Recipes |
| `docs/audit/zero-to-ready/AUDIT_AXIS_4_DISTRIBUTION_FEASIBILITY.md` | COMPLETE | Path/interpreter/subprocess/dynamic/resource audit and route ranking |
| `docs/audit/zero-to-ready/AUDIT_ZERO_TO_READY_EXECUTIVE_SUMMARY.md` | COMPLETE | Cross-axis verdicts, Spike and Friction registers |

## Architecture Assumption Verdict

| # | Assumption | Verdict | Code-grounded reason |
|---:|---|---|---|
| 1 | Release can avoid a system Python dependency | `NOT_YET_PROVABLE` | Explicit runtime selection exists, but current installers fall back to host `python.exe`; no private runtime has been packaged (`console/install_emh_gateway_tunnel.ps1:44`, `console/install_emh_gateway_tunnel.ps1:47`) |
| 2 | Existing Python Core can be wrapped without rewrite | `PARTIALLY_CONFIRMED` | Conventional imports and explicit interpreter hooks support a spike; resource/native closure remains unproved (`console/install_emh_autostart.ps1:27`, `runtime/schema_gate.py:24`) |
| 3 | Source Development and Release dependencies can be separated | `PARTIALLY_CONFIRMED` | Library Core and Console/MCP/UI roles are distinguishable, but only one mixed requirements file exists and the current `console/emh.py` CLI imports MCP/Pydantic before dispatch (`console/requirements-mcp.txt:2`, `runtime/schema_gate.py:18`, `console/emh.py:31`, `console/console_runtime/mcp_server.py:48`, `console/console_runtime/transport_auth.py:16`) |
| 4 | Git is not a Core-required dependency | `CONFIRMED_BY_CODE` | Git is called by evidence/project helpers, not Journal/Schema Core; evidence supports typed absence (`console/console_runtime/receipt_producer.py:234`, `console/console_runtime/receipt_producer.py:252`) |
| 5 | Transport/Gateway state can be decoupled from Core | `PARTIALLY_CONFIRMED` | Engine read-only is listener-independent; resident health/recovery is HTTP-coupled (`runtime/engine.py:61`, `console/console_runtime/resident.py:41`) |
| 6 | Export over Mutate is compatible with current code | `PARTIALLY_CONFIRMED` | No tracked client-config writers were found; current locator is EMH-owned. Absence is scope-bounded, not universal proof (`console/console_runtime/mcp_server.py:1127`, `console/console_runtime/mcp_server.py:1138`) |
| 7 | Integration Profiles can replace invasive adapters | `NOT_YET_PROVABLE` | Neither an invasive tracked adapter fleet nor a versioned Integration Profile generator exists in current scope |
| 8 | An `EMH_SELF` abstraction is necessary | `PARTIALLY_CONFIRMED` | Current carriers are distinct: Console uses `-m console_runtime.server`, Gateway uses `-m console_runtime.mcp_server`, watchdog uses an absolute `resident.py`, and discovery publishes `console/emh.py`; Release self-resolution must preserve module/script and WorkingDirectory contracts (`console/install_emh_autostart.ps1:104`, `console/install_emh_autostart.ps1:113`, `console/install_emh_gateway_tunnel.ps1:112`, `console/console_runtime/mcp_server.py:1157`) |
| 9 | Machine contracts should avoid raw shell authority | `CONFIRMED_BY_CODE` | Existing runtime execution uses argv lists/no shell and the receipt adapter explicitly is not an execution engine (`console/console_runtime/resident.py:95`, `ingestion/adapters/runtime_receipt.py:6`) |
| 10 | Preflight can be a pure read-only deterministic evaluator | `CONTRADICTED_BY_CODE` for reuse of current composition; future design remains possible | Current health/Bootstrap composition can create/open SQLite/FTS and write lock metadata (`console/console_runtime/canonical.py:44`, `runtime/sqlite_projection.py:126`, `runtime/fts5_discovery.py:815`) |
| 11 | Composite State Model is compatible with product structure | `PARTIALLY_CONFIRMED` | Existing health reports distinct dimensions, but no versioned composite contract/profile-scoped blocking exists (`console/console_runtime/health.py:57`, `console/console_runtime/health.py:65`, `console/console_runtime/health.py:81`) |
| 12 | Product has a clear Distribution Layer gap | `CONFIRMED_BY_CODE` | No Release lock/artifact layout, source-relative resources, checkout-relative mutable roots, and untracked UI dist (`console/console_runtime/paths.py:35`, `.gitignore:22`, `console/console_runtime/server.py:96`) |

Summary:

```yaml
confirmed:
  - 4_GIT_NOT_CORE_REQUIRED
  - 9_NO_RAW_SHELL_MACHINE_AUTHORITY
  - 12_DISTRIBUTION_LAYER_GAP
partially_confirmed:
  - 2_WRAP_EXISTING_PYTHON_CORE
  - 3_SOURCE_RELEASE_DEPENDENCY_SEPARATION
  - 5_TRANSPORT_CORE_DECOUPLING
  - 6_EXPORT_OVER_MUTATE_COMPATIBILITY
  - 8_EMH_SELF_NECESSITY
  - 11_COMPOSITE_STATE_COMPATIBILITY
contradicted:
  - 10_CURRENT_HEALTH_BOOTSTRAP_AS_PURE_PREFLIGHT
not_yet_provable:
  - 1_RELEASE_WITHOUT_SYSTEM_PYTHON
  - 7_INTEGRATION_PROFILE_REPLACEMENT
```

## Distribution Route Priority

| Rank | Route | Evidence strength | Principal blocker | Phase 2 meaning |
|---:|---|---|---|---|
| 1 | Private / Portable Python Runtime | Conditional spike priority 1; Windows/source-layout biased | Runtime/dependency/resource/data layout absent | Explore a hermetic baseline; not a production selection |
| 2 | Native Launcher + Private Runtime | Delivery shell over Rank 1, not an independent runtime route | No `EMH_SELF`/installation-root/carrier contract | Compare stable invocation and host escape with the private-runtime candidate |
| 3 | Frozen Executable | Plausible but least tested | Resource collection, native closure, hidden imports, and freezer behavior remain `UNKNOWN` | Compare only after prerequisite evidence; no blocker is claimed insurmountable |

Evidence and complete caveats are in `AUDIT_AXIS_4_DISTRIBUTION_FEASIBILITY.md`. `PRODUCTION_ROUTE_SELECTED: false`.

## Phase 2 Spike Candidate Register

### `ZTR-S01-PRIVATE-RUNTIME-LAYOUT`

```yaml
id: ZTR-S01-PRIVATE-RUNTIME-LAYOUT
question_to_answer: Can the current library Core, current product CLI, and local Gateway run from a private CPython tree with no global Python or PATH dependency?
evidence_from_phase_1:
  - console/install_emh_gateway_tunnel.ps1:12
  - console/emh.py:31
  - console/console_runtime/mcp_server.py:48
  - console/console_runtime/transport_auth.py:16
  - console/console_runtime/mcp_server.py:22
  - runtime/dependencies.json:4
bounded_scope: Isolated temporary install root; one Windows AMD64 target; no production task/service registration.
expected_artifact: Reproducible layout manifest, invocation transcript, dependency inventory, teardown record.
success_criteria: All selected entrypoints run using only private interpreter/packages; minimal current CLI acceptance includes MCP/Pydantic unless a separately reviewed split is implemented; host Python removal from PATH does not change results; zero external writes outside declared temp/data roots.
risks: Native DLL closure, licensing, accidental system Python fallback.
priority: P0_1
```

### `ZTR-S02-SQLITE-FTS-NATIVE-CLOSURE`

```yaml
id: ZTR-S02-SQLITE-FTS-NATIVE-CLOSURE
question_to_answer: Does the packaged runtime preserve SQLite, FTS5/trigram, JSON functions, pydantic-core, rpds-py, cryptography, cffi, and the actually required Windows native dependencies?
evidence_from_phase_1:
  - runtime/dependencies.json:8
  - runtime/fts5_discovery.py:811
  - runtime/sqlite_projection.py:128
  - .venv/Lib/site-packages/mcp-1.26.0.dist-info/METADATA:28
  - .venv/Lib/site-packages/pyjwt-2.13.0.dist-info/METADATA:28
  - .venv/Lib/site-packages/cryptography-50.0.0.dist-info/METADATA:25
  - .venv/Lib/site-packages/cryptography-50.0.0.dist-info/RECORD:37
  - .venv/Lib/site-packages/cffi-2.1.1.dist-info/RECORD:2
bounded_scope: Isolated runtime probe and minimal Core replay; no Canonical production data.
expected_artifact: Machine-readable metadata/extras/markers graph, actual-load trace, minimum-bundle/DLL manifest, license inventory, and capability results.
success_criteria: Keep installed-metadata requirements, actual entrypoint loading, and minimum production bundle as separate results; exact selected-entrypoint imports and FTS/JSON probes pass on a clean VM; no undeclared DLL lookup.
risks: CPython ABI, VC runtime, SQLite compile options, native Rust/cffi artifacts, platform wheel availability, overclaiming file presence as runtime necessity.
priority: P0_2
```

### `ZTR-S03-RESOURCE-DATA-ROOT-SEPARATION`

```yaml
id: ZTR-S03-RESOURCE-DATA-ROOT-SEPARATION
question_to_answer: Can schemas/UI resources be read from an immutable install root while all mutable state is confined to declared data/run/readmodel roots?
evidence_from_phase_1:
  - runtime/schema_gate.py:24
  - console/console_runtime/server.py:96
  - console/console_runtime/paths.py:35
bounded_scope: Temporary read-only installation directory and temporary writable data roots.
expected_artifact: Candidate layout contract, file-access trace, path matrix.
success_criteria: Runs from arbitrary CWD and read-only install root; every write is declared; schema/UI loading succeeds.
risks: Hidden relative-path assumptions, locator/script identity, WAL/temp behavior.
priority: P0_3
```

### `ZTR-S04-PREFLIGHT-SIDE-EFFECT-ISOLATION`

```yaml
id: ZTR-S04-PREFLIGHT-SIDE-EFFECT-ISOLATION
question_to_answer: What minimal probes can evaluate prerequisites without creating SQLite, FTS, lock, token, PID, log, registry, task, or client files?
evidence_from_phase_1:
  - console/console_runtime/canonical.py:44
  - runtime/fts5_discovery.py:815
  - console/console_runtime/candidate_store.py:174
bounded_scope: New isolated probe prototype only after explicit Phase 2 authorization; temporary empty roots.
expected_artifact: Probe contract, before/after filesystem and OS-state diff, deterministic state table.
success_criteria: Byte/metadata-identical environment before/after except declared test logs; repeated results deterministic.
risks: SQLite implicit creation, lock owner metadata, network/DNS probes.
priority: P0_4
```

### `ZTR-S05-EMH-SELF-AND-SUBPROCESS-ISOLATION`

```yaml
id: ZTR-S05-EMH-SELF-AND-SUBPROCESS-ISOLATION
question_to_answer: Can one self-reference resolve the CLI script, Console/Gateway module carriers, watchdog script, Scheduled Tasks, locator, and verification calls without host PATH escape or carrier collapse?
evidence_from_phase_1:
  - console/console_runtime/mcp_server.py:1157
  - console/install_emh_autostart.ps1:104
  - console/install_emh_autostart.ps1:113
  - console/install_emh_autostart.ps1:151
  - console/install_emh_gateway_tunnel.ps1:112
  - console/install_emh_gateway_tunnel.ps1:132
bounded_scope: Resolver contract and isolated launcher/shim comparison; no persistent task registration.
expected_artifact: Versioned `EMH_SELF` candidate contract, argv traces, missing-binary matrix.
success_criteria: Exact executable/argv/WorkingDirectory provenance; module-versus-script behavior preserved; `shell: false`; no bare python/emh fallback; typed optional external-binary failures.
risks: Quoting, spaces/Unicode paths, update relocation, Windows process semantics.
priority: P1_1
```

### `ZTR-S06-NATIVE-LAUNCHER`

```yaml
id: ZTR-S06-NATIVE-LAUNCHER
question_to_answer: Does a minimal launcher materially improve self-resolution and lifecycle over a script wrapper?
evidence_from_phase_1:
  - console/install_emh_autostart.ps1:104
  - console/console_runtime/mcp_server.py:1148
bounded_scope: One throwaway Windows launcher and equivalent script shim against the S01 private runtime; no installer.
expected_artifact: Comparative startup/exit/signal/path report and disposable binaries.
success_criteria: Correct root/interpreter resolution, argv forwarding, exit codes, no PATH mutation, clean teardown.
risks: Signing/AV, launcher maintenance, premature platform commitment.
priority: P1_2
```

### `ZTR-S07-FROZEN-EXECUTABLE-COMPARISON`

```yaml
id: ZTR-S07-FROZEN-EXECUTABLE-COMPARISON
question_to_answer: After resource separation, what hidden imports, resources, native files, and runtime behavior does a selected freezer actually require for Core and Gateway?
evidence_from_phase_1:
  - console/console_runtime/mcp_server.py:1936
  - runtime/schema_gate.py:24
  - console/console_runtime/server.py:96
bounded_scope: Minimal Core then local Gateway in a temporary lab; no production artifact or install.
expected_artifact: Tool-neutral freezer findings, hidden-import/data/native manifest, size/startup comparison.
success_criteria: Report hidden imports, resource collection, and freezer behavior from executed evidence; functional parity on clean VM, deterministic resource resolution, no writes to extraction/install root.
risks: Tool-specific lock-in, AV/signing, one-file extraction, native library collection.
priority: P1_3
```

### `ZTR-S08-CANDIDATE-RECIPE-SANDBOX`

```yaml
id: ZTR-S08-CANDIDATE-RECIPE-SANDBOX
question_to_answer: Can structured executable references and argv-only recipes be authorized, executed, verified, repeated, and audited safely?
evidence_from_phase_1:
  - console/console_runtime/receipt_producer.py:236
  - console/console_runtime/resident.py:95
  - ingestion/adapters/runtime_receipt.py:6
bounded_scope: Disposable sandbox; read-only Git probe first; no credential/OAuth/tunnel production action.
expected_artifact: Candidate schema, executor threat model, transcripts, idempotency/elevation verdicts.
success_criteria: Display fields never execute; allowlisted refs only; exact argv/provenance; typed denial/failure; verified postcondition.
risks: Authority confusion, shell injection, elevation, ambiguous ownership.
priority: P1_4
```

### `ZTR-S09-INTEGRATION-PROFILE-EXPORT`

```yaml
id: ZTR-S09-INTEGRATION-PROFILE-EXPORT
question_to_answer: Can EMH generate declarative client snippets/profiles without writing third-party configuration?
evidence_from_phase_1:
  - console/console_runtime/mcp_server.py:1142
  - console/console_runtime/mcp_server.py:1150
bounded_scope: One or two public-profile formats and output-only generator in a temporary directory; no client mutation.
expected_artifact: Versioned profile schema, generated examples, validation/readback plan.
success_criteria: Deterministic secret-free export; user-controlled placement; no third-party file writes.
risks: Client schema drift, secret leakage, confusing generated with verified.
priority: P1_5
```

### `ZTR-S10-CLEAN-MACHINE-LIFECYCLE`

```yaml
id: ZTR-S10-CLEAN-MACHINE-LIFECYCLE
question_to_answer: Can the selected route install, first-run, upgrade, rollback, and uninstall while preserving user data and leaving no undeclared host state?
evidence_from_phase_1:
  - console/install_emh_autostart.ps1:206
  - console/install_emh_gateway_tunnel.ps1:208
  - console/console_runtime/paths.py:41
bounded_scope: Disposable VM after route selection; explicit state inventory; no production host.
expected_artifact: Lifecycle transcript, state diff, rollback/uninstall manifest, retention policy evidence.
success_criteria: Reproducible clean install; declared state only; safe data preservation/removal choices; exact readback.
risks: Scheduled Tasks, ACLs, credentials, locked files, rollback/data-version compatibility.
priority: P2_AFTER_ROUTE_DECISION
```

```yaml
PHASE_2_SPIKE_CANDIDATES:
  count: 10
  ordered_list:
    - ZTR-S01-PRIVATE-RUNTIME-LAYOUT
    - ZTR-S02-SQLITE-FTS-NATIVE-CLOSURE
    - ZTR-S03-RESOURCE-DATA-ROOT-SEPARATION
    - ZTR-S04-PREFLIGHT-SIDE-EFFECT-ISOLATION
    - ZTR-S05-EMH-SELF-AND-SUBPROCESS-ISOLATION
    - ZTR-S06-NATIVE-LAUNCHER
    - ZTR-S07-FROZEN-EXECUTABLE-COMPARISON
    - ZTR-S08-CANDIDATE-RECIPE-SANDBOX
    - ZTR-S09-INTEGRATION-PROFILE-EXPORT
    - ZTR-S10-CLEAN-MACHINE-LIFECYCLE
phase_1_execution_of_spikes: NONE
```

The numbered list is an exploration order, not the acceptance dependency graph. The latter is:

```yaml
PHASE_2_ACCEPTANCE_DEPENDENCIES:
  - S01_layout_experiment <-> S03_resource_data_root_contract
  - S03_root_isolation_evidence -> S01_hermetic_acceptance
  - S05_selected_entrypoint_subprocess_isolation -> S01_hermetic_acceptance
  - S01_candidate_runtime -> S02_native_capability_verification
  - S02_verified_native_closure -> S01_hermetic_acceptance
  - S03_mutation_root_inventory -> S04_side_effect_free_verification
  - S01 + S05 -> S06_native_launcher_comparison
  - S03 + S02_inventory -> S07_freezer_comparison
  - selected_route + layout + executable_identity -> S10_lifecycle_verification
phase_2_authorized_by_this_report: false
```

## Friction Register

### `FRICTION-ZTR-01-READ-METHODS-CREATE-DERIVED-STATE`

```yaml
id: FRICTION-ZTR-01-READ-METHODS-CREATE-DERIVED-STATE
observation: Health/Canonical read composition can create/open SQLite and FTS files.
evidence:
  - console/console_runtime/canonical.py:44
  - runtime/sqlite_projection.py:126
  - runtime/fts5_discovery.py:815
impact: Blocks direct reuse as a side-effect-free Preflight and makes empty-root observation alter the root.
category: STATE_MODEL
suggested_followup: Separate non-creating inspection from create/open and prove filesystem identity in S04.
phase: PHASE_2
```

### `FRICTION-ZTR-02-READ-LOCK-METADATA-WRITES`

```yaml
id: FRICTION-ZTR-02-READ-LOCK-METADATA-WRITES
observation: Candidate initialization/get/list, Relation get/list, and Goal Ledger/projection reads acquire WriterLock; lock acquisition creates its directory/file and writes owner metadata.
evidence:
  - console/console_runtime/candidate_store.py:174
  - console/console_runtime/candidate_store.py:268
  - console/console_runtime/relation_work.py:498
  - console/console_runtime/orchestrator.py:572
  - console/console_runtime/goal_ledger.py:204
  - console/console_runtime/goal_ledger.py:206
  - console/console_runtime/goal_projection.py:251
  - runtime/writer_lock.py:59
  - runtime/writer_lock.py:64
impact: A logically read request is not filesystem-side-effect-free.
category: STATE_MODEL
suggested_followup: Define read concurrency behavior separately from writer ownership before Preflight reuse.
phase: PHASE_2
```

### `FRICTION-ZTR-03-SOURCE-DATA-COLOCATION`

```yaml
id: FRICTION-ZTR-03-SOURCE-DATA-COLOCATION
observation: Canonical, run, and Read Model defaults are all derived from the source checkout.
evidence:
  - console/console_runtime/paths.py:35
  - console/console_runtime/paths.py:41
  - console/console_runtime/paths.py:47
impact: Read-only installation roots, upgrades, multi-user ownership, backup, and uninstall cannot be specified cleanly.
category: DISTRIBUTION
suggested_followup: S03 layout contract; keep Canonical authority unchanged.
phase: PHASE_2
```

### `FRICTION-ZTR-04-NO-RELEASE-DEPENDENCY-CONTRACT`

```yaml
id: FRICTION-ZTR-04-NO-RELEASE-DEPENDENCY-CONTRACT
observation: The only tracked Python requirements file mixes library Core, current CLI, Console/MCP packages, while runtime/dependencies.json is a validated snapshot rather than an install lock; installed metadata additionally exposes cryptography/cffi native inputs.
evidence:
  - console/requirements-mcp.txt:2
  - runtime/dependencies.json:3
  - runtime/dependencies.json:47
impact: Release dependency closure, the current CLI's MCP/Pydantic import-hard boundary, transitive native files, licenses, extras, and platform markers are not reproducible from one authority.
category: BUILD
suggested_followup: Produce a route-specific locked manifest during S01/S02 without changing Source Development requirements prematurely.
phase: PHASE_2
```

### `FRICTION-ZTR-05-UI-DIST-NOT-TRACKED`

```yaml
id: FRICTION-ZTR-05-UI-DIST-NOT-TRACKED
observation: UI build output and node_modules are ignored; server runtime expects dist unless static serving is disabled.
evidence:
  - .gitignore:22
  - .gitignore:23
  - console/console_runtime/api.py:323
impact: A source archive is not automatically a complete Console Release.
category: BUILD
suggested_followup: Define deterministic frontend build input/output and include only immutable dist in Release artifact.
phase: PHASE_2
```

### `FRICTION-ZTR-06-HOST-PYTHON-ESCAPE`

```yaml
id: FRICTION-ZTR-06-HOST-PYTHON-ESCAPE
observation: Manual Console and watchdog wrappers invoke bare python; installers fall back to host Get-Command python.exe.
evidence:
  - console/start_emh_console.ps1:39
  - console/emh_runtime_watchdog.ps1:13
  - console/install_emh_gateway_tunnel.ps1:47
impact: Release execution can escape to an incompatible host interpreter.
category: DISTRIBUTION
suggested_followup: S01/S05 must prove absence of all Release-mode fallbacks.
phase: PHASE_2
```

### `FRICTION-ZTR-07-IGNORED-TUNNEL-PAYLOAD`

```yaml
id: FRICTION-ZTR-07-IGNORED-TUNNEL-PAYLOAD
observation: Tracked runtime requires an explicit tunnel executable/key/profile, while the locally present tunnel payload is ignored and therefore not a reproducible tracked Release input.
evidence:
  - .gitignore:50
  - console/console_runtime/tunnel_resident.py:186
  - console/console_runtime/tunnel_resident.py:189
impact: Remote-tunnel packaging, licensing, provenance, and upgrade ownership remain outside Core distribution evidence.
category: INTEGRATION
suggested_followup: Keep tunnel as an optional integration profile and audit its artifact contract separately.
phase: LATER
```

### `FRICTION-ZTR-08-RESIDENT-HTTP-RECOVERY-COUPLING`

```yaml
id: FRICTION-ZTR-08-RESIDENT-HTTP-RECOVERY-COUPLING
observation: Any HTTP/parse failure or partial health payload is treated as unhealthy and may trigger a registered runtime task; a zero `schtasks` code records only recovery-request acceptance.
evidence:
  - console/console_runtime/resident.py:47
  - console/console_runtime/resident.py:50
  - console/console_runtime/resident.py:128
  - console/console_runtime/resident.py:132
impact: Port/listener/HTTP/payload failure can drive deployment recovery even when Canonical Core may be readable in-process; the current result does not prove a fresh PID or restored Runtime/Core readiness.
category: STATE_MODEL
suggested_followup: Test profile-scoped liveness and Core health independently before defining state transitions.
phase: PHASE_2
```

### `FRICTION-ZTR-09-LOG-RETENTION-UNDEFINED`

```yaml
id: FRICTION-ZTR-09-LOG-RETENTION-UNDEFINED
observation: Resident and service logs append to run files; no rotation/retention contract was found in the inspected paths.
evidence:
  - console/console_runtime/resident.py:73
  - console/console_runtime/resident.py:76
  - console/console_runtime/paths.py:22
impact: Long-lived Release disk usage and support-data lifecycle are unspecified.
category: DOCUMENTATION
suggested_followup: Define bounded retention and sanitized support export after the data-root contract.
phase: LATER
```

### `FRICTION-ZTR-10-AUDIT-CARRIER-PATH-ERROR`

```yaml
id: FRICTION-ZTR-10-AUDIT-CARRIER-PATH-ERROR
observation: During read-only evidence collection, the executor initially queried ingestion/adapters/runtime_receipt.py under an incorrect console/console_runtime prefix; one bounded corrected read succeeded.
evidence: Tool transcript for this audit; no repository file is evidence of an executor input typo.
impact: One failed read and one retry; no state mutation and no audit conclusion changed.
category: TESTABILITY
suggested_followup: None; report as executor self-error and retain corrected citation ingestion/adapters/runtime_receipt.py:6.
phase: NONE
```

### `FRICTION-ZTR-11-GATEWAY-ONLY-EXISTING-TUNNEL-KEY-COUPLING`

```yaml
id: FRICTION-ZTR-11-GATEWAY-ONLY-EXISTING-TUNNEL-KEY-COUPLING
observation: The combined installer validates and opens the existing Tunnel RuntimeKeyFile before it computes the GatewayOnly branch.
evidence:
  - console/install_emh_gateway_tunnel.ps1:96
  - console/install_emh_gateway_tunnel.ps1:103
  - console/install_emh_gateway_tunnel.ps1:139
impact: GatewayOnly skips specific later Tunnel registration/client/profile/doctor behavior, but a clean user without the existing key can fail before that isolation takes effect.
category: STATE_MODEL_OR_DEPLOYMENT_PROFILE
suggested_followup: In Phase 2, isolate or explicitly contract Gateway-only prerequisites; do not create, read, or copy credential content for the spike.
phase: PHASE_2
```

```yaml
FRICTION:
  count: 11
  hidden_for_pass: false
```

## Self-attack verdict

The required attacks changed or narrowed several initially attractive conclusions:

- `requirements-mcp.txt` is not a single-layer dependency truth source: library Core is smaller, the current CLI has an unconditional MCP/Pydantic import closure, and installed metadata exposes cryptography/cffi native inputs whose actual loads/minimum bundle remain unknown (`runtime/schema_gate.py:18`, `console/emh.py:31`, `console/console_runtime/mcp_server.py:48`, `console/console_runtime/transport_auth.py:16`, `.venv/Lib/site-packages/mcp-1.26.0.dist-info/METADATA:28`).
- Git is not hard Core, but FTS is hard for current Bootstrap despite being a derived index (`console/console_runtime/bootstrap.py:305`, `console/console_runtime/bootstrap.py:307`).
- A method/comment labelled read-only is not sufficient evidence of zero writes (`console/console_runtime/health.py:49`, `console/console_runtime/canonical.py:44`).
- Shell-free Python subprocesses do not eliminate PATH assumptions in PowerShell wrappers (`console/start_emh_console.ps1:39`).
- Absence of EMH dynamic plugins does not eliminate third-party hidden imports/native resources (`console/console_runtime/mcp_server.py:1936`).
- Gateway method calls do not imply HTTP transport, while Resident health does (`console/console_runtime/bootstrap.py:227`, `console/console_runtime/resident.py:48`).
- GatewayOnly does not fully isolate installation prerequisites because the existing Tunnel key is opened before the branch (`console/install_emh_gateway_tunnel.ps1:103`, `console/install_emh_gateway_tunnel.ps1:139`).
- Current-machine test success does not prove clean Release behavior (`runtime/dependencies.json:47`, `runtime/dependencies.json:48`).

No code fact found forces a language rewrite. No code fact proves a Release route ready.

## Phase 1 boundary compliance

```yaml
code_mutation: NONE
runtime_or_product_config_mutation: NONE
build_script_mutation: NONE
packaging_artifact_generation: NONE
host_environment_mutation: NONE
environment_variable_mutation: NONE
registry_or_service_or_scheduled_task_mutation: NONE
third_party_client_config_mutation: NONE
runtime_gateway_tunnel_reload: NONE
oauth_or_auth3_mutation: NONE
emh_write: NONE
git_commit: NONE
git_push: NONE
authorized_document_writes_only: true
```

## Recommendation

Review this corrected evidence independently before authorizing Phase 2. The spike numbering is exploratory; acceptance must follow the explicit dependency graph above, including current CLI closure, selected-entrypoint isolation, native/SQLite/cryptography/cffi evidence, resource/data-root separation, and side-effect-free Preflight verification. Treat the private runtime as a conditional Windows/source-layout-biased spike priority and the native launcher as its delivery shell, not a selected independent route. Do not start an Installer until a route, layout, lifecycle, executable-reference/carrier contract, and Gateway-only prerequisite boundary have each passed isolated-machine verification.
