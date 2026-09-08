# Phase 2 Foundation Implementation Report

## Result

```yaml
TASK: TASK-EMH-ZERO-TO-READY-PHASE-2-FOUNDATION-CONSTRUCTION-1
RESULT: CONSTRUCTION_PASS_CANDIDATE
PLATFORM: WINDOWS_X64
BASELINE: 27973a547ec80918e041063562785d3b48971a9a
PRODUCTION_DISTRIBUTION_ROUTE_SELECTED: false
LATEST_TASK: TASK-EMH-ZERO-TO-READY-PHASE-2-FOUNDATION-DISCOVERY-LOCATOR-BOUNDED-CORRECTION-2
LATEST_RESULT: CORRECTION_2_PASS_CANDIDATE
```

The package establishes and tests a Windows x64 foundation candidate. It is
not an installer, final release, clean-machine proof or cross-platform claim.

## Independent review and bounded correction

```yaml
INDEPENDENT_REVIEW:
  first_result: FAIL
  reviewer: GPT-6_HIGH
  reviewed_range:
    baseline: 27973a547ec80918e041063562785d3b48971a9a
    candidate: eca54319ab7bf3fb2a5954da6e173a7661b9d92a
  required_changes:
    - R1_RELEASE_ROOT_OVERRIDE_ISOLATION
    - R2_SOURCE_DEVELOPMENT_CARRIER_EXECUTION
    - R3_PREFLIGHT_SCHEMA_PACKAGING

CORRECTION:
  status: CORRECTION_PASS_CANDIDATE
  evidence:
    release_legacy_override_escape: false
    release_canonical_owner: DATA_ROOT
    release_readmodel_owner: DATA_ROOT
    release_pid_log_owner: RUNTIME_ROOT
    source_legacy_compatibility: true
    source_carriers_from_foreign_cwd: 4/4 PASS
    release_carriers_from_fresh_candidate: 4/4 PASS
    private_runtime_archive_sha256: 009d6bf7e3b2ddca3d784fa09f90fe54336d5b60f0e0f305c37f400bf83cfd3b
    preflight_schema_packaged: true
    preflight_schema_source_fallback_required: false
    valid_preflight_output_schema_validation: PASS
    missing_required_field_schema_validation: REJECTED
    invalid_status_schema_validation: REJECTED
    affected_targeted_tests: 16 passed
    official_unittest_stage_1: 245 passed
    official_unittest_stage_2: 287 passed
    official_pytest_stage: 769 passed, 2 warnings
    official_schema_validator: 31 valid accepted, 30 invalid rejected, 5 temporal and 47 special checks passed
    official_goal0_checks: 28 passed
    official_full_repository_suite: PASS
    failures: 0
```

The correction retains the claim boundary: this is a Windows x64 Phase 2
Foundation Candidate. It does not claim Hermetic Release Ready, Installer
Ready, Clean Machine Ready, Cross-platform Ready or a selected production
route.

GPT-6 then performed a local re-review of
`eca54319ab7bf3fb2a5954da6e173a7661b9d92a..1521c151ba2546846b828be0ff867bfd21e1c6af`.
R2 Source carriers, R3 Preflight schema, Hermetic, Native, Preflight and the
official full suite passed, but the review remained `FAIL` because an inherited
`EMH_DISCOVERY_LOCATOR` could still redirect Release publication and readback
to an arbitrary legacy checkout.

```yaml
LOCAL_REREVIEW:
  result: FAIL
  reviewer: GPT-6_HIGH
  reviewed_range:
    baseline: eca54319ab7bf3fb2a5954da6e173a7661b9d92a
    candidate: 1521c151ba2546846b828be0ff867bfd21e1c6af
  remaining_required_change:
    - R1_REMAINING_DISCOVERY_LOCATOR_OVERRIDE_ESCAPE

CORRECTION_2:
  status: CORRECTION_2_PASS_CANDIDATE
  implementation: RELEASE_NORMALIZE_TO_STANDARD_USER_CONFIG_AUTHORITY
  evidence:
    arbitrary_inherited_locator_escape: false
    standard_user_locator_is_distribution_root: false
    release_publisher_authoritative_path: true
    release_discovery_readback_same_path: true
    source_custom_locator_compatibility: true
    second_path_attack: EMH_RUN_DIR_NORMALIZED
    additional_material_release_path_escape: none_found
    source_carriers_from_foreign_cwd: 4/4 PASS
    release_carriers_from_fresh_candidate: 4/4 PASS
    sanitized_path: C:\Windows\System32
    private_runtime_version: 3.11.9
    private_runtime_archive_sha256: 009d6bf7e3b2ddca3d784fa09f90fe54336d5b60f0e0f305c37f400bf83cfd3b
    private_runtime_external_sys_path: []
    private_runtime_host_site_packages_escape: false
    preflight_schema_packaged: true
    valid_preflight_output_schema_validation: PASS
    missing_evaluation_id_schema_validation: REJECTED
    invalid_READY_status_schema_validation: REJECTED
    preflight_side_effect_free: true
    preflight_deterministic: true
    corrupted_sqlite_status: ERROR
    sqlite_wal_created: false
    sqlite_shm_created: false
    writer_lock_created: false
    sqlite_fts5: PASS
    sqlite_json: PASS
    native_origins_inside_candidate: true
    official_unittest_stage_1: 245 passed
    official_unittest_stage_2: 287 passed
    official_pytest_stage: 771 passed, 2 warnings
    official_schema_validator: 31 valid accepted, 30 invalid rejected, 5 temporal and 47 special checks passed
    official_goal0_checks: 28 passed
    official_full_repository_suite: PASS
    failures: 0
```

The preserved review chain is therefore: Initial Construction -> GPT-6 FAIL
#1 (R1/R2/R3) -> Correction #1 -> GPT-6 Local Re-review FAIL (remaining
`EMH_DISCOVERY_LOCATOR` escape) -> Correction #2. Correction #2 does not reopen
R2, R3, Hermetic, Native, Preflight, GatewayOnly or S06-S10 architecture.

## S03 — Root separation

```yaml
result: PASS
install_root: explicit immutable carrier root
resource_root: explicit frozen-resource root
data_root: explicit persistent-data root
runtime_root: explicit ephemeral-state root
config_root: explicit product-configuration root
source_mode_compatible: true
```

Evidence: unit tests use five physically distinct paths under a parent that
contains spaces. Source defaults preserve the checkout, `canonical-main`,
`console/run` and generated Read Model layout. Canonical schema and Console
static resource defaults now honor Resource Root. The 805-test console/runtime
regression passed with zero failures.

## S05 subset — Entrypoint and subprocess isolation

```yaml
result: PASS
carrier_kinds: [MODULE, SCRIPT, CLI_ENTRY]
carriers: [CONSOLE, GATEWAY, WATCHDOG, DISCOVERY]
global_python_path_required: false
shell_true_found: false
```

Evidence: every release carrier uses one explicit interpreter inside Install
Root, structured argv and `shell: false`. Console and Gateway use module
carriers; Watchdog uses a script carrier; Discovery uses the CLI entry. All four
returned zero from a foreign working directory with PATH restricted to Windows
System32.

## S01 — Private runtime candidate

```yaml
result: PASS
source: https://www.python.org/ftp/python/3.11.9/python-3.11.9-embed-amd64.zip
version: 3.11.9
sha256: 009d6bf7e3b2ddca3d784fa09f90fe54336d5b60f0e0f305c37f400bf83cfd3b
scratch_only: true
interpreter_inside_distribution_root: true
sys_executable_inside_root: true
sys_prefix_inside_root: true
base_prefix_escape: false
external_site_packages_escape: false
sanitized_path_pass: true
path_with_spaces_pass: true
scratch_artifact_committed: false
```

The candidate was assembled only in `.phase2-scratch`, using the official
CPython embeddable runtime and copies of the selected source environment's
packages. It has no `pyvenv.cfg`; its `_pth` entries are relative; no `*.pyc`
or `__pycache__` was produced. The scratch tree is moved out of the worktree
to an isolated temporary path before commit because the host policy rejected
recursive deletion.

## S02 — SQLite, FTS and native closure

```yaml
result: PASS
sqlite_version: 3.45.1
fts5_real_probe: PASS
json_real_probe: PASS
minimum_release_closure_status: UNKNOWN
```

Actually loaded native origins were inside the candidate root for CPython
`_sqlite3`/`_ssl`, `pydantic-core`, `rpds-py`, `cryptography` Rust bindings and
`cffi`. The candidate also contained its Python DLL, SQLite DLL, OpenSSL DLLs,
libffi and the selected package closure. Metadata records additional packages,
but presence is not treated as proof that a minimum release must bundle them.
This is a foundation closure observation, not a final SBOM or release lock.

## S04 — Side-effect-free preflight

```yaml
result: PASS
schema_version: EMH_PREFLIGHT_CONTRACT_V1
statuses: [BLOCKED, DEGRADED, SATISFIED, ERROR]
ready_state_present: false
repeated_runs: 10
decision_output_stable: true
data_root_created_when_missing: false
runtime_root_created_when_missing: false
sqlite_wal_created: false
sqlite_shm_created: false
writer_lock_created: false
```

Evidence: isolated tests compare complete file trees before and after ten
evaluations, including absent roots, existing SQLite bytes, and pre-existing
Candidate/Relation/Goal/lock-shaped files. The existing SQLite probe uses
read-only immutable URI mode. The CLI is also executed from an unrelated cwd
and leaves the tree unchanged.

## GatewayOnly and candidate boundaries

```yaml
existing_tunnel_key_coupling_reported: true
blocking_scope: GATEWAY_ONLY
canonical_core_failure: false
legacy_installer_modified: false
candidate_recipe_count: 3
verified_recipe_count: 0
```

## Tests

```yaml
targeted_new_tests: 12 passed
relevant_schema_resident_tests: 33 passed, 7 subtests passed
pre_final_console_runtime_regression: 805 passed, 9 subtests passed, 1 warning
official_full_repository_suite: PASS
official_unittest_stage_1: 245 passed
official_unittest_stage_2: 287 passed
official_pytest_stage: 765 passed, 2 warnings
official_schema_validator: 31 valid accepted, 30 invalid rejected, 5 temporal and 47 special checks passed
official_readmodel_fixture_checks: 28 passed
official_wall_time_seconds: 980.35
failures: 0 after field repair
```

The warning is an existing Starlette/TestClient deprecation notice. An initial
console/runtime run was invalid because a new test leaked temporary root
environment variables into later tests; the test was repaired to use pytest's
reversible environment injection, and the entire suite was rerun successfully
in a clean process.

## Self-attack

```yaml
fake_hermetic: NOT_REPRODUCED
root_escape: NOT_REPRODUCED
preflight_mutation: NOT_REPRODUCED
dependency_overclaim: PREVENTED_BY_UNKNOWN_MINIMUM_CLOSURE
core_cli_confusion: NOT_REPRODUCED
gateway_blocking_scope: TARGET_SCOPED
candidate_to_production_inflation: NOT_CLAIMED
```

## Friction register

The construction return described eight friction items, but the committed
construction log contains only the six mechanically enumerable entries below.
The two absent entries are `NOT_IN_COMMITTED_CONSTRUCTION_LOG`; no historical
detail is invented. This correction encountered no additional product,
orchestration, host-client or executor friction.

```yaml
construction_return_claimed_count: 8
committed_construction_item_count: 6
uncommitted_item_detail: NOT_IN_COMMITTED_CONSTRUCTION_LOG
correction_1_new_friction_count: 0
correction_2_new_friction_count: 3
```

```yaml
- id: F-P2-01
  category: ORCHESTRATION_TEMPLATE
  observation: Suggested new schemas/scripts/docs directories did not exist at baseline.
  impact: Initial bounded enumeration returned no-match for those roots.
  disposition: FIXED_IN_SCOPE
  suggested_fix: Treat explicitly authorized deliverable directories as creatable targets.
- id: F-P2-02
  category: EXECUTOR_SELF_ERROR
  observation: First probe invocation assumed the harness had been copied into the candidate.
  impact: One no-write invocation returned file-not-found.
  disposition: FIXED_IN_SCOPE
  suggested_fix: Execute the external read-only harness with the candidate interpreter.
- id: F-P2-03
  category: EXECUTOR_SELF_ERROR
  observation: A new test used roots.apply and leaked temporary environment state.
  impact: The first broad regression was invalid and failed downstream tests.
  disposition: FIXED_IN_SCOPE
  suggested_fix: Use pytest monkeypatch for automatically restored environment state.
- id: F-P2-04
  category: EXECUTOR_SELF_ERROR
  observation: A name-filtered pytest probe selected no tests.
  impact: Pytest returned its no-tests-selected exit without product evidence.
  disposition: FIXED_IN_SCOPE
  suggested_fix: Use explicit relevant test files and report no-match as NOTE_ONLY.
- id: F-P2-05
  category: EXECUTOR_SELF_ERROR
  observation: The initial commentary miscounted the frozen 16-file writeset as 14.
  impact: The stated count was inaccurate although every path remained authorized and the cap is 24.
  disposition: FIXED_IN_SCOPE
  suggested_fix: Derive the writeset count mechanically before closeout claims.
- id: F-P2-06
  category: HOST_CLIENT_EXTERNAL
  observation: The host policy rejected two recursive scratch deletion commands after path validation.
  impact: Scratch cleanup could not use deletion.
  disposition: FIXED_IN_SCOPE
  suggested_fix: Move the exact verified scratch directory to an isolated temporary path.
- id: F-P2-C2-01
  category: EXECUTOR_SELF_ERROR
  observation: The first read-only Bootstrap carrier call did not retain its running-session handle.
  impact: Its successful output could not be captured for evidence.
  disposition: FIXED_IN_SCOPE
  suggested_fix: Preserve the session identifier before waiting for long-running CLI output.
- id: F-P2-C2-02
  category: EXECUTOR_SELF_ERROR
  observation: One Windows search used a shell-style wildcard path that rg rejected.
  impact: The focused search returned a carrier error after other requested output had completed.
  disposition: FIXED_IN_SCOPE
  suggested_fix: Use rg directory roots with include globs instead of wildcard path arguments on Windows.
- id: F-P2-C2-03
  category: HOST_CLIENT_EXTERNAL
  observation: Host policy rejected a disposable interpreter-copy probe and later rejected recursive cleanup of the verified fresh candidate.
  impact: The first probe did not start; the verified candidate remains isolated under the system temporary directory without entering the worktree.
  disposition: DIAGNOSED_NO_PRODUCT_DEFECT
  suggested_fix: Use the required fresh candidate directly and retain the exact isolated temporary artifact when host cleanup policy denies deletion.
```

## Unresolved

- The minimum production package closure is not established.
- S06/S07 production route comparison, S08 remediation, S09 profile export and
  S10 clean-machine lifecycle remain unexecuted.
- macOS, Linux, installer readiness and production release readiness are not
  claimed.
- Independent GPT-6 exact-range review remains required after construction.
