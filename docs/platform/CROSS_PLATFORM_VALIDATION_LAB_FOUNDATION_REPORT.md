# Cross-Platform Validation Lab Foundation Report

Task: `TASK-EMH-CROSS-PLATFORM-VALIDATION-LAB-FOUNDATION-BOUNDED-CORRECTION-1`

Source construction: `TASK-EMH-CROSS-PLATFORM-VALIDATION-LAB-FOUNDATION-CONSTRUCTION-1`

Goal: `GOAL-EMH-ZERO-TO-SELF-SERVICE-DEPLOYMENT-1`

Baseline: `07db2f2eabb814dcfd5e62305f64421b98430cf8`

Evidence date: 2026-09-09 (Asia/Shanghai)

## Result

```yaml
RESULT: CORRECTION_PASS_CANDIDATE
ORIGINAL_CONSTRUCTION_RESULT: CONSTRUCTION_PASS_CANDIDATE
INDEPENDENT_REVIEW:
  reviewer: GPT-6_HIGH
  result: FAIL
  required_changes:
    - R1_EVIDENCE_PRIVACY_AND_ERROR_SANITIZATION
    - R2_SCHEMA_AND_CROSS_FIELD_CONFORMANCE
    - R3_GIT_FAILURE_CLASSIFICATION
    - R4_PROBE_CLEANUP_TRUTHFULNESS
    - R5_ASSUMPTION_AUDIT_CORRECTION
    - R6_CAPABILITY_FAILURE_SEMANTICS_AND_OPTIONAL_SQLITE
CORRECTION:
  status: PASS_CANDIDATE
LAB_FOUNDATION_ESTABLISHED: true
LINUX_SUPPORTED: false
MACOS_SUPPORTED: false
CROSS_PLATFORM_READY: false
CLEAN_MACHINE_READY: false
INSTALLER_READY: false
PRODUCTION_ROUTE_SELECTED: false
```

The original construction result and the subsequent independent Review FAIL are
preserved. This bounded correction addresses R1-R6 and re-establishes only a lab
foundation candidate. It does not establish cross-platform product support.

## GPT-6 required-changes correction

| Change | Corrected behavior | Verification |
|---|---|---|
| R1 privacy | Every serialized free-form string crosses one host-independent sanitizer; Windows/UNC/Linux/macOS identity paths, unsafe executable basenames, credentials, tokens, SSH-like values, and raw exception text cannot enter output. | Cross-host attacks, serialization attack, conformance rejection, missing-parent and write-denied CLI attacks passed. |
| R2 conformance | The stdlib validator now matches the V1 machine schema for required/type/enum/non-empty/placeholder constraints and rejects real duplicated-fact contradictions. Invalid input writes no conformed output. | Seven schema differential negatives and three cross-field output-suppression cases passed. |
| R3 Git | Only an explicit Git non-repository diagnostic produces `NOT_REPOSITORY`; config errors, timeouts, unexpected nonzero results, and broken execution produce `BROKEN` / `UNKNOWN`. | Available repository/bare, definitive non-repository, unavailable, broken executable, config error, and timeout cases passed. |
| R4 cleanup | Scratch deletion no longer ignores errors. `filesystem.cleanup` and `warnings` expose a safe failure reason without retaining the scratch path. | Synthetic delete-denied case left scratch present, reported failure, and remained schema-valid. |
| R5 audit | C02 is no longer unconditional Core/Keep, and the three product security-path gaps found by Review are recorded without modifying product code. | Corrected audit has 40 findings; original 37-finding snapshot and Review FAIL remain visible. |
| R6 status semantics | `UNAVAILABLE` is limited to absent/known-limited paths; present/expected paths with unexpected failure are `BROKEN`. SQLite import is optional, and symlink errno classes retain safe structured cause. | Missing/present-broken SQLite plus `ENOTSUP`, `EPERM`, and `EIO` attacks passed. |

## P3-0 Baseline and environment discovery

| Item | Observation |
|---|---|
| Primary | `master` at exact baseline; clean before construction |
| Construction | `codex/cross-platform-validation-lab-foundation`; clean baseline at creation |
| Windows | Windows 11 Pro, version `10.0.26200`, build `26200`, x64 |
| Python | CPython `3.11.15`, AMD64; existing Primary venv used by absolute path |
| Git | `2.54.0.windows.1` |
| PowerShell | `7.6.5` Core, Win32NT |
| WSL | WSL `2.6.3.0`; default `Ubuntu-24.04`, WSL version 2 |
| Docker | CLI `29.4.3` present; daemon was not probed or mutated |
| Remote | No Git remote configured |
| Existing workflow directory | Not present at baseline |

Only `wsl.exe --status`, `--version`, `-l -v`, bounded read-only Linux identity
commands, and the new stdlib probe/conformance were used. No WSL install/update,
configuration change, package install, or system configuration mutation occurred.

## P3-1 Assumption audit

The complete file:line audit is in `CROSS_PLATFORM_ASSUMPTION_AUDIT_V1.md`.

```yaml
ASSUMPTION_AUDIT:
  original_findings: 37
  corrected_findings: 40
  windows_specific_count: 18
  illegal_core_leak_count: 7
  platform_provider_candidate_count: 7
  native_evidence_required_count: 8
  complete: true
```

High priority findings:

1. `console/console_runtime/projects.py:22` hard-codes a Windows drive binding inside
   Core project resolution.
2. `console/console_runtime/resident.py:96` directly invokes Task Scheduler from a
   generic Resident restart function.
3. `ingestion/envelope.py:38` and its normalization/adapter peers expose
   `POWERSHELL_FACT` as a Core-facing machine evidence kind without a neutral
   cross-platform peer.
4. Existing platform seams are useful but not proof: root overrides, shell-free argv,
   Windows/POSIX writer locks, stdlib SQLite, and reparse/symlink guards all still need
   native evidence.

All three illegal leaks are `FOLLOW_UP_PRODUCT_REFACTOR`; none blocked the lab itself,
and no existing product code was changed.

## P3-2 Capability contract

`docs/contracts/EMH_PLATFORM_CAPABILITY_CONTRACT_V1.md` establishes version V1 with
16 deliberately bounded capabilities:

```text
PLATFORM_IDENTITY, ARCHITECTURE, USER_HOME, USER_CONFIG_LOCATION,
TEMP_LOCATION, PATH_SEMANTICS, FILESYSTEM_CASE_SENSITIVITY,
FILE_PERMISSION_MODEL, TEMP_READ_WRITE, ATOMIC_REPLACE, PROCESS_SPAWN,
EXECUTABLE_DISCOVERY, GIT_CAPABILITY, SQLITE_CAPABILITY,
SERVICE_MANAGER_CAPABILITY, SYMLINK_CAPABILITY
```

Statuses are `SATISFIED`, `UNAVAILABLE`, `NOT_APPLICABLE`, `BROKEN`, and `UNKNOWN`.
Git unavailable, Git broken, and `NOT_REPOSITORY` are separate. Git
`NOT_APPLICABLE` requires explicit target/profile semantics and is never inferred by
the Foundation probe.

## P3-3 Evidence Bundle schema

```yaml
EVIDENCE_SCHEMA:
  version: EMH_PLATFORM_EVIDENCE_BUNDLE_V1
  path: schemas/EMH_PLATFORM_EVIDENCE_BUNDLE_V1.schema.json
  draft: 2020-12
  schema_valid: true
  generated_bundle_valid: true
  sensitive_fields_present: false
  path_sanitization: PASS
```

Paths are classified as `<HOME>`, `<TEMP>`, `<WORKSPACE>`, `<SYSTEM>`,
`<EXTERNAL>`, or `<EXTERNAL_EXECUTABLE>`. Sanitization occurs again at the final
serialization boundary and recognizes Windows, UNC, Linux-home, and macOS-home
identity patterns on every host. Relative identity components become `<USER>`;
unsafe external executable names are suppressed. Environment dumps, usernames,
credentials, SSH material, raw exception messages, and repository secrets are not
part of the schema or probe output. Capability failures retain only structured
`reason_code` and `errno_class`; filesystem cleanup is explicit. Evidence instances
were written only to system Temp or WSL `/tmp` for validation and were removed; none
is committed.

## P3-4 Portable probe and conformance

Both scripts are Python-standard-library-only and have no product imports. They use no
network, admin, install, shell command string, resident, OAuth, tunnel, or system
configuration operation.

- `platform_probe.py` measures OS/runtime identity, Temp create/write/read, alternate
  case lookup, same-directory replace, symlink availability, safe child process,
  read-only Git identity/repository state, optional stdlib SQLite, service-manager
  presence, and truthful scratch cleanup.
- `platform_conformance.py` validates exact structure, enum/status semantics, Git state
  separation, N/A provenance, strict value types/path placeholders, duplicated-fact
  consistency, cleanup semantics, and the sensitive-data boundary.
- Exit `0` means conformance execution completed; unavailable/unknown capabilities do
  not automatically fail the harness.

## P3-5 Windows reference evidence

```yaml
WINDOWS_REFERENCE:
  evidence_level: L1_REFERENCE_NATIVE
  platform: Windows
  probe: PASS
  conformance: PASS
  bundle_schema_valid: true
  capability_count: 16
  capability_statuses:
    SATISFIED: 16
  scratch_cleanup: SATISFIED
  filesystem_case_sensitive: false
  symlink: SATISFIED_ON_THIS_MACHINE
  writable_temp: true
  git:
    availability: SATISFIED
    version: 2.54.0.windows.1
    repository_state: NOT_REPOSITORY
  service_manager: WINDOWS_TASK_SCHEDULER
  foreign_cwd: PASS
  path_with_spaces: PASS
  output_location: SYSTEM_TEMP_ONLY
  repository_artifact: NONE
  cross_host_posix_identity_attack: PASS
```

`NOT_REPOSITORY` is expected because the required execution used a foreign Temp cwd;
it is not Git unavailable or Git broken.

## P3-6 WSL2 compatibility evidence

```yaml
WSL:
  installed: true
  product_version: 2.6.3.0
  distro: Ubuntu 24.04 LTS
  distro_wsl_version: 2
  kernel: 6.6.87.2-microsoft-standard-WSL2
  architecture: x86_64
  systemctl_present: true
  systemd_observed: false
  service_manager_probe: SYSTEMD_PRESENT_STATE_UNKNOWN
  python: 3.12.3
  git: 2.43.0
  probe_executed: true
  probe_result: PASS
  conformance_executed: true
  conformance_result: PASS
  scratch_cleanup: SATISFIED
  evidence_level: L2_COMPATIBILITY_ENVIRONMENT
  linux_supported: false
  native_linux_validated: false
  cross_host_windows_identity_attack: PASS
```

The L2 probe observed case-sensitive Temp behavior, working symlinks, stdlib SQLite
`3.45.1`, safe child-process execution, and Git available with `NOT_REPOSITORY` for
the Windows-mounted invocation cwd. WSL emitted a host networking/localhost warning;
the probe used no network and completed. The distro init process was not observed as
systemd, so `systemctl` presence remains `UNKNOWN`, not `SATISFIED`.

An initial multiline `sh -lc` carrier lost a temporary-directory variable at its
`mkdir` step. No product action had run and no installation/configuration occurred.
A bounded direct-argv retry of the same Python entry points passed. This is execution
carrier friction, not Linux native acceptance.

## P3-7 Native hosted scaffold

```yaml
HOSTED_NATIVE:
  workflow_created: true
  workflow: .github/workflows/emh-platform-conformance.yml
  runner_matrix:
    - windows-2025
    - ubuntu-24.04
    - macos-15
  python: 3.11
  permissions: contents_read
  fail_fast: false
  actions:
    checkout: v7
    setup_python: v7
    upload_artifact: v7
  artifact_names:
    - emh-platform-evidence-windows
    - emh-platform-evidence-linux
    - emh-platform-evidence-macos
  remote_available: false
  push_executed: false
  workflow_executed: false
  syntax_static_checked: true
  local_yaml_parser_available: false
  hosted_execution_validated: false
  windows_native_result: NOT_EXECUTED_NO_PUSH_AUTHORIZATION
  linux_native_result: NOT_EXECUTED_NO_PUSH_AUTHORIZATION
  macos_native_result: NOT_EXECUTED_NO_PUSH_AUTHORIZATION
```

The workflow uses no secrets, sudo, apt, Homebrew, resident, OAuth, tunnel, or runner
configuration mutation. Current official GitHub documentation and official action
release pages were checked on 2026-09-09 for the three runner labels and v7 action
majors. Local `PyYAML` was unavailable and was not installed; static workflow contract
tests passed, but only a hosted execution can validate GitHub workflow semantics.

## Tests and verification

```yaml
TESTS:
  platform_targeted: 46_passed
  platform_plus_related_preflight_schema: 66_passed_7_subtests
  new_schema:
    meta_schema: PASS
    generated_bundle: PASS
  frozen_canonical_schema_regression: ALL_GREEN
  official_full:
    ingestion_unittest: 245_passed
    runtime_unittest: 287_passed
    pytest: 771_passed
    failures: 0
    skipped: 0
    warnings: 2
```

The two official-full warnings are existing dependency warnings:
`StarletteDeprecationWarning` for the TestClient/httpx boundary and a Pydantic Settings
`IncompleteFieldDefinitionWarning`. Neither is introduced by the platform lab.

## P3-8 Self-attack

| Attack | Result | Evidence |
|---|---|---|
| Windows disguised as portable | PASS | Matches are only explicit Windows provider observation or Windows-path rejection; no drive, PowerShell, or Windows executable dependency. |
| POSIX disguised as portable | PASS | Matches are only explicit systemd/launchd/XDG branches and POSIX-path rejection; no bash, `/usr/bin`, sudo, or chmod dependency. |
| Git confusion | PASS | Tests distinguish unavailable, broken, non-repository, and N/A provenance. |
| CI inflation | PASS | Workflow existence is reported as scaffold only; all L3 results remain not executed. |
| WSL inflation | PASS | L2 passed; Linux support and native validation remain false. |
| Sensitive evidence leak | PASS | Malicious path rejection, username-redaction regression, strict schema, and conformance all pass; no evidence instance is retained. |
| Product scope creep | PASS | Capability set is closed at 16 EMH deployability/validation/recovery needs. |
| Cross-host identity patterns | PASS | Windows tests reject/sanitize Linux/macOS identities; WSL sanitizes Windows identities. |
| Free-form metadata | PASS | Platform/Git version, provider/error strings, token markers, and unsafe executable basenames cross the serialization boundary. |
| Raw exception | PASS | Missing output parent and synthetic write denial return structured JSON with no traceback or path. |
| Schema gap | PASS | Seven Draft 2020-12 negatives and the stdlib validator reject the same malformed bundles. |
| Cross-field contradiction | PASS | Git availability, platform identity, and architecture contradictions return nonzero and suppress output. |
| Git execution failures | PASS | Config error and timeout are `BROKEN` / `UNKNOWN`, never successful non-repository evidence. |
| Cleanup denial | PASS | Remaining scratch and cleanup failure are both visible while the bundle stays schema-valid. |
| Missing SQLite | PASS | Missing module emits `UNAVAILABLE`; all other capabilities are still observed and the bundle conforms. |
| Symlink errno classes | PASS | `ENOTSUP`/`EPERM` are `UNAVAILABLE`; `EIO` is `BROKEN`, with structured cause only. |

## Friction feedback

| Class | Item | Disposition |
|---|---|---|
| `ORCHESTRATION_TEMPLATE` | A linked worktree has no local `.venv`; a relative interpreter command was mis-carried by PowerShell. | Used the repository's documented explicit absolute Python parameter; no environment change. |
| `EXECUTOR_SELF_ERROR` | The first Bootstrap wait wrapper expired before returning the session id. | Confirmed the read-only process completed, then retried once with a resumable session and obtained `ENGINEERING_CONTEXT_READY`. |
| `EMH_PRODUCT` | Initial Temp sanitization preserved a username embedded inside a Temp-relative pytest directory name. | Fixed in the authorized new probe; added regression coverage; final targeted/full pass. |
| `EXECUTOR_SELF_ERROR` | A multiline WSL shell carrier lost its scratch variable. | Direct argv retry passed; no product or host mutation. |
| `HOST_CLIENT_EXTERNAL` | WSL emitted an encoded localhost/NAT warning. | Recorded as host warning; network was unused and conformance passed. |
| `HOST_CLIENT_EXTERNAL` | No local YAML parser is installed. | No package install; workflow remains static-checked and hosted-unvalidated. |
| `HOST_CLIENT_EXTERNAL` | The command carrier rejected recursive PowerShell Temp cleanup despite a resolved-path guard. | Deleted the two exact known files and empty directory through bounded same-process APIs; no repository or system configuration change. |
| `EXECUTOR_SELF_ERROR` | The first Windows Temp creation retry used unsupported `New-Item -LiteralPath`, and two WSL summary carriers had quoting errors after probe/conformance had already succeeded. | Verified partial state, changed only the carrier, read back the existing evidence, completed the cross-host attack, and removed both Temp locations. Product code and evidence results were not regenerated to hide the friction. |

## Next evidence needed

1. Independent GPT-6 local re-review of R1-R6 plus Windows L1 and WSL L2 regression
   over `96223618...<correction commit>`.
2. Only after that review and explicit push authorization, run the three L3 hosted jobs and bind
   each completed artifact to its job/commit identity.
3. Use actual L3 failures to choose the smallest product provider/refactor boundary,
   beginning with project locator, Resident lifecycle, or machine-evidence taxonomy as
   evidence warrants.
4. Later obtain L4 clean-machine/real-user lifecycle evidence before any
   clean-machine or product-readiness claim.

Do not merge, push, write EMH, reload resident/Gateway/tunnel, mutate OAuth, or claim
Linux/macOS product support from this report.
