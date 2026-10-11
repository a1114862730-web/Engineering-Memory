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
    monkeypatch.setattr(h, "host_observations", lambda *_: {"fixture": "host observations"})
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


def test_compatibility_helper_uses_full_native_trust_not_name_only():
    a = m.Admission(Path(sys.executable).parent)
    try:
        row, _ = a._pin(a.system / "apphelp.dll")
        assert row["purpose"] == "windows_host_compatibility"
        assert row["machine"] == "AMD64" and len(row["signer_certificate_sha256"]) == 64
        assert row["final_path"] == w.path_key(a.system / "apphelp.dll")
        assert not {"shimeng.dll", "aclayers.dll", "acgenral.dll", "psapi.dll"} & set(m.DEPENDENCIES)
    finally:
        a.stack.close()


def test_all_refusals_reported_in_one_census(monkeypatch, tmp_path):
    monkeypatch.setattr(m.artifacts, "verify_directory", lambda *_a, **_k: {"files": []})
    paths = [tmp_path / "bad-app.dll", tmp_path.parent / "bad-system.dll"]
    monkeypatch.setattr(m, "loaded_images", lambda: paths)
    a = m.Admission(tmp_path)
    with pytest.raises(m.AdmissionError) as caught:
        with a:
            pytest.fail("failed census admitted")
    report = caught.value.management_admission
    assert report["census_complete"] and report["refused_count"] == 2
    assert {x["name"] for x in report["images"]} == {x.name for x in paths}
    assert all(x["status"] == "REFUSE" for x in report["images"])
    assert not report["reusable_authority"]


def test_signature_failure_does_not_hide_later_unknown_image(monkeypatch, tmp_path):
    a = m.Admission(tmp_path)
    monkeypatch.setattr(m.artifacts, "verify_directory", lambda *_a, **_k: {"files": []})
    monkeypatch.setattr(m, "loaded_images", lambda: [a.system / "apphelp.dll", a.system / "unknown.dll"])
    monkeypatch.setattr(a.trust, "verify", lambda *_: m.fail("MANAGEMENT_SIGNATURE_REJECTED"))
    with pytest.raises(m.AdmissionError) as caught:
        with a:
            pytest.fail("signature failure admitted")
    codes = {r["reason_code"] for r in caught.value.management_admission["images"]}
    assert codes == {"MANAGEMENT_SIGNATURE_REJECTED", "MANAGEMENT_SYSTEM_IMAGE_NOT_ADMITTED"}


@pytest.mark.parametrize("folder", ["user", "development", "cwd"])
def test_compatibility_helper_signed_copy_outside_system_refused(tmp_path, folder):
    a = m.Admission(tmp_path)
    path = tmp_path / folder / "apphelp.dll"
    path.parent.mkdir()
    shutil.copyfile(a.system / "apphelp.dll", path)
    try:
        with pytest.raises(w.WindowsInstallationError, match="SYSTEM_IMAGE_NOT_ADMITTED"):
            a._pin(path)
    finally:
        a.stack.close()


def test_later_identity_drift_refuses_after_previous_pass(monkeypatch, tmp_path):
    monkeypatch.setattr(m.artifacts, "verify_directory", lambda *_a, **_k: {"files": []})
    a = m.Admission(tmp_path)
    monkeypatch.setattr(m, "loaded_images", lambda: [a.system / "apphelp.dll"])
    with a:
        assert a.check()["status"] == "PASS"
        actual = m._identity
        monkeypatch.setattr(m, "_identity", lambda handle: {**actual(handle), "file_index": -1})
        with pytest.raises(m.AdmissionError, match="IDENTITY_CHANGED"):
            a.check()


def test_diagnostic_exception_chain_does_not_disclose_messages():
    try:
        try:
            raise ValueError("credential-like-private-value")
        except ValueError as cause:
            raise RuntimeError("private absolute caller path") from cause
    except RuntimeError as exc:
        chain = m.exception_chain(exc)
    assert [r["type"] for r in chain] == ["RuntimeError", "ValueError"]
    assert "private" not in json.dumps(chain)


def test_defender_is_dedicated_and_never_a_generic_system_dll(monkeypatch, tmp_path):
    from console_runtime import management_defender_origin as defender
    a = m.Admission(tmp_path)
    assert 'mpoav.dll' not in m.DEPENDENCIES
    observed = []
    def reject(stack, path):
        observed.append(path)
        m.fail('REGISTERED_DEFENDER_SOURCE_REQUIRED')
    monkeypatch.setattr(defender, 'Origin', reject)
    try:
        with pytest.raises(w.WindowsInstallationError, match='REGISTERED_DEFENDER_SOURCE_REQUIRED'):
            a._pin(a.system / 'MpOav.dll')
        assert observed == [a.system / 'MpOav.dll']
    finally:
        a.stack.close()


@pytest.mark.parametrize('fault', ['source', 'mapping'])
def test_cached_defender_object_rechecks_authority_and_mapping(monkeypatch, tmp_path, fault):
    a = m.Admission(tmp_path)
    path = tmp_path.parent / 'MpOav.dll'
    identity = {'final_path': w.path_key(path), 'volume': 1, 'file_index': 2, 'size': 3}
    class Origin:
        def check(self):
            if fault == 'source': m.fail('DEFENDER_SOURCE_CHANGED')
    class Mapping:
        def check(self, raw):
            if fault == 'mapping': m.fail('DEFENDER_MAPPED_CODE_MISMATCH')
    a.defender = (w.path_key(path), Origin(), Mapping(), b'file')
    a.verified[w.path_key(path)] = (identity, object())
    monkeypatch.setattr(m, '_identity', lambda _: identity)
    monkeypatch.setattr(m, 'loaded_images', lambda: [path])
    monkeypatch.setattr(m.artifacts, 'verify_directory', lambda *_a, **_k: {'files': []})
    with pytest.raises(m.AdmissionError, match='DEFENDER_'):
        with a:
            pytest.fail('cached object became permanent authority')


def test_absent_defender_never_resolves_registry_or_loads_provider(monkeypatch, tmp_path):
    from console_runtime import management_defender_origin as defender
    monkeypatch.setattr(defender, 'source_snapshot', lambda *_: pytest.fail('absent provider consulted'))
    monkeypatch.setattr(m, 'loaded_images', lambda: [])
    monkeypatch.setattr(m.artifacts, 'verify_directory', lambda *_a, **_k: {'files': []})
    with m.Admission(tmp_path) as admission:
        assert admission.defender is None


def test_preflight_never_enters_writer_and_run_rechecks(handoff_world, monkeypatch, tmp_path):
    world, card = handoff_world
    manager, store, *_ = world
    monkeypatch.setattr(h, "host_observations", lambda *_: {"fixture": "OS"})
    monkeypatch.setattr(m.Admission, "check", lambda *_: {"status": "PASS", "images": []})
    path = tmp_path / "preflight.json"; path.write_text(json.dumps(card))
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    before = (manager.root / "selection.json").read_bytes(), store.read_bytes()
    calls = []
    monkeypatch.setattr(h, "execute", lambda *_: calls.append("WRITER") or {"status": "TEST_SENTINEL"})
    result = h.child_action(manager, path, digest, preflight=True)
    assert result["status"] == "HANDOFF_PREFLIGHT_PASS"
    assert calls == [] and result["fence_performed"] is False
    assert before == ((manager.root / "selection.json").read_bytes(), store.read_bytes())
    monkeypatch.setattr(m.Admission, "check", lambda *_: m.fail("NEW_UNKNOWN_IMAGE"))
    with pytest.raises(w.WindowsInstallationError, match="NEW_UNKNOWN_IMAGE") as caught:
        h.child_action(manager, path, digest)
    assert calls == [] and caught.value.management_diagnostics["fence_execution_entered"] is False
    assert before == ((manager.root / "selection.json").read_bytes(), store.read_bytes())


def test_preflight_refuses_concurrent_state_change(handoff_world, monkeypatch, tmp_path):
    world, card = handoff_world; manager, *_ = world
    monkeypatch.setattr(h, "host_observations", lambda *_: {})
    monkeypatch.setattr(m.Admission, "check", lambda *_: {"status": "PASS"})
    samples = iter([{"control_sha256": "a"}, {"control_sha256": "b"}, {"control_sha256": "b"}])
    monkeypatch.setattr(h, "observation_snapshot", lambda *_: next(samples))
    monkeypatch.setattr(h, "execute", lambda *_: pytest.fail("preflight invoked writer"))
    p = tmp_path / "card.json"; p.write_text(json.dumps(card))
    with pytest.raises(Exception, match="PREFLIGHT_STATE_CHANGED"):
        h.child_action(manager, p, hashlib.sha256(p.read_bytes()).hexdigest(), preflight=True)
