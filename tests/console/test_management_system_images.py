"""Native Windows trust positives and isolated fault injection at admission."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "console"))
from console_runtime import management_system_images as m
from console_runtime import windows_installation as w
from console_runtime import rollout_handoff as h
from test_no_effect_rollout_handoff import handoff_world  # shared real control/store fixture
from test_rollout_finalization import world

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows x64 image trust")


def test_real_windows_image_and_catalog_trust():
    a = m.Admission(Path(sys.executable).parent)
    try:
        row, handle = a._pin(a.system / "ntdll.dll")
        assert row["machine"] == "AMD64" and row["size"] > 0
        assert len(row["signer_certificate_sha256"]) == 64
        catalog = a.trust.verify_catalog(a.system / "ntdll.dll", handle)
        assert catalog["method"] == "WINTRUST_CATALOG_SHA256"
    finally:
        a.stack.close()


@pytest.mark.parametrize("folder", ["user", "development", "cwd"])
def test_same_signed_bytes_wrong_location_refused(tmp_path, folder):
    a = m.Admission(Path(sys.executable).parent)
    path = tmp_path / folder / "ntdll.dll"
    path.parent.mkdir()
    shutil.copyfile(a.system / "ntdll.dll", path)
    assert hashlib.sha256(path.read_bytes()).digest() == hashlib.sha256((a.system / "ntdll.dll").read_bytes()).digest()
    try:
        with pytest.raises(w.WindowsInstallationError, match="SYSTEM_IMAGE_NOT_ADMITTED"):
            a._pin(path)
    finally:
        a.stack.close()


def test_caller_environment_cannot_supply_system_root_or_allowlist(monkeypatch, tmp_path):
    actual = m.system_directory()
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    monkeypatch.setenv("EMH_SYSTEM_IMAGE_ALLOWLIST", "attacker.dll")
    assert m.system_directory() == actual
    assert "attacker.dll" not in m.DEPENDENCIES


@pytest.mark.parametrize("fault", ["architecture", "signature", "physical_alias", "identity_unknown"])
def test_faults_refuse_without_windows_mutation(monkeypatch, fault):
    a = m.Admission(Path(sys.executable).parent)
    if fault == "architecture":
        monkeypatch.setattr(m, "pe_machine", lambda _: 0x14c)
    elif fault == "signature":
        monkeypatch.setattr(a.trust, "verify", lambda *_: m.fail("MANAGEMENT_SIGNATURE_REJECTED"))
    elif fault == "physical_alias":
        original = m._identity
        monkeypatch.setattr(m, "_identity", lambda handle: {**original(handle), "final_path": "c:\\wrong\\ntdll.dll"})
    else:
        monkeypatch.setattr(m, "_identity", lambda *_: m.fail("MANAGEMENT_IMAGE_IDENTITY_UNKNOWN"))
    try:
        with pytest.raises(w.WindowsInstallationError):
            a._pin(a.system / "ntdll.dll")
    finally:
        a.stack.close()


def test_signed_but_unlisted_component_is_not_business_admission():
    a = m.Admission(Path(sys.executable).parent)
    try:
        with pytest.raises(w.WindowsInstallationError, match="SYSTEM_IMAGE_NOT_ADMITTED"):
            a._pin(a.system / "notepad.exe")
    finally:
        a.stack.close()


def test_actual_tampered_signed_image_fails_native_trust(tmp_path):
    path = tmp_path / "ntdll.dll"
    raw = bytearray((m.system_directory() / "ntdll.dll").read_bytes())
    raw[4096] ^= 1
    path.write_bytes(raw)
    import win32file
    handle = win32file.CreateFile(str(path), 0x80000000, 1, None, 3, 0, None)
    try:
        with pytest.raises(w.WindowsInstallationError, match="SIGNATURE_"):
            m.WindowsTrust().verify(path, handle)
    finally:
        handle.Close()


def test_request_cannot_choose_wider_profile(handoff_world):
    _, card = handoff_world
    card["management_images"] = True
    with pytest.raises(Exception, match="HANDOFF_CARD_INVALID"):
        h.validate_card(card)


@pytest.mark.parametrize("fault", ["wrong_origin", "signature", "unknown", "late_module"])
def test_image_failure_precedes_fence(handoff_world, monkeypatch, tmp_path, fault):
    world, card = handoff_world
    manager, store, *_ = world
    raw_before = (manager.root / "selection.json").read_bytes()
    store_before = store.read_bytes()
    path = tmp_path / "card.json"
    path.write_text(json.dumps(card))
    monkeypatch.setattr(h, "qualify", lambda *_a, **_k: {})  # isolate image gate, not its positive proof
    monkeypatch.setattr(m.Admission, "check", lambda *_: m.fail("MANAGEMENT_" + fault.upper()))
    with pytest.raises(w.WindowsInstallationError, match="MANAGEMENT_"):
        h.child_action(manager, path, hashlib.sha256(path.read_bytes()).hexdigest())
    assert (manager.root / "selection.json").read_bytes() == raw_before
    assert store.read_bytes() == store_before
    assert "rollout_handoff" not in manager.read()
    assert manager.read()["pending"]["stage"] == "first_write_admission_open"


def test_new_unlisted_module_is_rechecked(monkeypatch, tmp_path):
    a = m.Admission(tmp_path, "a" * 64)
    monkeypatch.setattr(m.artifacts, "verify_directory", lambda *_a, **_k: {"files": []})
    monkeypatch.setattr(m, "loaded_images", lambda: ())
    with a:
        assert a.check()["profile"] == m.VERSION
        monkeypatch.setattr(m, "loaded_images", lambda: (tmp_path / "unlisted.dll",))
        with pytest.raises(w.WindowsInstallationError, match="UNLISTED_APPLICATION_IMAGE"):
            a.check()


def test_unknown_census_refused(monkeypatch, tmp_path):
    a = m.Admission(tmp_path, "a" * 64)
    monkeypatch.setattr(m.artifacts, "verify_directory", lambda *_a, **_k: {"files": []})
    monkeypatch.setattr(m, "loaded_images", lambda: m.fail("MANAGEMENT_IMAGE_CENSUS_UNKNOWN"))
    with pytest.raises(w.WindowsInstallationError, match="CENSUS_UNKNOWN"):
        with a:
            pytest.fail("unknown census entered")


def test_windows_module_casing_matches_verified_manifest(monkeypatch, tmp_path):
    monkeypatch.setattr(m.artifacts, "verify_directory", lambda *_a, **_k:
                        {"files": [{"path": "python3.dll"}]})
    monkeypatch.setattr(m, "loaded_images", lambda: (tmp_path / "python3.DLL",))
    with m.Admission(tmp_path, "a" * 64) as admission:
        assert admission.check()["profile"] == m.VERSION


def test_unproven_dependencies_are_not_enrolled():
    assert not {"msvcp140.dll", "normaliz.dll", "wintypes.dll"} & set(m.DEPENDENCIES)
