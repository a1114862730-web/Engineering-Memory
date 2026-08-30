# GOAL-EMH-11 — ChatGPT Engineering Orchestrator Gateway & Silent Runtime Report

```yaml
GOAL_ID: GOAL-EMH-11
REPORT_DATE: 2026-08-11
RESULT: CAPABILITY_COMPLETE_WITH_CLIENT_CAPABILITY_NOT_AVAILABLE

CANONICAL_BEFORE:
  sequence: 49
  revision: journal:9b194e8e763d15f1954ead974f7227dfa42f33479ce34241eaf7db886c49eb00
  checkpoint_digest: da6252d29ebb1957327d881f9cd9f85818d1cdb1fcdbdebd89ead358a02d2134
  sqlite: CURRENT_AT_CHECKPOINT
  fts: CURRENT_AT_PROJECTION
  read_model: OK
  candidates: 7
  review: 0
  pending: 0

CANONICAL_AFTER:
  checked_at: 2026-08-11T21:03:36+08:00
  sequence: 49
  revision: journal:9b194e8e763d15f1954ead974f7227dfa42f33479ce34241eaf7db886c49eb00
  checkpoint_digest: da6252d29ebb1957327d881f9cd9f85818d1cdb1fcdbdebd89ead358a02d2134
  sqlite: CURRENT_AT_CHECKPOINT
  fts: CURRENT_AT_PROJECTION
  read_model: OK
  candidates: 7
  review: 0
  pending: 0
  construction_writes_to_real_canonical: 0

SILENT_RUNTIME: PASS_BOUNDED_REAL_ACCEPTANCE
WATCHDOG:
  scheduler_action: DIRECT_TRUE_BASE_PYTHONW
  scheduler_shell_wrapper: false
  restart_child_console: CREATE_NO_WINDOW
  hidden_task: true
  interval: PT5M
  two_real_cycles:
    - 2026-08-11T20:50:01+08:00 HEALTHY
    - 2026-08-11T20:55:01+08:00 HEALTHY
  two_cycle_window_samples: 5021
  two_cycle_suspicious_windows: 0
  controlled_recovery:
    autostart_end: 2026-08-11T20:58:34.956+08:00
    listener_disappeared_seconds: 3.354
    watchdog_run: 2026-08-11T20:58:53.796+08:00
    watchdog_receipt: 2026-08-11T20:58:55+08:00 RESTARTED_rc_0
    listener_recovered_seconds: 5.595
    recovered_process: true_base_pythonw
    post_recovery_health: 2026-08-11T21:00:01+08:00 HEALTHY
    recovery_window_samples: 1479
    suspicious_console_windows: 0
  power_shell_flash: NOT_OBSERVED_IN_BOUNDED_ACCEPTANCE

TUNNEL_RUNTIME:
  implementation: PASS
  runtime_status: NOT_CONFIGURED
  reason: CLIENT_CAPABILITY_NOT_AVAILABLE
  scheduled_task: NOT_REGISTERED
  process: NOT_RUNNING
  profile: NOT_PRESENT
  tunnel_id: NOT_PRESENT
  runtime_key: NOT_PRESENT
  credential_target: NOT_PRESENT
  public_or_lan_listener_created: false

MCP_SERVER:
  implementation: CAPABILITY_COMPLETE
  local_protocol_e2e: PASS
  endpoint: 127.0.0.1:8790/mcp
  lan_or_public_binding: false
  resident_carrier: true_base_pythonw
  resident_status: RUNNING

MCP_TOOL_SURFACE:
  count: 7
  tools:
    - emh_project_context
    - emh_recall
    - emh_explain
    - emh_memory_work
    - emh_relation_work
    - emh_inspect
    - emh_health

ACTOR:
  actor_id: WEB_CHATGPT
  role: ENGINEERING_ORCHESTRATOR
  fixed_by_gateway: true

POLICY:
  decisions:
    - ALLOW
    - REQUIRE_CONFIRMATION
    - DENY
  delegation_modes:
    - MANUAL
    - DELEGATED
    - CONFIRM_ON_HIGH_IMPACT
  active_mode: CONFIRM_ON_HIGH_IMPACT
  high_impact_mcp_self_confirmation: DENIED
  trusted_local_confirmation_receipt: REQUIRED
  direct_journal_mutation: DENIED
  destructive_history_rewrite: DENIED

CHATGPT_CONNECTION: CLIENT_CAPABILITY_NOT_AVAILABLE
WEB_CHATGPT_CONNECTED: false

REAL_READ_E2E: CLIENT_CAPABILITY_NOT_AVAILABLE
REAL_WHY_E2E: CLIENT_CAPABILITY_NOT_AVAILABLE
REAL_WRITE_E2E: CLIENT_CAPABILITY_NOT_AVAILABLE
FRESH_CHAT_E2E: CLIENT_CAPABILITY_NOT_AVAILABLE

CLIENT_CAPABILITIES:
  web_chatgpt_authenticated_session_available_during_probe: false
  chrome_control_probe: "Browser is not available: chrome"
  secure_tunnel_prerequisites_present: false
  interpretation: >-
    The current acceptance environment could not establish Web ChatGPT to
    Secure MCP Tunnel to local Gateway. This does not claim that the OpenAI
    product globally lacks MCP write capability.
  server_capability_removed_due_to_client_limit: false

AUDIT:
  result: PASS
  lifecycle:
    - INTENT
    - OUTCOME
    - OUTCOME_CONTINUATION
  durable_intent_before_operation: true
  exact_canonical_before_after: true
  partial_failure_continuation: true
  audit_pending_exposed_after_double_failure: true
  secret_or_token_logging_allowed: false

CANONICAL_INVARIANTS:
  result: PASS
  direct_journal_edit: DENIED
  sqlite_as_fact_source: DENIED
  historical_overwrite: DENIED
  fabricated_evidence: DENIED
  transaction_bypass: DENIED
  implicit_newest_wins: DENIED
  explicit_relation_required: true
  supersedes_explicit: true
  writer_lock_enforced: true
  endpoint_type_self_duplicate_reverse_validation: true

ROOM_BOUNDARY:
  result: PASS
  default_scope:
    - GLOBAL_ALWAYS
    - CURRENT_PROJECT_ACTIVE_ROOM
  closed_room_catalog_discoverable: true
  closed_room_detail_default_excluded: true
  project_and_room_binding_on_candidate_actions: true

TESTS:
  mcp:
    result: PASS
    passed: 59
    warnings: 2
    elapsed_seconds: 51.79
  console:
    result: PASS
    passed: 74
    elapsed_seconds: 23.75
  runtime:
    result: PASS
    passed: 266
    subtests_passed: 7
    elapsed_seconds: 43.61
  ingestion:
    result: PASS
    passed: 173
    elapsed_seconds: 70.830
  static:
    python_ast: PASS_32
    powershell_ast: PASS_4
    trailing_whitespace: PASS_38
    controlled_source_test_files: 37
    controlled_files_including_report: 38
    manifest_format: sorted_relative_path_TAB_lowercase_file_sha256_LF
    manifest_sha256: 5d6516e289780fa245d33b6daf0373db969bb04d535b6c64bd63bce625ac17b6
    manifest_excludes_this_report_to_avoid_self_reference: true
    git_verification: NOT_AVAILABLE_ROOT_IS_NOT_A_GIT_REPOSITORY
  local_mcp_read_e2e:
    result: PASS
    project: project:quant-research-workbench
    evidence_items: 9
    canonical_revision_visible: true
    closed_detail_excluded: true
  local_mcp_why_e2e:
    result: PASS
    unsupported_causal_chain_behavior: EVIDENCE_GAP
    model_memory_backfill: false
  local_mcp_write_e2e:
    result: PASS
    canonical_target: TEMPORARY_ISOLATED_CANONICAL
    candidate_flow:
      - create
      - attach_evidence
      - prepare
      - reject_mcp_self_confirmation
      - approve_via_local_console
      - canonical_ingest
      - recall_from_fresh_mcp_session
    relation_flow:
      - prepare
      - reject_mcp_self_confirmation
      - consume_local_confirmation_receipt
      - commit
    events_appended: 3
    provenance_entities: 2
    real_canonical_touched: false

BUGS_FOUND:
  - Canonical relation endpoint, type, self, duplicate, reverse and SUPERSEDES invariants were incomplete.
  - Candidate storage needed process-safe locking, atomic persistence and compare-and-swap behavior.
  - Candidate and evidence public serialization needed recursive sanitization and closed metadata ingress.
  - Token ACL, effective Windows identity and token-prefix logging needed hardening.
  - Gateway audit needed durable INTENT-to-OUTCOME recovery semantics.
  - MCP high-impact confirmation could self-authorize from caller-supplied public request data.
  - WHY completeness could overstate causality and ignore the response budget.
  - Gateway and Console resident startup used a managed-venv pythonw launcher that became python.exe.
  - Genuine pythonw startup exposed Uvicorn and Console logging dependencies on stdout.
  - PowerShell direct invocation of a GUI-subsystem pythonw did not wait or set LASTEXITCODE.
  - Windows PowerShell 5.1 nested ConvertFrom-Json array semantics broke installer prefix detection.
  - Tunnel credentials and resident lifecycle needed a non-plaintext, no-console implementation.

BUGS_FIXED:
  - Enforced relation and SUPERSEDES invariants in the canonical write path.
  - Added OS-level candidate locking, atomic replace, CAS revision and bounded evidence handling.
  - Added recursive public-data sanitization, metadata allowlisting and secret/path ingress rejection.
  - Hardened token creation ACL and effective-identity checks; removed token-prefix logging.
  - Added actor, action and scope policy decisions and blocked MCP self-confirmation.
  - Added durable audit intent, outcome continuation and exact canonical before/after receipts.
  - Added checkpoint-safe relation continuation without duplicate canonical events.
  - Required an explicit causal relation with scoped VERIFIED provenance for WHY completeness.
  - Added deterministic WHY budget truncation with EVIDENCE_GAP and BUDGET_TRUNCATED.
  - Moved Gateway, Console Autostart and Watchdog to genuine base pythonw with explicit venv site-packages.
  - Removed Uvicorn and Console dependence on stdout/stderr under pythonw.
  - Made the installer pythonw dependency probe hidden, synchronous and ExitCode-bound.
  - Added a real Windows PowerShell 5.1 prefix-array regression contract.
  - Added Credential Manager-backed Tunnel credential handling and bounded resident recovery.

FILES_CREATED:
  count: 19
  paths:
    - console/console_runtime/audit.py
    - console/console_runtime/gateway_contracts.py
    - console/console_runtime/mcp_server.py
    - console/console_runtime/orchestrator.py
    - console/console_runtime/policy.py
    - console/console_runtime/relation_work.py
    - console/console_runtime/tunnel_resident.py
    - console/install_emh_gateway_tunnel.ps1
    - console/requirements-mcp.txt
    - console/set_emh_tunnel_credential.ps1
    - console/uninstall_emh_gateway_tunnel.ps1
    - tests/console/test_gateway_tunnel_scripts.py
    - tests/mcp/conftest.py
    - tests/mcp/test_gateway_contracts_policy.py
    - tests/mcp/test_mcp_protocol.py
    - tests/mcp/test_memory_gateway_hardening.py
    - tests/mcp/test_recall_gateway.py
    - tests/mcp/test_relation_gateway.py
    - docs/GOAL_EMH_11_CHATGPT_ORCHESTRATOR_GATEWAY_REPORT.md

FILES_MODIFIED:
  count: 19
  paths:
    - console/console_runtime/candidate_store.py
    - console/console_runtime/contracts.py
    - console/console_runtime/health.py
    - console/console_runtime/recall.py
    - console/console_runtime/resident.py
    - console/console_runtime/security.py
    - console/console_runtime/server.py
    - console/console_runtime/write_loop.py
    - console/install_emh_autostart.ps1
    - ingestion/approval.py
    - ingestion/normalizer.py
    - ingestion/pipeline.py
    - runtime/state.py
    - tests/console/test_api_security.py
    - tests/console/test_resident_watchdog.py
    - tests/console/test_write_loop.py
    - tests/runtime/test_entity_create_validation.py
    - tests/runtime/test_fts5_room_boundary.py
    - tests/runtime/test_schema_gate.py

KNOWN_LIMITATIONS:
  - >-
    The current environment has no usable authenticated Web ChatGPT MCP
    session and no configured Secure MCP Tunnel, so the four real Web E2E
    fields remain CLIENT_CAPABILITY_NOT_AVAILABLE. Local MCP E2E is not used
    as a substitute for Web acceptance.
  - >-
    127.0.0.1:8790 has no separate local caller authentication and therefore
    cannot mechanically distinguish the Tunnel client from another local
    process. High-impact work still cannot self-approve through MCP request
    fields. No undocumented Tunnel header contract was invented.
  - >-
    No Tunnel profile exists, so its eventual local endpoint cannot yet be
    mechanically checked against 127.0.0.1:8790. The installer uses the
    official profile and doctor flow when those prerequisites exist.
  - Relation checkpoint recovery currently reuses the private _heal_checkpoint_if_needed path.
  - MCP regression retains two third-party websockets and Uvicorn deprecation warnings.
  - >-
    An old local Console log previously contained an old token prefix. The log
    was redacted and the old token rotated or removed; the current token file
    has protected, non-inherited ACL entries only for SYSTEM, Administrators
    and the effective user. This report does not claim zero historical prefix
    exposure and discloses no credential value.
  - >-
    D:/Engineering-Memory is not a Git repository. Git diff name-only, stat and
    check cannot prove a clean worktree; scope evidence instead uses the exact
    controlled file list, AST checks, whitespace check and content manifest.
  - >-
    POWER_SHELL_FLASH is only NOT_OBSERVED_IN_BOUNDED_ACCEPTANCE. It is not an
    assertion that no unrelated future software can ever create a window.

READY_TO_RETURN_QUANT: true
```

## Capability and acceptance boundary

The Gateway is capability-complete rather than a client-limited read-only
variant. Its fixed actor is `WEB_CHATGPT / ENGINEERING_ORCHESTRATOR`; seven
tools cover project resolution, eight Recall intents, Candidate lifecycle,
policy-controlled Canonical workflow, Relation work, Audit, Inspect and Health.

Local isolated MCP clients completed read, WHY, Candidate write, Relation and
fresh-session Recall. Every write acceptance used a temporary Canonical. The
real Canonical retained the exact sequence, revision, digest and projection
health shown above.

Real Web ChatGPT acceptance is deliberately separate. The current environment
could not establish Web ChatGPT to Secure MCP Tunnel to local Gateway, so the
four real Web fields are `CLIENT_CAPABILITY_NOT_AVAILABLE`; no Web PASS was
fabricated and no server capability was removed.

## OpenAI connection basis

[OpenAI Secure MCP Tunnels](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)
documents an outbound HTTPS Tunnel client that forwards to a locally reachable
MCP server and requires a tunnel ID, runtime API key and server endpoint. EMH
therefore remains loopback-only and creates no LAN listener, public endpoint,
router port or UPnP rule.

[OpenAI MCP and Connectors](https://developers.openai.com/api/docs/guides/tools-connectors-mcp)
documents MCP tools and approval handling. EMH additionally enforces its own
Actor, Policy, Audit and Canonical transaction boundary. The reviewed official
pages do not define a fixed local Tunnel caller-authentication header, so this
implementation does not invent one and records that boundary above.

## Silent runtime evidence

The installed Autostart, Watchdog and MCP Gateway actions all point directly to
the genuine base `pythonw.exe`. Console and Gateway receive the selected venv
through an explicit `--runtime-site-packages` argument. The installed tasks are
hidden and no scheduled action goes through PowerShell or CMD.

After the final repair, the Watchdog produced real `HEALTHY` receipts at 20:50
and 20:55. High-frequency bounded Windows observation collected 5,021 samples
spanning those two five-minute cycles without a new visible window. A
controlled Autostart stop followed by running only the Watchdog produced
`RESTARTED (rc=0)`, restored the loopback listener with a new true-pythonw PID,
and was followed by another `HEALTHY` receipt at 21:00. No PowerShell, CMD or
Python console window was observed in that bounded recovery window.

## Tunnel single-owner retirement note (2026-08-30)

The Autostart and Watchdog observations above are retained as historical
evidence, but those tasks are no longer part of the supported runtime. The sole
Tunnel lifecycle owner is now the `EMH-MCP-Tunnel` Scheduled Task, whose action
hosts `console/console_runtime/tunnel_resident.py` and whose task definition
owns restart-on-failure behavior.

The exact legacy task names `EMH-Tunnel-Watchdog` and
`EMH-Tunnel-Autostart` are retired by the formal installer and covered by the
formal uninstaller. No wildcard task removal is permitted. Ignored historical
launchers under `tools/tunnel-client/startup/` may remain as `LEGACY_UNUSED`,
but they must not own or recover the Tunnel runtime.

## Final assessment

```yaml
FINAL_ASSESSMENT:
  gateway_capability: COMPLETE
  policy_control: COMPLETE
  local_mcp_protocol: PASS
  local_read_why_write_relation_fresh_session: PASS
  canonical_preservation: PASS
  silent_runtime: PASS_BOUNDED_REAL_ACCEPTANCE
  secure_tunnel_implementation: PASS
  secure_tunnel_runtime: NOT_CONFIGURED
  real_web_chatgpt_acceptance: CLIENT_CAPABILITY_NOT_AVAILABLE
  scope_expansion: NONE
  next_mainline: quant-research-workbench

READY_TO_RETURN_QUANT: true

STOP:
  GOAL_EMH_11_CHATGPT_ENGINEERING_ORCHESTRATOR_GATEWAY_AWAITING_CHATGPT_REVIEW
```
