"""Execute the real Console entry; only network/OS observation is replaced."""
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
import pytest
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "console"))
from console_runtime import server, security, installation as i
from console_runtime import same_selection_recovery as r
from test_b4a_restart_policy import enrolled, start


class Permit:
    initial = False
    def __init__(self, fail_on=None):
        self.checks = 0
        self.fail_on = fail_on
    @contextmanager
    def guarded(self):
        self.checks += 1
        if self.checks == self.fail_on:
            raise i.InstallationError("RESTART_REVOKED")
        yield


@pytest.fixture
def console_entry(tmp_path, monkeypatch):
    run = tmp_path / "run"
    run.mkdir()
    monkeypatch.setenv("EMH_RUN_DIR", str(run))
    monkeypatch.setenv("EMH_CANONICAL_ROOT", str(tmp_path / "canonical"))
    monkeypatch.setenv("EMH_READMODEL_DIR", str(tmp_path / "readmodel"))
    effects = []
    monkeypatch.setattr(server, "_runtime_log_handlers", lambda: [])
    monkeypatch.setattr(server, "create_app", lambda **kw: effects.append("CREATE_APP") or object())
    monkeypatch.setattr(server, "load_or_create_token", lambda: pytest.fail("RECOVERY_CREATED_TOKEN"))
    import uvicorn
    class Socket:
        def close(self): effects.append("CLOSE_SOCKET")
    class Config:
        def __init__(self, *args, **kwargs): pass
        def bind_socket(self):
            effects.append("BIND")
            return Socket()
    class Server:
        def __init__(self, config): pass
        def run(self, **kwargs): effects.append("SERVE")
    monkeypatch.setattr(uvicorn, "Config", Config)
    monkeypatch.setattr(uvicorn, "Server", Server)
    return run, effects, ["--no-static", "--run-dir", str(run), "--canonical-root", str(tmp_path / "canonical")]


@pytest.mark.parametrize("state", ["missing", "invalid", "valid"])
def test_real_server_recovery_never_creates_credential(console_entry, monkeypatch, state):
    run, effects, args = console_entry
    path = run / "write_token"
    if state != "missing": path.write_text("0" * 64 if state == "valid" else "not-valid", encoding="ascii")
    before = path.read_bytes() if path.exists() else None
    permit = Permit()
    monkeypatch.setattr(server, "admit_entry", lambda *a, **kw: permit)
    if state == "valid":
        server.main(args)
        assert effects == ["CREATE_APP", "BIND", "SERVE", "CLOSE_SOCKET"]
    else:
        with pytest.raises(security.SecurityError, match="RESTART_EXISTING_CREDENTIAL_REQUIRED"):
            server.main(args)
        assert effects == [] and not (run / "console.pid").exists()
    assert (path.read_bytes() if path.exists() else None) == before


@pytest.mark.parametrize("fail_on", [1, 2, 3])
def test_concurrent_revocation_blocks_next_entry_effect(console_entry, monkeypatch, fail_on):
    run, effects, args = console_entry
    (run / "write_token").write_text("0" * 64, encoding="ascii")
    monkeypatch.setattr(server, "admit_entry", lambda *a, **kw: Permit(fail_on))
    with pytest.raises(i.InstallationError, match="RESTART_REVOKED"):
        server.main(args)
    assert "BIND" not in effects and "SERVE" not in effects


def test_bad_context_never_initialization_fallback(console_entry, monkeypatch):
    run, effects, args = console_entry
    def refuse(*args, **kwargs): raise i.InstallationError("RESTART_ENTRY_ROOTS_MISMATCH")
    monkeypatch.setattr(server, "admit_entry", refuse)
    with pytest.raises(i.InstallationError, match="RESTART_ENTRY_ROOTS_MISMATCH"):
        server.main(args)
    assert effects == [] and not (run / "write_token").exists()


def test_source_initialization_retains_original_path(console_entry, monkeypatch):
    run, effects, args = console_entry
    monkeypatch.setattr(server, "admit_entry", lambda *a, **kw: None)
    monkeypatch.setattr(server, "load_or_create_token", lambda: effects.append("INITIALIZE"))
    import uvicorn
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: effects.append("SOURCE_SERVE"))
    server.main(args)
    assert effects == ["INITIALIZE", "CREATE_APP", "SOURCE_SERVE"]


def test_entry_permit_rejects_epoch_root_and_operation(monkeypatch):
    original = start(enrolled())
    manager = SimpleNamespace(root=Path("D:/isolated-b4a"), read=lambda: original)
    monkeypatch.setattr(r, "role_identity", lambda *a: None)
    permit = r.EntryPermit(manager, original, "console", False)
    assert permit.check() is original
    original["restart_policy"]["enabled"] = False
    original["restart_policy"]["epoch"] += 1
    original["restart_policy"]["revocation_reason"] = "STOP"
    with pytest.raises(i.InstallationError, match="RESTART_REVOKED"):
        permit.check()
