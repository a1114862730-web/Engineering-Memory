"""Real CLI process boundaries against isolated, generated persistence."""
import json
import hashlib
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from persisted_chain_helpers import (
    PROJECT, GOAL, PHASE, NEXT, cli, fresh_recover, navigation_receipt,
    process, recover, save, freeze_seed,
)
import persisted_chain_helpers as helper


def test_cli_child_observes_isolated_profile_and_closed_environment(tmp_path, monkeypatch):
    root = tmp_path / "store"
    root.mkdir()
    monkeypatch.setenv("EMH_CONTROL_ROOT", "inherited-control-must-not-be-used")
    monkeypatch.setenv("PYTHONPATH", "inherited-python-must-not-be-used")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "inherited-git-must-not-be-used")
    monkeypatch.setenv("CLI_TEST_UNRELATED", "must-not-be-forwarded")
    program = (
        "import json,os,sys;"
        f"sys.path.insert(0,{str(helper.REPO)!r});"
        f"sys.path.insert(0,{str(helper.REPO / 'console')!r});"
        "from console_runtime.installation import default_control_root;"
        "print(json.dumps(dict(home=os.environ['HOME'],profile=os.environ['USERPROFILE'],"
        "control=str(default_control_root()),"
        "leaked=[k for k in ('EMH_CONTROL_ROOT','PYTHONPATH','GIT_CONFIG_GLOBAL',"
        "'CLI_TEST_UNRELATED') if k in os.environ])))"
    )
    profile = helper.cli_profile(root)
    for minimal in (True, False):
        result = process(["-c", program], root=root, cwd=tmp_path, minimal=minimal)
        assert result.returncode == 0, result.stderr
        actual = json.loads(result.stdout)
        assert actual["home"] == actual["profile"] == str(profile)
        assert Path(actual["control"]) == profile / ".emh-installation"
        assert actual["leaked"] == []
        assert not os.path.lexists(profile / ".emh-installation")


def test_cli_bad_profile_rejected_before_child_and_store_unchanged(tmp_path, monkeypatch):
    root = tmp_path / "store"
    root.mkdir()
    (root / "public.txt").write_bytes(b"unchanged synthetic store")
    def snapshot():
        return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in root.rglob("*") if p.is_file()}
    before = snapshot()
    calls = []
    def forbidden_launch(*args, **kwargs):
        calls.append(args)
        raise AssertionError("CLI_CHILD_MUST_NOT_START")
    monkeypatch.setattr(helper.subprocess, "run", forbidden_launch)
    for supplied in ("", "relative-profile", str(tmp_path / "missing-profile")):
        monkeypatch.setenv("EMH_TEST_CLI_PROFILE_ROOT", supplied)
        with pytest.raises((ValueError, FileNotFoundError)):
            process(["-c", "raise SystemExit(99)"], root=root, cwd=tmp_path)
    profile = tmp_path / "public-profile"
    profile.mkdir()
    monkeypatch.setenv("EMH_TEST_CLI_PROFILE_ROOT", str(profile))
    with monkeypatch.context() as aliases:
        original_lstat = Path.lstat
        def reparse_metadata(path, *args, **kwargs):
            if path == profile:
                return SimpleNamespace(st_mode=0o040700, st_file_attributes=0x400)
            return original_lstat(path, *args, **kwargs)
        aliases.setattr(Path, "lstat", reparse_metadata)
        with pytest.raises(ValueError, match="CLI_TEST_PROFILE_REPARSE"):
            process(["-c", "raise SystemExit(99)"], root=root, cwd=tmp_path)
    (profile / ".emh-installation").mkdir()
    with pytest.raises(ValueError, match="CLI_TEST_PROFILE_HAS_CONTROL"):
        process(["-c", "raise SystemExit(99)"], root=root, cwd=tmp_path)
    assert calls == []
    assert snapshot() == before


def git(repo, *args):
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                            text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.fixture
def cli_world(tmp_path):
    root = tmp_path / "store"
    freeze_seed(root)
    repo = tmp_path / "registered"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "persisted@example.invalid")
    git(repo, "config", "user.name", "Persisted CLI Test")
    (repo / "tracked.txt").write_text("synthetic repository\n", encoding="utf-8")
    git(repo, "add", "tracked.txt")
    git(repo, "commit", "-q", "-m", "synthetic fixture")
    save(root / "run" / "project-registry.json", {
        "registry_version": "EMH_PROJECT_REGISTRY_V1", "projects": {
            PROJECT: {"title": "Sandbox Alpha", "directories": [str(repo)]}}})
    return root, repo


def task_result(task):
    value = navigation_receipt(task)
    for key in ("receipt_version", "git"):
        value.pop(key)
    return value


@pytest.mark.parametrize("location,minimal", [
    ("root", True), ("subdirectory", False), ("worktree", True),
])
def test_independent_produce_submit_and_third_process_recovery(cli_world, tmp_path, location, minimal):
    root, repo = cli_world
    cwd = repo
    if location == "subdirectory":
        cwd = repo / "child"
        cwd.mkdir()
    elif location == "worktree":
        cwd = tmp_path / "dedicated-worktree"
        git(repo, "worktree", "add", "-q", "-b", "dedicated", str(cwd), "HEAD")
        (cwd / "tracked.txt").write_text("distinct worktree commit\n", encoding="utf-8")
        git(cwd, "add", "tracked.txt")
        git(cwd, "commit", "-q", "-m", "worktree evidence")
        assert git(cwd, "rev-parse", "HEAD") != git(repo, "rev-parse", "HEAD")
        assert not (cwd / ".venv").exists()
        # CLI submit has no working-dir option. Its formal Git guard resolves the
        # registered project root; use the registered linked tree as that root.
        save(root / "run" / "project-registry.json", {
            "registry_version": "EMH_PROJECT_REGISTRY_V1", "projects": {
                PROJECT: {"title": "Sandbox Alpha", "directories": [str(cwd)]}}})
    task = "TASK-CLI-" + location.upper()
    source, output = tmp_path / "task.json", tmp_path / "receipt.json"
    save(source, task_result(task))
    assert not output.exists()
    produced = cli(root, cwd, "produce-receipt", "--task-result", source,
                   "--output", output, "--repo-root", cwd, minimal=minimal)
    assert produced.returncode == 0, produced.stdout
    generated = json.loads(produced.stdout)
    receipt = json.loads(output.read_text(encoding="utf-8"))
    assert generated["status"] == "RECEIPT_GENERATED"
    assert generated["receipt_id"] == receipt["receipt_id"]
    assert receipt["git"]["after"]["head"] == git(cwd, "rev-parse", "HEAD")
    submitted = cli(root, cwd, "submit-receipt", "--file", output, minimal=minimal)
    assert submitted.returncode == 0, submitted.stdout
    committed = json.loads(submitted.stdout)
    assert committed["canonical_effect"] == "CANONICAL_COMMITTED", committed
    assert committed["candidate_status"] == "APPROVED", committed
    # This third CLI interpreter receives only explicit project and path locators.
    recovered = cli(root, cwd, "bootstrap", "--project", PROJECT, minimal=minimal)
    assert recovered.returncode == 0, recovered.stdout
    bootstrap = json.loads(recovered.stdout)
    assert bootstrap["status"] == "ENGINEERING_CONTEXT_READY"
    assert bootstrap["canonical_revision"] == committed["canonical_revision"]
    nav = bootstrap["current_context"]["projection"]
    assert nav["active_goal"]["value"] == GOAL
    assert nav["current_phase"]["value"] == PHASE
    assert nav["next_action"]["value"] == NEXT
    expected = recover(root, receipt["receipt_id"], task)["state"]
    fresh = fresh_recover(root, receipt["receipt_id"], task, tmp_path)
    assert fresh["state"] == expected
    outside = cli(root, tmp_path, "bootstrap", "--project", PROJECT, minimal=minimal)
    assert outside.returncode == 0, outside.stdout
    assert json.loads(outside.stdout)["canonical_revision"] == committed["canonical_revision"]


@pytest.mark.parametrize("case,reason", [
    ("malformed", "TASK_RESULT_INVALID"),
    ("missing", "TASK_RESULT_FIELD_REQUIRED"),
    ("invalid", "TASK_RESULT_INVALID"),
])
def test_bad_producer_input_has_no_durable_effect(cli_world, tmp_path, case, reason):
    root, repo = cli_world
    source, output = tmp_path / "input.json", tmp_path / "output.json"
    if case == "malformed":
        source.write_text("{broken", encoding="utf-8")
    else:
        save(source, {} if case == "missing" else [])
    before = {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    result = cli(root, repo, "produce-receipt", "--task-result", source,
                 "--output", output, "--repo-root", repo)
    assert result.returncode == 2
    assert json.loads(result.stdout)["reason_code"] == reason
    assert not output.exists()
    assert {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()} == before


def test_invalid_receipt_and_unresolved_project_fail_closed(cli_world, tmp_path):
    root, repo = cli_world
    source = tmp_path / "bad.json"
    source.write_text("{broken", encoding="utf-8")
    invalid = cli(root, repo, "submit-receipt", "--file", source)
    assert invalid.returncode == 2
    assert json.loads(invalid.stdout)["reason_code"] == "RECEIPT_FILE_INVALID"
    unresolved = cli(root, tmp_path, "bootstrap", "--project", "project:unregistered")
    assert unresolved.returncode == 2
    assert json.loads(unresolved.stdout)["status"] == "ENGINEERING_CONTEXT_NOT_READY"
    missing = cli(root, tmp_path, "bootstrap")
    assert missing.returncode == 2
    assert "--project" in missing.stderr


def test_working_directory_resolution_uses_registered_repository_identity(cli_world, tmp_path):
    root, repo = cli_world
    subdir = repo / "child"
    subdir.mkdir()
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", "-b", "linked", str(linked), "HEAD")
    # No CLI project-discover command exists. Probe its public resolver in a
    # fresh interpreter, passing the real process cwd explicitly as contracted.
    worker = """
import json, os, sys
sys.path[:0] = [sys.argv[1], sys.argv[1] + '/console']
from console_runtime.orchestrator import OrchestratorGateway
result = OrchestratorGateway().project_discover(working_dir=os.getcwd())
print(json.dumps(result))
"""
    from persisted_chain_helpers import REPO
    for cwd, expected in [(repo, "OK"), (subdir, "OK"), (linked, "OK"), (tmp_path, "PROJECT_CONTEXT_REQUIRED")]:
        result = process(["-c", worker, REPO], root=root, cwd=cwd)
        assert result.returncode == 0, result.stderr
        body = json.loads(result.stdout)
        assert body["status"] == expected, body
        if expected == "OK":
            assert body["project"]["project_id"] == PROJECT
            if cwd == linked:
                assert body["result"]["resolution_method"] == "project_repository_identity"
    # The same repository mapped to two projects is ambiguous, even though it
    # is a valid Git cwd. The resolver must not select an arbitrary project.
    save(root / "run" / "project-registry.json", {
        "registry_version": "EMH_PROJECT_REGISTRY_V1", "projects": {
            project: {"directories": [str(repo)]}
            for project in (PROJECT, "project:sandbox-beta")}})
    ambiguous = process(["-c", worker, REPO], root=root, cwd=repo)
    assert ambiguous.returncode == 0
    assert json.loads(ambiguous.stdout)["status"] == "PROJECT_CONTEXT_REQUIRED"
