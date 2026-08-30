import sys
from pathlib import Path


WORKSPACE = Path(__file__).resolve().parents[2]
for entry in (WORKSPACE, WORKSPACE / "console"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from console_runtime.actor_project_bindings import ActorProjectBindings  # noqa: E402


def test_actor_starts_with_zero_projects_and_can_join_multiple(tmp_path):
    bindings = ActorProjectBindings(tmp_path)
    assert bindings.list_for_actor("CLAUDE_TEST") == []

    first = bindings.bind("CLAUDE_TEST", "project:alpha")
    second = bindings.bind("CLAUDE_TEST", "project:beta")
    replay = bindings.bind("CLAUDE_TEST", "project:alpha")

    assert first["created"] is True
    assert second["created"] is True
    assert replay["created"] is False
    assert {item["project_id"] for item in
            bindings.list_for_actor("CLAUDE_TEST")} == {
                "project:alpha", "project:beta"}


def test_project_accepts_multiple_actors_and_unbind_is_narrow(tmp_path):
    bindings = ActorProjectBindings(tmp_path)
    bindings.bind("CLAUDE_TEST", "project:alpha")
    bindings.bind("CURSOR_TEST", "project:alpha")
    bindings.bind("CLAUDE_TEST", "project:beta")

    result = bindings.unbind("CLAUDE_TEST", "project:alpha")

    assert result["removed"] is True
    assert bindings.check("CLAUDE_TEST", "project:alpha") is False
    assert bindings.check("CLAUDE_TEST", "project:beta") is True
    assert bindings.check("CURSOR_TEST", "project:alpha") is True
    assert [item["actor_id"] for item in
            bindings.list_for_project("project:alpha")] == ["CURSOR_TEST"]


def test_unbind_preserves_actor_project_and_historical_provenance_bytes(tmp_path):
    provenance = tmp_path / "historical-provenance.json"
    provenance.write_bytes(b'{"executor":"CLAUDE_TEST","status":"historical"}\n')
    before = provenance.read_bytes()
    bindings = ActorProjectBindings(tmp_path / "run")
    bindings.bind("CLAUDE_TEST", "project:alpha")

    assert bindings.unbind("CLAUDE_TEST", "project:alpha")["removed"] is True
    assert bindings.list_for_actor("CLAUDE_TEST") == []
    assert bindings.list_for_project("project:alpha") == []
    assert provenance.read_bytes() == before
