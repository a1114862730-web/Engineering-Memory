"""Carrier loader and selected legacy identity are separate trust decisions."""
import hashlib
import json
import os
from contextlib import nullcontext
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "console"))
from console_runtime import artifact_verification as artifacts  # noqa: E402
from console_runtime import selected_artifact_recovery as recovery  # noqa: E402
from console_runtime import windows_installation as windows  # noqa: E402


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows identity contract")


def _artifact_directory(tmp_path, *, application_identity):
    root = tmp_path / "artifact"
    members = {
        "python.exe": b"private interpreter",
        "pythonw.exe": b"private windowed interpreter",
        "console/emh.py": b"management entry",
        "console/console_runtime/gateway_lifecycle.py": b"gateway member",
    }
    rows = []
    for name, raw in members.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        rows.append({"path": name, "size": len(raw),
                     "sha256": hashlib.sha256(raw).hexdigest()})
    manifest = {
        "runtime_manifest_version": "EMH_PRIVATE_RUNTIME_MATERIALIZED_V1",
        "source": {"repository": "Engineering-Memory", "commit": "1" * 40,
                   "tree": "2" * 40},
        "files": rows,
    }
    if application_identity:
        app = [row for row in rows if row["path"] == "console/emh.py"]
        manifest["application_paths"] = ["console/emh.py"]
        manifest["application_identity"] = artifacts.application_identity(app)
    raw = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    (root / "runtime-manifest.json").write_bytes(raw)
    return root, hashlib.sha256(raw).hexdigest()


def test_selected_legacy_identity_eligible_but_carrier_requires_strict(tmp_path, monkeypatch):
    root, manifest_sha = _artifact_directory(tmp_path, application_identity=False)
    extra = root / "console" / "__pycache__" / "emh.cpython-311.pyc"
    extra.parent.mkdir(parents=True)
    extra.write_bytes(b"unlisted bytecode")
    monkeypatch.setattr(windows, "assert_acl", lambda *_a, **_kw: None)
    monkeypatch.setattr(windows, "path_guard", lambda *_a, **_kw: nullcontext())
    installation = type("Installation", (), {"root": tmp_path})()
    record = {"version": "EMH_INSTALLATION_SELECTION_V1",
              "current": {"roots": {"install_root": str(root)},
                          "artifact": {"archive_sha256": "a" * 64,
                                       "manifest_sha256": manifest_sha}}}
    monkeypatch.setattr(recovery, "selected_root", lambda *_a: root)
    observed = recovery.scan_selected(installation, record)
    assert observed["application_identity_status"] == "LEGACY_APPLICATION_IDENTITY_NOT_PRESENT"
    assert observed["selected"]["listed_count"] == 4
    assert [row["path"] for row in observed["extra_set"]["entries"]] == [
        "console/__pycache__/emh.cpython-311.pyc"]
    with pytest.raises(artifacts.ArtifactVerificationError,
                       match="ARTIFACT_CLOSURE_MISMATCH"):
        artifacts.verify_directory(root, manifest_sha256=manifest_sha,
                                   require_application_identity=True)
    extra.unlink()
    with pytest.raises(recovery.RecoveryContractError,
                       match="RECOVERY_UNPLANNED_DIRECTORY"):
        recovery.scan_selected(installation, record)
    after = recovery.scan_selected(
        installation, record, allowed_empty_directories={"console/__pycache__"})
    assert after["extra_set"]["entries"] == []
    assert after["selected"] == observed["selected"]
    with pytest.raises(artifacts.ArtifactVerificationError,
                       match="APPLICATION_IDENTITY_REQUIRED"):
        artifacts.verify_directory(root, manifest_sha256=manifest_sha,
                                   require_application_identity=True)
    assert artifacts.verify_directory(root, manifest_sha256=manifest_sha,
                                      require_application_identity=False)


def test_application_identity_carrier_passes_strict_official_verifier(tmp_path, monkeypatch):
    root, manifest_sha = _artifact_directory(tmp_path, application_identity=True)
    monkeypatch.setattr(windows, "assert_acl", lambda *_a, **_kw: None)
    verified = artifacts.verify_directory(root, manifest_sha256=manifest_sha,
                                          require_application_identity=True)
    assert "application_identity" in verified


def test_selected_manifest_member_change_refuses_plan(tmp_path, monkeypatch):
    root, manifest_sha = _artifact_directory(tmp_path, application_identity=False)
    (root / "console" / "emh.py").write_bytes(b"different member bytes")
    monkeypatch.setattr(windows, "assert_acl", lambda *_a, **_kw: None)
    monkeypatch.setattr(windows, "path_guard", lambda *_a, **_kw: nullcontext())
    monkeypatch.setattr(recovery, "selected_root", lambda *_a: root)
    record = {"version": "EMH_INSTALLATION_SELECTION_V1",
              "current": {"artifact": {"archive_sha256": "a" * 64,
                                       "manifest_sha256": manifest_sha}}}
    with pytest.raises(recovery.RecoveryContractError,
                       match="ARTIFACT_MEMBER_CHANGED"):
        recovery.scan_selected(type("Installation", (), {"root": tmp_path})(), record)


def test_exact_builder_private_pth_and_modified_import_line(tmp_path):
    root = tmp_path / "carrier"
    (root / "Lib" / "site-packages").mkdir(parents=True)
    (root / "python311.zip").write_bytes(b"stdlib")
    path = root / "python311._pth"
    exact = b"python311.zip\n.\nLib\nLib\\site-packages\nconsole\nimport site\n"
    path.write_bytes(exact)
    listed = {"python311._pth": {"size": len(exact),
                                  "sha256": hashlib.sha256(exact).hexdigest()}}
    recovery._builder_pth(root, listed)
    path.write_bytes(exact + b"import os\n")
    with pytest.raises(recovery.RecoveryContractError,
                       match="RECOVERY_PRIVATE_LOADER_INVALID"):
        recovery._builder_pth(root, listed)
    path.write_bytes(exact)
    (root / "Lib" / "site-packages" / "malicious.pth").write_text("import os\n")
    with pytest.raises(recovery.RecoveryContractError,
                       match="RECOVERY_PRIVATE_LOADER_HOOK_REJECTED"):
        recovery._builder_pth(root, listed)
