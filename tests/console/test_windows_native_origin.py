"""Native DLL relocation proof; no process, Task, credential or service mutation."""
from contextlib import ExitStack, nullcontext
import hashlib
import json
from pathlib import Path

import pytest
from console_runtime import windows_installation as w


@pytest.fixture
def declared_copy(tmp_path, monkeypatch):
    root = tmp_path / "runtime"
    expected = root / "Lib/site-packages/pywin32_system32/pywintypes311.dll"
    expected.parent.mkdir(parents=True)
    payload = b"fixed verified wheel member"
    expected.write_bytes(payload)
    native = root / expected.name
    native.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    manifest = {
        "runtime_manifest_version": "EMH_PRIVATE_RUNTIME_MATERIALIZED_V1",
        "files": [{"path": name, "sha256": digest, "size": len(payload),
                   "mode_class": "EXECUTABLE"} for name in
                  ("python.exe", "pythonw.exe", "console/emh.py",
                   "console/console_runtime/gateway_lifecycle.py",
                   "Lib/site-packages/pywin32_system32/pywintypes311.dll",
                   "pywintypes311.dll")],
        "dependencies": [{"normalized_name": "pywin32", "version": "312",
                          "artifact_filename": "pywin32-312-cp311-cp311-win_amd64.whl",
                          "sha256": "a" * 64}],
        "dependency_member_provenance": [{
            "dependency": "pywin32", "materialization": "RELOCATE_EXACT_BYTES",
            "source_member": "pywin32_system32/pywintypes311.dll",
            "source_member_sha256": digest,
            "materialized_member": "pywintypes311.dll",
            "materialized_member_sha256": digest,
            "wheel_filename": "pywin32-312-cp311-cp311-win_amd64.whl",
            "wheel_sha256": "a" * 64}],
    }
    monkeypatch.setattr(w.sys, "executable", str(root / "python.exe"))
    # These tests isolate content/provenance, while packaged native qualification
    # separately exercises the real dependency handles and OS path guards.
    monkeypatch.setattr(w, "dependency_file_guard", lambda path: nullcontext())
    return root, native, expected, manifest


def allowed(fixture):
    root, native, expected, manifest = fixture
    (root / "runtime-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with ExitStack() as guards:
        return w._manifested_native_relocation(native, expected, guards)


def test_exact_declared_relocation_is_accepted(declared_copy):
    assert allowed(declared_copy)


@pytest.mark.parametrize("attack", [
    "changed_bytes", "self_asserted_new_hash", "undeclared_file",
    "missing_provenance", "duplicate_provenance", "wrong_source",
    "wrong_wheel", "wrong_materialization", "foreign_same_bytes",
    "missing_source_file", "malformed_manifest",
])
def test_relocation_does_not_admit_other_code_or_unproven_paths(declared_copy, attack):
    root, native, expected, manifest = declared_copy
    if attack == "changed_bytes":
        native.write_bytes(b"other code")
    elif attack == "self_asserted_new_hash":
        native.write_bytes(b"other code")
        digest = hashlib.sha256(native.read_bytes()).hexdigest()
        manifest["files"][-1].update(sha256=digest, size=native.stat().st_size)
        manifest["dependency_member_provenance"][0]["materialized_member_sha256"] = digest
    elif attack == "undeclared_file":
        manifest["files"].pop()
    elif attack == "missing_provenance":
        manifest["dependency_member_provenance"] = []
    elif attack == "duplicate_provenance":
        manifest["dependency_member_provenance"] *= 2
    elif attack == "wrong_source":
        manifest["dependency_member_provenance"][0]["source_member"] = "other.dll"
    elif attack == "wrong_wheel":
        manifest["dependency_member_provenance"][0]["wheel_sha256"] = "b" * 64
    elif attack == "wrong_materialization":
        manifest["dependency_member_provenance"][0]["materialization"] = "EXACT_BYTES"
    elif attack == "foreign_same_bytes":
        other = root / "foreign"
        other.mkdir()
        alternate = other / native.name
        alternate.write_bytes(native.read_bytes())
        declared_copy = (root, alternate, expected, manifest)
    elif attack == "missing_source_file":
        manifest["files"] = [v for v in manifest["files"]
                             if not v["path"].startswith("Lib/")]
    elif attack == "malformed_manifest":
        manifest["runtime_manifest_version"] = "UNRECOGNIZED"
    assert not allowed(declared_copy)

