import copy
import hashlib
import json
from pathlib import Path
import stat
import subprocess
import zipfile

import pytest

from scripts import phase2_build_private_runtime as builder
from scripts import phase2_probe_private_runtime as probe


REPOSITORY = Path(__file__).resolve().parents[2]
COMMIT = "a" * 40
TREE = "b" * 40


def _manifest():
    return json.loads((REPOSITORY / builder.MANIFEST_PATH).read_text(encoding="utf-8"))


def _zip_info(name, executable=False):
    info = zipfile.ZipInfo(name, builder.FIXED_ZIP_TIME)
    info.create_system = 3
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = (stat.S_IFREG | (0o755 if executable else 0o644)) << 16
    return info


def _artifact_fixture(tmp_path, *, extra=None):
    payload = {"python.exe": b"private-python"}
    files = [{"path": "python.exe", "sha256": hashlib.sha256(
        payload["python.exe"]).hexdigest(), "size": len(payload["python.exe"]),
        "mode_class": "EXECUTABLE"}]
    runtime_manifest = {
        "runtime_manifest_version": "EMH_PRIVATE_RUNTIME_MATERIALIZED_V1",
        "source": {"repository": "Engineering-Memory", "commit": COMMIT, "tree": TREE},
        "files": files,
    }
    runtime_bytes = builder._json_bytes(runtime_manifest)
    artifact = tmp_path / builder.ARTIFACT_NAME
    with zipfile.ZipFile(artifact, "w") as archive:
        archive.writestr(_zip_info("python.exe", True), payload["python.exe"])
        archive.writestr(_zip_info(builder.RUNTIME_MANIFEST_NAME), runtime_bytes)
        if extra:
            archive.writestr(_zip_info(extra), b"unexpected")
    archive_hash = builder.sha256_file(artifact)
    descriptor_body = {
        "artifact_contract": "EMH_PRIVATE_RUNTIME_ARTIFACT_V1",
        "artifact_identity": "sha256:" + archive_hash,
        "source_commit": COMMIT, "source_tree": TREE,
        "runtime_manifest_sha256": hashlib.sha256(runtime_bytes).hexdigest(),
        "artifact_sha256": archive_hash, "artifact_size": artifact.stat().st_size,
        "logical_manifest_identity": "sha256:" + hashlib.sha256(runtime_bytes).hexdigest(),
        "limitations": [],
    }
    descriptor = tmp_path / builder.DESCRIPTOR_NAME
    descriptor.write_bytes(builder._json_bytes(descriptor_body))
    return artifact, descriptor


def test_manifest_is_exact_windows_cp311_binary_input_contract():
    manifest = _manifest()
    builder._validate_manifest(manifest)
    assert manifest["profile"] == "WINDOWS_X64_CP311_PRIVATE_RUNTIME"
    assert manifest["python"]["version"] == "3.11.9"
    assert manifest["python"]["sha256"] == (
        "009d6bf7e3b2ddca3d784fa09f90fe54336d5b60f0e0f305c37f400bf83cfd3b")
    assert len(manifest["application_files"]) == 77
    assert len(manifest["dependencies"]) == 33
    assert all(item["artifact_filename"].endswith(".whl")
               for item in manifest["dependencies"])


def test_product_source_has_no_baked_quant_project_mapping_or_default():
    projects = (REPOSITORY / "console/console_runtime/projects.py").read_text("utf-8")
    contracts = (REPOSITORY / "console/console_runtime/contracts.py").read_text("utf-8")
    assert "D:\\\\quant-research-workbench" not in projects
    assert "DEFAULT_PROJECT_ID" not in contracts
    assert "PROJECT_DIR_MAP = {}" in projects


def test_builder_has_no_recursive_source_or_host_site_packages_copy():
    source = (REPOSITORY / "scripts/phase2_build_private_runtime.py").read_text("utf-8")
    assert "copytree(" not in source
    assert "--no-index" in source
    assert "--no-deps" in source
    assert "--no-compile" in source
    assert "GIT_BLOB_AT_SOURCE_COMMIT" in source


def test_artifact_writer_uses_existing_canonical_session_open_contract():
    assert "session.open()" in probe.WRITER_CODE
    assert "session.open(read_only=" not in probe.WRITER_CODE


def test_duplicate_manifest_path_fails_closed():
    manifest = _manifest()
    manifest["schemas"].append(copy.deepcopy(manifest["schemas"][0]))
    with pytest.raises(builder.DistributionBuildError, match="duplicate manifest path"):
        builder._validate_manifest(manifest)


def test_wrong_platform_input_fails_closed():
    manifest = _manifest()
    manifest["python"]["abi"] = "cp312"
    with pytest.raises(builder.DistributionBuildError, match="wrong platform input"):
        builder._validate_manifest(manifest)


def test_non_wheel_dependency_fails_closed():
    manifest = _manifest()
    manifest["dependencies"][0]["artifact_filename"] = "dependency.tar.gz"
    with pytest.raises(builder.DistributionBuildError,
                       match="invalid dependency artifact identity"):
        builder._validate_manifest(manifest)


def test_dependency_hash_mismatch_fails_closed(tmp_path):
    manifest = {"python": {"archive_filename": "python.zip", "sha256": "0" * 64},
                "dependencies": []}
    (tmp_path / "python.zip").write_bytes(b"tampered")
    with pytest.raises(builder.DistributionBuildError,
                       match="CPython input SHA-256 mismatch"):
        builder._verify_inputs(manifest, tmp_path)


def test_unexpected_input_artifact_fails_closed(tmp_path):
    python = tmp_path / "python.zip"; python.write_bytes(b"python")
    manifest = {"python": {"archive_filename": python.name,
                            "sha256": builder.sha256_file(python)},
                "dependencies": []}
    (tmp_path / "host-site-packages.zip").write_bytes(b"forbidden")
    with pytest.raises(builder.DistributionBuildError,
                       match="unexpected dependency input artifact"):
        builder._verify_inputs(manifest, tmp_path)


def test_archive_traversal_member_fails_closed(tmp_path):
    path = tmp_path / "traversal.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("../escape.txt", b"escape")
    with zipfile.ZipFile(path) as archive:
        with pytest.raises(builder.DistributionBuildError, match="unsafe archive member"):
            builder._archive_members(archive)


def test_duplicate_normalized_archive_member_fails_closed(tmp_path):
    path = tmp_path / "duplicate.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("Lib/Proof.py", b"one")
        archive.writestr("lib/proof.py", b"two")
    with zipfile.ZipFile(path) as archive:
        with pytest.raises(builder.DistributionBuildError,
                           match="duplicate normalized member"):
            builder._archive_members(archive)


@pytest.mark.parametrize("relative", [
    "canonical-main/events.jsonl", "console/run/project-registry.json",
    "readmodel/generated-v0.1/readmodel.json", "tests/test_hidden.py",
    "docs/secret.md", "node_modules/package.json", "tools/helper.py",
])
def test_state_and_development_members_are_forbidden(relative):
    manifest = _manifest()
    assert builder._forbidden_artifact_path(relative, manifest)


def test_executable_pth_fails_closed(tmp_path):
    site = tmp_path / "site-packages"; site.mkdir()
    (site / "hostile.pth").write_text("import hostile_bootstrap\n", encoding="utf-8")
    with pytest.raises(builder.DistributionBuildError, match="executable .pth"):
        builder._validate_installed_metadata(site)


def test_absolute_pth_fails_closed(tmp_path):
    site = tmp_path / "site-packages"; site.mkdir()
    (site / "hostile.pth").write_text("C:\\host\\source\n", encoding="utf-8")
    with pytest.raises(builder.DistributionBuildError, match="absolute .pth"):
        builder._validate_installed_metadata(site)


def test_egg_link_fails_closed(tmp_path):
    site = tmp_path / "site-packages"; site.mkdir()
    (site / "editable.egg-link").write_text("source\n", encoding="utf-8")
    with pytest.raises(builder.DistributionBuildError, match="editable install"):
        builder._validate_installed_metadata(site)


def test_editable_direct_url_fails_closed(tmp_path):
    site = tmp_path / "site-packages"; site.mkdir()
    (site / "direct_url.json").write_text(json.dumps({
        "url": "file:///host/source", "dir_info": {"editable": True}}), encoding="utf-8")
    with pytest.raises(builder.DistributionBuildError, match="editable or host-path"):
        builder._validate_installed_metadata(site)


def test_pywin32_bootstrap_is_materialized_without_executable_pth(tmp_path):
    staging = tmp_path / "artifact"
    site = staging / "Lib" / "site-packages"
    dlls = site / "pywin32_system32"
    dlls.mkdir(parents=True)
    (site / "pywin32.pth").write_text(
        "# wheel bootstrap\nwin32\nwin32\\lib\npythonwin\n"
        "import pywin32_bootstrap\n", encoding="utf-8")
    (dlls / "pywintypes311.dll").write_bytes(b"types")
    (dlls / "pythoncom311.dll").write_bytes(b"com")

    builder._materialize_pywin32_portable(staging)
    builder._validate_installed_metadata(site)

    assert (staging / "pywintypes311.dll").read_bytes() == b"types"
    assert (staging / "pythoncom311.dll").read_bytes() == b"com"
    assert "import " not in (site / "pywin32.pth").read_text(encoding="utf-8")


def test_build_root_bound_console_scripts_and_records_are_removed(tmp_path):
    site = tmp_path / "site-packages"
    scripts = site / "bin"; scripts.mkdir(parents=True)
    (scripts / "tool.exe").write_bytes(b"contains-build-root")
    dist = site / "tool-1.0.dist-info"; dist.mkdir()
    record = dist / "RECORD"
    record.write_text(
        "../../bin/tool.exe,sha256=unstable,19\n"
        "tool/__init__.py,sha256=stable,4\n", encoding="utf-8")

    builder._remove_generated_console_scripts(site)

    assert not scripts.exists()
    assert record.read_text(encoding="utf-8") == (
        "tool/__init__.py,sha256=stable,4\n")


def test_dependency_test_and_fixture_trees_are_removed_with_records(tmp_path):
    site = tmp_path / "site-packages"
    package = site / "package"; package.mkdir(parents=True)
    (package / "__init__.py").write_text("runtime = True\n", encoding="utf-8")
    for name in ("test", "tests", "fixtures"):
        directory = package / name; directory.mkdir()
        (directory / "payload.py").write_text("not_runtime = True\n", encoding="utf-8")
    dist = site / "package-1.0.dist-info"; dist.mkdir()
    record = dist / "RECORD"
    record.write_text(
        "package/__init__.py,sha256=runtime,15\n"
        "package/test/payload.py,sha256=test,19\n"
        "package/tests/payload.py,sha256=tests,19\n"
        "package/fixtures/payload.py,sha256=fixture,19\n",
        encoding="utf-8")

    builder._remove_dependency_test_trees(site)

    assert (package / "__init__.py").is_file()
    assert not any((package / name).exists() for name in ("test", "tests", "fixtures"))
    assert record.read_text(encoding="utf-8") == (
        "package/__init__.py,sha256=runtime,15\n")


def test_deterministic_zip_has_stable_bytes_and_metadata(tmp_path):
    first = tmp_path / "first"; second = tmp_path / "second"
    first.mkdir(); second.mkdir()
    for root in (first, second):
        (root / "b.txt").write_bytes(b"b")
        (root / "a.txt").write_bytes(b"a")
    zip_a, zip_b = tmp_path / "a.zip", tmp_path / "b.zip"
    builder._write_deterministic_zip(first, zip_a)
    builder._write_deterministic_zip(second, zip_b)
    assert zip_a.read_bytes() == zip_b.read_bytes()
    with zipfile.ZipFile(zip_a) as archive:
        assert archive.namelist() == ["a.txt", "b.txt"]
        assert {item.date_time for item in archive.infolist()} == {builder.FIXED_ZIP_TIME}


def test_valid_descriptor_manifest_and_archive_verify(tmp_path):
    artifact, descriptor = _artifact_fixture(tmp_path)
    result = probe.verify_artifact(artifact=artifact, descriptor=descriptor,
                                   expected_commit=COMMIT, expected_tree=TREE)
    assert result["archive_sha256"] == builder.sha256_file(artifact)


def test_tampered_archive_fails_closed(tmp_path):
    artifact, descriptor = _artifact_fixture(tmp_path)
    with artifact.open("ab") as handle:
        handle.write(b"tamper")
    with pytest.raises(probe.ArtifactAcceptanceError, match="ARCHIVE_TAMPERED"):
        probe.verify_artifact(artifact=artifact, descriptor=descriptor,
                              expected_commit=COMMIT, expected_tree=TREE)


def test_tampered_runtime_manifest_digest_fails_closed(tmp_path):
    artifact, descriptor = _artifact_fixture(tmp_path)
    body = json.loads(descriptor.read_text("utf-8"))
    body["runtime_manifest_sha256"] = "0" * 64
    descriptor.write_bytes(builder._json_bytes(body))
    with pytest.raises(probe.ArtifactAcceptanceError, match="MANIFEST_TAMPERED"):
        probe.verify_artifact(artifact=artifact, descriptor=descriptor,
                              expected_commit=COMMIT, expected_tree=TREE)


def test_extra_archive_member_fails_closed(tmp_path):
    artifact, descriptor = _artifact_fixture(tmp_path, extra="undeclared.txt")
    with pytest.raises(probe.ArtifactAcceptanceError,
                       match="UNEXPECTED_ARTIFACT_MEMBER"):
        probe.verify_artifact(artifact=artifact, descriptor=descriptor,
                              expected_commit=COMMIT, expected_tree=TREE)


def test_wrong_commit_and_tree_fail_closed(tmp_path):
    artifact, descriptor = _artifact_fixture(tmp_path)
    with pytest.raises(probe.ArtifactAcceptanceError,
                       match="SOURCE_IDENTITY_MISMATCH"):
        probe.verify_artifact(artifact=artifact, descriptor=descriptor,
                              expected_commit="c" * 40, expected_tree=TREE)


def test_privacy_scan_detects_actual_paths_and_secret_carriers():
    assert probe.privacy_findings({"value": "C:\\Users\\person\\state"})
    assert probe.privacy_findings({"value": "Bearer actual-secret-value"})
    assert not probe.privacy_findings({
        "field_name": "token", "schema_literal": "Authorization",
        "relative": "console/console_runtime/security.py"})


def test_wrong_source_commit_fails_before_clean_checkout_requirement():
    actual = subprocess.run(
        ["git", "-C", str(REPOSITORY), "rev-parse", "HEAD^{tree}"],
        capture_output=True, text=True, check=True).stdout.strip()
    with pytest.raises(builder.DistributionBuildError, match="wrong source commit"):
        builder._source_identity(REPOSITORY, "0" * 40, actual)
