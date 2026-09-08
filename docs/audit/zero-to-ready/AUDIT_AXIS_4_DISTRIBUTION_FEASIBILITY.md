# Axis 4 — Distribution Feasibility Code Audit

Audit identity: `TASK-EMH-ZERO-TO-READY-READ-ONLY-AUDIT-1`
Baseline: `master @ a05407147c83f229a6fb6c09e66f1d4cc2fa7f32`
Evidence boundary: static tracked-code/config inspection plus safe read-only interpreter/SQLite/package metadata probes. No runtime, freezer, launcher, installer, or packaging artifact was downloaded or built.

## Executive finding

The current Python Core is a credible packaging target, but the repository is still a source-layout deployment rather than a distributable product. The highest-evidence Phase 2 exploration priority is a **private/portable CPython runtime**, with a **small native launcher as a delivery shell over that same private-runtime candidate**. This ranking is conditional and biased toward the currently evidenced Windows/source layout; it is not a production selection. A **frozen executable** remains plausible but ranks third because resource collection, native-wheel closure, package internals, hidden imports, and actual freezer behavior remain `UNKNOWN` until tested.

This is a spike priority, not a production route selection.

The dominant blockers are not Python language semantics. They are:

- source-tree-relative module/resource discovery (`console/emh.py:16`, `runtime/schema_gate.py:24`);
- mutable data roots colocated with the source checkout (`console/console_runtime/paths.py:35`, `console/console_runtime/paths.py:41`, `console/console_runtime/paths.py:47`);
- explicit venv `site-packages` injection and host-interpreter selection (`console/console_runtime/mcp_server.py:22`, `console/console_runtime/mcp_server.py:39`, `console/install_emh_gateway_tunnel.ps1:43`, `console/install_emh_gateway_tunnel.ps1:47`);
- static UI output that is locally generated but not tracked (`.gitignore:22`, `console/console_runtime/api.py:323`);
- Windows deployment scripts and optional tunnel integration that assume external host facilities (`console/install_emh_autostart.ps1:206`, `console/install_emh_gateway_tunnel.ps1:208`, `console/console_runtime/tunnel_resident.py:186`).

## 1. Path Resolution Audit

| Pattern | Locations | Current semantics | frozen_runtime_risk | private_runtime_risk | launcher_risk | Severity |
|---|---|---|---|---|---|---|
| `__file__` → source parents | `console/emh.py:16`, `console/console_runtime/server.py:40`, `console/console_runtime/mcp_server.py:44`, `console/console_runtime/paths.py:15` | Discovers workspace/console roots from source layout | High: freezer extraction/install roots differ | Medium: works only if preserved layout | Medium: launcher must pass a stable install root | High |
| Schema directory beside repository root | `runtime/schema_gate.py:24`, `runtime/schema_gate.py:50`, `runtime/schema_gate.py:66` | Loads JSON schemas from `<source-root>/schema/v0.1` at runtime | High: schemas must be collected and addressable | Medium: bundle layout must preserve or override resource root | Medium | High |
| UI static directory beside Console package | `console/console_runtime/server.py:96`, `console/console_runtime/server.py:97`, `console/console_runtime/api.py:323` | Defaults to `console/ui/dist`; returns a build error if absent | High: collected data required | Medium: distribution must include built assets | Low if launcher supplies explicit `--static-dir` | High |
| Workspace-relative mutable roots | `console/console_runtime/paths.py:30`, `console/console_runtime/paths.py:35`, `console/console_runtime/paths.py:41`, `console/console_runtime/paths.py:47` | Defaults Canonical, run, and Read Model under checkout | High: frozen/install root may be read-only/ephemeral | High: Program Files-style install cannot be data root | High: launcher must resolve/install data roots | Critical |
| Discovery locator defaults `cli_entry` from source | `console/console_runtime/mcp_server.py:1142`, `console/console_runtime/mcp_server.py:1148`, `console/console_runtime/mcp_server.py:1157` | Exports absolute `console/emh.py` path | High: script may not exist in frozen form | Medium: works only with preserved source layout | High: should export launcher/EMH_SELF | High |
| Installer derives repository root from script root | `console/install_emh_autostart.ps1:25`, `console/install_emh_gateway_tunnel.ps1:42` | Installer assumes scripts live within the product tree | Medium | Medium | Low if formalized as installation root | Medium |
| Manual start sets Console as working directory | `console/start_emh_console.ps1:39`, `console/start_emh_console.ps1:41` | Module import depends on working directory/PATH behavior | Medium | High | High unless launcher pins module path/env | High |
| Runtime resident derives Console/workspace parents | `console/console_runtime/resident.py:22`, `console/console_runtime/resident.py:23`, `console/console_runtime/resident.py:153` | Assumes repository-shaped directory hierarchy | High | Medium | Medium | Medium |

### Negative findings

- No product occurrence of `os.getcwd()`, `Path.cwd()`, or `sys.argv[0]` was found in tracked Python under `runtime/`, `ingestion/`, and `console/console_runtime/`. This reduces ambient-CWD risk inside the Core, but wrappers still choose a working directory explicitly (`console/start_emh_console.ps1:41`).
- No hard-coded `D:\Engineering-Memory` path was found in the principal tracked Core/Console modules. Hard-coded paths exist in historical/local scripts under `console/run/`; those files are operational evidence/experiments and must not be silently packaged as product entrypoints. One example is `console/run/e2e_quant_write.py:114`.
- Environment overrides for data roots exist (`console/console_runtime/paths.py:37`, `console/console_runtime/paths.py:43`, `console/console_runtime/paths.py:49`), but environment mutation is not a Release layout design. A launcher could set child-process-only values; a formal configuration/data-root contract is still needed.

## 2. Interpreter Resolution Audit

### Current interpreter behavior

- Both installed HTTP carriers accept an explicit `RuntimePythonExe`; absent that, they resolve host `python.exe` through `Get-Command` (`console/install_emh_autostart.ps1:13`, `console/install_emh_autostart.ps1:27`, `console/install_emh_autostart.ps1:30`; `console/install_emh_gateway_tunnel.ps1:12`, `console/install_emh_gateway_tunnel.ps1:44`, `console/install_emh_gateway_tunnel.ps1:47`).
- The installers validate selected imports before registration (`console/install_emh_autostart.ps1:38`, `console/install_emh_gateway_tunnel.ps1:55`). That is good fail-fast behavior but proves a source/resident prerequisite, not a hermetic Release.
- For managed venvs, the Scheduled Task can invoke the base interpreter's `pythonw.exe` and inject the venv `site-packages` explicitly (`console/console_runtime/mcp_server.py:23`, `console/console_runtime/mcp_server.py:28`, `console/console_runtime/mcp_server.py:36`, `console/console_runtime/mcp_server.py:39`). The Console server has the same hook (`console/console_runtime/server.py:25`, `console/console_runtime/server.py:34`).
- The installed execution carriers are distinct. The Console task uses `pythonw.exe -m console_runtime.server` and a Console WorkingDirectory (`console/install_emh_autostart.ps1:104`, `console/install_emh_autostart.ps1:147`, `console/install_emh_autostart.ps1:150`, `console/install_emh_autostart.ps1:151`); the Gateway task uses `pythonw.exe -m console_runtime.mcp_server` (`console/install_emh_gateway_tunnel.ps1:94`, `console/install_emh_gateway_tunnel.ps1:112`, `console/install_emh_gateway_tunnel.ps1:132`); and the watchdog carries the absolute `resident.py` script (`console/install_emh_autostart.ps1:108`, `console/install_emh_autostart.ps1:113`). Discovery separately exports the `console/emh.py` CLI script (`console/console_runtime/mcp_server.py:1148`, `console/console_runtime/mcp_server.py:1157`). A Release resolver must not collapse these module and script carriers into one `console/emh.py` path.
- Manual Console and watchdog wrappers use bare `python` (`console/start_emh_console.ps1:39`, `console/emh_runtime_watchdog.ps1:13`). These are direct host-PATH escape paths.
- Receipt tools default to repository `.venv\Scripts\python.exe` or `EMH_TEST_PYTHON`, which is appropriate for source development but not a Release resolver (`tools/produce_emh_receipt.ps1:16`, `tools/produce_emh_receipt.ps1:20`; `tools/submit_emh_receipt.ps1:130`, `tools/submit_emh_receipt.ps1:141`).
- The tracked Python product does not spawn a generic bare `python` subprocess. Uses of `sys.executable` are confined to developer/trial tooling, e.g. `tools/authority_bound_trial.py:86`, rather than the Core runtime.

### Host escape verdict

```yaml
source_development:
  host_python_dependency: EXPECTED_AND_PRESENT
release_currently:
  host_python_dependency: PRESENT
  path_escape_risk:
    - console/start_emh_console.ps1
    - console/emh_runtime_watchdog.ps1
  private_runtime_ready: NOT_YET_PROVABLE
```

A private runtime could reuse the existing explicit-interpreter hooks. Phase 2 must prove that every production carrier resolves only the private interpreter and that no wrapper falls back to `Get-Command python.exe` or bare `python` in Release mode.

## 3. Subprocess Audit

| Caller/capability | Invocation | shell | External binary | Path resolution | Release risk | Candidate mitigation |
|---|---|---:|---|---|---|---|
| Git evidence adapter | argv list + timeout/capture | false | `git` | PATH by program name | Capability unavailable on clean host | Explicit `EXTERNAL_GIT` capability probe; typed unavailable; optional integration (`ingestion/adapters/git_file.py:117`) |
| Project/Git inspection | argv list | false | `git` | PATH | Same | Keep out of Core-ready gate (`console/console_runtime/projects.py:196`, `console/console_runtime/projects.py:198`) |
| Receipt producer/Gateway Git facts | argv list + cwd | false | `git` | PATH | Same | Profile capability and provenance result (`console/console_runtime/receipt_producer.py:234`, `console/console_runtime/receipt_gateway.py:937`) |
| Resident recovery | fixed argv list | false | `schtasks.exe` | Windows system resolution | Windows-only deployment and task-name coupling | Deployment-profile executor reference (`console/console_runtime/resident.py:95`) |
| Token ACL hardening | fixed tuple argv | false | `icacls.exe` | Windows system resolution | Windows-only security behavior | Typed OS capability probe; fail closed for write surface (`console/console_runtime/security.py:91`, `console/console_runtime/security.py:102`) |
| Tunnel resident doctor/run | resolved absolute executable + argv | false | tunnel client | Explicit path | Binary is external/ignored; Windows Job APIs and credential store | Separate optional integration package/profile (`console/console_runtime/tunnel_resident.py:186`, `console/console_runtime/tunnel_resident.py:203`, `console/console_runtime/tunnel_resident.py:214`) |
| Tunnel long-running process | `Popen` argv + sanitized child environment | false | tunnel client | Explicit path | Same; packaging/license/provenance unknown | Do not place in Core package until separately sourced and verified (`console/console_runtime/tunnel_resident.py:195`, `console/console_runtime/tunnel_resident.py:224`) |
| UI build | npm/Vite scripts | shell controlled by npm outside Python Core | Node/npm | Host toolchain in source development | Static assets absent from tracked checkout | Build once in release pipeline; ship immutable output (`console/ui/package.json:6`, `console/ui/package.json:11`) |

No `shell=True`, `os.system`, `subprocess.check_call`, or `subprocess.check_output` was found in the principal tracked Python product. PowerShell scripts necessarily execute host commands, but their role is installer/developer/ops rather than a generic machine recipe engine.

### Platform assumptions

- Resident recovery and ACL hardening directly name Windows tools (`console/console_runtime/resident.py:96`, `console/console_runtime/security.py:92`).
- Tunnel supervision uses Windows Job Object behavior and Credential Manager access; the tracked module describes a Windows-resident integration, not a portable Core (`console/console_runtime/tunnel_resident.py:21`, `console/console_runtime/tunnel_resident.py:89`, `console/console_runtime/tunnel_resident.py:223`).
- Core runtime dependencies record Windows AMD64 as the currently validated platform (`runtime/dependencies.json:5`, `runtime/dependencies.json:6`). This is evidence of the current target, not proof of a portable multi-platform Release.

## 4. Dynamic Loading and Static-Analysis Blind Spots

### Findings

- No product plugin loader using `importlib`, `pkgutil`, filesystem module scanning, or variable-name `__import__` was found under the principal tracked runtime/ingestion/Console packages.
- Source bootstraps manipulate `sys.path` from `__file__` (`console/emh.py:16`, `console/emh.py:18`, `console/console_runtime/mcp_server.py:44`, `console/console_runtime/mcp_server.py:46`). A freezer must replace or validate those assumptions.
- `site.addsitedir` injects selected venv packages before FastMCP/FastAPI imports (`console/console_runtime/mcp_server.py:22`, `console/console_runtime/mcp_server.py:39`; `console/console_runtime/server.py:34`). This is explicit dynamic package-path loading even though module names are static.
- Uvicorn is imported late inside server entrypoints (`console/console_runtime/server.py:108`, `console/console_runtime/mcp_server.py:1936`). Freezer discovery must include it.
- Installer import probes use string `__import__` for dependency validation (`console/install_emh_autostart.ps1:89`, `console/install_emh_autostart.ps1:93`). These are build/install probes, not runtime plugin loading.

### Freezer blind spots

1. Transitive internals of MCP/FastAPI/Uvicorn/Pydantic may load modules or resources not visible in EMH's own AST. Phase 1 did not inspect or freeze third-party package source.
2. Native extensions in `pydantic-core`, `rpds-py`, and the installed Windows MCP metadata closure (`pywin32`, `cryptography`, and `cffi`) are S02/freezer inventory inputs; actual selected-entrypoint loading and the minimum bundle remain `UNKNOWN_OR_NOT_YET_PROVABLE`; see Axis 1.
3. Late Uvicorn import and ASGI/MCP package metadata/resources need a freezer collection trace.
4. Source-relative schemas and static UI files are data files, not imports, so a hidden-import fix alone is insufficient.

**Verdict:** low evidence of an EMH-specific dynamic plugin blocker, but significant third-party/freezer unknowns remain. Hidden imports, resource collection completeness, and freezer behavior were not tested and remain `UNKNOWN`; they are not proven insurmountable blockers. `FROZEN_EXECUTABLE_FEASIBLE: NOT_YET_PROVABLE`.

## 5. Data and Resource Loading

| Resource/data | Current location method | Portable runtime implication | Frozen binary implication | Native launcher + private runtime implication |
|---|---|---|---|---|
| Canonical JSON Schemas | `Path(__file__).parents[1]/schema/v0.1` (`runtime/schema_gate.py:24`) | Preserve install-relative resource tree or add explicit resource root | Collect as freezer data and resolve via freezer-safe resource API | Launcher can supply stable installation/resource root |
| Console UI | Default `console/ui/dist` beside package (`console/console_runtime/server.py:96`) | Ship prebuilt dist; Node not needed at runtime | Collect static tree; validate MIME/routing | Launcher/config can pass `--static-dir` |
| Canonical Journal | Workspace-relative or `EMH_CANONICAL_ROOT` (`console/console_runtime/paths.py:35`) | Must move to writable data root | Must never default inside one-file extraction tree | Launcher resolves user/machine data root |
| SQLite projection and FTS | Under Canonical root (`runtime/sqlite_projection.py:102`, `runtime/fts5_discovery.py:187`) | Bundle SQLite capability with private Python; preserve writable/WAL semantics | Include `_sqlite3`/SQLite DLL; test WAL/temp/locking | Same as portable runtime |
| Read Model | Workspace-relative or `EMH_READMODEL_DIR` (`console/console_runtime/paths.py:47`) | Explicit durable derived-data root | Avoid extraction/temp root | Launcher resolves derived-data root |
| PID/token/log/Candidate/Goal state | `console/run` or override (`console/console_runtime/paths.py:41`) | Explicit per-user/per-machine runtime root | Avoid installed/extraction root | Launcher is well placed to choose root/ACL policy |
| Discovery locator | per-user config path, absolute CLI entry (`console/console_runtime/mcp_server.py:1138`, `console/console_runtime/mcp_server.py:1157`) | Replace source script entry with Release self identity | Point at frozen executable | Point at native launcher |
| Tunnel executable/key/profile | explicit resolved external paths (`console/console_runtime/tunnel_resident.py:186`, `console/console_runtime/tunnel_resident.py:189`) | Keep as optional integration, not implicit Core payload | Separate artifact/licensing decision | Launcher/profile resolver may discover it explicitly |

No certificate bundle or custom OpenSSL asset owned by EMH was found in tracked source. HTTP/TLS behavior inherited from Python/MCP/HTTP dependencies remains a transitive packaging concern rather than an EMH resource contract.

## 6. Distribution Candidate Route Ranking

### Rank 1 — Route A: Private / Portable Python Runtime

```yaml
route: PRIVATE_OR_PORTABLE_PYTHON_RUNTIME
ranking_basis: CONDITIONAL_SPIKE_PRIORITY_WINDOWS_SOURCE_LAYOUT_BIASED
evidence_supported_strengths:
  - Existing code already accepts an explicit runtime Python path.
  - Current verified kernel is CPython 3.11.15 on Windows AMD64.
  - Product imports are conventional Python modules with no EMH plugin loader.
  - Native extensions can remain ordinary wheel payloads in a controlled site-packages tree.
known_blockers:
  - No Release dependency lock or artifact manifest.
  - Source-relative resources and mutable roots are not separated.
  - Bare-python/Get-Command fallbacks exist.
  - UI dist and tunnel payload are not tracked Release inputs.
unknowns:
  - Clean-machine VC runtime/native DLL closure.
  - License/notices and redistribution policy.
  - Cross-platform wheel/runtime matrix.
  - Upgrade/uninstall/data preservation semantics.
phase_2_spikes_required:
  - private-runtime-layout
  - dependency-and-native-wheel-closure
  - sqlite-fts-json-package-probe
  - resource-and-data-root-isolation
  - subprocess-host-escape-audit
relative_complexity: MEDIUM
recommended_spike_priority: 1
production_route_selected: false
```

Evidence: explicit runtime selection and site-package injection already exist (`console/install_emh_gateway_tunnel.ps1:12`, `console/console_runtime/mcp_server.py:22`, `console/console_runtime/mcp_server.py:39`); the validated interpreter is recorded in `runtime/dependencies.json:4` through `runtime/dependencies.json:6`.

### Rank 2 — Route C: Native Launcher + Private Runtime

```yaml
route: NATIVE_LAUNCHER_PLUS_PRIVATE_RUNTIME
route_role: DELIVERY_SHELL_OVER_PRIVATE_RUNTIME_CANDIDATE_NOT_INDEPENDENT_RUNTIME_ROUTE
evidence_supported_strengths:
  - Can provide a stable EMH_SELF identity and installation-root resolver.
  - Can pin the private interpreter and child-only data/resource configuration.
  - Reuses Route A instead of rewriting the Python Core.
known_blockers:
  - Depends on completing the private-runtime layout first.
  - Launcher language, signing, update, error-reporting, and platform matrix are undefined.
  - Existing discovery locator exports a Python script path.
unknowns:
  - Exact launcher contract and process/signal behavior.
  - Whether a script/shim suffices on non-Windows platforms.
  - Code-signing and SmartScreen/user-trust behavior.
phase_2_spikes_required:
  - emh-self-resolution-contract
  - launcher-process-and-exit-code-probe
  - discovery-locator-release-shape
relative_complexity: MEDIUM_HIGH
recommended_spike_priority: 2
production_route_selected: false
```

Evidence: current installation already pins different execution shapes: Console and Gateway module arguments plus WorkingDirectory, and an absolute watchdog script (`console/install_emh_autostart.ps1:104`, `console/install_emh_autostart.ps1:113`, `console/install_emh_autostart.ps1:151`, `console/install_emh_gateway_tunnel.ps1:112`, `console/install_emh_gateway_tunnel.ps1:132`), while discovery exports `console/emh.py` (`console/console_runtime/mcp_server.py:1148`, `console/console_runtime/mcp_server.py:1157`). A launcher would be a delivery shell over the private runtime candidate that formalizes installation-root, interpreter, module-versus-script, WorkingDirectory, and locator identity; it is not an independent runtime distribution route.

### Rank 3 — Route B: Frozen Executable

```yaml
route: FROZEN_EXECUTABLE
evidence_supported_strengths:
  - Principal EMH modules use static imports.
  - Could expose one stable executable and eliminate host Python at runtime.
known_source_constraints:
  - Schemas and UI assets are currently source-relative.
  - Mutable roots currently default into the source checkout.
unknowns:
  - Whether resource collection/resolution changes work under a selected freezer.
  - Which native extensions and platform DLLs the selected entrypoints actually load and the freezer must collect.
  - MCP/FastAPI/Uvicorn hidden imports, metadata, and resource behavior under a selected freezer.
  - One-file versus one-directory behavior.
  - Multiprocess/network/server behavior after freezing.
  - Startup latency, AV false positives, signing, update replacement.
  - Whether tunnel integration remains a separate executable.
phase_2_spikes_required:
  - minimal-core-freezer-analysis
  - full-gateway-hidden-import-trace
  - schema-ui-resource-bundle
  - sqlite-fts-native-extension-probe
relative_complexity: HIGH
recommended_spike_priority: 3
production_route_selected: false
```

No PyInstaller, Nuitka, Briefcase, or other freezer configuration is tracked. Phase 1 did not run any freezer.

## 7. Cross-route Comparison

| Criterion | Private runtime | Native launcher + private runtime | Frozen executable |
|---|---|---|---|
| Reuses validated Python Core | Strong | Strong | Strong, subject to freezer behavior |
| Removes host Python requirement | Candidate yes | Candidate yes | Candidate yes |
| Requires Core rewrite | No evidence | No evidence | No evidence |
| Solves stable `EMH_SELF` | Needs wrapper/entry script | Strongest fit | Yes |
| Handles source-relative resources unchanged | Only with preserved layout | Launcher can supply roots | No; collection/resolver work needed |
| Native extension risk | Ordinary wheel/runtime closure | Same as private runtime | Freezer-specific binary collection |
| Clean upgrade/uninstall design | Missing | Missing | Missing |
| Phase 1 proof level | Partial | Partial, depends on Route A | Not yet provable |

## 8. Phase 2 Spike Requirements Derived From Axis 4

1. **Private runtime layout:** materialize a bounded, non-global runtime in an isolated directory; prove no PATH or system-Python use for each selected module/script carrier. The current `console/emh.py` acceptance input includes its unconditional MCP/Pydantic import closure.
2. **Native dependency closure:** enumerate exact installed metadata requirements, extras/markers, wheels, `.pyd`, DLLs, VC runtime, and notices—including cryptography/cffi as inputs—then separately prove actual loads and the minimum production closure on a clean Windows VM.
3. **SQLite capability:** prove SQLite version, FTS5 tokenizer, JSON functions, WAL/locking, and no extension loading in packaged layout.
4. **Resource layout:** package schemas and UI dist; relocate Canonical/run/Read Model roots; prove operation from a read-only install root and arbitrary CWD.
5. **Subprocess isolation:** exercise every selected module/script entrypoint and production subprocess with missing/present binaries; prove interpreter provenance, WorkingDirectory behavior, and Core versus capability status.
6. **EMH_SELF/launcher:** define how the CLI script, Console/Gateway modules, watchdog script, Scheduled Tasks, locator, child interpreter, exit codes, and upgrades resolve the same installation without erasing their carrier distinctions.
7. **Freezer comparison:** only after resource/data separation, test rather than assume hidden imports, resource collection, native files, and freezer behavior in a minimal and full Gateway build.
8. **Lifecycle:** install, first run, upgrade, rollback, uninstall-with-data-retention, and clean-machine validation.

## 9. Self-attack results

- **Requirements omission attack:** source imports exposed library-Core hard dependencies (`jsonschema`, `referencing`) and a current CLI import-hard MCP/Pydantic closure; installed metadata exposed native transitive packages, including cryptography/cffi, not visible as top-level lines in `requirements-mcp.txt`. Axis 1 records the three evidence layers.
- **System binary attack:** Git is reached through helper modules, while `schtasks.exe`, `icacls.exe`, and the tunnel client are hidden behind runtime helpers (`console/console_runtime/resident.py:95`, `console/console_runtime/security.py:102`, `console/console_runtime/tunnel_resident.py:224`). None may be inferred from Python imports.
- **Shell/PATH attack:** principal Python subprocesses avoid a shell, but legacy/manual PowerShell wrappers still escape to bare `python` (`console/start_emh_console.ps1:39`, `console/emh_runtime_watchdog.ps1:13`).
- **Dynamic-loading attack:** no EMH plugin loader was found, but `site.addsitedir`, late Uvicorn imports, third-party package internals, and native wheels remain packaging blind spots (`console/console_runtime/mcp_server.py:39`, `console/console_runtime/mcp_server.py:1936`).
- **Optional/hard inversion:** Git is optional evidence, whereas FTS—architecturally a disposable index—is a hard gate for current Bootstrap (`console/console_runtime/bootstrap.py:307`).
- **Release-environment gap:** tests and runtime manifests validate this source/venv machine; they do not prove operation on a clean Release host (`runtime/dependencies.json:47`, `runtime/dependencies.json:48`).
- **Rewrite hypothesis attack:** none of the found blockers requires changing implementation language. Conversely, absence of a language blocker does not prove any packaging route works.

## Axis 4 verdict

```yaml
status: COMPLETE
current_distribution_form: SOURCE_DEVELOPMENT_OR_RESIDENT_SOURCE_LAYOUT
release_without_system_python: NOT_YET_PROVABLE
python_core_wrappable_without_rewrite: PARTIALLY_CONFIRMED
ranked_phase_2_routes:
  - 1: PRIVATE_OR_PORTABLE_PYTHON_RUNTIME
  - 2: NATIVE_LAUNCHER_PLUS_PRIVATE_RUNTIME
  - 3: FROZEN_EXECUTABLE
production_route_selected: false
packaging_artifact_generated: false
material_gaps:
  - NO_RELEASE_DEPENDENCY_LOCK
  - NO_INSTALLATION_DATA_RESOURCE_LAYOUT_CONTRACT
  - NO_EMH_SELF_RESOLVER
  - HOST_PYTHON_PATH_FALLBACKS
  - UNTRACKED_UI_BUILD_OUTPUT
  - UNPROVEN_NATIVE_EXTENSION_AND_DLL_CLOSURE
```
