# GOAL-EMH | P5 CLI GENERATION BINDING | INDEPENDENT EXACT-RANGE ATTACK REVIEW #1

```yaml
TASK: TASK-EMH-P5-CLI-GENERATION-BINDING-INDEPENDENT-ATTACK-REVIEW-1
MODE: READ_ONLY_REVIEW
RESULT: P5_CLI_GENERATION_BINDING_INDEPENDENT_REVIEW_PASS
MUTATIONS: none (source_edit false, test_edit false, git_write false,
           production_write false, canonical_write false, candidate_mutation false,
           selection_change false, guard_change false, runtime_restart false,
           artifact_rebuild false, emh_write false)
```

## 1. Exact range identity (mechanically derived)

```yaml
IDENTITY:
  expected_parent: 108995c098f8b0dfc4af9ee87a5364f89f1cf651
  actual_parent:   108995c098f8b0dfc4af9ee87a5364f89f1cf651   MATCH
  expected_commit: b6a54c98b4090f29e86a55ed7993ae335b2038d8
  actual_commit:   b6a54c98b4090f29e86a55ed7993ae335b2038d8   MATCH
  tree:            489a792c2d7913a1d89d3b1286546cf6305303e1   MATCH
  commit_count:    1                                          MATCH
  subject:         Bind local CLI writes to selected generation  MATCH
  head_of_worktree: b6a54c98... (this checkout is the reviewed commit)
CHANGED_FILES (git diff --name-status, derived not trusted):
  M console/console_runtime/generation_convergence.py  (+116/-6 region)
  M console/console_runtime/installation.py            (+57)
  M console/console_runtime/receipt_gateway.py         (+42/-1 region)
  M console/emh.py                                     (+45)
  A tests/console/test_cli_generation_admission.py     (+342)
  M tests/console/test_generation_convergence.py       (+36/-2 region)
  total: 6 files, 632 insertions, 6 deletions
```

The six expected correction paths are exactly the six changed paths. No unexpected file was touched.

## 2. Adjudication

```yaml
P5:
  status: CLOSED
  independently_closed: true
MIXED_GENERATION_LOCAL_WRITE_WINDOW:
  status: CLOSED
PRODUCTION_ADMISSION_PASS: NOT CLAIMED
PRODUCTION_CUTOVER_READY: NOT CLAIMED
PRODUCT_SUCCESS: NOT CLAIMED
```

The construction's final-gate claim is **verified true**: no production Candidate/Canonical side effect is reachable through a first-party local process without an exact, request-bound, live-generation proof. Every attempted low-level, spoofing, aliasing, fake-observation and TOCTOU path failed closed.

One **non-blocking** defect was found and is reported as NBF-1: the new CLI dispatcher gate is not host-isolated in one existing test (`tests/mcp/test_relation_gateway.py::test_local_cli_is_the_production_confirmation_entry`), which is now red in this environment. It is a test-environment defect, not a security bypass.

## 3. Real authority chain (traced, not assumed)

```text
console/emh.py main()            :1314-1326  -> _requires_cli_generation_admission -> require_local_cli_write_generation
  remember | material-batch | candidate {prepare,approve,reject} | relation confirm-local
console/emh.py _loop()/WriteLoop -> CandidateStore._mutation (guard, see 3.3)
  submit-receipt / produce-receipt --submit -> OrchestratorGateway.submit_engineering_receipt
    -> ReceiptGateway.submit  (receipt_gateway.py:210, @gateway_request_boundary)
      -> ReceiptGateway._submit (receipt_gateway.py:264-303)  <-- SECOND, UNCONDITIONAL GATE
         inserted BEFORE validation, replay and any store touch
         -> require_local_cli_write_generation -> generations.classify_local_cli_ingress
            -> CandidateStore / WriteLoop / Canonical   (only reachable after ALLOW)
3.3 CandidateStore._mutation (candidate_store.py:496-531, pre-existing)
    re-derives candidate_mutation_context BEFORE and AFTER acquiring the store lock;
    any difference -> CandidateStoreReadOnlyError("PRODUCTION_CONTROL_CHANGED") before mutation
3.4 RelationWork.commit (relation_work.py:283-331) appends canonical directly.
    It is reached from MCP ingress (gated in mcp_server.py:1697-1746) and is not a new
    surface of this commit; see NBF-4.
```

## 4. Attack A–O results

| # | Attack | Observed | Required | Verdict |
|---|--------|----------|----------|---------|
| A | low-level ReceiptGateway (`submit`, `_submit`, `OrchestratorGateway.submit_engineering_receipt`) × transports `CLI/MCP/omitted/""/mCp/UNKNOWN` | `ingestion_status REJECTED`, `candidate_created false`, `canonical_effect NONE`; canonical snapshot and store rows byte-identical | no Candidate/Canonical effect | PASS |
| B | transport spoofing `MCP/CLI/cli/""/UNKNOWN/None/Mcp` | transport is **not** an admission input; `require_cli_launcher` only hardens, never relaxes. With `transport="MCP"` the launcher check is skipped by design, but carrier root, `sys.executable`, runtime-manifest digest and all five module origins are still derived from the live process and must equal the selected install root | transport label cannot grant generation trust | PASS |
| C | production-store role spoofing: live production store, relative path, `..` path, alternate store inside production roots, unresolved store, real-`%TEMP%` store, real-`%TEMP%` hardlink alias, explicit-empty `EMH_CONTROL_ROOT`, explicit control root + temp store | `PRODUCTION_GUARD_NOT_ESTABLISHED` / `ALTERNATE_PRODUCTION_STORE_DENIED` / `STORE_ROLE_UNRESOLVED` / `STORE_PATH_ALIAS_REJECTED` / `CONTROL_ROOT_INVALID`. Scratch role requires: control root **absent** AND `EMH_CONTROL_ROOT` unset AND target under `tempfile.gettempdir()` — unreachable for a real production store | `UNKNOWN STORE ROLE != SAFE TEST STORE`; production store fails closed | PASS |
| D | forged `local_cli` observation | `local_cli` is **computed inside** `Installation.production_generation_status` (installation.py:2031-2042) from the on-disk selected artifact plus the live scheduler; the only production caller path supplies computed values. A caller-built observation dict can force `CONVERGED` at the `evaluate_convergence` layer — no production caller exists (see NBF-3); missing/UNKNOWN/stale/root-mismatch/interpreter-mismatch/policy-mismatch all yield `NOT_READY` | `CONVERGED` not obtainable from caller-controlled `local_cli` claims | PASS |
| E | launcher / interpreter identity, with a fully valid self-consistent runtime present | E1 wrong interpreter -> `CLI_EXECUTABLE_IDENTITY_MISMATCH`; E2 launcher from mutable checkout -> `CLI_LAUNCHER_IDENTITY_MISMATCH`; E4 carrier root != selected root -> `CLI_RUNTIME_ROOT_MISMATCH`; E4 alias (`..`, `.`, doubled separators) normalizes to the selected root and stays bound to that root; E3/E5 discussed as NBF-2 | DENY on each split | PASS |
| F | module-origin split brain (each of the 5 modules separately, missing key, extra key) | each -> `CLI_MODULE_ORIGIN_MISMATCH` with `mismatched_modules` naming the offender; key-set mismatch -> `CLI_MODULE_ORIGIN_UNKNOWN` | WRITE_DENIED; no single stale module ignored | PASS |
| G | metadata matches, runtime bytes do not | different tree with the **same source commit** -> different `generation_id` -> `CLI_RUNTIME_GENERATION_MISMATCH`; a runtime manifest whose bytes were mutated afterwards -> `CLI_RUNTIME_GENERATION_MISMATCH` (`runtime_contract()` re-verifies the file closure and returns `None`) | DENY | PASS |
| H | absent / non-V2 record, missing guard, `generation: null`, non-dict current, malformed generation contract | `CLI_GENERATION_CONTRACT_UNAVAILABLE` ×4 and `GENERATION_HOST_CONTRACT_INVALID`; no side effect | FAIL_CLOSED BEFORE SIDE EFFECT | PASS |
| I | convergence `NOT_READY/UNKNOWN/MISMATCH/absent/None`; selection manifest != contract manifest | all DENY before any store touch (`CROSS_CARRIER_GENERATION_NOT_CONVERGED`, `CLI_SELECTED_MANIFEST_MISMATCH`) | only exact selected+converged+writable may write | PASS |
| J | gateway+console+tunnel MATCH but `local_cli` missing | `NOT_READY`, blockers include `LOCAL_CLI_GENERATION_NOT_READY` | NOT_READY | PASS |
| K | non-Receipt CLI surfaces: `remember`, `material-batch`, `candidate prepare/approve/reject`, `relation confirm-local`, `submit-receipt` | all four write routes: exit 2, `{"status":"BLOCKED","reason_code":"PRODUCTION_GUARD_NOT_ESTABLISHED","candidate_created":false,"canonical_effect":"NONE"}` with empty argv-independent probe; `submit-receipt` (not in the dispatcher list) is denied **inside the gateway core** with the full rejection envelope | DENIED BEFORE Candidate/Canonical mutation | PASS |
| L | direct library calls | gateway object, `_submit` private core, producer helper, `WriteLoop`-backed CLI paths all denied; `WriteLoop.create/update/...` funnel into `CandidateStore._mutation` and are re-checked there | security invariant belongs to the store boundary, not only to the frontend | PASS |
| M | TOCTOU: guard mode + selection id + revision change after admission | `CandidateStoreReadOnlyError("PRODUCTION_CONTROL_CHANGED")`, zero bytes written | no stale admission may authorize a write into a changed generation | PASS |
| N | TOCTOU: store path/role redirected, `None -> production`, `production -> None` after classification | all three -> `PRODUCTION_CONTROL_CHANGED`, no file created in either location | store authority change must abort before mutation | PASS |
| O | current machine: new source CLI vs live selection | `require_local_cli_write_generation` -> `PRODUCTION_GUARD_NOT_ESTABLISHED`; `runtime_contract(source checkout)` -> `None`; real `submit-receipt` with a valid receipt -> `ingestion_status REJECTED`, `candidate_created false`, `canonical_effect NONE`; `canonical-main/events.jsonl` and `console/run/candidates.jsonl` byte-identical before/after | DENY | PASS |

Attacks M and N were the requested focus. The binding is **not** a single check-then-act: admission is re-derived at the store boundary after the process lock is held, and the compared context includes the control `revision`, `selection_id`, guard `mode`, the production store path and the first-write permit. Every mutation of those fields between admission and write aborts the write (`PRODUCTION_CONTROL_CHANGED`), including the `None -> production` and `production -> None` role transitions. Residual window: if a future cross-generation cutover reused the same `data_root`, the store path and binding would be unchanged and only the canonical target would move; that is P6 (OLD_B rollback closure) scope, not a P5 bypass.

## 5. Attack G — the mandatory metadata-vs-bytes check

The admission primitive itself compares **path strings** and the manifest digest carried by the guard's generation contract; it never reads first-party module bytes. Byte identity is nevertheless enforced, because `runtime_contract(carrier_root)` re-verifies the selected runtime's complete materialized closure (manifest digest + every member's size and digest + reparse-point/ACL constraints) on every call:

```text
runtime-manifest.json missing / any member byte changed / reparse point present
  -> runtime_contract() -> None
  -> classify_local_cli_ingress: active.get("runtime_manifest_sha256") != selected  -> DENY
```

Empirically: a self-consistent fabricated runtime is ADMITTED (as it must be — it is a validly materialized selected runtime), while the same runtime with one mutated module byte, a mutated launcher, or a second runtime claiming the same source commit is DENIED with `CLI_RUNTIME_GENERATION_MISMATCH`. `metadata equality != runtime identity proof` is therefore inherited, not weakened.

## 6. Test-fixture adversarial review

```yaml
poison_technique: process-abort sentinel (os._exit(97)) installed in the real
                  implementation after collection; a test that still passes
                  provably never reached it
real_gate_exercised:
  classify_local_cli_ingress:
    gateway routes (6 parametrizations): sentinel hit 6/6 -> ALL DEPEND ON REAL CODE
    cli candidate route:                 1/1
    positive control:                    1/1
    premise counterexample test:         1/1
    attack matrix (10 attacks):         10/10
  require_local_cli_write_generation:     reached on every route
  validate_host_contract:                 reached by the positive control
  evaluate_convergence:                   reached by the local_cli-omission test
  Installation.production_generation_status (real): reached by
    test_live_installation_status_requires_exact_tasks_residents_and_dependencies
    and test_live_status_rejects_selected_artifact_disk_drift
  read-only CLI test: sentinel NOT hit -> correct (no generation consultation)
synthetic_fixture_bypass:
  masked: test_every_cli_receipt_route... installs a synthetic candidate_mutation_context,
          a SyntheticInstallation record and a stubbed production_generation_status
          => the real verifier (artifact _verify, scheduler observation, tunnel re-hash)
          is NOT exercised there; only the new classifier is (proved by poison)
  not masked: test_generation_convergence.py exercises the real
          production_generation_status/evaluate_convergence with a stubbed _verify
          and a stubbed scheduler
product_test_bypasses: none (no EMH_TEST*/PYTEST*/BYPASS switch exists in product code)
autouse_fixtures:
  tests/console/conftest.py : no autouse fixture
  tests/mcp/conftest.py     : autouse install_converged_generation_admission patches
                              generations.runtime_contract, attestation_from_headers and
                              installation.Installation for the whole MCP tree;
                              test_production_generation_admission.py re-installs its own
                              converged selection, so the gate's decision points are still
                              evaluated, against synthetic inputs
gate_itself_mocked: false
```

## 7. Test evidence

```yaml
targeted (reviewer run):
  tests/console/test_cli_generation_admission.py + test_generation_convergence.py
  -> 43 passed
official runner auxiliary scripts (reviewer run):
  tests/schema/validate_schema_v0_1.py -> ALL GREEN (47/47 special checks)
  tests/goal0/validate.py              -> 28/28 checks
  tests/goal0/validate_readmodel.py    -> pass true
  emh.py --help, emh.py material-batch --help -> exit 0
broad (reviewer run, tests/console + tests/mcp + tests/goal_ledger + tests/contracts
        + tests/runtime/test_readmodel_publish_gate.py,
        --deselect tests/console/test_artifact_verification.py):
  -> 5 failed, 1772 passed, 13 skipped, 56 deselected, 26 subtests passed
isolation of the 5 failures:
  4 x test_installation_consistency.py::test_g1_real_external_controllers_resume_owned_gateway[resolved|stop-intent|effect-before-accounting|exit-accounted]
      -> pytest.exit("G1_FIXTURE_QUALIFICATION_FAILED: CROSS_USER_WRITABLE_PATH")
         because EMH_G1_TEST_ROOT is unset/empty in this environment
      -> NOT P5. These tests never construct an OrchestratorGateway, never call
         emh.main(), and write a VERSION (V1) control record; they drive
         continue_v2_rollout with real subprocesses. -> classified P2.
  1 x test_relation_gateway.py::test_local_cli_is_the_production_confirmation_entry
      -> exit 2, {"status":"BLOCKED","reason_code":"PRODUCTION_GUARD_NOT_ESTABLISHED"}
      -> IS P5-ADJACENT (see NBF-1)
construction claim "affected_broad passed 547 skipped 1 deselected 4" cannot be
reproduced verbatim in this environment (different collection set, and the
environment now exposes NBF-1); the failure taxonomy above is the reviewer's
own machine evidence.
```

## 8. Read-only behaviour

```yaml
status: PRESERVED
evidence (live machine, real control root, real stores):
  emh.py status / projects / rooms / candidate list / search -> exit 0, real data
  emh.py validate-receipt -> exit 2 only because the probe file did not exist
                             (RECEIPT_FILE_ERROR), i.e. no generation consultation
  test_read_only_cli_command_does_not_require_generation_admission -> poison proves
                             the write-generation primitive is never consulted
  canonical revision unchanged: journal:e04cb3fe... sequence 2201, events.jsonl 5,979,828 B
  candidate store unchanged: 45,774,185 B
P5 is a write-generation correction, not a CLI availability gate.
```

## 9. Non-blocking findings

```yaml
NBF-1:
  title: new CLI dispatcher gate is not host-isolated in one existing test (RED test)
  evidence_class: MACHINE (pytest, this host, this commit)
  failing_test: tests/mcp/test_relation_gateway.py::test_local_cli_is_the_production_confirmation_entry
  observed: exit_code 2;
            {"status":"BLOCKED","reason_code":"PRODUCTION_GUARD_NOT_ESTABLISHED",
             "generation_status":"NOT_READY","candidate_created":false,
             "canonical_effect":"NONE"}
  mechanism: the test seeds a synthetic world under pytest tmp_path but sets no
             EMH_RUN_DIR/EMH_DATA_ROOT, so emh_cli._gateway() -> selected_cli_routes()
             returns None (no runtime-manifest.json at the repo root) and the gateway
             falls back to the machine's real production candidate store
             (D:\Engineering-Memory\console\run\candidates.jsonl). The new gate then
             classifies that path as production, reads the live V1 control record
             (C:\Users\Administrator\.emh-installation\selection.json, version
             EMH_INSTALLATION_SELECTION_V1, no guard) and denies.
  regression_proof: git show 108995c0:console/emh.py contains no
             _requires_cli_generation_admission and no
             require_local_cli_write_generation, and
             git show 108995c0:console/console_runtime/receipt_gateway.py contains no
             gate call -> this exact failure mode cannot exist at the parent commit.
  is_security_bypass: false (fail-closed; denial, no side effect)
  is_functional_regression: false for the operator (the same command is denied
             identically outside pytest), true for the test suite (host-dependent,
             would pass on a host with no protected installation)
  severity: MEDIUM (test evidence / isolation, not product authority)
  minimal_repair_direction: isolate the test's roots (set EMH_RUN_DIR/EMH_DATA_ROOT to
             the synthetic world, or patch candidate_mutation_context/Installation as
             test_cli_generation_admission.py does). Do NOT weaken the gate.
NBF-2:
  title: launcher identity is enforced only for the CLI transport branch
  detail: receipt_gateway._submit passes
          require_cli_launcher=(str(transport).upper()=="CLI"); a first-party process
          passing transport="MCP" skips the sys.argv[0] check. carrier_root,
          sys.executable, runtime-manifest digest and module origins are still derived
          from the live process and cannot be spoofed, so this is a defence-in-depth
          asymmetry, not a bypass.
  severity: LOW
NBF-3:
  title: evaluate_convergence trusts caller-supplied observations
  detail: local_cli is an asserted input of evaluate_convergence; the trusted producer is
          Installation.production_generation_status, which computes it from record,
          scheduler and disk. Any future caller passing untrusted observations could
          manufacture CONVERGED (demonstrated: a wholly caller-built observation dict
          yields CONVERGED). No such caller exists today.
  severity: LOW / LATENT DESIGN HAZARD
NBF-4:
  title: canonical append primitives are not generation-gated themselves
  detail: RelationWork.commit (relation_work.py:312) and IngestionPipeline
          (ingestion/pipeline.py:707) call JournalEngine.append_event directly. They are
          gated at the callers (MCP ingress gate, ReceiptGateway core, WriteLoop ->
          CandidateStore guard), but in-process code that calls them directly receives no
          generation check. Pre-existing trust assumption, unchanged by this commit.
  severity: LOW (pre-existing, out of exact range)
NBF-5:
  title: dead/ambiguous branch for a non-dict generation contract
  detail: installation.require_local_cli_write_generation checks
          record["guard"].get("generation") is None before evaluating
          isinstance(record.get("current"), dict); a non-dict generation value passes
          that test and fails later inside validate_host_contract. Fail-closed (no
          write), but the reason code can be a host-contract code instead of
          CLI_GENERATION_CONTRACT_UNAVAILABLE. Verified: H.5 denied.
  severity: INFO
NBF-6:
  title: two gate layers are wired by hand-maintained lists
  detail: _requires_cli_generation_admission enumerates command/action names; the
          gateway core is name-independent. A future non-Receipt mutating subcommand
          would rely on the list being updated.
  severity: INFO / MAINTENANCE HAZARD
```

## 10. Mutation boundary / git status

```yaml
MUTATIONS: all false
temporary_isolated_reproducers: D:\emh-p5-review\* (outside the repository; sandbox
  worlds, poison plugins, harnesses). No repository file outside this untracked report
  was created or modified.
GIT_STATUS:
  HEAD: b6a54c98b4090f29e86a55ed7993ae335b2038d8 (unchanged)
  tracked modifications: none
  untracked: pre-existing (.c2accept/, .c2final/, .c2final2/, .c2scratch/, .c2verify/,
    .submit-timeout-replay-evidence/, .workbuddy/, docs/DSH_DETACHED_SERVICE_*.md,
    docs/reviews/) plus this new review document only
production stores: unchanged (events.jsonl 5,979,828 B; candidates.jsonl 45,774,185 B;
  canonical sequence 2201)
```

## 11. Next action

```yaml
immediate:
  - record P5 as independently CLOSED (product invariant), with NBF-1 as a bounded
    test-isolation correction carried by the next package
  - do not cite the construction's aggregate "547 pass" as-is; annotate it with NBF-1
next_package_order (unchanged, fixed by orchestration):
  P3 tunnel dependency/restart closure
  -> P6 OLD_B rollback closure (absorb the shared-data_root cross-generation note in §4M)
  -> P4 WorkBuddy/C4 compatibility
  -> P2 protected test harness (EMH_G1_TEST_ROOT / EMH_SC_TEST_ROOT qualification;
     the 4 G1 failures are P2 and do not overlap P5)
  -> Fresh Production Admission #2
```
