import json

import anyio
import httpx

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from console_runtime.mcp_server import build_mcp_server
from console_runtime.orchestrator import OrchestratorGateway
from console_runtime.receipt_schema import normalize_receipt
from console_runtime.write_frontdoor_contract import (
    CANDIDATE_REQUEST_FIELDS,
    WRITE_ACTIONS,
    WRITE_CONTRACT_SECTIONS,
    WRITE_FRONTDOOR_CONTRACT_VERSION,
    build_write_frontdoor_contract,
)


def test_registry_is_closed_partitioned_and_receipt_first():
    contract = build_write_frontdoor_contract("FULL")
    assert contract["contract_version"] == WRITE_FRONTDOOR_CONTRACT_VERSION
    assert contract["intent_routes"]["record_engineering_result_or_friction"] == {
        "tool": "emh_submit_engineering_receipt",
        "priority": "PRIMARY",
        "reason": (
            "Receipt-first preserves evidence and promotes routine records "
            "only after the machine contract passes."),
    }
    receipt_forbidden = contract["receipt_first"]["forbidden_fields"]
    assert receipt_forbidden["rule"] \
        == "ALL_FIELDS_NOT_LISTED_IN_REQUIRED_OR_OPTIONAL_FIELDS"
    assert set(receipt_forbidden["explicit_examples"]) == {
        "room_id", "canonical_room_id",
    }
    assert set(contract["receipt_first"]["required_fields"]).isdisjoint(
        contract["receipt_first"]["optional_fields"])
    assert set(contract["candidate_route"]["wire_actions"]) \
        == set(CANDIDATE_REQUEST_FIELDS)
    assert WRITE_ACTIONS == set(CANDIDATE_REQUEST_FIELDS) - {"list", "inspect"}

    for action, fields in CANDIDATE_REQUEST_FIELDS.items():
        exposed = contract["candidate_route"]["actions"][action]
        assert set(exposed["required_fields"]).isdisjoint(
            exposed["optional_fields"])
        assert set(exposed["required_fields"]) | set(exposed["optional_fields"]) \
            == set(fields)
        assert exposed["forbidden_fields"]["rule"] \
            == "ALL_FIELDS_NOT_LISTED_IN_REQUIRED_OR_OPTIONAL_FIELDS"


def test_receipt_example_is_valid_and_candidate_example_uses_allowed_fields():
    contract = build_write_frontdoor_contract("CANDIDATE")
    receipt_contract = build_write_frontdoor_contract("FULL")
    receipt = receipt_contract["receipt_first"]["request_shape"]["receipt"]
    normalized, digest = normalize_receipt(receipt)
    assert normalized["receipt_version"] == "EMH_ENGINEERING_FACT_RECEIPT_V1"
    assert normalized["receipt_id"].startswith("EFR-")
    assert normalized["actor"] == "WEB_CHATGPT"
    assert normalized["actor_role"] == "ORCHESTRATOR"
    assert len(digest) == 64

    example = contract["candidate_route"]["correct_example"]
    assert example["action"] == "create"
    assert set(example["request"]) <= CANDIDATE_REQUEST_FIELDS["create"]
    assert {"project_id", "candidate_type", "claim", "claim_domain",
            "evidence_text"} <= set(example["request"])


def test_fresh_agent_can_mechanically_discover_receipt_semantics():
    semantics = build_write_frontdoor_contract("FULL")["receipt_first"][
        "receipt_semantics"]
    mapping = semantics["mapping"]

    assert semantics["classification_rule"] == "EXACT_RECEIPT_TYPE_PROFILE"
    assert mapping["GOAL_CLOSEOUT"]["candidate_type"] == "TASK_CLOSEOUT"
    assert mapping["GOAL_CLOSEOUT"]["true_goal_closeout"] is True
    assert all(
        receipt_type == "GOAL_CLOSEOUT"
        for receipt_type, profile in mapping.items()
        if profile["candidate_type"] == "TASK_CLOSEOUT")

    incident = mapping["INCIDENT_HISTORY"]
    assert incident["canonical_semantic"] == {
        "entity_type": "MEMORY", "memory_type": "EVENT"}
    assert "INCIDENT" in incident["recall_semantic"]
    assert incident["history_or_retrospective"] is True
    assert incident["current_context_eligibility"] == "CONDITIONAL"
    assert incident["current_context_force_include"] is False

    runtime = mapping["RUNTIME_ACCEPTANCE"]
    assert runtime["candidate_type"] == "RUNTIME_OBSERVATION"
    assert runtime["canonical_semantic"]["memory_type"] == "FACT"
    assert runtime["current_context_eligibility"] == "CONDITIONAL"

    unknown = semantics["unknown_fallback"]
    assert unknown["candidate_type"] == "EXPLICIT_REMEMBER"
    assert unknown["candidate_type"] != "TASK_CLOSEOUT"
    assert unknown["current_context_eligibility"] == "CONDITIONAL"
    assert unknown["current_context_force_include"] is False
    assert unknown["recording_allowed"] is True
    assert unknown["authority_escalation"] is False
    assert unknown["incident_semantics"] is False
    assert unknown["policy_semantics"] is False
    assert semantics["rules"]["true_closeout"] == "ONLY_GOAL_CLOSEOUT"
    assert semantics["rules"]["responsibility"] == \
        "IDENTITY_BOUNDARY_AND_ELIGIBILITY_ONLY"
    assert semantics["read_time_compatibility"][
        "MEM-3Q9ENDCTCSMXPEYCS3PM1XEZMS"]["mutation"] == "NONE"


def test_observation_binding_contract_is_minimal_open_and_transport_bound():
    binding = build_write_frontdoor_contract("FULL")["observation_binding"]

    assert binding["source_of_truth"] == "receipt.extensions.observation"
    assert binding["extension"]["observed_at"]["type"] == \
        "RFC3339 timestamp"
    assert binding["extension"]["target_revision"] == {
        "type": "string_or_null", "vocabulary": "OPEN"}
    assert set(binding["required_for"]) == {
        "RUNTIME_ACCEPTANCE", "INCIDENT_HISTORY",
        "ENGINEERING_USAGE_FRICTION", "VERIFICATION", "SELF_USAGE_TEST"}
    assert binding["identity_separation"]["separate"] is True
    assert binding["authority_elevation"] is False


def test_git_contract_exposes_shape_guard_states_and_machine_gate():
    contract = build_write_frontdoor_contract("GIT")
    git_contract = contract["git_contract"]

    shape = git_contract["shape"]
    assert shape["git"] == {
        "required": True,
        "type": "object",
        "allowed_fields": ["before", "after"],
        "closed": True,
    }
    assert shape["before"]["type"] == "object_or_null"
    assert shape["before"]["gateway_machine_checked_fields"] == []
    assert shape["after"]["type"] == "object_or_null"
    assert shape["after"]["gateway_machine_checked_fields"] == ["head"]
    assert set(shape["after"]["receipt_producer_fields"]) == {
        "head", "status_porcelain",
    }

    nullability = git_contract["nullability"]
    null_git = {"before": None, "after": None}
    assert nullability["read_only_reviewer"]["required_value"] == null_git
    assert nullability["read_only_reviewer"]["non_null_result"] \
        == "ROLE_GIT_CONFLICT"
    assert nullability["not_applicable"]["required_value"] == null_git
    assert nullability["not_applicable"]["git_verification"]["status"] \
        == "NOT_APPLICABLE"
    assert nullability["non_null_git_claim"]["missing_after_head"] == {
        "status": "EVIDENCE_GAP",
        "reason_code": "GIT_AFTER_HEAD_REQUIRED",
    }

    required = git_contract["required_when"]
    assert required["receipt_schema_by_receipt_type"] \
        == "NO_NON_NULL_CONDITIONAL_REQUIREMENT"
    assert required["receipt_producer_non_read_only"]["after_fields"] \
        == ["head", "status_porcelain"]
    assert required["construction_with_git_change_or_git_closeout"][
        "machine_checkable_guard"] == "git.after.head"
    assert required["no_git_change_or_no_authorized_current_guard"] \
        == {"value": null_git, "result": "NOT_APPLICABLE"}

    guard = git_contract["guards"]["head_consistency"]
    assert guard["receipt_field"] == "git.after.head"
    assert guard["stage"] == "BEFORE_POLICY_EVALUATION_AND_CANDIDATE_INTAKE"
    assert guard["mismatch"] == {
        "git_verification_status": "CONFLICT",
        "git_verification_reason_code": "GIT_HEAD_MISMATCH",
        "gateway_ingestion_status": "CONFLICT",
        "gateway_reason_code": "GIT_EVIDENCE_CONFLICT",
        "candidate_created": False,
        "machine_contract_promotion_continues": False,
    }

    states = git_contract["states"]
    assert states["dirty"]["after"]["status_porcelain"] \
        == ["<non-empty porcelain-v1 line>"]
    assert states["clean"]["after"]["status_porcelain"] == []
    assert states["no_commit"]["dedicated_field"] is False
    assert states["committed"]["dedicated_field"] is False
    assert states["branch"]["machine_checked_by_gateway"] is False

    machine = git_contract["routine_machine_contract"]
    assert machine["git_gate_required"] is True
    assert machine["satisfying_git_verification_statuses"] \
        == ["VERIFIED", "NOT_APPLICABLE"]
    assert machine["evidence_gap_behavior"] == {
        "candidate_status": "READY_FOR_REVIEW",
        "ingestion_status": "REVIEW_REQUIRED",
        "machine_contract_promotion": False,
    }
    assert machine["routine_per_record_human_confirmation_required"] is False
    assert machine["all_machine_contract_gates_must_pass"] is True


def test_lifecycle_and_security_do_not_grant_agent_canonical_authority():
    contract = build_write_frontdoor_contract("FULL")
    lifecycle = contract["lifecycle"]
    assert "DRAFT" not in lifecycle["candidate_statuses"]
    assert "CANONICAL" not in lifecycle["candidate_statuses"]
    assert "MACHINE_CONTRACT_APPROVAL" in lifecycle["receipt_flow"]

    boundaries = contract["security_boundaries"]
    assert boundaries["agent_is_canonical_writer"] is False
    assert boundaries["receipt_is_canonical_memory"] is False
    assert boundaries["unconditional_auto_approve"] is False
    assert boundaries["routine_receipt_machine_promotion"] is True
    assert boundaries["machine_approver"] == "EMH_MACHINE_CONTRACT"
    assert boundaries["caller_may_select_room"] is False
    assert boundaries[
        "caller_confirm_or_public_digests_are_trusted_approval"] is False
    invariant = contract["architecture_invariants"]
    assert invariant["routine_record_pipeline_non_blocking"] is True
    assert invariant["routine_per_record_human_confirmation_required"] is False
    assert set(invariant["protected_high_impact_boundaries"]) == {
        "DESTRUCTIVE_MUTATION", "AUTHORITY_CHANGE", "HIGH_IMPACT_RELATION"}

def test_gateway_contract_is_context_free_and_has_zero_runtime_revision():
    gateway = object.__new__(OrchestratorGateway)
    body = gateway.write_contract("FULL")
    assert body["status"] == "OK"
    assert body["project"] == {}
    assert body["scope"] == {}
    assert body["canonical_revision"] is None
    assert body["result"]["tool_identity"]["requires_project_context"] is False
    assert body["tool_access_context"] == {
        "mode": "CONTEXT_FREE_PUBLIC_READ",
        "authentication_required": False,
        "identity_meaning": (
            "This access label is not a Receipt executor or policy principal."),
    }


def test_sectioned_contract_is_closed_bounded_and_self_contained():
    gateway = object.__new__(OrchestratorGateway)
    default = gateway.write_contract()
    explicit = gateway.write_contract("FULL")
    assert default != explicit
    assert set(default["result"]["available_sections"]) == \
        set(WRITE_CONTRACT_SECTIONS)
    assert default["result"]["selected_section"] == "INDEX"
    assert default["result"]["authoritative"] is True
    assert "primary_receipt_route" in default["result"]
    assert "security_boundaries" in explicit["result"]

    index = gateway.write_contract("INDEX")["result"]
    producer = gateway.write_contract("RECEIPT_PRODUCER")["result"]
    git = gateway.write_contract("GIT")["result"]
    onboarding = gateway.write_contract("ONBOARDING")["result"]
    sizes = {
        name: len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
        for name, value in (
            ("INDEX", index), ("RECEIPT_PRODUCER", producer),
            ("GIT", git), ("ONBOARDING", onboarding))
    }
    assert sizes["INDEX"] <= 4096
    assert sizes["RECEIPT_PRODUCER"] <= 8192
    assert sizes["GIT"] <= 8192
    assert sizes["ONBOARDING"] <= 6144
    producer_contract = producer["receipt_producer"]
    assert producer_contract["input_version"]
    assert producer_contract["required_fields"]
    assert producer_contract["optional_fields"]
    assert producer_contract["machine_owned_fields"]
    assert producer_contract["actor_roles"]
    assert producer_contract["outcome_values"]
    assert producer_contract["git_evidence_modes"]
    assert producer_contract["failure"]
    assert "working_dir" in producer_contract["optional_fields"]
    assert producer_contract["working_dir_semantics"] == {
        "required": False,
        "role": "LOCATOR_ONLY",
        "normalization": "CONCRETE_GIT_WORKTREE_ROOT",
        "membership_authority": "REGISTERED_PROJECT_REPOSITORY_IDENTITY",
        "gateway_revalidation": True,
        "requires_git_evidence_mode": "CURRENT_PROJECT_STATE",
    }
    assert producer["identity_separation"][
        "transport_actor_rewrites_executor"] is False
    assert git["git_contract"]["guards"]["head_consistency"]
    assert git["git_contract"]["nullability"]["read_only_reviewer"]
    assert onboarding["generic_ai_onboarding"]["auth_probe"]
    assert onboarding["generic_ai_onboarding"]["secret_injection"]
    assert onboarding["generic_ai_onboarding"]["reload"]
    assert explicit["result"]["selected_section"] == "FULL"
    assert explicit["result"]["authoritative"] is True

    rejected = gateway.write_contract("NOT_A_SECTION")
    assert rejected["status"] == "REJECTED"
    assert rejected["result"]["result"] == "REJECTED"
    assert rejected["result"]["reason_code"] == \
        "UNKNOWN_WRITE_CONTRACT_SECTION"


def test_onboarding_exposes_client_tool_schema_refresh_lifecycle():
    onboarding = build_write_frontdoor_contract("ONBOARDING")[
        "generic_ai_onboarding"]
    assert onboarding["lifecycle"] == [
        "EMH_LOCATE", "SELF_DISCOVER", "CAPABILITY_CHECK",
        "ACTOR_RESOLVE_OR_REGISTER", "PROJECT_DISCOVER",
        "PROJECT_BINDING", "TRANSPORT_CONFIG",
        "SECRET_INJECTION_BOUNDARY", "RELOAD_IF_REQUIRED",
        "AUTH_PROBE", "BOOTSTRAP", "WRITE_CONTRACT",
        "REAL_ACCEPTANCE", "READY",
    ]

    reload_contract = onboarding["reload"]
    assert reload_contract["reasons"] == [
        "SECRET_INJECTED_AFTER_CLIENT_START",
        "TRANSPORT_CONFIGURATION_CHANGED",
        "SERVER_TOOL_SCHEMA_CHANGED_WITHOUT_LIVE_SCHEMA_REFRESH",
    ]
    assert reload_contract["detail_section"] == "ONBOARDING"

    schema = onboarding["tool_schema_lifecycle"]
    assert schema["source_of_truth"] == "CURRENT_MCP_SERVER_TOOLS_LIST"
    assert schema["fresh_conversation_proves_fresh_schema"] is False
    assert onboarding["diagnostic_boundary"]["server_cannot_observe"] == [
        "HOST_TOOL_REGISTRATION", "MODEL_CALLABLE_TOOL_VISIBILITY"]


def test_cross_ai_challenge_and_late_friction_are_machine_discoverable():
    receipt_first = build_write_frontdoor_contract("RECEIPT_FIRST")[
        "receipt_first"]
    challenge = receipt_first["cross_ai_continuity_challenge"]
    friction = receipt_first["late_discovered_friction"]
    assert challenge == {
        "secret": False,
        "system_grade_csprng": True,
        "minimum_entropy_bits": 128,
        "implementation_neutral": True,
        "required_runtime_api": None,
    }
    assert friction["consolidation_required"] is True
    assert friction["historical_receipt_mutation"] == "FORBIDDEN"
    assert friction["approved_candidate_claim_mutation"] == "FORBIDDEN"
    assert friction["allowed_routes"] == [
        "FINAL_ACCEPTANCE_RECEIPT",
        "ENGINEERING_USAGE_FRICTION_RECEIPT",
    ]


def test_tools_list_makes_contract_first_and_receipt_first_discoverable(
        gateway_world):
    mcp, _gateway = build_mcp_server(
        canonical_root_dir=str(gateway_world["canonical"]),
        run_dir_path=str(gateway_world["run_dir"]),
        readmodel_dir_path=str(gateway_world["readmodel_dir"]),
        delegation_mode="CONFIRM_ON_HIGH_IMPACT",
        host="127.0.0.1", port=8790)

    async def run():
        tools = {tool.name: tool for tool in await mcp.list_tools()}
        assert "emh_write_contract" in tools
        assert "before any EMH write" in tools["emh_write_contract"].description
        assert "requires no project or chat context" in \
            tools["emh_write_contract"].description
        assert "Call emh_write_contract first" in \
            tools["emh_memory_work"].description
        assert "not the normal engineering write entry" in \
            tools["emh_memory_work"].description
        assert "Primary write entry" in \
            tools["emh_submit_engineering_receipt"].description
        contract_schema = tools["emh_write_contract"].inputSchema
        assert contract_schema["properties"]["section"]["default"] == "INDEX"
        assert set(contract_schema["properties"]["section"]["enum"]) == \
            set(WRITE_CONTRACT_SECTIONS)
        receipt_schema = tools["emh_submit_engineering_receipt"].inputSchema
        assert set(receipt_schema["properties"]) == {"receipt", "status_only"}
        assert receipt_schema["properties"]["status_only"]["default"] is False
        assert receipt_schema["properties"]["status_only"]["type"] == "boolean"
        assert "submission_scope" not in receipt_schema["properties"]
        assert "room_id" not in receipt_schema["properties"]

    anyio.run(run)


def test_fresh_mcp_only_agent_discovers_valid_receipt_without_chat(
        gateway_world):
    mcp, _gateway = build_mcp_server(
        canonical_root_dir=str(gateway_world["canonical"]),
        run_dir_path=str(gateway_world["run_dir"]),
        readmodel_dir_path=str(gateway_world["readmodel_dir"]),
        delegation_mode="CONFIRM_ON_HIGH_IMPACT",
        host="127.0.0.1", port=8790)
    app = mcp.streamable_http_app()

    async def run():
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://127.0.0.1:8790") as http:
                async with streamable_http_client(
                        "http://127.0.0.1:8790/mcp",
                        http_client=http) as streams:
                    async with ClientSession(
                            streams[0], streams[1]) as session:
                        await session.initialize()
                        tools = {tool.name: tool
                                 for tool in (await session.list_tools()).tools}
                        assert "emh_write_contract" in tools
                        call = await session.call_tool(
                            "emh_write_contract", {})
                        assert call.isError is False
                        body = call.structuredContent
                        assert body["status"] == "OK"
                        contract = body["result"]
                        route = contract["primary_receipt_route"]
                        assert route["tool"] == \
                            "emh_submit_engineering_receipt"
                        assert route["producer_input_discriminator"] == \
                            "producer_input_version"
                        assert route["required_fields"]
                        assert route["routine_boundary"][
                            "per_record_human_confirmation_required"] is False
                        assert contract["git_evidence_overview"][
                            "read_section_when_needed"] == "GIT"

    anyio.run(run)

def _seam_contract_module_identity():
    from pathlib import Path
    import hashlib
    from console_runtime import write_frontdoor_contract as module
    path = Path(module.__file__).resolve()
    return {"module": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def test_seam_O01_focused_observation_contract_is_really_discoverable(request):
    full = build_write_frontdoor_contract("FULL")
    focused = build_write_frontdoor_contract("RECEIPT_FIRST")
    evidence = {"test_id": "O01", "loaded": _seam_contract_module_identity(),
                "advertised_detail": full["observation_binding"]["detail_section"],
                "focused_has_binding": "observation_binding" in focused}
    request.node.user_properties.append(("seam_evidence", json.dumps(evidence)))
    assert full["observation_binding"]["detail_section"] == "RECEIPT_FIRST"
    assert focused["observation_binding"] == full["observation_binding"]
    binding = focused["observation_binding"]
    assert set(binding["extension"]) == {"observed_at", "target", "target_revision"}
    assert binding["extension"]["target_revision"]["type"] == "string_or_null"
    assert set(binding["required_for"]) == {
        "RUNTIME_ACCEPTANCE", "INCIDENT_HISTORY", "ENGINEERING_USAGE_FRICTION",
        "VERIFICATION", "SELF_USAGE_TEST"}
    assert binding["authority_elevation"] is False


def test_seam_O02_actual_focused_wire_keeps_required_binding_and_budget(
        gateway_world, request):
    from console_runtime import mcp_server as server
    mcp, _gateway = build_mcp_server(
        canonical_root_dir=str(gateway_world["canonical"]),
        run_dir_path=str(gateway_world["run_dir"]),
        readmodel_dir_path=str(gateway_world["readmodel_dir"]),
        delegation_mode="CONFIRM_ON_HIGH_IMPACT", host="127.0.0.1", port=8790)
    app = mcp.streamable_http_app()

    async def observe():
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://127.0.0.1:8790") as http:
                async with streamable_http_client(
                        "http://127.0.0.1:8790/mcp", http_client=http) as streams:
                    async with ClientSession(streams[0], streams[1]) as session:
                        await session.initialize()
                        call = await session.call_tool(
                            "emh_write_contract", {"section": "RECEIPT_FIRST"})
                        body = call.structuredContent
                        sizes = {
                            "actual_call_tool_result_chars":
                                server.measure_actual_mcp_call_tool_result_chars(call),
                            "single_copy_chars":
                                server.measure_actual_mcp_call_tool_result_chars(
                                    server._single_copy_call_tool_result(body))}
                        request.node.user_properties.append(("seam_evidence", json.dumps({
                            "test_id": "O02", "loaded": _seam_contract_module_identity(),
                            "transport": "real MCP ClientSession over in-memory ASGI; no socket bind",
                            **sizes, "status": body["status"],
                            "focused_has_binding": "observation_binding" in body["result"]})))
                        assert call.isError is False and body["status"] == "OK"
                        assert sizes["actual_call_tool_result_chars"] <= 32768
                        assert sizes["single_copy_chars"] <= server._WRITE_CONTRACT_WIRE_LIMITS["RECEIPT_FIRST"]
                        assert body["result"]["observation_binding"] == \
                            build_write_frontdoor_contract("FULL")["observation_binding"]
    anyio.run(observe)

import pytest

def _r1_actual_contract_for_actor(actor):
    from console_runtime import mcp_server as server
    from console_runtime.actor_registry import normalize_actor_id
    from console_runtime.orchestrator import OrchestratorGateway
    if actor is not None:
        assert normalize_actor_id(actor) == actor
    body = server._stamp_transport_actor(
        OrchestratorGateway.write_contract(None, "RECEIPT_FIRST"), actor)
    result = server._bounded_write_contract_result(
        body, "RECEIPT_FIRST", server._WRITE_CONTRACT_WIRE_LIMITS["RECEIPT_FIRST"],
        server._write_contract_wire_gap)
    size = server.measure_actual_mcp_call_tool_result_chars(
        server._single_copy_call_tool_result(body))
    return body, result, size


@pytest.mark.parametrize("actor", [
    None, "CODEX", "DEEPSEEK", "WEB_CHATGPT", "AA",
    "A" * 15, "A" * 16, "A" * 64])
def test_r1_legal_actor_boundaries_keep_normal_focused_contract(actor, request):
    from console_runtime import mcp_server as server
    body, result, size = _r1_actual_contract_for_actor(actor)
    actual = result.structuredContent
    request.node.user_properties.append(("r1_evidence", json.dumps({
        "test": "R1_BOUNDARY", "actor": actor,
        "actor_length": None if actor is None else len(actor),
        "loaded": _seam_contract_module_identity(), "single_copy_chars": size,
        "returned_status": actual["status"],
        "observation_present": "observation_binding" in actual["result"],
        "authentication": "Accepted transport label model only; no registration/credential"})))
    assert actual["status"] == "OK"
    assert actual["actor"]["actor_id"] == actor  # Never truncate identity to fit.
    assert size <= 8192
    assert server.measure_actual_mcp_call_tool_result_chars(result) <= 32768
    assert actual["result"]["observation_binding"] == \
        build_write_frontdoor_contract("FULL")["observation_binding"]
    normalize_receipt(actual["result"]["receipt_first"]["request_shape"]["receipt"])


def test_r1_entire_legal_actor_length_domain_preserves_required_contract(request):
    rows = []
    for length in range(2, 65):
        body, result, size = _r1_actual_contract_for_actor("A" * length)
        rows.append({"length": length, "single_copy_chars": size,
                     "status": result.structuredContent["status"]})
    request.node.user_properties.append(("r1_evidence", json.dumps({
        "test": "R1_FULL_DOMAIN", "loaded": _seam_contract_module_identity(),
        "rows": rows, "range": "2..64 inclusive"})))
    assert all(row["status"] == "OK" and row["single_copy_chars"] <= 8192
               for row in rows)


def test_r1_maximum_legal_actor_has_real_mcp_contract_not_small_fallback(
        gateway_world, monkeypatch, request):
    from console_runtime import mcp_server as server
    actor = "A" * 64
    # Model only the legitimate label after transport authentication. Delegate
    # to the original actor stamp; builder, bound/fallback and MCP stay real.
    stamp = server._stamp_transport_actor
    def accepted_label(body, original_actor):
        return stamp(body, actor if body.get("result", {}).get(
            "selected_section") == "RECEIPT_FIRST" else original_actor)
    monkeypatch.setattr(server, "_stamp_transport_actor", accepted_label)
    mcp, _gateway = build_mcp_server(
        canonical_root_dir=str(gateway_world["canonical"]),
        run_dir_path=str(gateway_world["run_dir"]),
        readmodel_dir_path=str(gateway_world["readmodel_dir"]),
        delegation_mode="CONFIRM_ON_HIGH_IMPACT", host="127.0.0.1", port=8790)
    app = mcp.streamable_http_app()

    async def observe():
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://127.0.0.1:8790") as http:
                async with streamable_http_client(
                        "http://127.0.0.1:8790/mcp", http_client=http) as streams:
                    async with ClientSession(streams[0], streams[1]) as session:
                        await session.initialize()
                        result = await session.call_tool(
                            "emh_write_contract", {"section": "RECEIPT_FIRST"})
                        body = result.structuredContent
                        single = server.measure_actual_mcp_call_tool_result_chars(
                            server._single_copy_call_tool_result(body))
                        wire = server.measure_actual_mcp_call_tool_result_chars(result)
                        request.node.user_properties.append(("r1_evidence", json.dumps({
                            "test": "R1_REAL_MAX_ACTOR", "actor": actor,
                            "loaded": _seam_contract_module_identity(),
                            "returned_status": body["status"],
                            "returned_reason": body.get("reason_code"),
                            "single_copy_chars": single, "actual_wire_chars": wire,
                            "observation_present": "observation_binding" in body["result"],
                            "transport": "Real MCP ClientSession/in-memory ASGI; no socket bind",
                            "authentication": "Accepted label modeled; credentials not issued/tested"})))
                        assert result.isError is False and body["status"] == "OK"
                        assert body["actor"]["actor_id"] == actor
                        assert body["result"]["observation_binding"] == \
                            build_write_frontdoor_contract("FULL")["observation_binding"]
                        assert single <= 8192 and wire <= 32768
    anyio.run(observe)
