"""Secure MCP Tunnel silent-runtime contracts (GOAL-EMH-11).

These tests never read/write a real credential and never register a real task.
They exercise the credential carrier with a fake subprocess and inspect the
PowerShell task definitions as data.
"""
import json
import os
import re
import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree
import pytest


WORKSPACE = Path(__file__).resolve().parents[2]
CONSOLE_DIR = WORKSPACE / "console"
sys.path.insert(0, str(CONSOLE_DIR))

from console_runtime import tunnel_resident  # noqa: E402


INSTALL = CONSOLE_DIR / "install_emh_gateway_tunnel.ps1"
UNINSTALL = CONSOLE_DIR / "uninstall_emh_gateway_tunnel.ps1"
SET_CREDENTIAL = CONSOLE_DIR / "set_emh_tunnel_credential.ps1"
REQUIREMENTS = CONSOLE_DIR / "requirements-mcp.txt"
POWERSHELL_SCRIPTS = (SET_CREDENTIAL, INSTALL, UNINSTALL)
SECRET = "RUNTIME_KEY_SENTINEL_NOT_A_REAL_CREDENTIAL"
ACTOR_SECRET = "ACTOR_KEY_SENTINEL_NOT_A_REAL_CREDENTIAL"


@pytest.fixture(autouse=True)
def _generation_attestation(monkeypatch):
    monkeypatch.setattr(tunnel_resident, "runtime_manifest_attestation", lambda *args: {
        "status": "ATTESTED", "protocol": "EMH_EXTERNAL_INGRESS_ATTESTATION_V1",
        "carrier_generation": "1" * 64, "runtime_manifest_sha256": "2" * 64,
        "source_commit": "3" * 64, "source_tree": "4" * 64,
        "application_identity_sha256": "5" * 64})
    @contextmanager
    def guarded(dependencies, *, dependency_root):
        yield [{**item, "status": "MATCH"} for item in dependencies]
    monkeypatch.setattr(
        tunnel_resident, "guarded_external_dependencies", guarded)
    # The synthetic runtime trees in this module are not materialized artifacts;
    # carrier-byte proof has its own focused regression.
    monkeypatch.setattr(tunnel_resident, "_require_carrier_members",
                        lambda *args, **kwargs: {"carriers": {}})
    monkeypatch.setattr(tunnel_resident, "_observe_spawned_child",
                        _fake_observe_spawned_child)
    # The bundled Cloudflared identity is observed from the executed binary; the
    # synthetic fixtures here cannot report it, so the seam is pinned.
    from console_runtime import generation_convergence as _convergence
    monkeypatch.setattr(_convergence, "observe_bundled_cloudflared",
                        lambda executable: dict(_BUNDLED))


BUNDLED_RELEASE_COMMIT = "8679787525edc8575b2948a7c4a50b6292c6d426"
_BUNDLED = {
    "name": "cloudflared",
    "bundling": "BUNDLED_IN_TUNNEL_CLIENT",
    "version": "2026.7.2",
    "module": "github.com/cloudflare/cloudflared@"
              "v0.0.0-20260715110107-8679787525ed",
    "release_commit": BUNDLED_RELEASE_COMMIT,
    "inspection_source": "tunnel-client cloudflared version",
    "provenance": "CLOUDFLARE_BUNDLED_RELEASE:2026.7.2",
}


def _fake_client(tmp_path):
    """The only externally executed dependency is tunnel-client.

    A standalone cloudflared.exe may still sit on disk; it carries no
    production execution authority and must never be required as proof.
    """
    root = tmp_path / "external-dependencies"
    path = root / "tunnel-client" / "tunnel-client.exe"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"not executed")
    return path


def _dependencies(client):
    import hashlib
    return [
        {"name": "tunnel-client", "locator": str(client.resolve()),
         "sha256": hashlib.sha256(client.read_bytes()).hexdigest(),
         "version": "fixture", "provenance":
             "OPENAI_TUNNEL_CLIENT_RELEASE:fixture"},
    ]


def _unused_standalone_cloudflared(tmp_path):
    """A perfectly matching standalone file that nothing ever executes."""
    import hashlib
    path = tmp_path / "external-dependencies" / "cloudflared" / "cloudflared.exe"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"unused standalone cloudflared")
    return {"name": "cloudflared", "locator": str(path),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "version": "2026.7.2", "provenance": "CLOUDFLARE_RELEASE:2026.7.2"}


def _dependency_cli(client):
    return [json.dumps(item, ensure_ascii=True, sort_keys=True,
                       separators=(",", ":"))
            for item in _dependencies(client)]


def _bundled_cli():
    return json.dumps(_BUNDLED, ensure_ascii=True, sort_keys=True,
                      separators=(",", ":"))


def _fake_child_identity(pid, *, executable, parent_pid):
    return {"pid": int(pid), "creation_time": 133000000000000000 + int(pid),
            "executable": str(executable), "parent_pid": int(parent_pid),
            "owner_sid": "S-1-5-21-0-0-0-500"}


def _fake_observe_spawned_child(pid, *, dependencies):
    """Synthetic-but-shaped child observation; the real observer has its own test."""
    client = Path(next(item["locator"] for item in dependencies
                       if item["name"] == "tunnel-client"))
    return _fake_child_identity(pid, executable=client, parent_pid=os.getpid())


def _generation_args(client):
    return {
        "external_dependencies": _dependencies(client),
        "external_dependency_root": str(client.parents[1]),
        "expected_generation": "1" * 64,
        "selected_runtime_root": str(WORKSPACE),
        "carrier_manifest_sha256": "2" * 64,
        "bundled_cloudflared": dict(_BUNDLED),
    }


def _main_generation_args(client, monkeypatch):
    # main() reads the real synthetic record and checks its runtime/manifest.
    # Only the new OS path/cache qualification is modeled in these Job/log tests.
    from console_runtime import installation, windows_installation
    control = client.parents[2] / "control"
    control.mkdir()
    data = control.parent / "data"
    runtime = data / "console" / "run"
    selection = {"layout": "legacy", "artifact": {
        "archive_sha256": "a" * 64, "manifest_sha256": "2" * 64},
        "roots": {"install_root": str(WORKSPACE),
                  "resource_root": str(WORKSPACE), "data_root": str(data),
                  "runtime_root": str(runtime), "config_root": str(runtime)}}
    record = {"version": installation.VERSION, "owner_sid": "synthetic-owner",
              "current": selection, "pending": None, "release_floor": 1}
    (control / installation.RECORD).write_text(
        json.dumps(record), encoding="utf-8")
    cache_calls = []

    @contextmanager
    def synthetic_path_guard(path):
        assert Path(path) == control
        yield [(str(control), 0, 0)]

    def synthetic_cache_context(*, control_root):
        assert Path(control_root) == control
        cache_calls.append(control)
        return {"qualification": "SYNTHETIC_OS_ONLY"}

    monkeypatch.setattr(windows_installation, "path_guard", synthetic_path_guard)
    monkeypatch.setattr(windows_installation, "ensure_cache_context",
                        synthetic_cache_context)
    result = [
        "--selected-runtime-root", str(WORKSPACE),
        "--control-root", str(control),
        "--expected-generation", "1" * 64,
        "--carrier-manifest-sha256", "2" * 64,
        "--bundled-cloudflared", _bundled_cli(),
        "--external-dependency-root", str(client.parents[1]),
    ]
    for item in _dependency_cli(client):
        result.extend(["--external-dependency", item])
    return result, cache_calls


def _runtime_key_file(tmp_path, monkeypatch):
    path = tmp_path / "openai-tunnel-runtime.key"
    path.write_text(SECRET, encoding="utf-8")
    monkeypatch.setattr(tunnel_resident, "DEFAULT_RUNTIME_KEY_FILE", path)
    return path


def _capture_run(monkeypatch, returncode=0):
    captured = {"events": []}

    class FakeProcess:
        pid = 4242

        def __init__(self):
            self.returncode = None

        def wait(self, timeout=None):
            captured.setdefault("wait_timeouts", []).append(timeout)
            self.returncode = returncode
            return returncode

        def poll(self):
            return self.returncode

        def terminate(self):
            captured["terminated"] = True

        def kill(self):
            captured["killed"] = True

    def fake_run(command, **kwargs):
        captured["events"].append("run")
        captured["command"] = list(command)
        captured["kwargs"] = dict(kwargs)
        # The carrier clears its private dictionary after the child returns;
        # retain a copy of the child-visible environment for the assertion.
        captured["child_env"] = dict(kwargs["env"])
        return SimpleNamespace(returncode=returncode)

    def fake_popen(command, **kwargs):
        captured["events"].append("spawn")
        captured["command"] = list(command)
        captured["kwargs"] = dict(kwargs)
        captured["child_env"] = dict(kwargs["env"])
        process = FakeProcess()
        captured["process"] = process
        return process

    def fake_bind():
        captured["events"].append("bind")

    monkeypatch.setattr(tunnel_resident.subprocess, "run", fake_run)
    monkeypatch.setattr(tunnel_resident.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        tunnel_resident, "_bind_current_process_to_kill_on_close_job",
        fake_bind)
    return captured


def _live_dependency_pair(tmp_path):
    """Two real, live process incarnations whose images carry accepted names.

    Native system executables are copied to the accepted dependency file names
    so the OS-observed image path is exactly the contract locator.  Both are
    long-lived and are direct children of this process.
    """
    import shutil as _shutil
    import time as _time
    source = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "ping.exe"
    if not source.is_file():
        pytest.exit("LIVE_DEPENDENCY_SOURCE_UNAVAILABLE", returncode=2)
    deps = tmp_path / "external-dependencies"
    client = deps / "tunnel-client" / "tunnel-client.exe"
    cloudflared = deps / "cloudflared" / "cloudflared.exe"
    client.parent.mkdir(parents=True, exist_ok=True)
    cloudflared.parent.mkdir(parents=True, exist_ok=True)
    _shutil.copyfile(source, client)
    _shutil.copyfile(source, cloudflared)
    keep_alive = ["-n", "60", "127.0.0.1"]
    client_process = subprocess.Popen(
        [str(client), *keep_alive], stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    cloudflared_process = subprocess.Popen(
        [str(cloudflared), *keep_alive], stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = _time.monotonic() + 30
    client_identity = None
    while client_identity is None and _time.monotonic() < deadline:
        client_identity = tunnel_resident._observe_child_identity(
            client_process.pid, expected_executable=client,
            expected_parent_pid=os.getpid())
        if client_identity is None:
            _time.sleep(0.05)
    if client_identity is None:
        client_process.kill()
        cloudflared_process.kill()
        pytest.exit("LIVE_CHILD_OBSERVATION_UNAVAILABLE", returncode=2)
    return (client, cloudflared, client_process, cloudflared_process,
            client_identity)


def _stop(process):
    try:
        process.kill()
        process.wait(timeout=10)
    except Exception:  # noqa: BLE001 - teardown must not mask the assertion
        pass


def test_runtime_attestation_round_trip_binds_real_child_incarnations(
        tmp_path, monkeypatch):
    """Writer observes the OS; reader re-observes it. Neither trusts the file."""
    from console_runtime import installation
    client, _cloudflared, client_process, cloudflared_process, client_identity = \
        _live_dependency_pair(tmp_path)
    try:
        # Only tunnel-client is an executed dependency; Cloudflared is bundled
        # inside it and is carried as the reviewed identity.
        dependencies = [
            {"name": "tunnel-client", "locator": str(client),
             "sha256": "a" * 64, "version": "1", "provenance":
                 "OPENAI_TUNNEL_CLIENT_RELEASE:1"},
        ]
        bundled = dict(_BUNDLED)
        run_dir = tmp_path / "run"
        restart = {
            "generation_id": "1" * 64,
            "external_dependency_contract_sha256":
                tunnel_resident.external_dependency_contract_sha256(dependencies),
            "external_dependency_root": str(client.parents[1]),
            "runtime_attestation_locator": str(
                run_dir / installation.TUNNEL_RUNTIME_ATTESTATION),
            "tunnel_dependencies": dependencies,
            "bundled_cloudflared": bundled,
        }
        row = tunnel_resident._write_runtime_attestation(
            run_dir, generation_id="1" * 64, dependencies=dependencies,
            dependency_root=str(client.parents[1]),
            client_identity=client_identity,
            bundled_cloudflared=bundled)
        assert row["version"] == "EMH_TUNNEL_RUNTIME_ATTESTATION_V3"
        assert row["child_pid"] == client_process.pid
        assert row["bundled_cloudflared"] == bundled

        # The reader must observe the wrapper in the task instance list.
        assert installation.tunnel_runtime_attestation_matches(
            restart, [{"engine_pid": os.getpid()}],
            manifest_sha256=None, runtime_root=None) is True

        # A drifted bundled Cloudflared identity is never accepted.
        tampered_bundled = json.loads(json.dumps(row))
        tampered_bundled["bundled_cloudflared"]["version"] = "2026.9.9"
        tampered_bundled["bundled_cloudflared"]["provenance"] = \
            "CLOUDFLARE_BUNDLED_RELEASE:2026.9.9"
        (run_dir / installation.TUNNEL_RUNTIME_ATTESTATION).write_text(
            json.dumps(tampered_bundled), encoding="utf-8")
        assert installation.tunnel_runtime_attestation_matches(
            restart, [{"engine_pid": os.getpid()}],
            manifest_sha256=None, runtime_root=None) is False

        # A contract whose bundled identity differs from the attestation is not
        # admitted either, even when both are individually well-formed.
        other_contract = dict(restart, bundled_cloudflared=dict(
            bundled,
            version="2026.9.9",
            provenance="CLOUDFLARE_BUNDLED_RELEASE:2026.9.9"))
        (run_dir / installation.TUNNEL_RUNTIME_ATTESTATION).write_text(
            json.dumps(row), encoding="utf-8")
        assert installation.tunnel_runtime_attestation_matches(
            other_contract, [{"engine_pid": os.getpid()}],
            manifest_sha256=None, runtime_root=None) is False

        # A stale child incarnation cannot be re-observed.
        stale = json.loads(json.dumps(row))
        stale["child_identity"]["creation_time"] += 1
        (run_dir / installation.TUNNEL_RUNTIME_ATTESTATION).write_text(
            json.dumps(stale), encoding="utf-8")
        assert installation.tunnel_runtime_attestation_matches(
            restart, [{"engine_pid": os.getpid()}],
            manifest_sha256=None, runtime_root=None) is False

        # A wrapper that published itself as the child is never accepted.
        self_child = json.loads(json.dumps(row))
        self_child["child_identity"] = dict(
            self_child["child_identity"], pid=os.getpid())
        self_child["child_pid"] = os.getpid()
        (run_dir / installation.TUNNEL_RUNTIME_ATTESTATION).write_text(
            json.dumps(self_child), encoding="utf-8")
        assert installation.tunnel_runtime_attestation_matches(
            restart, [{"engine_pid": os.getpid()}],
            manifest_sha256=None, runtime_root=None) is False

        # A dead child (pid reuse aside) cannot be re-observed.
        dead = json.loads(json.dumps(row))
        dead["child_identity"] = dict(dead["child_identity"], pid=0x7FFFFFF0)
        dead["child_pid"] = 0x7FFFFFF0
        (run_dir / installation.TUNNEL_RUNTIME_ATTESTATION).write_text(
            json.dumps(dead), encoding="utf-8")
        assert installation.tunnel_runtime_attestation_matches(
            restart, [{"engine_pid": os.getpid()}],
            manifest_sha256=None, runtime_root=None) is False
    finally:
        _stop(client_process)
        _stop(cloudflared_process)


def test_carrier_byte_divergence_denies_before_any_spawn(
        tmp_path, monkeypatch):
    """The reviewer counterexample: correct metadata over drifted runtime bytes."""
    from console_runtime import generation_convergence as convergence
    client = _fake_client(tmp_path)
    runtime_key = _runtime_key_file(tmp_path, monkeypatch)
    run_dir = tmp_path / "run"
    captured = _capture_run(monkeypatch)
    seen = {}

    def refused(runtime_root, manifest_sha256):
        seen["runtime_root"] = str(runtime_root)
        seen["manifest_sha256"] = manifest_sha256
        raise convergence.GenerationConvergenceError(
            "TUNNEL_CARRIER_MEMBER_DIGEST_MISMATCH")

    monkeypatch.setattr(tunnel_resident, "_require_carrier_members", refused)

    with pytest.raises(RuntimeError, match="TUNNEL_CARRIER_MEMBER_DIGEST_MISMATCH"):
        tunnel_resident.run_tunnel(
            client, "local-http", runtime_key, run_dir,
            **_generation_args(client))

    assert seen["manifest_sha256"] == "2" * 64
    assert captured["events"] == []          # no bind, no spawn, no wait
    assert not (run_dir / tunnel_resident.RUNTIME_ATTESTATION_FILE).exists()
    assert not (run_dir / tunnel_resident.LOG_FILE).exists()


@pytest.mark.parametrize("attack", ["bundled-identity-drift",
                                    "bundled-identity-unobserved"])
def test_bundled_cloudflared_drift_denies_before_any_spawn(
        tmp_path, monkeypatch, attack):
    """The executed implementation must report the reviewed bundled identity."""
    from console_runtime import generation_convergence as convergence
    client = _fake_client(tmp_path)
    # A perfectly matching standalone cloudflared.exe is present and is never
    # consulted: it must not be able to rescue admission.
    unused = _unused_standalone_cloudflared(tmp_path)
    assert Path(unused["locator"]).is_file()
    runtime_key = _runtime_key_file(tmp_path, monkeypatch)
    run_dir = tmp_path / "run"
    captured = _capture_run(monkeypatch)

    if attack == "bundled-identity-drift":
        monkeypatch.setattr(
            convergence, "observe_bundled_cloudflared",
            lambda executable: dict(_BUNDLED, version="2026.9.9",
                                    provenance="CLOUDFLARE_BUNDLED_RELEASE:2026.9.9"))
        expected = "TUNNEL_BUNDLED_CLOUDFLARED_IDENTITY_MISMATCH"
    else:
        monkeypatch.setattr(convergence, "observe_bundled_cloudflared",
                            lambda executable: None)
        expected = "TUNNEL_BUNDLED_CLOUDFLARED_UNOBSERVED"

    with pytest.raises(RuntimeError, match=expected):
        tunnel_resident.run_tunnel(
            client, "local-http", runtime_key, run_dir,
            **_generation_args(client))

    assert captured["events"] == []          # no bind, no spawn, no wait
    assert not (run_dir / tunnel_resident.RUNTIME_ATTESTATION_FILE).exists()
    assert not (run_dir / tunnel_resident.LOG_FILE).exists()


def test_standalone_cloudflared_row_is_refused_by_the_wrapper(tmp_path,
                                                              monkeypatch):
    """An executed-dependency list that still claims a cloudflared row is denied."""
    client = _fake_client(tmp_path)
    runtime_key = _runtime_key_file(tmp_path, monkeypatch)
    captured = _capture_run(monkeypatch)
    arguments = _generation_args(client)
    arguments["external_dependencies"] = [
        *arguments["external_dependencies"],
        _unused_standalone_cloudflared(tmp_path)]

    with pytest.raises(RuntimeError, match="TUNNEL_DEPENDENCY_CONTRACT_INVALID"):
        tunnel_resident.run_tunnel(
            client, "local-http", runtime_key, tmp_path / "run", **arguments)

    assert captured["events"] == []


def _here_string(script, variable):
    marker = '$%s = @"' % variable
    return script.split(marker, 1)[1].split('"@', 1)[0].strip()


def _task_values(xml_text):
    root = ElementTree.fromstring(xml_text)
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    value = lambda path: root.find(path, ns).text
    return {
        "command": value(".//t:Exec/t:Command"),
        "arguments": value(".//t:Exec/t:Arguments"),
        "working_directory": value(".//t:Exec/t:WorkingDirectory"),
        "hidden": value(".//t:Settings/t:Hidden"),
        "network": value(".//t:Settings/t:RunOnlyIfNetworkAvailable"),
        "restart_interval": value(".//t:RestartOnFailure/t:Interval"),
        "restart_count": value(".//t:RestartOnFailure/t:Count"),
        "multiple_instances": value(".//t:Settings/t:MultipleInstancesPolicy"),
        "principal_user": value(".//t:Principals/t:Principal/t:UserId"),
    }


def test_profile_run_injects_credential_only_into_child_environment(
        tmp_path, monkeypatch):
    client = _fake_client(tmp_path)
    runtime_key = _runtime_key_file(tmp_path, monkeypatch)
    run_dir = tmp_path / "run"
    monkeypatch.setenv("CONTROL_PLANE_API_KEY", "inherited-placeholder")
    calls = []
    monkeypatch.setattr(tunnel_resident, "read_generic_credential",
                        lambda target: calls.append(target) or ACTOR_SECRET)
    captured = _capture_run(monkeypatch)

    code = tunnel_resident.run_tunnel(
        client, "local-http", runtime_key, run_dir,
        **_generation_args(client))

    assert code == 0
    assert calls == ["EMH/WEB_CHATGPT"]
    assert captured["command"][:10] == [
        str(client.resolve()), "run", "--profile", "local-http",
        "--control-plane.api-key", "file:" + str(runtime_key.resolve()),
        "--mcp.extra-headers",
        "Authorization: env:EMH_WEB_CHATGPT_BEARER",
        "--mcp.discovery-extra-headers",
        "Authorization: env:EMH_WEB_CHATGPT_BEARER",
    ]
    assert len(captured["command"][10:]) == 24
    assert "x-emh-runtime-manifest-sha256: " + "2" * 64 in captured["command"]
    assert SECRET not in repr(captured["command"])
    assert ACTOR_SECRET not in repr(captured["command"])
    assert "CONTROL_PLANE_API_KEY" not in captured["child_env"]
    assert "OPENAI_API_KEY" not in captured["child_env"]
    assert captured["child_env"]["EMH_WEB_CHATGPT_BEARER"] \
        == "Bearer " + ACTOR_SECRET
    # The carrier never mutates its own process environment.
    assert os.environ["CONTROL_PLANE_API_KEY"] == "inherited-placeholder"
    assert "EMH_WEB_CHATGPT_BEARER" not in os.environ
    kwargs = captured["kwargs"]
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"] is subprocess.DEVNULL
    assert kwargs["stderr"] is subprocess.DEVNULL
    assert kwargs.get("shell") in (None, False)
    assert kwargs["creationflags"] == getattr(
        subprocess, "CREATE_NO_WINDOW", 0)
    assert kwargs["close_fds"] is True
    assert captured["events"] == ["bind", "spawn"]
    assert captured["wait_timeouts"] == [None]

    log_text = (run_dir / tunnel_resident.LOG_FILE).read_text(encoding="utf-8")
    assert SECRET not in log_text
    assert ACTOR_SECRET not in log_text
    assert "CONTROL_PLANE_API_KEY" not in log_text
    rows = [json.loads(line) for line in log_text.splitlines()]
    assert [row["status"] for row in rows] == ["STARTING", "EXITED"]
    assert rows[-1]["returncode"] == 0


def test_dependency_guard_remains_held_through_actual_spawn_and_wait(
        tmp_path, monkeypatch):
    client = _fake_client(tmp_path)
    runtime_key = _runtime_key_file(tmp_path, monkeypatch)
    monkeypatch.setattr(tunnel_resident, "read_generic_credential",
                        lambda target: ACTOR_SECRET)
    captured = _capture_run(monkeypatch)

    @contextmanager
    def guarded(dependencies, *, dependency_root):
        captured["events"].append("dependency-lock-enter")
        try:
            yield [{**item, "status": "MATCH"} for item in dependencies]
        finally:
            captured["events"].append("dependency-lock-exit")

    monkeypatch.setattr(
        tunnel_resident, "guarded_external_dependencies", guarded)

    assert tunnel_resident.run_tunnel(
        client, "local-http", runtime_key, tmp_path / "run",
        **_generation_args(client)) == 0
    assert captured["events"] == [
        "dependency-lock-enter", "bind", "spawn", "dependency-lock-exit"]


def test_dependency_revalidation_failure_denies_before_main_spawn(
        tmp_path, monkeypatch):
    client = _fake_client(tmp_path)
    runtime_key = _runtime_key_file(tmp_path, monkeypatch)
    spawned = []

    @contextmanager
    def denied(dependencies, *, dependency_root):
        raise tunnel_resident.GenerationConvergenceError(
            "TUNNEL_DEPENDENCY_IDENTITY_MISMATCH")
        yield  # pragma: no cover

    monkeypatch.setattr(
        tunnel_resident, "guarded_external_dependencies", denied)
    monkeypatch.setattr(
        tunnel_resident.subprocess, "Popen",
        lambda *args, **kwargs: spawned.append((args, kwargs)))

    with pytest.raises(RuntimeError, match="TUNNEL_DEPENDENCY_IDENTITY_MISMATCH"):
        tunnel_resident.run_tunnel(
            client, "local-http", runtime_key, tmp_path / "run",
            **_generation_args(client))
    assert spawned == []


def test_doctor_uses_official_profile_command_and_silent_process(
        tmp_path, monkeypatch):
    client = _fake_client(tmp_path)
    runtime_key = _runtime_key_file(tmp_path, monkeypatch)
    monkeypatch.setattr(tunnel_resident, "read_generic_credential",
                        lambda target: ACTOR_SECRET)
    captured = _capture_run(monkeypatch, returncode=7)

    code = tunnel_resident.run_tunnel(
        client, "local-http", runtime_key, tmp_path / "run",
        **_generation_args(client), doctor=True)

    assert code == 7
    assert captured["command"][:11] == [
        str(client.resolve()), "doctor", "--profile", "local-http",
        "--explain", "--control-plane.api-key",
        "file:" + str(runtime_key.resolve()), "--mcp.extra-headers",
        "Authorization: env:EMH_WEB_CHATGPT_BEARER",
        "--mcp.discovery-extra-headers",
        "Authorization: env:EMH_WEB_CHATGPT_BEARER",
    ]
    assert len(captured["command"][11:]) == 24
    assert captured["kwargs"]["stdout"] is subprocess.DEVNULL
    assert captured["kwargs"]["stderr"] is subprocess.DEVNULL
    assert captured["events"] == ["run"]


def test_resident_job_uses_kill_on_close_and_binds_current_process(
        monkeypatch):
    events = []
    job_handle = 0x1234
    current_process = 0x5678

    class FakeKernel32:
        def CreateJobObjectW(self, security, name):
            events.append(("create", security, name))
            return job_handle

        def SetInformationJobObject(self, handle, info_class, info, size):
            limits = info._obj
            events.append((
                "set", handle, info_class,
                limits.BasicLimitInformation.LimitFlags, size))
            return True

        def GetCurrentProcess(self):
            events.append(("current",))
            return current_process

        def AssignProcessToJobObject(self, handle, process):
            events.append(("assign", handle, process))
            return True

        def CloseHandle(self, handle):
            events.append(("close", handle))
            return True

    monkeypatch.setattr(tunnel_resident, "_PROCESS_LIFETIME_JOB_HANDLE", None)
    monkeypatch.setattr(tunnel_resident, "_load_job_api", FakeKernel32)

    tunnel_resident._bind_current_process_to_kill_on_close_job()

    assert events == [
        ("create", None, None),
        ("set", job_handle,
         tunnel_resident._JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
         tunnel_resident._JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
         tunnel_resident.ctypes.sizeof(
             tunnel_resident._JOBOBJECT_EXTENDED_LIMIT_INFORMATION)),
        ("current",),
        ("assign", job_handle, current_process),
    ]
    assert tunnel_resident._PROCESS_LIFETIME_JOB_HANDLE == job_handle


def test_resident_job_bind_failure_closes_handle_and_spawns_nothing(
        tmp_path, monkeypatch):
    client = _fake_client(tmp_path)
    runtime_key = _runtime_key_file(tmp_path, monkeypatch)
    run_dir = tmp_path / "run"
    spawned = []
    closed = []

    class FakeKernel32:
        def CreateJobObjectW(self, security, name):
            return 0x1234

        def SetInformationJobObject(self, handle, info_class, info, size):
            return True

        def GetCurrentProcess(self):
            return 0x5678

        def AssignProcessToJobObject(self, handle, process):
            return False

        def CloseHandle(self, handle):
            closed.append(handle)
            return True

    monkeypatch.setattr(tunnel_resident, "_PROCESS_LIFETIME_JOB_HANDLE", None)
    monkeypatch.setattr(tunnel_resident, "_load_job_api", FakeKernel32)
    monkeypatch.setattr(
        tunnel_resident, "_last_windows_error",
        lambda: OSError("job bind failed " + ACTOR_SECRET))
    monkeypatch.setattr(tunnel_resident, "read_generic_credential",
                        lambda target: ACTOR_SECRET)
    monkeypatch.setattr(
        tunnel_resident.subprocess, "Popen",
        lambda *args, **kwargs: spawned.append((args, kwargs)))

    generation_args, cache_calls = _main_generation_args(client, monkeypatch)
    with pytest.raises(SystemExit) as stopped:
        tunnel_resident.main([
            "--tunnel-client", str(client),
            "--profile", "local-http",
            "--runtime-key-file", str(runtime_key),
            "--run-dir", str(run_dir),
            *generation_args,
        ])

    assert stopped.value.code == 2
    assert len(cache_calls) == 1
    assert closed == [0x1234]
    assert spawned == []
    log_text = (run_dir / tunnel_resident.LOG_FILE).read_text(encoding="utf-8")
    assert ACTOR_SECRET not in log_text
    rows = [json.loads(line) for line in log_text.splitlines()]
    assert [row["status"] for row in rows] == ["STARTING", "FAILED"]
    assert rows[-1]["error_code"] == "OSError"


def test_wrapper_shutdown_terminates_and_reaps_spawned_child(
        tmp_path, monkeypatch):
    client = _fake_client(tmp_path)
    runtime_key = _runtime_key_file(tmp_path, monkeypatch)
    events = []

    class InterruptingProcess:
        pid = 4242
        returncode = None

        def wait(self, timeout=None):
            events.append(("wait", timeout))
            if timeout is None:
                raise KeyboardInterrupt()
            self.returncode = 1
            return self.returncode

        def poll(self):
            return self.returncode

        def terminate(self):
            events.append(("terminate",))

        def kill(self):
            events.append(("kill",))

    monkeypatch.setattr(tunnel_resident, "read_generic_credential",
                        lambda target: ACTOR_SECRET)
    monkeypatch.setattr(
        tunnel_resident, "_bind_current_process_to_kill_on_close_job",
        lambda: events.append(("bind",)))
    monkeypatch.setattr(
        tunnel_resident.subprocess, "Popen",
        lambda *args, **kwargs: events.append(("spawn",)) or
        InterruptingProcess())

    with pytest.raises(KeyboardInterrupt):
        tunnel_resident.run_tunnel(
            client, "local-http", runtime_key, tmp_path / "run",
            **_generation_args(client))

    assert events == [
        ("bind",), ("spawn",), ("wait", None), ("terminate",),
        ("wait", tunnel_resident._CHILD_TERMINATION_TIMEOUT_SECONDS),
    ]


def test_child_hang_escalates_to_bounded_kill(tmp_path, monkeypatch):
    client = _fake_client(tmp_path)
    runtime_key = _runtime_key_file(tmp_path, monkeypatch)
    events = []

    class HangingProcess:
        pid = 4242
        returncode = None

        def wait(self, timeout=None):
            events.append(("wait", timeout))
            if timeout is None:
                raise RuntimeError("wrapper wait failed")
            if len([event for event in events if event[0] == "wait"]) == 2:
                raise subprocess.TimeoutExpired("tunnel-client", timeout)
            self.returncode = 1
            return self.returncode

        def poll(self):
            return self.returncode

        def terminate(self):
            events.append(("terminate",))

        def kill(self):
            events.append(("kill",))

    monkeypatch.setattr(tunnel_resident, "read_generic_credential",
                        lambda target: ACTOR_SECRET)
    monkeypatch.setattr(
        tunnel_resident, "_bind_current_process_to_kill_on_close_job",
        lambda: events.append(("bind",)))
    monkeypatch.setattr(
        tunnel_resident.subprocess, "Popen",
        lambda *args, **kwargs: events.append(("spawn",)) or HangingProcess())

    with pytest.raises(RuntimeError, match="wrapper wait failed"):
        tunnel_resident.run_tunnel(
            client, "local-http", runtime_key, tmp_path / "run",
            **_generation_args(client))

    timeout = tunnel_resident._CHILD_TERMINATION_TIMEOUT_SECONDS
    assert events == [
        ("bind",), ("spawn",), ("wait", None), ("terminate",),
        ("wait", timeout), ("kill",), ("wait", timeout),
    ]


def test_child_cleanup_failure_is_surfaced(tmp_path, monkeypatch):
    client = _fake_client(tmp_path)
    runtime_key = _runtime_key_file(tmp_path, monkeypatch)

    class CleanupFailureProcess:
        pid = 4242
        returncode = None

        def wait(self, timeout=None):
            raise RuntimeError("wrapper wait failed")

        def poll(self):
            return None

        def terminate(self):
            raise OSError("cleanup failed")

    monkeypatch.setattr(tunnel_resident, "read_generic_credential",
                        lambda target: ACTOR_SECRET)
    monkeypatch.setattr(
        tunnel_resident, "_bind_current_process_to_kill_on_close_job",
        lambda: None)
    monkeypatch.setattr(
        tunnel_resident.subprocess, "Popen",
        lambda *args, **kwargs: CleanupFailureProcess())

    with pytest.raises(OSError, match="cleanup failed"):
        tunnel_resident.run_tunnel(
            client, "local-http", runtime_key, tmp_path / "run",
            **_generation_args(client))


@pytest.mark.parametrize("profile,use_expected_file,actor_target", [
    ("../profile", True, "EMH/WEB_CHATGPT"),
    ("profile with spaces", True, "EMH/WEB_CHATGPT"),
    ("local-http", False, "EMH/WEB_CHATGPT"),
    ("local-http", True, "not-emh/actor"),
    ("local-http", True, "EMH/actor\nsecret"),
])
def test_profile_and_credential_target_are_closed_identifiers(
        tmp_path, monkeypatch, profile, use_expected_file, actor_target):
    runtime_key = _runtime_key_file(tmp_path, monkeypatch)
    selected_key = runtime_key if use_expected_file else tmp_path / "other.key"
    if not use_expected_file:
        selected_key.write_text(SECRET, encoding="utf-8")
    calls = []
    monkeypatch.setattr(tunnel_resident, "read_generic_credential",
                        lambda value: calls.append(value) or SECRET)
    with pytest.raises(RuntimeError):
        tunnel_resident.run_tunnel(
            _fake_client(tmp_path), profile, selected_key, tmp_path / "run",
            actor_credential_target=actor_target)
    assert calls == []


def test_failure_log_records_error_code_not_secret_message(tmp_path, monkeypatch):
    client = _fake_client(tmp_path)
    runtime_key = _runtime_key_file(tmp_path, monkeypatch)

    def fail_without_exposing_value(target):
        raise RuntimeError("credential failure included " + ACTOR_SECRET)

    monkeypatch.setattr(tunnel_resident, "read_generic_credential",
                        fail_without_exposing_value)
    generation_args, cache_calls = _main_generation_args(client, monkeypatch)
    with pytest.raises(SystemExit) as stopped:
        tunnel_resident.main([
            "--tunnel-client", str(client),
            "--profile", "local-http",
            "--runtime-key-file", str(runtime_key),
            "--actor-credential-target", "EMH/WEB_CHATGPT",
            "--run-dir", str(tmp_path / "run"),
            *generation_args,
        ])
    assert stopped.value.code == 2
    assert len(cache_calls) == 1
    log_text = (tmp_path / "run" / tunnel_resident.LOG_FILE).read_text(
        encoding="utf-8")
    assert ACTOR_SECRET not in log_text
    assert "credential failure" not in log_text
    row = json.loads(log_text.splitlines()[-1])
    assert row["status"] == "FAILED"
    assert row["error_code"] == "RuntimeError"


def test_credential_provisioning_is_manual_secure_store_only():
    script = SET_CREDENTIAL.read_text(encoding="utf-8")
    parameter_block = script.split("param(", 1)[1].split(")", 1)[0]
    assert "ApiKey" not in parameter_block
    assert "Token" not in parameter_block
    assert "-AsSecureString" in script
    assert "CredWrite" in script
    assert "CRED_TYPE_GENERIC" not in script  # no external credential utility
    assert "ZeroFreeGlobalAllocUnicode" in script
    assert "CredentialBlob" in script
    assert "ValidatePattern" in script
    assert "CONTROL_PLANE_API_KEY" not in script
    assert "target only" in script


def test_actor_credential_source_is_windows_credential_manager_only():
    source = (CONSOLE_DIR / "console_runtime" / "tunnel_resident.py").read_text(
        encoding="utf-8")
    reader = source.split("def read_generic_credential", 1)[1].split(
        "\ndef _log", 1)[0]
    assert 'ctypes.WinDLL("Advapi32.dll")' in reader
    assert "CredReadW" in reader
    assert "CredFree" in reader
    assert "os.environ" not in reader
    assert "os.getenv" not in reader


def test_tunnel_runtime_key_is_passed_by_file_reference_without_reading():
    source = (CONSOLE_DIR / "console_runtime" / "tunnel_resident.py").read_text(
        encoding="utf-8")
    runner = source.split("def run_tunnel", 1)[1].split(
        "\ndef main", 1)[0]
    assert '"file:" + str(runtime_key)' in runner
    assert "read_text" not in runner
    assert "read_bytes" not in runner
    assert "runtime_key.open(" not in runner
    assert "open(runtime_key" not in runner
    assert 'environment.pop("CONTROL_PLANE_API_KEY", None)' in runner
    assert 'environment.pop("OPENAI_API_KEY", None)' in runner


def test_scheduled_tasks_are_direct_pythonw_hidden_and_loopback_only():
    script = INSTALL.read_text(encoding="utf-8")
    gateway_xml = _here_string(script, "GatewayXml")
    tunnel_xml = _here_string(script, "TunnelXml")
    gateway = _task_values(gateway_xml)
    tunnel = _task_values(tunnel_xml)

    for xml_text, task in ((gateway_xml, gateway), (tunnel_xml, tunnel)):
        assert task["command"] == "$RuntimePythonwXml"
        assert task["hidden"] == "true"
        assert task["principal_user"] == "$UserXml"
        assert task["restart_interval"] == "PT1M"
        assert task["restart_count"] == "3"
        assert task["multiple_instances"] == "IgnoreNew"
        for forbidden in ("powershell.exe", "pwsh.exe", "cmd.exe",
                          "python.exe"):
            assert forbidden not in xml_text.lower()

    assert gateway["arguments"] == "$GatewayArgsXml"
    assert "-m {0}{1} --host 127.0.0.1" in script
    assert "pyvenv.cfg" in script
    assert 'Join-Path $RuntimeHome "pythonw.exe"' in script
    assert 'Join-Path $RuntimePythonRoot "Lib\\site-packages"' in script
    assert "--runtime-site-packages" in script
    assert "Selected pythonw.exe cannot load MCP dependencies" in script
    assert gateway["network"] == "false"
    assert "console_runtime\\tunnel_resident.py" in script
    assert tunnel["arguments"] == "$TunnelArgsXml"
    assert "--runtime-key-file" in script
    assert "--credential-target" not in script
    assert "--actor-credential-target" in script
    assert tunnel["network"] == "true"
    assert "--host" not in tunnel["arguments"]
    assert "0.0.0.0" not in script
    assert "CONTROL_PLANE_API_KEY" not in script
    assert 'inbound_firewall_required = $false' in script
    assert "ValidatePattern" in script
    assert "tunnel-client must be a file" in script


def test_gateway_only_does_not_touch_tunnel_runtime_key():
    script = INSTALL.read_text(encoding="utf-8")
    gateway_only_branch = script.split("if ($RegisterTunnel) {", 1)[1]
    before_branch = script.split("if ($RegisterTunnel) {", 1)[0]
    assert "$RuntimeKeyItem = Get-Item" not in before_branch
    assert "$RuntimeKeyItem = Get-Item" in gateway_only_branch
    assert "RuntimeKeyFile must reuse the existing tunnel runtime key file" in gateway_only_branch


def test_task_state_and_arguments_never_contain_runtime_key():
    script = INSTALL.read_text(encoding="utf-8")
    state_block = script.split("$State = [ordered]@{", 1)[1].split(
        "} | ConvertTo-Json", 1)[0]
    lowered = state_block.lower()
    assert "api_key" not in lowered
    assert "runtime_key" not in lowered
    assert "token" not in lowered
    assert "secret" not in lowered
    assert "credential_target" in lowered  # identifier, never its value
    assert "actor_credential_target" in lowered
    assert "tunnel_runtime_carrier" in lowered
    assert "runtime_key_file" not in lowered
    assert "$Secret" not in script
    assert SECRET not in script


def test_uninstall_is_exact_and_preserves_credential_and_canonical():
    script = UNINSTALL.read_text(encoding="utf-8")
    task_literals = set(re.findall(r"EMH-MCP-[A-Za-z0-9-]+", script))
    assert task_literals == {"EMH-MCP-Gateway", "EMH-MCP-Tunnel"}
    assert "/End" in script and "/Delete" in script
    assert '@("mcp-gateway.pid", "mcp-resident.json")' in script
    assert '@("task-mcp-gateway.xml", "task-mcp-tunnel.xml")' in script
    assert "ReparsePoint" in script
    assert "unexpected content" in script
    assert "-Recurse" not in script
    assert "CredDelete" not in script
    assert "canonical-main" not in script
    assert "events.jsonl" not in script
    assert "checkpoint_head" not in script


def test_powershell_scripts_parse_without_ast_errors():
    powershell = shutil.which("pwsh.exe") or shutil.which("powershell.exe")
    if not powershell:
        pytest.skip("PowerShell parser is unavailable")
    for path in POWERSHELL_SCRIPTS:
        quoted = str(path).replace("'", "''")
        command = (
            "$tokens=$null;$errors=$null;"
            "[System.Management.Automation.Language.Parser]::ParseFile("
            "'%s',[ref]$tokens,[ref]$errors)|Out-Null;"
            "if($errors.Count){$errors|ForEach-Object{$_.Message};exit 1}"
            % quoted)
        result = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-Command", command],
            text=True, capture_output=True, timeout=15)
        assert result.returncode == 0, "%s: %s" % (path, result.stdout + result.stderr)


def test_mcp_runtime_dependencies_are_exactly_pinned():
    requirements = {}
    for line in REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        package, version = line.split("==", 1)
        requirements[package] = version
    assert requirements == {
        "mcp": "1.26.0",
        "fastapi": "0.133.1",
        "uvicorn": "0.41.0",
        "pydantic": "2.13.4",
        "httpx": "0.28.1",
        "jsonschema": "4.26.0",
        "referencing": "0.37.0",
    }


def test_gateway_pythonw_runtime_does_not_require_console_log_handles():
    source = (CONSOLE_DIR / "console_runtime" / "mcp_server.py").read_text(
        encoding="utf-8")
    run_call = source.split("uvicorn.run(app", 1)[1].split(")", 1)[0]
    assert "log_config=None" in run_call
    assert "access_log=False" in run_call


def _powershell_string_array(script, variable):
    match = re.search(
        rf"\${re.escape(variable)}\s*=\s*@\((.*?)\)", script, re.DOTALL)
    assert match is not None
    return set(re.findall(r'"([A-Za-z0-9-]+)"', match.group(1)))


def test_installer_retires_only_exact_legacy_tunnel_tasks():
    script = INSTALL.read_text(encoding="utf-8")
    legacy = _powershell_string_array(script, "LegacyTunnelTaskNames")

    assert legacy == {"EMH-Tunnel-Watchdog", "EMH-Tunnel-Autostart"}
    assert legacy.isdisjoint({"EMH-MCP-Gateway", "EMH-MCP-Tunnel"})
    retirement = script.split("$LegacyTunnelTaskNames =", 1)[1].split(
        'schtasks.exe /Create /XML $GatewayXmlPath', 1)[0]
    assert "schtasks.exe /Query /TN $LegacyTaskName" in retirement
    assert "schtasks.exe /End /TN $LegacyTaskName" in retirement
    assert "schtasks.exe /Delete /TN $LegacyTaskName /F" in retirement
    create_targets = set(re.findall(
        r'schtasks\.exe /Create .*? /TN "([A-Za-z0-9-]+)"', script))
    assert create_targets == {"EMH-MCP-Gateway", "EMH-MCP-Tunnel"}
    assert "runtimes status emh --json" in retirement
    assert "must be retired before formal registration" in retirement
    assert "emh_tunnel_ensure.py" not in script
    assert "runtimes connect" not in script


def test_uninstaller_covers_formal_and_legacy_tasks_by_exact_name():
    script = UNINSTALL.read_text(encoding="utf-8")
    formal = _powershell_string_array(script, "FormalMcpTaskNames")
    legacy = _powershell_string_array(script, "LegacyTunnelTaskNames")

    assert formal == {"EMH-MCP-Gateway", "EMH-MCP-Tunnel"}
    assert legacy == {"EMH-Tunnel-Watchdog", "EMH-Tunnel-Autostart"}
    assert formal.isdisjoint(legacy)
    assert 'foreach ($TaskName in @($LegacyTunnelTaskNames + $FormalMcpTaskNames))' in script
    assert '"EMH-*"' not in script
    assert '"*Tunnel*"' not in script
