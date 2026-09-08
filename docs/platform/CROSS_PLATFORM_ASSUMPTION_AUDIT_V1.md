# Cross-Platform Assumption Audit V1

Baseline: `07db2f2eabb814dcfd5e62305f64421b98430cf8`

Scope: `console/`, `ingestion/`, `readmodel/`, `runtime/`, `scripts/`, `tools/`

Method: static source audit (`L0_STATIC`); no product code was changed

## Acceptance counts

```yaml
WINDOWS_SPECIFIC_ASSUMPTIONS:
  count: 14
ILLEGAL_CORE_LEAKS:
  count: 3
WINDOWS_PROVIDER_CANDIDATES:
  count: 7
UNKNOWN_NATIVE_EVIDENCE_REQUIRED:
  count: 8
CLASS_COUNTS:
  CORE_SEMANTIC: 4
  PORTABLE_CAPABILITY: 11
  PLATFORM_PROVIDER: 4
  DISTRIBUTION_PLATFORM_SPECIFIC: 7
  ILLEGAL_PLATFORM_LEAK: 3
  UNKNOWN_NATIVE_EVIDENCE_REQUIRED: 8
```

`WINDOWS_SPECIFIC_ASSUMPTIONS` counts the 4 current platform implementations,
7 Windows distribution assumptions, and 3 illegal Core leaks below. The seven
provider candidates are the four legal provider implementations plus the three leaks
whose likely disposition is provider/taxonomy extraction. Counts describe assumption
groups, not raw search hits.

## Findings

Every row is classified exactly once. `FOLLOW_UP_PRODUCT_REFACTOR` is evidence for a
later task, not authorization to modify existing product code here.

| ID | Class | Source evidence | Finding | Disposition |
|---|---|---|---|---|
| C01 | `CORE_SEMANTIC` | `ingestion/evidence_store.py:285`, `ingestion/evidence_store.py:301` | Evidence intake rejects linked/reparse-backed objects to preserve object identity; the integrity rule is platform-independent. | Keep semantic; providers may implement detection. |
| C02 | `CORE_SEMANTIC` | `ingestion/adapters/git_file.py:145`, `ingestion/adapters/git_file.py:152` | Git material paths are repository-logical and normalized to `/`; this is Git object semantics, not host path semantics. | Keep. |
| C03 | `CORE_SEMANTIC` | `console/console_runtime/security.py:159`, `console/console_runtime/security.py:175` | Origin and loopback boundaries describe local-write security independent of OS. | Keep. |
| C04 | `CORE_SEMANTIC` | `ingestion/adapters/binary_file.py:30`, `ingestion/adapters/binary_file.py:43` | Sensitive material detection must recognize Windows and credential-manager syntax even when ingestion runs elsewhere. | Keep multi-platform recognition. |
| P01 | `PORTABLE_CAPABILITY` | `console/console_runtime/paths.py:40`, `console/console_runtime/paths.py:67` | Install/resource/data/runtime/config roots use explicit environment overrides and `Path`. | Validate on native POSIX. |
| P02 | `PORTABLE_CAPABILITY` | `console/console_runtime/distribution.py:28`, `console/console_runtime/distribution.py:37` | Per-user config discovery already expresses XDG, Windows environment, then home fallback. | Retain as capability evidence; validate precedence natively. |
| P03 | `PORTABLE_CAPABILITY` | `console/console_runtime/distribution.py:133`, `console/console_runtime/distribution.py:152` | Carrier construction uses an explicit interpreter argv and shell-free execution spec. | Validate quoting/foreign cwd on each OS. |
| P04 | `PORTABLE_CAPABILITY` | `console/console_runtime/distribution.py:146`, `console/console_runtime/distribution.py:147` | Source-mode `PYTHONPATH` joins entries with `os.pathsep`. | Keep; native evidence required before support. |
| P05 | `PORTABLE_CAPABILITY` | `console/console_runtime/preflight.py:111`, `console/console_runtime/preflight.py:112` | Preflight obtains OS and architecture through Python platform APIs. | Reuse semantic identifiers, not support claims. |
| P06 | `PORTABLE_CAPABILITY` | `console/console_runtime/preflight.py:27`, `console/console_runtime/preflight.py:40` | SQLite read-only probing is expressed through stdlib SQLite and a file URI. | Keep with native filesystem evidence. |
| P07 | `PORTABLE_CAPABILITY` | `ingestion/adapters/git_file.py:113`, `ingestion/adapters/git_file.py:120` | Git runs as argv with `shell=False`. | Preserve; classify executable availability separately. |
| P08 | `PORTABLE_CAPABILITY` | `console/console_runtime/projects.py:196`, `console/console_runtime/projects.py:203` | Project Git probing uses bounded subprocess execution and explicit failure codes. | Preserve; native CLI behavior still needs evidence. |
| P09 | `PORTABLE_CAPABILITY` | `ingestion/receipt.py:64`, `ingestion/receipt.py:71` | Receipt persistence uses same-directory temp creation plus `os.replace`. | Validate atomicity/durability per filesystem. |
| P10 | `PORTABLE_CAPABILITY` | `console/console_runtime/candidate_store.py:221`, `console/console_runtime/candidate_store.py:239` | Candidate persistence uses `mkstemp`, fsync, replace, and bounded cleanup. | Keep implementation; validate locking/replace natively. |
| P11 | `PORTABLE_CAPABILITY` | `runtime/engine.py:258`, `runtime/engine.py:260` | Durability reporting exposes `os.replace` use and platform identity rather than hiding platform limits. | Keep evidence field; do not infer equal durability. |
| V01 | `PLATFORM_PROVIDER` | `console/console_runtime/security.py:77`, `console/console_runtime/security.py:104` | Private-file hardening selects POSIX mode bits or Windows `icacls`. | Legal provider seam; later extract only if evidence justifies. |
| V02 | `PLATFORM_PROVIDER` | `runtime/writer_lock.py:99`, `runtime/writer_lock.py:116` | Writer lock selects `msvcrt.locking` on Windows and `fcntl.flock` on POSIX. | Legal provider implementation; native lock tests required. |
| V03 | `PLATFORM_PROVIDER` | `console/console_runtime/tunnel_resident.py:78`, `console/console_runtime/tunnel_resident.py:100` | Tunnel credential acquisition is explicitly Windows Credential Manager. | Keep as current Windows provider; other credential providers deferred. |
| V04 | `PLATFORM_PROVIDER` | `console/console_runtime/tunnel_resident.py:115`, `console/console_runtime/tunnel_resident.py:131` | Child lifetime is bound with Windows Job Objects. | Keep as Windows provider; do not generalize to POSIX. |
| D01 | `DISTRIBUTION_PLATFORM_SPECIFIC` | `console/install_emh_autostart.ps1:25`, `console/install_emh_autostart.ps1:99` | Current console distribution requires Windows `pythonw.exe`. | Valid Windows reference distribution only. |
| D02 | `DISTRIBUTION_PLATFORM_SPECIFIC` | `console/install_emh_autostart.ps1:206`, `console/install_emh_autostart.ps1:208` | Autostart/watchdog lifecycle is installed with Task Scheduler. | Valid Windows distribution; not service semantic. |
| D03 | `DISTRIBUTION_PLATFORM_SPECIFIC` | `console/install_emh_gateway_tunnel.ps1:7`, `console/install_emh_gateway_tunnel.ps1:97` | Current tunnel key-file default uses `%APPDATA%` and Windows separators. | Valid legacy Windows installer input; credential migration separate. |
| D04 | `DISTRIBUTION_PLATFORM_SPECIFIC` | `console/install_emh_gateway_tunnel.ps1:72`, `console/install_emh_gateway_tunnel.ps1:93` | Gateway runtime carrier explicitly resolves and probes `pythonw.exe`. | Valid Windows distribution. |
| D05 | `DISTRIBUTION_PLATFORM_SPECIFIC` | `console/install_emh_gateway_tunnel.ps1:184`, `console/install_emh_gateway_tunnel.ps1:216` | Gateway/tunnel installation and rollback use `schtasks.exe`. | Valid Windows distribution. |
| D06 | `DISTRIBUTION_PLATFORM_SPECIFIC` | `console/set_emh_tunnel_credential.ps1:10`, `console/set_emh_tunnel_credential.ps1:54` | Credential issuance is a PowerShell/Windows Credential Manager operation. | Valid Windows administration surface. |
| D07 | `DISTRIBUTION_PLATFORM_SPECIFIC` | `scripts/phase2_build_private_runtime.py:1`, `scripts/phase2_build_private_runtime.py:65`, `scripts/phase2_build_private_runtime.py:85` | Phase 2 private-runtime builder targets Windows embedded Python layout. | Keep Phase 2 artifact; future distributions require real native evidence. |
| L01 | `ILLEGAL_PLATFORM_LEAK` | `console/console_runtime/projects.py:20`, `console/console_runtime/projects.py:22` | A Core project resolver contains a hard-coded `D:\quant-research-workbench` binding. Windows path is acting as built-in product knowledge. | `FOLLOW_UP_PRODUCT_REFACTOR`: move binding fully behind registry/config evidence. |
| L02 | `ILLEGAL_PLATFORM_LEAK` | `console/console_runtime/resident.py:80`, `console/console_runtime/resident.py:96` | Generic Resident restart semantics directly invoke `schtasks.exe` and a Task Scheduler task name. | `FOLLOW_UP_PRODUCT_REFACTOR`: separate watchdog decision from lifecycle provider. |
| L03 | `ILLEGAL_PLATFORM_LEAK` | `ingestion/envelope.py:38`, `ingestion/normalizer.py:31`, `ingestion/adapters/runtime_receipt.py:31` | `POWERSHELL_FACT` is embedded in Core machine-evidence taxonomies; other shells/platform probes have no neutral equivalent. | `FOLLOW_UP_PRODUCT_REFACTOR`: design backward-compatible neutral evidence kind only after native evidence. |
| U01 | `UNKNOWN_NATIVE_EVIDENCE_REQUIRED` | `runtime/dependencies.json:3`, `runtime/dependencies.json:6` | Runtime reproducibility records only the Windows CPython reference. | Obtain L3 Python/SQLite/native-module evidence. |
| U02 | `UNKNOWN_NATIVE_EVIDENCE_REQUIRED` | `runtime/fts5_discovery.py:167`, `runtime/fts5_discovery.py:210` | Stdlib SQLite and FTS5 availability/tokenizers vary by Python distribution. | Native hosted capability probe; Phase 2 FTS closure is not portable proof. |
| U03 | `UNKNOWN_NATIVE_EVIDENCE_REQUIRED` | `runtime/readmodel_builder.py:40`, `runtime/readmodel_builder.py:1237` | Directory swap explicitly reports a Windows atomicity limit; POSIX/macOS durability is not thereby proven. | Native filesystem fault/replace evidence. |
| U04 | `UNKNOWN_NATIVE_EVIDENCE_REQUIRED` | `console/console_runtime/candidate_store.py:172`, `console/console_runtime/candidate_store.py:231` | Candidate replacement handles known Windows sharing behavior; other lock/replace races are unproven. | Native concurrency tests. |
| U05 | `UNKNOWN_NATIVE_EVIDENCE_REQUIRED` | `console/console_runtime/projects.py:216`, `console/console_runtime/projects.py:219` | Git `--path-format=absolute` and linked-worktree paths are trusted across native Git builds. | L3 Git/worktree fixtures on all three OSes. |
| U06 | `UNKNOWN_NATIVE_EVIDENCE_REQUIRED` | `ingestion/batch.py:68`, `ingestion/batch.py:75` | Symlink/junction/reparse detection combines POSIX mode and Windows attributes; behavior on macOS and mounted filesystems is unproven. | L3 plus later L4 filesystem fixtures. |
| U07 | `UNKNOWN_NATIVE_EVIDENCE_REQUIRED` | `ingestion/projection_restore.py:66`, `console/console_runtime/preflight.py:30` | SQLite URI read-only/immutable semantics may differ by SQLite build and filesystem. | Native hosted read-only artifact tests. |
| U08 | `UNKNOWN_NATIVE_EVIDENCE_REQUIRED` | `scripts/phase2_probe_private_runtime.py:15`, `scripts/phase2_probe_private_runtime.py:18` | Native extension closure names are Python-package semantics, but binary formats/availability are platform-specific. | Build native evidence before defining distribution providers. |

## High-priority conclusions

1. Windows is a usable `REFERENCE_PLATFORM`, but project binding, Resident lifecycle,
   and machine-evidence naming currently leak Windows details into broader Core-facing
   surfaces.
2. Existing code already contains real portable seams: root overrides, `pathlib`,
   shell-free argv, stdlib SQLite, and explicit Windows/POSIX lock branches.
3. Static evidence cannot prove filesystem case behavior, symlink permissions,
   SQLite build features, Git/worktree behavior, or durability on Linux/macOS.
4. No full three-provider architecture is justified yet. The immediate next evidence
   is L3 hosted execution, followed by bounded product refactors driven by failures.

## Search coverage notes

The audit explicitly searched for `sys.platform`, `platform.system`, `os.name`,
`win32`, `Windows`, `pythonw.exe`, `schtasks`, `icacls`, `PowerShell`,
`LOCALAPPDATA`, `APPDATA`, `USERPROFILE`, executable/native-module suffixes,
drive-letter/backslash handling, `chmod`, `systemd`, `launchd`, `XDG_`, `HOME`,
`Path.home`, Git invocation/discovery, SQLite, file locking, symlink/reparse handling,
temporary/runtime roots, and process spawning. Package-lock platform packages and
comments were not counted as independent product assumptions unless they expressed a
runtime/distribution rule.
