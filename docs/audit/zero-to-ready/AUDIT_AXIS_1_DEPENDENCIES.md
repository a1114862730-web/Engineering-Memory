# Axis 1 — Dependency Stratification & Distribution Isolation

Audit identity: `TASK-EMH-ZERO-TO-READY-READ-ONLY-AUDIT-1`
Baseline: `master @ a05407147c83f229a6fb6c09e66f1d4cc2fa7f32`
Method: tracked-file inventory, source import/subprocess search, installed-distribution metadata, and read-only in-memory runtime probes. No package was installed, upgraded, downloaded, or built.

## Executive finding

The repository already contains a comparatively separable Python Core, but it does not contain a Release dependency specification or self-contained runtime. The only tracked Python requirements file combines Console and MCP dependencies, while `runtime/dependencies.json` separately describes the Canonical/Projection/FTS runtime. Current Windows installation scripts select a host `python.exe`, resolve its base `pythonw.exe`, and attach a venv `site-packages`; therefore the current deployment is source/resident deployment, not hermetic Release deployment (`console/install_emh_gateway_tunnel.ps1:43`, `console/install_emh_gateway_tunnel.ps1:47`, `console/install_emh_gateway_tunnel.ps1:59`, `console/install_emh_gateway_tunnel.ps1:72`, `console/install_emh_gateway_tunnel.ps1:89`).

The code does not support a Go/Rust rewrite conclusion. It supports a Phase 2 packaging investigation around the existing CPython kernel, with explicit work required for resource layout, native wheels, static UI assets, and data-root separation. At the library level, the Journal/Schema/Canonical and foundational projection implementation has direct hard dependencies on `jsonschema` and `referencing`, not an MCP listener. That fact does not make the current product CLI minimal: `console/emh.py` imports `read_discovery_locator` from `mcp_server` before command dispatch, and that module imports MCP plus `transport_auth`, which imports MCP and Pydantic (`console/emh.py:31`, `console/console_runtime/mcp_server.py:48`, `console/console_runtime/mcp_server.py:52`, `console/console_runtime/mcp_server.py:65`, `console/console_runtime/transport_auth.py:15`, `console/console_runtime/transport_auth.py:16`). Thus `mcp` and `pydantic` are current CLI import-hard dependencies. Whether Phase 2 can split that closure remains an open implementation question.

## 1. Dependency declaration facts

- No tracked `pyproject.toml`, `setup.py`, `setup.cfg`, `Pipfile`, `poetry.lock`, `uv.lock`, or `.github/` CI configuration was found at this baseline. The only tracked Python dependency declaration is `console/requirements-mcp.txt`.
- The requirements file pins exactly seven top-level packages: MCP, FastAPI, Uvicorn, Pydantic, HTTPX, jsonschema, and referencing (`console/requirements-mcp.txt:2`, `console/requirements-mcp.txt:3`, `console/requirements-mcp.txt:4`, `console/requirements-mcp.txt:5`, `console/requirements-mcp.txt:6`, `console/requirements-mcp.txt:7`, `console/requirements-mcp.txt:8`).
- The Core runtime manifest records CPython 3.11.15 on 64-bit Windows and identifies jsonschema/referencing as its third-party packages (`runtime/dependencies.json:4`, `runtime/dependencies.json:5`, `runtime/dependencies.json:6`, `runtime/dependencies.json:33`, `runtime/dependencies.json:35`, `runtime/dependencies.json:41`). It is a reproducibility record, not an installable lock (`runtime/dependencies.json:3`, `runtime/dependencies.json:47`, `runtime/dependencies.json:48`).
- The frontend has a separate npm dependency graph: React/ReactDOM are application dependencies; TypeScript, Vite, type packages, and the Vite React plugin are development/build dependencies (`console/ui/package.json:6`, `console/ui/package.json:11`, `console/ui/package.json:15`).
- `console/ui/dist/` and `console/ui/node_modules/` are ignored (`.gitignore:22`, `.gitignore:23`); the current local machine has a built `dist`, but zero files under it are tracked. A Release must therefore build and package static assets explicitly rather than assuming the source checkout contains them. The server otherwise returns a development error asking for `npm run build` (`console/console_runtime/api.py:323`, `console/console_runtime/api.py:325`, `console/console_runtime/api.py:342`, `console/console_runtime/api.py:345`).

## 2. Actual source import audit

An AST scan of product Python under `runtime/`, `ingestion/`, and `console/console_runtime/` found only these non-stdlib/non-project top-level imports:

| Imported module | Current code location | Dependency role |
|---|---|---|
| `jsonschema` | `runtime/schema_gate.py:18` | Core hard dependency: full Canonical schema validation |
| `referencing` | `runtime/schema_gate.py:19`, `runtime/schema_gate.py:20` | Core hard dependency: schema `$ref` resolution |
| `fastapi` | `console/console_runtime/api.py:13`, `console/console_runtime/api.py:14`, `console/console_runtime/api.py:15` | Local Console HTTP capability |
| `pydantic` | `console/console_runtime/api.py:16`, `console/console_runtime/transport_auth.py:16` | Console request models and transport-auth models |
| `mcp` | `console/console_runtime/mcp_server.py:48`, `console/console_runtime/mcp_server.py:52`, `console/console_runtime/transport_auth.py:15` | MCP Gateway/transport capability |
| `uvicorn` | `console/console_runtime/server.py:108`, `console/console_runtime/mcp_server.py:1936` | HTTP process serving capability; imported late |

`httpx` has no direct product import in that scan. It remains a Release dependency of the selected MCP/HTTP dependency closure, not an independently demonstrated Core dependency. The scan's library-level classification must also be kept separate from entrypoint reachability: the current `console/emh.py` CLI reaches `mcp` and `pydantic` through its unconditional top-level import chain before it dispatches a command. This rejects both treating every requirements line as Core-hard and treating every transport package as avoidable by the current CLI.

```yaml
LIBRARY_LEVEL_CORE:
  scope: JOURNAL_SCHEMA_CANONICAL_FOUNDATIONAL_PROJECTION
  direct_hard_dependencies:
    - jsonschema
    - referencing
CURRENT_PRODUCT_CLI_ENTRYPOINT: console/emh.py
CURRENT_CLI_IMPORT_HARD_DEP:
  - mcp
  - pydantic
future_split_feasibility: UNKNOWN_OR_NOT_YET_PROVABLE
```

## 3. Dependency inventory and Source/Release matrix

| Dependency/capability | Class | release_required | source_dev_required | capabilities affected | current resolution | Candidate distribution strategy |
|---|---|---:|---:|---|---|---|
| CPython 3.11-compatible runtime | `CORE_HARD_DEP` | Yes for the current implementation | Yes | All Python Core and services | Selected host/venv Python; exact validated snapshot is 3.11.15 | Bundle private CPython or freeze; do not require global PATH |
| Python stdlib (`json`, `hashlib`, `pathlib`, `sqlite3`, etc.) | `CORE_HARD_DEP` | Yes, via runtime | Yes | Canonical Journal, projection, FTS, ingestion | Interpreter stdlib; manifest lists the intended core set (`runtime/dependencies.json:19`) | Bundle with private runtime/frozen image |
| `jsonschema==4.26.0` | `CORE_HARD_DEP` | Yes | Yes | Schema gate and every Canonical entity validation | Pinned requirements and runtime manifest | Bundle wheel and transitive closure |
| `referencing==0.37.0` | `CORE_HARD_DEP` | Yes | Yes | Schema reference resolution | Pinned requirements and runtime manifest | Bundle wheel and transitive closure |
| `mcp==1.26.0` | `CURRENT_CLI_IMPORT_HARD_DEP` / capability dependency | Yes for the current `console/emh.py` CLI; otherwise MCP profiles | Yes for current CLI and MCP development/tests | Current CLI import closure; local/remote Streamable HTTP MCP | `console/emh.py` imports `mcp_server` before dispatch; pinned requirement | Include in the current CLI profile; test whether a later entrypoint split can narrow it |
| `fastapi==0.133.1` | `CAPABILITY_OPTIONAL` | Only for Console UI/API | Yes for Console development/tests | Local Console HTTP API/UI | Pinned requirements and direct imports | Profile-specific component or full default bundle |
| `uvicorn==0.41.0` | `CAPABILITY_OPTIONAL` | For Console/MCP HTTP serving | Yes for service development/tests | Local HTTP processes | Pinned; imported at service start | Bundle and include dynamic-import analysis in freezer spike |
| `pydantic==2.13.4` | `CURRENT_CLI_IMPORT_HARD_DEP` / capability dependency | Yes for the current `console/emh.py` CLI; otherwise Console/MCP auth profiles | Yes for current CLI and associated development | Current CLI import closure, API models, MCP auth | `mcp_server` imports `transport_auth`, which imports Pydantic; pulls native `pydantic-core` | Include in the current CLI profile and bundle a compatible platform wheel; test later split feasibility |
| `httpx==0.28.1` | `CAPABILITY_OPTIONAL` | Through MCP closure/current declared environment | Yes for MCP tests/tools | MCP SDK/client-side dependency closure | Pinned but no direct product import | Resolve from locked Release graph; consider whether direct pin is intentional |
| MCP/FastAPI/Uvicorn transitives | `CAPABILITY_OPTIONAL` | By chosen integration/deployment profile | Yes for associated development | HTTP/MCP/auth/SSE | Only transitively described by installed metadata; no Python lock file | Generate platform-specific locked Release bill of materials |
| React + ReactDOM runtime bundle | `CAPABILITY_OPTIONAL` | Static output required if Console UI ships | Yes | Browser UI | npm manifest; compiled local `dist` is ignored | Build reproducibly, then package immutable static assets |
| Node/TypeScript/Vite/type packages | `DEV_TOOLING` | No after static build | Yes for UI work/build | Frontend construction only | npm package/lock | Keep out of end-user runtime; use Release build pipeline |
| pytest | `DEV_TOOLING` | No | Yes | Formal Python verification | Formal runner imports it and enforces Python >=3.11 (`tools/run_tests.ps1:37`, `tools/run_tests.ps1:40`) | Development/test environment only |
| Git executable | `CAPABILITY_OPTIONAL` | Only for Git evidence/worktree profiles | Yes for repository workflow | Git adapter, Receipt machine facts, registered Git worktree discovery | `subprocess` argv, `shell=False` (`ingestion/adapters/git_file.py:117`, `ingestion/adapters/git_file.py:120`, `console/console_runtime/receipt_producer.py:234`, `console/console_runtime/receipt_producer.py:237`) | External requirement with profile-scoped preflight; Core must remain usable without it |
| PowerShell | `EXTERNAL_RUNTIME_DEP` | Only for current Windows install/ops scripts | Yes for formal Windows workflow | Install/uninstall, test/receipt wrappers | `.ps1` entrypoints | Installer bootstrap dependency or replace with packaged launcher operations |
| `schtasks.exe` | `EXTERNAL_RUNTIME_DEP` | Only for current Windows resident profile | No for Core source execution | Console/Gateway/Tunnel persistence and watchdog recovery | Exact scheduled task operations (`console/install_emh_autostart.ps1:206`, `console/install_emh_gateway_tunnel.ps1:208`, `console/console_runtime/resident.py:95`) | Windows integration profile; non-Core blocking only |
| `icacls.exe` | `EXTERNAL_RUNTIME_DEP` | Windows Console write-token initialization | No on non-Windows Core | Owner-only token ACL | Structured tuple subprocess (`console/console_runtime/security.py:91`, `console/console_runtime/security.py:102`) | Windows security implementation or native equivalent |
| `tunnel-client` | `CAPABILITY_OPTIONAL` / `EXTERNAL_RUNTIME_DEP` | Only REMOTE_TUNNEL behavior after installer prerequisites | No | Outbound tunnel | Caller supplies absolute executable; wrapper validates file (`console/console_runtime/tunnel_resident.py:179`, `console/console_runtime/tunnel_resident.py:186`, `console/console_runtime/tunnel_resident.py:203`) | Separate integration payload/profile; not Core readiness |
| Existing Tunnel `RuntimeKeyFile` | `CURRENT_INSTALLER_PROFILE_COUPLING` | Yes for the current Gateway installer, including `-GatewayOnly` | No | Gateway-only installation prerequisite and Tunnel credential ownership | Installer normalizes and opens the existing key before computing `$RegisterTunnel` (`console/install_emh_gateway_tunnel.ps1:96`, `console/install_emh_gateway_tunnel.ps1:103`, `console/install_emh_gateway_tunnel.ps1:139`) | Phase 2 must isolate Gateway-only prerequisites; do not create/read credential content during analysis |
| Windows Credential Manager / Advapi32 | `CAPABILITY_OPTIONAL` / platform API | Only current Tunnel credential flow after installation | No | Tunnel bearer/key ownership | Direct `ctypes` APIs (`console/console_runtime/tunnel_resident.py:78`, `console/console_runtime/tunnel_resident.py:81`); manual writer (`console/set_emh_tunnel_credential.ps1:28`, `console/set_emh_tunnel_credential.ps1:46`) | Windows integration module with explicit owner authorization |
| Cloudflared | `UNKNOWN` for tracked product; observed local tunnel payload | Only if the external tunnel package needs it | No | Remote tunnel internal implementation | Local ignored binary/manifest, not tracked product source | Treat as external package supply-chain responsibility until a tracked distribution contract exists |
| curl/OpenSSL/SSH/Tailscale/Docker | `UNKNOWN` / not found as product executable calls | No evidence of Core need | Possibly ops outside scoped source | None demonstrated in current tracked product | No matching product subprocess invocation in scoped search | Do not add to Release prerequisites without a profile-specific spike |

## 4. Python runtime facts

### Current source-development requirement

- The formal test runner mechanically requires `sys.version_info >= (3, 11)` (`tools/run_tests.ps1:37`, `tools/run_tests.ps1:40`).
- The runtime manifest records the actually verified interpreter as CPython 3.11.15, MSVC 1944, 64-bit AMD64 Windows (`runtime/dependencies.json:4`, `runtime/dependencies.json:5`, `runtime/dependencies.json:6`). This is evidence for the validated baseline, not proof that all later 3.11+ or all OS/architectures are supported.
- Current wrappers prefer an explicit `-Python`/`EMH_TEST_PYTHON`, then repository `.venv\Scripts\python.exe`; they reject absence rather than installing (`tools/run_tests.ps1:10`, `tools/run_tests.ps1:14`, `tools/run_tests.ps1:19`, `tools/produce_emh_receipt.ps1:16`, `tools/produce_emh_receipt.ps1:20`, `tools/produce_emh_receipt.ps1:22`).
- Current installer logic understands venv `pyvenv.cfg` and manually adds that venv's `Lib\site-packages` to a base `pythonw.exe` (`console/install_emh_autostart.ps1:65`, `console/install_emh_autostart.ps1:68`, `console/install_emh_autostart.ps1:78`, `console/console_runtime/server.py:20`, `console/console_runtime/server.py:34`). This directly couples current resident deployment to a host/base interpreter plus venv layout.
- No product code invokes `pip`, creates a virtualenv, or installs packages. That is favorable for packaging isolation, but it also means no Release dependency materialization exists.

### Future Release host requirement verdict

`NOT_YET_PROVABLE`: the code can plausibly be carried by a private runtime, but no private runtime, freezer configuration, native launcher, locked Release graph, or clean-machine evidence exists. Therefore Phase 1 must not claim that the Release already avoids system Python.

### CPython/layout/path assumptions

- Source bootstraps inject repository parents into `sys.path` (`console/emh.py:15`, `console/emh.py:18`, `console/console_runtime/mcp_server.py:44`, `console/console_runtime/mcp_server.py:46`, `console/console_runtime/server.py:39`, `console/console_runtime/server.py:42`).
- Schema resources are found via `Path(__file__).parents[1]` rather than package resources (`runtime/schema_gate.py:24`, `runtime/schema_gate.py:50`, `runtime/schema_gate.py:66`).
- Current Console and MCP resident modes accept a selected venv site-packages directory and call `site.addsitedir` before third-party imports (`console/console_runtime/server.py:20`, `console/console_runtime/server.py:34`, `console/console_runtime/mcp_server.py:22`, `console/console_runtime/mcp_server.py:39`).
- The manual Console start script calls bare `python` and relies on `-WorkingDirectory $ConsoleDir` (`console/start_emh_console.ps1:39`, `console/start_emh_console.ps1:40`, `console/start_emh_console.ps1:41`). This is a source/ops PATH assumption, not acceptable as a hermetic Release resolver.

## 5. SQLite, FTS5, and JSON facts

### Code facts

- SQLite is Python stdlib `sqlite3`; the projection and FTS modules import it directly (`runtime/sqlite_projection.py:31`, `runtime/fts5_discovery.py:51`). There is no independent Python SQLite binding in requirements.
- Projection opens `<data_dir>/canonical_projection.sqlite3` with stdlib `sqlite3.connect`, supports WAL or DELETE journal modes, and enables `synchronous=FULL`, foreign keys, and a 2-second busy timeout (`runtime/sqlite_projection.py:105`, `runtime/sqlite_projection.py:107`, `runtime/sqlite_projection.py:108`, `runtime/sqlite_projection.py:128`, `runtime/sqlite_projection.py:134`, `runtime/sqlite_projection.py:136`, `runtime/sqlite_projection.py:137`, `runtime/sqlite_projection.py:138`).
- FTS is a separate, disposable `<data_dir>/fts5_discovery.sqlite3` (`runtime/fts5_discovery.py:187`, `runtime/fts5_discovery.py:190`, `runtime/fts5_discovery.py:192`).
- Capability detection performs real in-memory `CREATE VIRTUAL TABLE ... USING fts5`, then tests both `trigram` and `unicode61`; it does not rely solely on compile flags (`runtime/fts5_discovery.py:155`, `runtime/fts5_discovery.py:167`, `runtime/fts5_discovery.py:170`, `runtime/fts5_discovery.py:172`).
- No `load_extension`/`enable_load_extension` use was found in tracked product Python. Therefore there is no code evidence of an external SQLite extension file requirement.

### Read-only runtime probe (alternative machine evidence)

The in-memory probe used `D:\Engineering-Memory\.venv\Scripts\python.exe`; it reported:

- CPython `3.11.15`, win32 AMD64, base prefix under the user's uv-managed CPython installation.
- `sqlite3.sqlite_version = 3.53.1`.
- `ENABLE_FTS5` present and real FTS5 table creation succeeded.
- `json_extract('{"a":1}', '$.a')` returned `1`; JSON SQL functionality is available. Modern SQLite may provide JSON without an `ENABLE_JSON1` compile-option token, so the successful SQL probe is the relevant fact.
- `_sqlite3` resolves to the base runtime's `DLLs\_sqlite3.pyd`, backed by that runtime's `DLLs\sqlite3.dll`; no repository-local SQLite DLL was used.

Implication: a private/frozen Windows runtime must carry the compatible `_sqlite3.pyd`, `sqlite3.dll`, Python DLL, and MSVC runtime assets and must repeat the real FTS5/tokenizer/JSON probe inside the packaged artifact. Current source-machine success is not packaged-runtime verification.

## 6. C-extension matrix

The installed dependency-closure probe evaluated active dependency markers for the current CPython 3.11/Windows AMD64 environment. It is machine evidence for this environment, not a cross-platform lock.

| Binary component | Why present | Current observed artifact | Portability concern | Phase 2 requirement |
|---|---|---|---|---|
| CPython `_sqlite3` | Core projection/FTS | `_sqlite3.pyd` plus `sqlite3.dll` in base runtime | Python ABI, Windows arch, SQLite build options | Packaged FTS5/JSON/transaction probe |
| CPython `_ctypes` | Tunnel wrapper uses Win32 APIs | `_ctypes.pyd` in base runtime | libffi/OS ABI; Win32-only behavior in tunnel code | Windows packaged tunnel smoke test |
| `pydantic-core 2.46.4` | Pydantic models | `_pydantic_core.cp311-win_amd64.pyd` | CPython minor ABI and architecture-specific wheel | Build matrix or bundled compatible wheel |
| `rpds-py 2026.6.3` | jsonschema/referencing transitive | `rpds.cp311-win_amd64.pyd` | Core path inherits native-wheel constraint | Core schema-gate packaged smoke test |
| `pywin32 312` | Active Windows dependency of MCP 1.26.0 metadata | multiple `.pyd` and `.dll` assets | Windows-only, broad binary payload; actual server-side import subset not proven | Determine required subset for MCP server/frozen collection |
| `cryptography 50.0.0` | Installed metadata chain `mcp` → `PyJWT[crypto]` → `cryptography` | `cryptography/hazmat/bindings/_rust.pyd` | Native Rust/OpenSSL binding collection and platform/ABI/license inventory | Include in S02 inputs; separately determine actual entrypoint loading and minimum Release bundle (`.venv/Lib/site-packages/mcp-1.26.0.dist-info/METADATA:28`, `.venv/Lib/site-packages/pyjwt-2.13.0.dist-info/METADATA:28`, `.venv/Lib/site-packages/cryptography-50.0.0.dist-info/METADATA:3`, `.venv/Lib/site-packages/cryptography-50.0.0.dist-info/RECORD:37`) |
| `cffi 2.1.1` | Installed `cryptography` metadata requires `cffi` on CPython | `_cffi_backend.cp311-win_amd64.pyd` | Native backend collection and CPython/platform ABI | Include in S02 inputs; separately determine actual entrypoint loading and minimum Release bundle (`.venv/Lib/site-packages/cryptography-50.0.0.dist-info/METADATA:25`, `.venv/Lib/site-packages/cffi-2.1.1.dist-info/METADATA:3`, `.venv/Lib/site-packages/cffi-2.1.1.dist-info/RECORD:2`) |
| Python DLL / MSVC runtime | CPython host | `python311.dll`, `vcruntime140.dll`, `vcruntime140_1.dll` observed in base runtime | OS/arch/runtime redistribution | Private runtime license/layout and clean-machine validation |

This matrix preserves three distinct claims. `INSTALLED_METADATA_REQUIRES` proves the active installed dependency graph and markers/extras above. `CURRENT_ENTRYPOINT_ACTUALLY_LOADS` is `UNKNOWN_OR_NOT_YET_PROVABLE` for the cryptography/cffi native artifacts because Phase 1 did not trace runtime module loading. `MINIMUM_RELEASE_MUST_BUNDLE` is also `UNKNOWN_OR_NOT_YET_PROVABLE` until the selected Release entrypoints and route are exercised. File presence does not prove that every DLL must ship, but cryptography/cffi cannot be omitted from S02, freezer comparison, native/license inventory, or extras/markers analysis.

No `.so`/`.dylib` evidence was generated because this audit ran on Windows and did not download other platform wheels. glibc/musl/macOS compatibility remains `UNKNOWN`.

## 7. External binary matrix and blocking scope

| Binary/API | used_by_core | used_by_capability | used_only_by_dev_or_ops | blocking_scope |
|---|---:|---:|---:|---|
| Git | No | Yes: Git adapter, project worktree validation, Receipt Git proof | Also development closeout | Git-evidence/project-worktree capability only. `GIT_UNAVAILABLE` is a capability failure/evidence gap (`console/console_runtime/receipt_producer.py:234`, `console/console_runtime/receipt_producer.py:242`); `NOT_APPLICABLE` is a distinct explicit valid branch where Git evidence was not requested (`console/console_runtime/receipt_producer.py:252`, `console/console_runtime/receipt_producer.py:254`) |
| PowerShell | No | Current Windows setup wrappers | Yes | Windows source/resident setup only |
| `schtasks.exe` | No | Windows resident/watchdog | No | Windows resident deployment profile |
| `icacls.exe` | No | Local Console write-token ACL | No | Windows Console write-enabled profile |
| `tunnel-client` | No | Remote tunnel | No | REMOTE_TUNNEL behavior only; the combined installer still has a separate existing-key prerequisite before its GatewayOnly branch |
| Existing Tunnel `RuntimeKeyFile` | No | Current combined Gateway installer | No | Current Gateway-only and Tunnel installation prerequisite; Phase 2 profile-isolation gap |
| Windows Credential Manager/Advapi32 | No | Tunnel credentials | No | Current Windows tunnel runtime profile |
| Browser shell via `Start-Process URL` | No | Convenience only | Yes | Never Core blocking (`console/start_emh_console.ps1:29`, `console/start_emh_console.ps1:75`) |
| Node/npm/tsc/Vite | No | Only to produce UI static bundle | Yes | Release build pipeline; not installed end-user runtime |
| curl/OpenSSL/SSH/Tailscale/Docker | No code evidence | Not demonstrated | Possible external operations outside product scope | Must not block any profile absent a future explicit requirement |

## 8. Hermetic packaging implications

1. The strongest code-supported route is a private CPython runtime first: current installers already prefer absolute interpreter paths and isolate venv site-packages after discovery (`console/install_emh_autostart.ps1:32`, `console/install_emh_autostart.ps1:63`, `console/install_emh_autostart.ps1:84`, `console/install_emh_autostart.ps1:101`). The missing step is to make Distribution own that interpreter/layout instead of discovering a host installation.
2. A Release dependency graph must split at least `LIBRARY_CORE`, `CURRENT_PRODUCT_CLI`, `CONSOLE_HTTP`, `MCP_GATEWAY`, `REMOTE_TUNNEL`, and `DEV_UI_BUILD`. The current single requirements file cannot express either the current CLI's unconditional MCP/Pydantic import closure or future profile-scoped blocking.
3. Native components make “copy `.py` files” insufficient. Package resolution must be per OS/architecture/Python ABI, and Linux glibc/musl remains unknown.
4. Static UI assets and schemas must become explicit Release resources. Schemas are tracked; UI `dist` is not.
5. Git must be a capability preflight, not global Core readiness.
6. Current Windows runtime integration includes Scheduled Tasks, ACL operations, Credential Manager, a tunnel executable, and a combined Gateway installer that checks the existing Tunnel key before its GatewayOnly branch. These do not belong to library Core, but current Gateway-only installation prerequisites are not yet fully profile-isolated (`console/install_emh_gateway_tunnel.ps1:96`, `console/install_emh_gateway_tunnel.ps1:103`, `console/install_emh_gateway_tunnel.ps1:139`).

## 9. UNKNOWN / NEEDS_SPIKE

- `NEEDS_SPIKE-PY-RANGE`: minimum supported Python beyond the tested `>=3.11` assertion, including 3.12/3.13 behavior.
- `NEEDS_SPIKE-LOCK`: reproducible, hash-bound dependency resolution for each Release profile.
- `NEEDS_SPIKE-CEXT-MATRIX`: Windows x64/arm64, macOS, Linux glibc, and Linux musl wheel/runtime compatibility.
- `NEEDS_SPIKE-SQLITE`: packaged `_sqlite3`/SQLite with FTS5 `trigram`, `unicode61`, JSON, WAL, and durability semantics.
- `NEEDS_SPIKE-PYWIN32`: whether the MCP server Release actually needs the full pywin32 payload or only SDK metadata currently forces installation.
- `NEEDS_SPIKE-CLI-CLOSURE`: whether a future CLI entrypoint can split the current unconditional MCP/Pydantic import closure; the current CLI must be accepted with that closure intact.
- `NEEDS_SPIKE-CRYPTO-CFFI`: distinguish installed extras/marker requirements from actual selected-entrypoint loading and the minimum Release bundle; include native artifacts and licenses in S02/freezer inputs.
- `NEEDS_SPIKE-UI`: deterministic frontend build and tracked/package-manifest inclusion without Node at end-user runtime.
- `NEEDS_SPIKE-TUNNEL-SUPPLY`: ownership, versioning, platform matrix, and whether the ignored local tunnel payload is an external prerequisite or distributable component.
- `NEEDS_SPIKE-GATEWAY-ONLY-KEY-ISOLATION`: remove or formally justify the current existing Tunnel key prerequisite before claiming Gateway-only installation prerequisites are isolated.
- `UNKNOWN-NONWINDOWS`: no current installer or runtime acceptance evidence for non-Windows hosts.

## 10. Self-attack results

- Requirements-only reasoning was rejected: library Core directly needs jsonschema/referencing, while the current `console/emh.py` CLI nevertheless imports MCP/Pydantic before dispatch; HTTPX is not directly imported by product source.
- The “SQLite is stdlib so it is pure Python” inference was rejected: `_sqlite3.pyd`, `sqlite3.dll`, Python DLL, and MSVC runtime are native Release assets.
- The “Node is a Release runtime dependency” inference was rejected: server runtime consumes static files; Node is a build dependency, but the output is currently ignored and missing from tracked Release inputs.
- The “Git is Core-hard” inference was rejected: Git calls live in adapters/project/Receipt evidence paths; the Core Journal/Projection code has no Git subprocess.
- The “tunnel binary is in the repo” inference was rejected: the observed `tools/tunnel-client/` payload is ignored and has zero tracked files at this baseline.

## Axis verdict

`COMPLETE_WITH_UNKNOWNS`. Dependency strata are sufficiently evidenced for Phase 2 planning, but no Release route is verified and no non-Windows/native-wheel matrix is proven.
