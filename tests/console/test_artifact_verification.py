import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import uuid
import zipfile

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "console"))
from console_runtime import artifact_verification as artifact
from console_runtime import windows_installation as windows


@pytest.fixture
def tiny_artifact(tmp_path):
    files = {"python.exe": b"synthetic", "pythonw.exe": b"synthetic",
             "console/emh.py": b"synthetic", "console/console_runtime/gateway_lifecycle.py": b"synthetic"}
    manifest = {"runtime_manifest_version": "EMH_PRIVATE_RUNTIME_MATERIALIZED_V1",
                "files": [{"path": name, "size": len(raw), "sha256": artifact.digest_bytes(raw)}
                          for name, raw in sorted(files.items())]}
    raw = json.dumps(manifest, sort_keys=True).encode()
    archive = tmp_path / "artifact.zip"
    with zipfile.ZipFile(archive, "w") as handle:
        for name, content in files.items():
            handle.writestr(name, content)
        handle.writestr("runtime-manifest.json", raw)
    return archive, artifact.digest_file(archive), artifact.digest_bytes(raw)


@pytest.mark.parametrize("path", ["../escape", "CON.py", "x:stream", "/abs", "x\\y", "x./y", "x//y"])
def test_archive_paths_fail_closed(path):
    with pytest.raises(artifact.ArtifactVerificationError):
        artifact.member_name(path)


def test_external_anchor_not_self_report(tiny_artifact):
    archive, _, _ = tiny_artifact
    with zipfile.ZipFile(archive) as handle:
        raw = handle.read("runtime-manifest.json")
    with pytest.raises(artifact.ArtifactVerificationError, match="EXTERNAL_MANIFEST"):
        artifact.parse_manifest(raw, "0" * 64)


@pytest.mark.skipif(os.name != "nt", reason="real Windows ACL and path handles")
def test_protected_materialization_and_launch_revalidation(tiny_artifact):
    archive, digest, manifest_digest = tiny_artifact
    root = Path.home() / (".emh-r6-disposable-" + uuid.uuid4().hex)
    windows.protect_new_directory(root)
    try:
        target = artifact.materialize(archive, archive_sha256=digest,
            manifest_sha256=manifest_digest, destination_parent=root)
        with windows.path_guard(target):
            artifact.verify_directory(target, manifest_sha256=manifest_digest)
        # A same-user test can alter bytes; the next invocation must reject it,
        # although resistance to an already compromised same user is not claimed.
        (target / "pythonw.exe").write_bytes(b"tampered")
        with windows.path_guard(target), pytest.raises(artifact.ArtifactVerificationError, match="MEMBER_CHANGED"):
            artifact.verify_directory(target, manifest_sha256=manifest_digest)
    finally:
        assert root.parent == Path.home() and root.name.startswith(".emh-r6-disposable-")
        windows.assert_regular(root)
        shutil.rmtree(root)


@pytest.mark.skipif(os.name != "nt", reason="real Windows ACL")
def test_broad_modify_acl_rejected(tmp_path):
    import win32security as security
    path = tmp_path / "acl-fixture"
    path.mkdir()
    descriptor = security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;%s)(A;OICI;0x1301bf;;;AU)" % windows.current_sid(), 1)
    security.SetNamedSecurityInfo(str(path), security.SE_FILE_OBJECT,
        security.DACL_SECURITY_INFORMATION | security.PROTECTED_DACL_SECURITY_INFORMATION,
        None, None, descriptor.GetSecurityDescriptorDacl(), None)
    with pytest.raises(windows.WindowsInstallationError, match="CROSS_USER_WRITABLE"):
        windows.assert_acl(path)


@pytest.mark.skipif(os.name != "nt", reason="real Windows replacement and reparse guards")
def test_ancestor_replacement_and_reparse_are_rejected():
    root = Path.home() / (".emh-r6-disposable-" + uuid.uuid4().hex)
    windows.protect_new_directory(root)
    parent, leaf, link = root / "parent", root / "parent" / "leaf", root / "link"
    try:
        windows.protect_new_directory(parent)
        windows.protect_new_directory(leaf)
        with windows.path_guard(leaf):
            with pytest.raises(OSError):
                os.rename(parent, root / "replacement")
        os.symlink(parent, link, target_is_directory=True)
        with pytest.raises(windows.WindowsInstallationError, match="REPARSE"):
            with windows.path_guard(link):
                pass
    finally:
        assert root.parent == Path.home() and root.name.startswith(".emh-r6-disposable-")
        if link.is_symlink():
            link.unlink()
        windows.assert_regular(root)
        shutil.rmtree(root)
