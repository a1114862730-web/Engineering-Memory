import json
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
MAP_PATH = ROOT / "docs" / "engineering-map" / "map.yaml"
HUMAN_MAP_PATH = ROOT / "docs" / "engineering-map" / "MAP.md"
AGENTS_PATH = ROOT / "AGENTS.md"
EXPECTED_LOCATOR_KEYS = {
    "mcp_front_door",
    "identity_access",
    "context_recovery",
    "receipt_chain",
    "evidence_provenance",
    "goal_tree",
    "connector_transport",
    "security_boundary",
    "contracts",
    "tests",
}


def _load_map():
    raw = MAP_PATH.read_text(encoding="utf-8")
    try:
        import yaml
    except ModuleNotFoundError:
        # JSON is a YAML 1.2 subset.  The repository test environment does not
        # require PyYAML merely to validate this navigation-only asset.
        return json.loads(raw)
    return yaml.safe_load(raw)


def _human_map_metadata():
    text = HUMAN_MAP_PATH.read_text(encoding="utf-8")
    version = re.search(r"^> `map_version: ([^`]+)`$", text, re.MULTILINE)
    source_head = re.search(
        r"^> `source_head: ([0-9a-f]{40})`$", text, re.MULTILINE)
    assert version
    assert source_head
    return {
        "map_version": version.group(1),
        "source_head": source_head.group(1),
    }


def test_map_assets_exist_and_parse():
    assert MAP_PATH.is_file()
    assert HUMAN_MAP_PATH.is_file()
    data = _load_map()
    assert re.fullmatch(r"\d+\.\d+\.\d+", data["map_version"])
    assert re.fullmatch(r"[0-9a-f]{40}", data["source_head"])
    assert data["authority"] == "NAVIGATION_ONLY"


def test_human_and_machine_maps_have_matching_identity_and_locator_index():
    data = _load_map()
    human_metadata = _human_map_metadata()
    human_map = HUMAN_MAP_PATH.read_text(encoding="utf-8")

    assert human_metadata["map_version"] == data["map_version"]
    assert human_metadata["source_head"] == data["source_head"]
    for locator_key, area in data["execution_locator"].items():
        assert f"`{locator_key}`" in human_map
        assert f"| {area['area']} |" in human_map


def test_project_identity_and_bootstrap_are_discoverable_from_front_door():
    data = _load_map()
    agents = AGENTS_PATH.read_text(encoding="utf-8")
    project = data["project"]

    assert project["project_id"] == "project:engineering-memory"
    assert project["front_door"] == "AGENTS.md"
    assert project["human_map"] == "docs/engineering-map/MAP.md"
    for marker in (
        "project_identity:",
        "project_id: project:engineering-memory",
        "bootstrap_command:",
        "engineering_map_pointer: docs/engineering-map/map.yaml",
    ):
        assert marker in agents

    front_door = agents.split("## 固定规则", 1)[0]
    for temporary_state_marker in (
        "当前正式主线",
        "current_goal:",
        "current_phase:",
        "current_task:",
    ):
        assert temporary_state_marker not in front_door


def test_front_door_and_machine_map_use_the_same_bootstrap_entry():
    data = _load_map()
    agents = AGENTS_PATH.read_text(encoding="utf-8")
    command = re.search(
        r"^bootstrap_command: (.+)$", agents, re.MULTILINE)
    assert command
    assert command.group(1) == data["project"]["bootstrap_command"]

    bootstrap_locator = data["execution_locator"]["mcp_front_door"]
    assert "console/console_runtime/bootstrap.py" in (
        bootstrap_locator["entry_files"])
    assert data["project"]["bootstrap_contract"] in (
        bootstrap_locator["contracts"])


def test_execution_locator_has_required_areas_and_existing_paths():
    data = _load_map()
    locator = data["execution_locator"]
    optional_roots = {
        Path(item["path"])
        for item in data["do_not_touch"]
        if not item["must_exist"]
    }
    assert set(locator) == EXPECTED_LOCATOR_KEYS

    assert "console/console_runtime/goal_ledger.py" in (
        locator["goal_tree"]["entry_files"])
    assert "console/console_runtime/goal_projection.py" in (
        locator["goal_tree"]["entry_files"])
    assert "console/console_runtime/actor_registry.py" in (
        locator["receipt_chain"]["entry_files"])
    assert "console/console_runtime/receipt_producer.py" in (
        locator["receipt_chain"]["entry_files"])
    assert "tests/console/test_receipt_producer.py" in (
        locator["receipt_chain"]["tests"])
    assert "console/console_runtime/mcp_server.py" in (
        locator["connector_transport"]["entry_files"])
    assert "console/console_runtime/policy.py" in (
        locator["security_boundary"]["entry_files"])
    assert "ingestion/approval.py" in (
        locator["security_boundary"]["entry_files"])
    assert "console/console_runtime/relation_work.py" in (
        locator["security_boundary"]["related_files"])

    for area in locator.values():
        assert area["area"]
        assert area["entry_files"]
        assert area["contracts"]
        assert area["tests"]
        assert area["responsibility"]
        assert area["when_to_use"]
        assert isinstance(area["cross_domain_links"], list)
        for field in ("entry_files", "related_files", "contracts", "tests"):
            for relative_path in area[field]:
                path = Path(relative_path)
                if not (ROOT / path).exists():
                    assert any(
                        path == optional or optional in path.parents
                        for optional in optional_roots
                    ), relative_path


def test_project_directory_areas_and_locators_have_exact_set_invariant():
    data = _load_map()
    directory = data["project_directory"]
    directory_ids = [item["domain_id"] for item in directory]
    directory_set = set(directory_ids)
    area_set = set(data["areas"])
    locator_set = set(data["execution_locator"])

    assert len(directory_ids) == 10
    assert len(directory_set) == 10
    assert len(area_set) == 10
    assert len(locator_set) == 10
    assert directory_set == area_set == locator_set == EXPECTED_LOCATOR_KEYS

    allowed_directory_fields = {
        "domain_id",
        "domain_name",
        "purpose",
        "when_to_use",
        "primary_map",
        "neighboring_domains",
    }
    for item in directory:
        assert set(item) == allowed_directory_fields
        prefix, domain_id = item["primary_map"].split(".", 1)
        assert prefix == "execution_locator"
        assert domain_id in locator_set
        assert set(item["neighboring_domains"]) <= locator_set

    serialized_directory = json.dumps(directory, ensure_ascii=False)
    for detail_marker in (".py", "tests/", "docs/", "::"):
        assert detail_marker not in serialized_directory


def test_every_cross_domain_link_resolves_without_self_links():
    locator = _load_map()["execution_locator"]
    locator_keys = set(locator)

    for domain_id, domain_map in locator.items():
        links = domain_map["cross_domain_links"]
        assert len(links) == len(set(links))
        assert domain_id not in links
        assert set(links) <= locator_keys


def test_navigation_rule_is_task_target_first():
    rule = _load_map()["navigation_rule"]
    assert rule == {
        "strategy": "TASK_TARGET_FIRST",
        "first_hop": "PROJECT_DIRECTORY",
        "detailed_maps_loaded_by_default": False,
        "multi_map": "ONLY_WHEN_TASK_IS_CROSS_DOMAIN",
    }


def test_test_entry_and_forbidden_map_are_complete():
    data = _load_map()
    test_entry = data["test_entry"]
    assert test_entry["official_gate"] == (
        "tools/run_tests.ps1 -Python <python.exe> -Suite full")
    assert test_entry["suite_contract"] == ["targeted", "full"]
    for relative_path in test_entry["domains"].values():
        assert (ROOT / relative_path).exists(), relative_path

    forbidden = {item["path"]: item for item in data["do_not_touch"]}
    required = {
        "canonical-main",
        "runtime",
        "schema/v0.1",
        "console/run",
        "console/console_runtime/write_loop.py",
        "console/console_runtime/receipt_gateway.py",
        "console/console_runtime/candidate_store.py",
        "ingestion/approval.py",
        "console/console_runtime/mcp_server.py",
        "secrets",
        "shadow",
        ".git",
    }
    assert required <= set(forbidden)
    for relative_path, item in forbidden.items():
        assert item["reason"]
        if item["must_exist"]:
            assert (ROOT / relative_path).exists(), relative_path


def test_map_keeps_current_state_out_of_navigation_layer():
    data = _load_map()
    serialized = json.dumps(data, ensure_ascii=False)
    for forbidden_state_key in (
        '"current_goal"',
        '"current_phase"',
        '"next_action"',
        '"active_constraints"',
        '"latest_decision"',
    ):
        assert forbidden_state_key not in serialized
    assert data["authority"] == "NAVIGATION_ONLY"


def test_partner_registry_wall_is_identity_only():
    data = _load_map()
    human_map = HUMAN_MAP_PATH.read_text(encoding="utf-8")
    receipt_chain = data["execution_locator"]["receipt_chain"]

    assert "registered AI Partner registry" in receipt_chain["responsibility"]
    for boundary in ("not IAM", "not a permanent role table",
                     "not an action-permission matrix"):
        assert boundary in receipt_chain["responsibility"]
    for boundary in ("非 IAM", "非岗位表", "非权限矩阵"):
        assert boundary in human_map


def test_friction_003_points_to_contract_discovery_entry():
    human_map = HUMAN_MAP_PATH.read_text(encoding="utf-8")
    friction = next(
        line for line in human_map.splitlines() if "FRICTION-003" in line)
    assert "docs/contracts/EMH_MCP_USAGE_PROTOCOL_V1.md" in friction
    assert "docs/engineering-map/map.yaml" not in friction
