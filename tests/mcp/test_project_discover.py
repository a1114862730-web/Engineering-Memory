import json
import shutil
import subprocess
from pathlib import Path

import pytest

from console.console_runtime.projects import (
    ProjectResolutionError,
    resolve_project,
)
from ingestion.pipeline import IngestionPipeline
from readmodel_fixture_world import T0, make_room
from runtime.engine import JournalEngine
from runtime.ids import new_event_id, ulid

from conftest import journal_snapshot


ENGINEERING_PROJECT_ID = "project:engineering-memory"


@pytest.fixture
def discovery_world(gateway_world):
    room = make_room(
        "ROOM-" + ulid(), "PROJECT", "Engineering Memory Hub", "ACTIVE",
        project_id=ENGINEERING_PROJECT_ID, default_detail_search=True,
        description="Engineering Memory project discovery fixture")
    engine = JournalEngine(str(gateway_world["canonical"]))
    engine.open()
    try:
        event = engine.append_event(
            event_id=new_event_id(), event_type="ENTITY_CREATED",
            payload={"entity_type": "ROOM", "entity_id": room["room_id"],
                     "entity": room},
            producer="AGENT", actor="pytest", occurred_at=T0)
        checkpoint = engine.create_checkpoint()
    finally:
        engine.close()
    pipeline = IngestionPipeline(
        str(gateway_world["canonical"]),
        root=str(gateway_world["canonical"] / "ingestion"),
        readmodel_dir=str(gateway_world["readmodel_dir"]))
    pipeline._run_downstream([event], checkpoint)

    registry = {
        "registry_version": "EMH_PROJECT_REGISTRY_V1",
        "projects": {
            ENGINEERING_PROJECT_ID: {
                "title": "Engineering Memory",
                "directories": [r"D:\Engineering-Memory"],
            },
            "project:quant-research-workbench": {
                "title": "Quant Research Workbench",
                "directories": [r"D:\quant-research-workbench"],
            },
        },
    }
    (gateway_world["run_dir"] / "project-registry.json").write_text(
        json.dumps(registry), encoding="utf-8")
    return gateway_world


def test_p1_working_directory_resolves_from_existing_registry(discovery_world):
    before = journal_snapshot(discovery_world["canonical"])
    body = discovery_world["gateway"].project_discover(
        working_dir=r"D:\Engineering-Memory")
    assert body["status"] == "OK"
    assert body["project"]["project_id"] == ENGINEERING_PROJECT_ID
    assert body["result"]["resolved_project_id"] == ENGINEERING_PROJECT_ID
    assert body["result"]["resolution_method"] == "project_registry"
    assert journal_snapshot(discovery_world["canonical"]) == before


@pytest.mark.parametrize("query", [
    "继续 EMH",
    "继续 Engineering Memory",
    "继续 Engineering Memory Hub",
    "继续 Engineering-Memory",
    "继续本地记忆",
    "继续本地记忆 EMH",
])
def test_p2_engineering_memory_aliases_resolve_uniquely(discovery_world, query):
    body = discovery_world["gateway"].project_discover(query=query)
    assert body["status"] == "OK"
    assert body["result"]["resolved_project_id"] == ENGINEERING_PROJECT_ID
    assert body["result"]["resolution_method"] == "query_alias"


def test_p3_existing_quant_alias_still_resolves(discovery_world):
    body = discovery_world["gateway"].project_discover(query="继续量化项目")
    assert body["status"] == "OK"
    assert body["result"]["resolved_project_id"] \
        == "project:quant-research-workbench"


def test_p4_unknown_query_fails_closed(discovery_world):
    body = discovery_world["gateway"].project_discover(
        query="一个不存在的项目")
    assert body["status"] == "PROJECT_CONTEXT_REQUIRED"
    assert body["result"]["project_id"] is None
    assert body["result"]["resolved_project_id"] is None


def test_p5_zero_input_never_selects_an_active_project(discovery_world):
    body = discovery_world["gateway"].project_discover()
    assert body["status"] == "PROJECT_CONTEXT_REQUIRED"
    assert body["result"]["resolved_project_id"] is None
    assert body["result"]["resolution_method"] is None
    assert body["result"]["known_projects"]


def test_p6_discovered_project_id_opens_existing_context(discovery_world):
    discovered = discovery_world["gateway"].project_discover(query="继续 EMH")
    context = discovery_world["gateway"].project_context(
        discovered["result"]["resolved_project_id"])
    assert context["status"] == "OK"
    assert context["project"]["project_id"] == ENGINEERING_PROJECT_ID


def test_p7_zero_argument_project_context_remains_fail_closed(discovery_world):
    body = discovery_world["gateway"].project_context()
    assert body["status"] == "ERROR"
    assert body["result"]["error_code"] == "ProjectResolutionError"


def _replace_registry_with_repo(discovery_world, repo):
    registry = {
        "registry_version": "EMH_PROJECT_REGISTRY_V1",
        "projects": {ENGINEERING_PROJECT_ID: {
            "title": "Engineering Memory", "directories": [str(repo)]}},
    }
    (discovery_world["run_dir"] / "project-registry.json").write_text(
        json.dumps(registry), encoding="utf-8")


def _git_repo(tmp_path, name="repo"):
    repo = tmp_path / name
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email",
         "project@example.invalid"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Project Test"],
        check=True)
    (repo / "tracked.txt").write_text("fixture\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "tracked.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", "fixture"],
        check=True)
    return repo


def test_p8_linked_and_detached_worktrees_resolve_by_repository_identity(
        discovery_world, tmp_path):
    repo = _git_repo(tmp_path)
    linked = tmp_path / "linked"
    detached = tmp_path / "detached"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-q", "-b", "linked",
         str(linked), "HEAD"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-q", "--detach",
         str(detached), "HEAD"], check=True)
    _replace_registry_with_repo(discovery_world, repo)

    primary = discovery_world["gateway"].project_discover(
        working_dir=str(repo))
    selected = discovery_world["gateway"].project_discover(
        working_dir=str(linked).replace("\\", "/"))
    detached_result = discovery_world["gateway"].project_discover(
        working_dir=str(detached).lower())

    assert primary["status"] == selected["status"] == \
        detached_result["status"] == "OK"
    assert primary["result"]["resolution_method"] == "project_registry"
    assert selected["result"]["resolution_method"] == \
        "project_repository_identity"
    assert detached_result["result"]["resolution_method"] == \
        "project_repository_identity"


def test_p9_foreign_nested_removed_and_stale_worktrees_fail_closed(
        discovery_world, tmp_path):
    repo = _git_repo(tmp_path, "registered")
    foreign = _git_repo(tmp_path, "foreign")
    nested = repo / "nested-foreign"
    nested.mkdir()
    subprocess.run(["git", "init", "-q", str(nested)], check=True)
    stale = tmp_path / "stale-linked"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-q", "-b", "stale",
         str(stale), "HEAD"], check=True)
    shutil.rmtree(stale)
    _replace_registry_with_repo(discovery_world, repo)

    for path in (foreign, nested, stale, tmp_path / "removed"):
        body = discovery_world["gateway"].project_discover(
            working_dir=str(path))
        assert body["status"] == "PROJECT_CONTEXT_REQUIRED"
        assert body["result"]["resolution_status"] == "NOT_FOUND"


@pytest.mark.parametrize("working_dir", [0, [], {}, Path("worktree"), "", "   "])
def test_p10_invalid_working_directory_has_controlled_error(
        discovery_world, working_dir):
    with pytest.raises(ProjectResolutionError, match="^WORKING_DIRECTORY_INVALID$"):
        resolve_project(
            working_dir=working_dir,
            run_dir_path=discovery_world["run_dir"])


def test_p11_none_working_directory_keeps_context_required_behavior(
        discovery_world):
    with pytest.raises(ProjectResolutionError, match="PROJECT_CONTEXT_REQUIRED"):
        resolve_project(
            working_dir=None,
            run_dir_path=discovery_world["run_dir"])
