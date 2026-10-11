"""Real coordinator/writer boundaries with explicitly modeled OS qualifications."""
import copy
import json
import math
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from test_installation_consistency import coordinator, plant
from console_runtime import installation as install
from console_runtime import windows_installation as windows

WAIT_BEFORE = install._wait_before


class Clock:
    def __init__(self):
        self.now = 0.0
    def monotonic(self):
        return self.now
    def sleep(self, seconds):
        self.now += seconds


def test_parent_wait_physically_releases_lock_and_revokes_capability(coordinator, monkeypatch):
    manager, backend, kwargs = coordinator
    manager.select(**kwargs)
    original_start = backend.start
    events = []
    def start(*args):
        assert install._owned_control_lock(manager.root) is not None
        original_start(*args)
        events.append("start-locked")
    def wait(predicate, deadline):
        assert install._owned_control_lock(manager.root) is None
        with manager.locked():
            events.append("child-can-lock")
        return predicate()
    monkeypatch.setattr(backend, "start", start)
    monkeypatch.setattr(install, "_wait_before", wait)
    assert manager.resume()["status"] == "RUNNING"
    assert events == ["start-locked", "child-can-lock"]
    assert manager.read()["pending"] is None


@pytest.mark.parametrize("change", ["raw", "operation", "target", "floor", "migration"])
def test_final_lock_rejects_wait_window_drift_without_write(coordinator, monkeypatch, change):
    manager, backend, kwargs = coordinator
    manager.select(**kwargs)
    changed = []
    def wait(predicate, deadline):
        path = manager.root / install.RECORD
        record = manager.read()
        if change == "raw":
            body = path.read_bytes() + b" "
        else:
            if change == "operation": record["pending"]["id"] = "e" * 32
            if change == "target": record["pending"]["target"]["selection_id"] = "e" * 32
            if change == "floor": record["release_floor"] += 1
            if change == "migration": record["migration"] = {"unapproved": True}
            body = json.dumps(record).encode("utf-8")
        path.write_bytes(body)  # explicitly hostile synthetic external mutation
        changed.append(body)
        return True
    monkeypatch.setattr(install, "_wait_before", wait)
    with pytest.raises(install.InstallationError, match="CONTROL_DIGEST_CONFLICT"):
        manager.resume()
    assert (manager.root / install.RECORD).read_bytes() == changed[0]


def test_final_task_drift_not_committed(coordinator, monkeypatch):
    manager, backend, kwargs = coordinator
    manager.select(**kwargs)
    def wait(predicate, deadline):
        backend.row["identity"] = "e" * 64
        return True
    monkeypatch.setattr(install, "_wait_before", wait)
    with pytest.raises(install.InstallationError, match="TARGET_NOT_VERIFIED"):
        manager.resume()
    record = manager.read()
    assert record["pending"]["stage"] == "selected"
    assert record["release_floor"] == 0


def test_preparation_enable_late_does_not_start(coordinator, monkeypatch):
    manager, backend, kwargs = coordinator
    manager.select(**kwargs)
    clock = Clock()
    monkeypatch.setattr(install, "time", clock)
    enable = backend.enable
    def late_enable(*args):
        enable(*args)
        clock.now = 31
    monkeypatch.setattr(backend, "enable", late_enable)
    with pytest.raises(install.InstallationError, match="PREPARATION_MUTATION_AFTER_DEADLINE"):
        manager.resume()
    assert backend.starts == 0
    assert backend.row["enabled"] is True
    assert manager.read()["pending"]["stage"] == "selected"


def test_preparation_validation_late_cannot_write_or_start(coordinator, monkeypatch):
    manager, backend, kwargs = coordinator
    manager.select(**kwargs)
    before = (manager.root / install.RECORD).read_bytes()
    clock = Clock()
    monkeypatch.setattr(install, "time", clock)
    validation = install.validate_control_record_structure
    def late_validation(value):
        validation(value)
        clock.now = 31
    monkeypatch.setattr(install, "validate_control_record_structure", late_validation)
    with pytest.raises(install.InstallationError, match="DEADLINE"):
        manager.resume()
    assert backend.starts == 0
    assert (manager.root / install.RECORD).read_bytes() == before


def test_final_observation_late_cannot_clear_pending(coordinator, monkeypatch):
    manager, backend, kwargs = coordinator
    manager.select(**kwargs)
    clock = Clock()
    monkeypatch.setattr(install, "time", clock)
    def wait(predicate, deadline):
        clock.now = 10
        return True
    observe = manager.observe
    def late_observe(selection):
        result = observe(selection)
        if clock.now >= 10: clock.now = 16
        return result
    monkeypatch.setattr(install, "_wait_before", wait)
    monkeypatch.setattr(manager, "observe", late_observe)
    with pytest.raises(install.InstallationError, match="CONTROL_WRITE_DEADLINE_EXCEEDED"):
        manager.resume()
    assert manager.read()["pending"]["stage"] == "selected"
    assert manager.read()["release_floor"] == 0


@pytest.mark.parametrize("when", ["before", "after"])
def test_final_save_distinguishes_no_write_and_committed_late(coordinator, monkeypatch, when):
    manager, backend, kwargs = coordinator
    manager.select(**kwargs)
    clock = Clock()
    monkeypatch.setattr(install, "time", clock)
    monkeypatch.setattr(install, "_wait_before", lambda predicate, deadline: True)
    atomic = install.atomic_record
    validation = install.validate_control_record_structure
    if when == "before":
        def late_validation(value):
            validation(value)
            if value.get("pending") is None: clock.now = 6
        monkeypatch.setattr(install, "validate_control_record_structure", late_validation)
    else:
        def late_atomic(path, value, **kwargs):
            result = atomic(path, value, **kwargs)
            if value.get("pending") is None: clock.now = 6
            return result
        monkeypatch.setattr(install, "atomic_record", late_atomic)
    reason = "CONTROL_WRITE_DEADLINE_EXCEEDED" if when == "before" else "COMMITTED_AFTER_DEADLINE"
    with pytest.raises(install.InstallationError, match=reason) as failure:
        manager.resume()
    actual = manager.read()
    if when == "before":
        assert actual["pending"]["stage"] == "selected"
        assert actual["release_floor"] == 0
    else:
        assert actual["pending"] is None and actual["release_floor"] == 1
        assert failure.value.durable_effect["control_sha256"] == install.artifacts.digest_file(manager.root / install.RECORD)


@pytest.mark.parametrize("value", [-1, math.inf, math.nan, "30"])
def test_resume_bad_timeout_before_mutation(coordinator, value):
    manager, backend, kwargs = coordinator
    manager.select(**kwargs)
    before = (manager.root / install.RECORD).read_bytes()
    with pytest.raises(install.InstallationError, match="RESUME_TIMEOUT_INVALID"):
        manager.resume(timeout=value)
    assert (manager.root / install.RECORD).read_bytes() == before
    assert backend.starts == 0


def test_absolute_wait_rejects_late_success_and_has_no_extra_final_probe(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(install, "time", clock)
    calls = []
    def late_success():
        calls.append(clock.now)
        clock.now = 2
        return True
    assert WAIT_BEFORE(late_success, 1) is False
    assert calls == [0]
    assert WAIT_BEFORE(late_success, 1) is False
    assert calls == [0]


def test_cache_explicit_realm_conflict_without_import_or_new_files(monkeypatch, tmp_path):
    monkeypatch.setattr(windows, "_CACHE_CONTEXT", {"realm": ("management", "trusted-profile"),
        "slot": "trusted-own-slot"})
    with pytest.raises(windows.WindowsInstallationError, match="COM_CACHE_REALM_CONFLICT"):
        windows.ensure_cache_context(control_root=tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_cache_unbound_preimport_refused_before_source_or_cache_effect(monkeypatch, tmp_path):
    monkeypatch.setattr(windows, "_CACHE_CONTEXT", None)
    monkeypatch.setitem(sys.modules, "win32com", SimpleNamespace())
    def forbidden(): raise AssertionError("qualification must not execute")
    monkeypatch.setattr(windows, "_qualified_com_carrier", forbidden)
    with pytest.raises(windows.WindowsInstallationError, match="COM_CLIENT_PREIMPORT_CONFLICT"):
        windows.ensure_cache_context(control_root=tmp_path)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("name", ["win32com.gen_py", "win32com.client",
                                  "win32com.client.gencache", "win32com.gen_py.foreign"])
def test_cache_bootstrap_rejects_nested_code_before_loader_effect(monkeypatch, name):
    import importlib.machinery
    events = []

    class ForeignLoader:
        def create_module(self, spec):
            return None
        def exec_module(self, module):
            events.append("foreign-code")

    class ForeignFinder:
        def find_spec(self, fullname, path=None, target=None):
            if fullname != name:
                return None
            events.append("spec:" + fullname)
            return importlib.machinery.ModuleSpec(fullname, ForeignLoader())

    finder = ForeignFinder()
    monkeypatch.setattr(sys, "meta_path", [finder, *sys.meta_path])
    before = tuple(sys.meta_path)
    with pytest.raises(windows.WindowsInstallationError) as exc:
        with windows._com_bootstrap_imports() as guard:
            guard.find_spec(name, ["trusted-root"])
    assert not isinstance(exc.value, ImportError)
    assert exc.value.code == ("COM_EXTERNAL_GEN_PY_REJECTED" if name == "win32com.gen_py"
                              else "COM_CLIENT_PREIMPORT_CONFLICT")
    assert "foreign-code" not in events
    assert tuple(sys.meta_path) == before
    assert events == (["spec:" + name] if name == "win32com.gen_py" else [])


@pytest.mark.parametrize("fails", [False, True])
def test_cache_bootstrap_guard_cleanup_on_success_and_failure(monkeypatch, fails):
    class AbsentFinder:
        def find_spec(self, fullname, path=None, target=None):
            return None
    finder = AbsentFinder()
    monkeypatch.setattr(sys, "meta_path", [finder, *sys.meta_path])
    before = tuple(sys.meta_path)
    def run():
        with windows._com_bootstrap_imports() as guard:
            assert sys.meta_path[0] is guard
            assert guard.find_spec("unrelated.namespace") is None
            with pytest.raises(ModuleNotFoundError):
                guard.find_spec("win32com.gen_py", ["trusted-root"])
            if fails:
                raise RuntimeError("injected root failure")
    if fails:
        with pytest.raises(RuntimeError, match="injected root failure"):
            run()
    else:
        run()
    assert tuple(sys.meta_path) == before


def test_cache_bootstrap_finder_importerror_cannot_be_swallowed(monkeypatch):
    class BrokenFinder:
        def find_spec(self, fullname, path=None, target=None):
            if fullname == "win32com.gen_py":
                raise ImportError("injected finder failure")
            return None
    finder = BrokenFinder()
    monkeypatch.setattr(sys, "meta_path", [finder, *sys.meta_path])
    before = tuple(sys.meta_path)
    with pytest.raises(windows.WindowsInstallationError, match="COM_SOURCE_IMPORT_CONFLICT"):
        with windows._com_bootstrap_imports() as guard:
            guard.find_spec("win32com.gen_py", ["trusted-root"])
    assert tuple(sys.meta_path) == before
