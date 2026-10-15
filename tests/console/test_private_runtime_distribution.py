import copy
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import zipfile

import pytest

from scripts import phase2_build_private_runtime as builder
from scripts import phase2_probe_private_runtime as probe
from console.console_runtime import projects as project_resolution


REPOSITORY = Path(__file__).resolve().parents[2]
COMMIT = "a" * 40
TREE = "b" * 40


def _manifest():
    return json.loads((REPOSITORY / builder.MANIFEST_PATH).read_text(encoding="utf-8"))


def test_carrier_manifest_is_exact_three_module_increment():
    # Frozen 109-member repair baseline, canonically hashed once independently.
    # This literal pins all baseline fields without a historical checkout/plugin.
    current=_manifest()
    added={'console/console_runtime/'+n+'.py' for n in ('normal_owner_authority','normal_target_handoff','owner_forward_permit')}
    assert len(current['application_files'])==112
    additions=[x for x in current['application_files'] if x['path'] in added]
    assert {x['path'] for x in additions}==added and len(additions)==3
    assert all(x=={'path':x['path'],'source_identity_rule':'GIT_BLOB_AT_SOURCE_COMMIT'} for x in additions)
    reduced=copy.deepcopy(current)
    reduced['application_files']=[x for x in current['application_files'] if x['path'] not in added]
    assert len(reduced['application_files'])==109
    canonical=json.dumps(reduced,sort_keys=True,separators=(',',':'),ensure_ascii=True).encode()
    assert hashlib.sha256(canonical).hexdigest()=="0c1e55c4674222478e3f300441b60f979620bf5e17e74f9bd1b7bd2454699626"
    assert len(current['schemas'])==13


def _zip_info(name, executable=False):
    info = zipfile.ZipInfo(name, builder.FIXED_ZIP_TIME)
    info.create_system = 3
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = (stat.S_IFREG | (0o755 if executable else 0o644)) << 16
    return info


def _minimal_wheel(directory, marker):
    directory.mkdir(parents=True, exist_ok=True)
    wheel = directory / "exact_binding_demo-1.0-py3-none-any.whl"
    package = "exact_binding_demo/__init__.py"
    dist = "exact_binding_demo-1.0.dist-info"
    members = {
        package: ("ORIGIN = %r\n" % marker).encode("utf-8"),
        dist + "/METADATA": (
            "Metadata-Version: 2.1\nName: exact-binding-demo\nVersion: 1.0\n"
        ).encode("utf-8"),
        dist + "/WHEEL": (
            "Wheel-Version: 1.0\nGenerator: EMH regression\n"
            "Root-Is-Purelib: true\nTag: py3-none-any\n"
        ).encode("utf-8"),
    }
    members[dist + "/RECORD"] = (
        "\n".join("%s,," % name for name in [*members, dist + "/RECORD"])
        + "\n").encode("utf-8")
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, value in members.items():
            archive.writestr(name, value)
    return wheel


def _binary_wheel(directory, *, dependency="demo", filename=None,
                  members=None):
    directory.mkdir(parents=True, exist_ok=True)
    filename = filename or "%s-1.0-cp311-cp311-win_amd64.whl" % dependency
    wheel = directory / filename
    dist = "%s-1.0.dist-info" % dependency.replace("-", "_")
    body = dict(members or {"demo/native.pyd": b"native-wheel-bytes"})
    body[dist + "/METADATA"] = (
        "Metadata-Version: 2.1\nName: %s\nVersion: 1.0\n" % dependency
    ).encode("utf-8")
    body[dist + "/RECORD"] = b""
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, value in body.items():
            archive.writestr(name, value)
    return wheel


def _privacy_fixture(tmp_path, payload, *, member, bind_member=True,
                     include_member_provenance=True):
    artifact_root = tmp_path / "extracted"
    site = artifact_root / "Lib" / "site-packages"
    target = artifact_root.joinpath(*Path(member).parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    dist = site / "demo-1.0.dist-info"
    dist.mkdir(parents=True)
    metadata = dist / "METADATA"
    metadata.write_text(
        "Metadata-Version: 2.1\nName: demo\nVersion: 1.0\n", encoding="utf-8")
    record = dist / "RECORD"
    rows = [
        ["demo-1.0.dist-info/METADATA",
         builder._record_digest(metadata.read_bytes()), str(metadata.stat().st_size)],
        ["demo-1.0.dist-info/RECORD", "", ""],
    ]
    if bind_member:
        rows.insert(0, [member.removeprefix("Lib/site-packages/"),
                        builder._record_digest(payload), str(len(payload))])
    builder._write_record(record, rows)
    runtime_manifest = {
        "dependencies": [{"normalized_name": "demo", "version": "1.0",
                          "artifact_filename": "demo-1.0-py3-none-any.whl",
                          "sha256": "a" * 64, "platform_tag": "py3-none-any"}],
        "dependency_member_provenance": [],
        "files": [],
    }
    if (bind_member and include_member_provenance
            and Path(member).suffix.casefold() in probe._NATIVE_SUFFIXES):
        source_member = member.removeprefix("Lib/site-packages/")
        digest = builder.sha256_bytes(payload)
        runtime_manifest["dependency_member_provenance"].append({
            "dependency": "demo",
            "wheel_filename": "demo-1.0-py3-none-any.whl",
            "wheel_sha256": "a" * 64,
            "source_member": source_member,
            "source_member_sha256": digest,
            "materialized_member": member,
            "materialized_member_sha256": digest,
            "materialization": "EXACT_BYTES",
        })
    for path in sorted(item for item in artifact_root.rglob("*") if item.is_file()):
        runtime_manifest["files"].append({
            "path": path.relative_to(artifact_root).as_posix()})
    artifact = tmp_path / "runtime.zip"
    with zipfile.ZipFile(artifact, "w") as archive:
        for item in runtime_manifest["files"]:
            path = artifact_root.joinpath(*Path(item["path"]).parts)
            archive.writestr(item["path"], path.read_bytes())
        archive.writestr(builder.RUNTIME_MANIFEST_NAME,
                         builder._json_bytes(runtime_manifest))
    return artifact, artifact_root, runtime_manifest


def _artifact_fixture(tmp_path, *, extra=None, legacy=False, mutate=None, descriptor_mutate=None):
    payload = {"python.exe": b"private-python", "console/application.py": b"application"}
    files = [{"path": name, "sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw),
        "mode_class": "EXECUTABLE" if name == "python.exe" else "DATA"} for name,raw in sorted(payload.items())]
    runtime_manifest = {
        "runtime_manifest_version": "EMH_PRIVATE_RUNTIME_MATERIALIZED_V1",
        "source": {"repository": "Engineering-Memory", "commit": COMMIT, "tree": TREE},
        "dependencies": [],
        "dependency_provenance": {
            "manifest_wheels": 0, "verified_wheels": 0,
            "installer_input_wheels": 0, "exact_path_binding": True,
            "unexpected_install_source": False,
        },
        "dependency_member_provenance": [],
        "record_integrity": {
            "result": "PASS", "distributions": 0,
            "entries_with_identity": 0, "standard_unhashed_entries": 0,
            "stale_entries": 0,
        },
        "files": files,
    }
    if not legacy:
        runtime_manifest.update(application_paths=["console/application.py"],
            application_identity=builder.application_artifacts.application_identity([
                {key:files[0][key] for key in ("path","size","sha256")}]))
    if mutate:mutate(runtime_manifest,payload)
    runtime_bytes = builder._json_bytes(runtime_manifest)
    artifact = tmp_path / builder.ARTIFACT_NAME
    with zipfile.ZipFile(artifact, "w") as archive:
        for name,raw in payload.items():archive.writestr(_zip_info(name,name == "python.exe"),raw)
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
    if "application_identity" in runtime_manifest:
        descriptor_body["application_identity"] = copy.deepcopy(runtime_manifest["application_identity"])
    if descriptor_mutate:descriptor_mutate(descriptor_body)
    descriptor = tmp_path / builder.DESCRIPTOR_NAME
    descriptor.write_bytes(builder._json_bytes(descriptor_body))
    return artifact, descriptor


def test_manifest_is_exact_windows_cp311_binary_input_contract():
    manifest = _manifest()
    builder._validate_manifest(manifest)
    assert manifest["generation_contract"] == {
        "artifact_contract": builder.generation_convergence.ARTIFACT_CONTRACT_VERSION,
        "recovery_protocol": builder.generation_convergence.recovery_protocol_contract(),
        "state_compatibility": builder.generation_convergence.DEFAULT_STATE_COMPATIBILITY,
    }
    assert manifest["profile"] == "WINDOWS_X64_CP311_PRIVATE_RUNTIME"
    assert manifest["python"]["version"] == "3.11.9"
    assert manifest["python"]["sha256"] == (
        "009d6bf7e3b2ddca3d784fa09f90fe54336d5b60f0e0f305c37f400bf83cfd3b")
@pytest.mark.parametrize("attack", ["missing", "unknown-state", "missing-recovery"])
def test_generation_build_input_capabilities_fail_closed(attack):
    manifest = _manifest()
    if attack == "missing":
        del manifest["generation_contract"]
    elif attack == "unknown-state":
        manifest["generation_contract"]["state_compatibility"][
            "canonical_journal_format"] = "UNKNOWN"
    else:
        del manifest["generation_contract"]["recovery_protocol"]
    with pytest.raises(builder.DistributionBuildError):
        builder._validate_manifest(manifest)
    assert len(manifest["application_files"]) == 112
    assert "console/console_runtime/management_defender_origin.py" in {row["path"] for row in manifest["application_files"]}
    assert {"runtime/atomic_files.py",
            "console/console_runtime/committed_upgrade.py",
            "console/console_runtime/upgrade_successor.py",
            "console/console_runtime/unbound_first_request.py",
            "console/console_runtime/native_startup_diagnostics.py",
            "console/console_runtime/installation.py",
            "console/console_runtime/rollout_handoff.py",
            "console/console_runtime/fenced_successor.py",
            "console/console_runtime/task_identity_compat.py",
            "console/console_runtime/candidate_store_maintenance.py",
            "console/console_runtime/windows_installation.py",
            "console/console_runtime/artifact_verification.py",
            "console/console_runtime/generation_convergence.py",
            "console/console_runtime/tunnel_resident.py",
            "console/console_runtime/legacy_tunnel_transport.py",
            "console/legacy_tunnel_launcher.py"}.issubset(
                {item["path"] for item in manifest["application_files"]})
    assert len(manifest["dependencies"]) == 33
    assert all(item["artifact_filename"].endswith(".whl")
               for item in manifest["dependencies"])


def test_private_materialized_application_imports_maintenance_without_checkout(tmp_path, monkeypatch):
    import sys
    manifest = _manifest()
    staging = tmp_path / "private-artifact"
    staging.mkdir()
    # Exercise the existing materializer on the exact current construction bytes.
    # Git-bound release packaging remains a post-commit gate.
    monkeypatch.setattr(builder, "_git_file", lambda root, commit, path: (REPOSITORY / path).read_bytes())
    builder._materialize_source(REPOSITORY, COMMIT, manifest, staging)
    (staging / "python311._pth").write_text("fixture")
    (staging / "python311.zip").write_bytes(b"fixture")
    (staging / "python.exe").write_bytes(b"fixture")
    builder._configure_embedded_python(staging)
    assert "console" in (staging / "python311._pth").read_text().splitlines()
    program = '''
import sys
from pathlib import Path
root = Path(sys.argv[1])
sys.path[:0] = [str(root / "console"), str(root)]
from console_runtime import candidate_store_maintenance, installation, mcp_server, windows_installation, writer_cohort
for module in (candidate_store_maintenance, installation, mcp_server, windows_installation, writer_cohort):
    assert Path(module.__file__).resolve().is_relative_to(root)
assert candidate_store_maintenance.scan_bytes(b"")["legacy_safe"]
print("PRIVATE_APPLICATION_IMPORTS_PASS")
'''
    result = subprocess.run([sys.executable, "-I", "-B", "-c", program, str(staging)],
        cwd=tmp_path, capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "PRIVATE_APPLICATION_IMPORTS_PASS"
    import shutil
    negative = tmp_path / "missing-writer-cohort"
    shutil.copytree(staging, negative)
    (negative / "console/console_runtime/writer_cohort.py").unlink()
    absent = subprocess.run([sys.executable, "-I", "-B", "-c", program, str(negative)],
        cwd=tmp_path, capture_output=True, text=True)
    assert absent.returncode != 0 and "writer_cohort" in absent.stderr
    missing = staging / "console/console_runtime/candidate_store_maintenance.py"
    missing.unlink()
    rejected = subprocess.run([sys.executable, "-I", "-B", "-c", program, str(staging)],
        cwd=tmp_path, capture_output=True, text=True)
    assert rejected.returncode != 0


def test_manifest_includes_generic_stdio_connector_closed_set():
    manifest = _manifest()
    application_files = {
        item["path"] for item in manifest["application_files"]}
    required = {
        "console/console_runtime/windows_credentials.py",
        "console/console_runtime/local_connector_profiles.py",
        "console/console_runtime/stdio_connector.py",
        "console/client_templates/emh-stdio.json",
    }

    assert required <= application_files
    assert "console/console_runtime/generation_convergence.py" in application_files
    assert "console/console_runtime/tunnel_resident.py" in application_files
    assert "STDIO_CONNECTOR" in manifest["capabilities"]
    assert "docs/contracts/EMH_LOCAL_STDIO_CONNECTOR_CONTRACT_V1.md" not in (
        application_files)


def test_manifest_ships_formal_gateway_lifecycle():
    manifest = _manifest()
    application_files = {
        item["path"] for item in manifest["application_files"]}
    assert "console/console_runtime/gateway_lifecycle.py" in application_files
    assert "GATEWAY_LIFECYCLE" in manifest["capabilities"]
    assert all("service autostart" not in item for item in manifest["limitations"])


def test_generic_stdio_template_is_single_brand_neutral_secret_free_template():
    template_path = REPOSITORY / "console/client_templates/emh-stdio.json"
    body = json.loads(template_path.read_text(encoding="utf-8"))
    serialized = json.dumps(body, sort_keys=True).casefold()
    server = body["mcpServers"]["engineering-memory"]

    assert server["type"] == "stdio"
    assert set(server) == {"type", "command", "args"}
    assert "--profile-id" in server["args"]
    assert "<profile_id>" in [str(item).casefold() for item in server["args"]]
    for forbidden in (
            "authorization", "bearer", "api key", "api_key", "gateway url",
            "credential", "trae", "qoder", "workbuddy", "kimi"):
        assert forbidden not in serialized


def test_product_source_has_no_baked_quant_project_mapping_or_default():
    projects = (REPOSITORY / "console/console_runtime/projects.py").read_text("utf-8")
    contracts = (REPOSITORY / "console/console_runtime/contracts.py").read_text("utf-8")
    assert "D:\\\\quant-research-workbench" not in projects
    assert "DEFAULT_PROJECT_ID" not in contracts
    assert "PROJECT_DIR_MAP = {}" in projects
    assert "project:engineering-memory" not in projects
    assert "project:quant-research-workbench" not in projects
    assert "project:quant-research-workbench" not in contracts


def test_product_query_alias_identity_comes_from_external_registry(tmp_path):
    registry = {
        "registry_version": project_resolution.PROJECT_REGISTRY_VERSION,
        "projects": {
            "project:external-memory": {
                "title": "Engineering Memory", "directories": []},
            "project:external-quant": {
                "title": "Quant Research Workbench", "directories": []},
        },
    }
    (tmp_path / project_resolution.REGISTRY_FILENAME).write_text(
        json.dumps(registry), encoding="utf-8")
    try:
        project_resolution.load_registry(tmp_path)
        assert project_resolution.detect_project_from_query(
            "继续 EMH") == "project:external-memory"
        assert project_resolution.detect_project_from_query(
            "继续量化项目") == "project:external-quant"
    finally:
        project_resolution._set_external_query_aliases({})


def test_builder_has_no_recursive_source_or_host_site_packages_copy():
    source = (REPOSITORY / "scripts/phase2_build_private_runtime.py").read_text("utf-8")
    assert "copytree(" not in source
    assert "--no-index" in source
    assert "--no-deps" in source
    assert "--no-compile" in source
    assert "--isolated" in source
    assert "--no-cache-dir" in source
    assert "GIT_BLOB_AT_SOURCE_COMMIT" in source


def test_exact_wheel_path_install_ignores_hostile_resolution(tmp_path, monkeypatch):
    approved = _minimal_wheel(tmp_path / "approved", "approved")
    hostile = _minimal_wheel(tmp_path / "hostile", "hostile")
    config = tmp_path / "pip.ini"
    config.write_text(
        "[global]\nno-index = true\nfind-links = %s\n" % hostile.parent,
        encoding="utf-8")
    monkeypatch.setenv("PIP_CONFIG_FILE", str(config))
    monkeypatch.setenv("PIP_FIND_LINKS", str(hostile.parent))
    monkeypatch.setenv("PIP_REQUIRE_VIRTUALENV", "1")
    manifest = {"dependencies": [{
        "normalized_name": "exact-binding-demo", "version": "1.0",
        "artifact_filename": approved.name,
        "sha256": builder.sha256_file(approved),
        "platform_tag": "py3-none-any",
    }]}
    target = tmp_path / "target"
    provenance = builder._install_dependencies(manifest, [approved], target)
    installed = (target / "exact_binding_demo/__init__.py").read_text(
        encoding="utf-8")
    assert "approved" in installed
    assert "hostile" not in installed
    assert list(target.glob("*.dist-info/direct_url.json"))
    builder._remove_installer_direct_url_metadata(target)
    assert not list(target.glob("*.dist-info/direct_url.json"))
    assert builder._validate_record_integrity(target, 1)["result"] == "PASS"
    assert provenance == {
        "manifest_wheels": 1, "verified_wheels": 1,
        "installer_input_wheels": 1, "exact_path_binding": True,
        "unexpected_install_source": False,
    }


def test_builder_binds_native_member_to_exact_verified_wheel_bytes(tmp_path):
    wheel = _binary_wheel(tmp_path / "inputs")
    manifest = {"dependencies": [{
        "normalized_name": "demo", "version": "1.0",
        "artifact_filename": wheel.name,
        "sha256": builder.sha256_file(wheel),
        "platform_tag": "cp311-cp311-win_amd64",
    }]}
    staging = tmp_path / "staging"
    target = staging / "Lib/site-packages/demo/native.pyd"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"native-wheel-bytes")

    records = builder._dependency_member_provenance(
        manifest, [wheel], staging, [])

    digest = builder.sha256_bytes(b"native-wheel-bytes")
    assert records == [{
        "dependency": "demo",
        "wheel_filename": wheel.name,
        "wheel_sha256": builder.sha256_file(wheel),
        "source_member": "demo/native.pyd",
        "source_member_sha256": digest,
        "materialized_member": "Lib/site-packages/demo/native.pyd",
        "materialized_member_sha256": digest,
        "materialization": "EXACT_BYTES",
    }]


def test_builder_binds_authorized_relocation_to_exact_wheel_bytes(tmp_path):
    payload = b"relocated-wheel-bytes"
    wheel = _binary_wheel(
        tmp_path / "inputs", dependency="pywin32",
        members={"pywin32_system32/pywintypes311.dll": payload})
    manifest = {"dependencies": [{
        "normalized_name": "pywin32", "version": "1.0",
        "artifact_filename": wheel.name,
        "sha256": builder.sha256_file(wheel),
        "platform_tag": "cp311-cp311-win_amd64",
    }]}
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "pywintypes311.dll").write_bytes(payload)

    records = builder._dependency_member_provenance(
        manifest, [wheel], staging, [{
            "source_member": "pywin32_system32/pywintypes311.dll",
            "materialized_member": "pywintypes311.dll",
        }])

    assert records[0]["source_member"] == (
        "pywin32_system32/pywintypes311.dll")
    assert records[0]["materialized_member"] == "pywintypes311.dll"
    assert records[0]["source_member_sha256"] == (
        records[0]["materialized_member_sha256"])
    assert records[0]["materialization"] == "RELOCATE_EXACT_BYTES"


def test_builder_rejects_native_member_changed_after_wheel_install(tmp_path):
    wheel = _binary_wheel(tmp_path / "inputs")
    manifest = {"dependencies": [{
        "normalized_name": "demo", "version": "1.0",
        "artifact_filename": wheel.name,
        "sha256": builder.sha256_file(wheel),
        "platform_tag": "cp311-cp311-win_amd64",
    }]}
    staging = tmp_path / "staging"
    target = staging / "Lib/site-packages/demo/native.pyd"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"post-install-mutation")

    with pytest.raises(builder.DistributionBuildError,
                       match="no exact wheel source"):
        builder._dependency_member_provenance(
            manifest, [wheel], staging, [])


def test_builder_rejects_ambiguous_native_member_wheel_owner(tmp_path):
    first = _binary_wheel(
        tmp_path / "inputs", dependency="demo-one",
        filename="demo_one-1.0-cp311-cp311-win_amd64.whl")
    second = _binary_wheel(
        tmp_path / "inputs", dependency="demo-two",
        filename="demo_two-1.0-cp311-cp311-win_amd64.whl")
    manifest = {"dependencies": [
        {"normalized_name": "demo-one", "version": "1.0",
         "artifact_filename": first.name, "sha256": builder.sha256_file(first),
         "platform_tag": "cp311-cp311-win_amd64"},
        {"normalized_name": "demo-two", "version": "1.0",
         "artifact_filename": second.name, "sha256": builder.sha256_file(second),
         "platform_tag": "cp311-cp311-win_amd64"},
    ]}
    staging = tmp_path / "staging"
    target = staging / "Lib/site-packages/demo/native.pyd"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"native-wheel-bytes")

    with pytest.raises(builder.DistributionBuildError,
                       match="ambiguous materialized dependency"):
        builder._dependency_member_provenance(
            manifest, [first, second], staging, [])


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
    dist = site / "pywin32-312.dist-info"; dist.mkdir()
    record = dist / "RECORD"
    original = (site / "pywin32.pth").read_bytes()
    builder._write_record(record, [
        ["pywin32.pth", builder._record_digest(original), str(len(original))],
        ["pywin32-312.dist-info/RECORD", "", ""],
    ])

    builder._materialize_pywin32_portable(staging)
    builder._synchronize_record_entry(site, "pywin32.pth")
    builder._validate_installed_metadata(site)
    integrity = builder._validate_record_integrity(site, 1)

    assert (staging / "pywintypes311.dll").read_bytes() == b"types"
    assert (staging / "pythoncom311.dll").read_bytes() == b"com"
    assert "import " not in (site / "pywin32.pth").read_text(encoding="utf-8")
    assert integrity["result"] == "PASS"
    row = builder._read_record(record)[0]
    assert row[1] == builder._record_digest((site / "pywin32.pth").read_bytes())
    assert row[2] == str((site / "pywin32.pth").stat().st_size)


def test_full_remaining_record_integrity_fails_on_rewritten_file(tmp_path):
    site = tmp_path / "site-packages"
    package = site / "package"; package.mkdir(parents=True)
    payload = package / "data.bin"; payload.write_bytes(b"approved")
    dist = site / "package-1.0.dist-info"; dist.mkdir()
    record = dist / "RECORD"
    builder._write_record(record, [
        ["package/data.bin", builder._record_digest(payload.read_bytes()),
         str(payload.stat().st_size)],
        ["package-1.0.dist-info/RECORD", "", ""],
    ])
    assert builder._validate_record_integrity(site, 1)["result"] == "PASS"
    payload.write_bytes(b"rewritten-without-record-update")
    with pytest.raises(builder.DistributionBuildError,
                       match="RECORD identity mismatch"):
        builder._validate_record_integrity(site, 1)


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
    assert result["application_identity_validation"]["status"] == "VERIFIED"


@pytest.mark.parametrize("attack", ["count", "bool", "float", "string", "bad-digest", "unknown-version", "half",
    "missing-list", "extra-member", "same-count", "changed-content", "descriptor-only", "embedded-only", "descriptor-bool"])
def test_application_acceptance_rejects_corruption_without_legacy_fallback(tmp_path,attack):
    def mutate(manifest,payload):
        claim=manifest['application_identity']
        if attack in {'count','bool','float','string'}:claim['file_count']={'count':2,'bool':True,'float':1.0,'string':'1'}[attack]
        elif attack=='bad-digest':claim['subtree_sha256']='INVALID'
        elif attack=='unknown-version':claim['identity_version']='UNKNOWN'
        elif attack=='half':del claim['file_count']
        elif attack=='missing-list':del manifest['application_paths']
        elif attack=='extra-member':manifest['application_paths'].append('python.exe')
        elif attack=='same-count':manifest['application_paths']=['python.exe']
        elif attack=='changed-content':
            payload['console/application.py']=b'altered'
            for row in manifest['files']:
                if row['path']=='console/application.py':row.update(size=7,sha256=hashlib.sha256(b'altered').hexdigest())
        elif attack=='descriptor-only':
            del manifest['application_identity'];del manifest['application_paths']
    def descriptor(body):
        if attack=='descriptor-only':body['application_identity']={'identity_version':'EMH_APPLICATION_SUBTREE_IDENTITY_V1','file_count':1,'subtree_sha256':'a'*64}
        if attack=='embedded-only':del body['application_identity']
        if attack=='descriptor-bool':body['application_identity']['file_count']=True
    archive,sidecar=_artifact_fixture(tmp_path,mutate=mutate,descriptor_mutate=descriptor)
    for legacy in [False,True]:
        with pytest.raises(probe.ArtifactAcceptanceError,match='APPLICATION_'):
            probe.verify_artifact(artifact=archive,descriptor=sidecar,expected_commit=COMMIT,expected_tree=TREE,
                allow_legacy_application_identity=legacy)


def test_legacy_acceptance_requires_explicit_request_and_reports_absence(tmp_path):
    archive,descriptor=_artifact_fixture(tmp_path,legacy=True)
    with pytest.raises(probe.ArtifactAcceptanceError,match='APPLICATION_IDENTITY_REQUIRED'):
        probe.verify_artifact(artifact=archive,descriptor=descriptor,expected_commit=COMMIT,expected_tree=TREE)
    result=probe.verify_artifact(artifact=archive,descriptor=descriptor,expected_commit=COMMIT,expected_tree=TREE,
        allow_legacy_application_identity=True)
    assert result['application_identity_validation']=={'status':'LEGACY_APPLICATION_IDENTITY_NOT_PRESENT'}


@pytest.mark.parametrize("attack", ["none", "changed-staging", "wrong-file-record", "duplicate", "case-collision"])
def test_builder_identity_uses_committed_members_and_actual_bytes(tmp_path,monkeypatch,attack):
    payload={'a.py':b'', 'b.py':b'x'}
    for name,raw in payload.items():(tmp_path/name).write_bytes(raw)
    manifest={'application_files':[{'path':'b.py'},{'path':'a.py'}]}
    files=builder._file_manifest(tmp_path)
    monkeypatch.setattr(builder,'_git_file',lambda root,commit,path:payload[path])
    if attack=='changed-staging':(tmp_path/'a.py').write_bytes(b'changed')
    if attack=='wrong-file-record':files[0]['sha256']='0'*64
    if attack=='duplicate':manifest['application_files'].append({'path':'a.py'})
    if attack=='case-collision':
        payload['A.py']=payload['a.py'];manifest['application_files'].append({'path':'A.py'})
        files.append({**files[0],'path':'A.py'})
    if attack!='none':
        with pytest.raises(builder.DistributionBuildError):builder._application_extension(REPOSITORY,COMMIT,manifest,tmp_path,files)
    else:
        extension=builder._application_extension(REPOSITORY,COMMIT,manifest,tmp_path,files)
        assert extension['application_paths']==['a.py','b.py']
        assert extension['application_identity']['subtree_sha256']=='fa13c8c51fe4554affcd5cdef654cf2acc6395f44c21093b684f50441483f46a'
        os.utime(tmp_path/'a.py',(10,10))
        assert builder._application_extension(REPOSITORY,COMMIT,manifest,tmp_path,files[::-1])==extension
        other=tmp_path/'other';other.mkdir()
        for name,raw in payload.items():(other/name).write_bytes(raw)
        monkeypatch.chdir(other)
        assert builder._application_extension(REPOSITORY,COMMIT,manifest,other,builder._file_manifest(other))==extension


def test_coherent_application_rewrite_still_fails_original_archive_anchor(tmp_path):
    archive,descriptor=_artifact_fixture(tmp_path)
    original_descriptor=descriptor.read_bytes()
    with zipfile.ZipFile(archive) as packed:payload={name:packed.read(name) for name in packed.namelist()}
    manifest=json.loads(payload[builder.RUNTIME_MANIFEST_NAME]);payload['console/application.py']=b'forged'
    for row in manifest['files']:
        if row['path']=='console/application.py':row.update(size=6,sha256=hashlib.sha256(b'forged').hexdigest())
    manifest['application_identity']=builder.application_artifacts.application_identity([
        {key:row[key] for key in ('path','size','sha256')} for row in manifest['files'] if row['path'] in manifest['application_paths']])
    payload[builder.RUNTIME_MANIFEST_NAME]=builder._json_bytes(manifest)
    with zipfile.ZipFile(archive,'w') as packed:
        for name,raw in payload.items():packed.writestr(_zip_info(name,name=='python.exe'),raw)
    assert descriptor.read_bytes()==original_descriptor
    with pytest.raises(probe.ArtifactAcceptanceError,match='ARCHIVE_TAMPERED'):
        probe.verify_artifact(artifact=archive,descriptor=descriptor,expected_commit=COMMIT,expected_tree=TREE)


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


def test_raw_and_extracted_first_party_private_payload_fails(tmp_path):
    payload = (str(REPOSITORY) + os.sep + "private-state").encode("utf-8")
    artifact, root, manifest = _privacy_fixture(
        tmp_path, payload, member="console/console_runtime/private_sentinel.py")
    report = probe.scan_artifact_privacy(
        artifact=artifact, descriptor={}, runtime_manifest=manifest,
        artifact_root=root, evidence_document={})
    assert report["archive_member_payloads_scanned"] is True
    assert report["extracted_member_payloads_scanned"] is True
    assert report["first_party_private_findings"] > 0
    assert report["result"] == "FAIL"


def test_production_project_identity_in_first_party_payload_fails(tmp_path):
    artifact, root, manifest = _privacy_fixture(
        tmp_path, b"project:real-production", member="console/project.py")
    report = probe.scan_artifact_privacy(
        artifact=artifact, descriptor={}, runtime_manifest=manifest,
        artifact_root=root, evidence_document={})
    assert report["production_identity_findings"] == 1
    assert report["result"] == "FAIL"


def test_hash_bound_third_party_native_build_path_is_reported_not_hidden(
        tmp_path):
    artifact, root, manifest = _privacy_fixture(
        tmp_path, b"C:\\Users\\upstream-builder\\native\\source.rs",
        member="Lib/site-packages/demo/native.pyd")
    assert builder._validate_record_integrity(
        root / "Lib/site-packages", 1)["result"] == "PASS"
    report = probe.scan_artifact_privacy(
        artifact=artifact, descriptor={}, runtime_manifest=manifest,
        artifact_root=root, evidence_document={})
    observations = report["third_party_build_provenance_observations"]
    assert observations["count"] == 1
    assert observations["member_provenance_verified"] is True
    assert observations["members"] == [{
        "dependency": "demo",
        "classification": "THIRD_PARTY_UPSTREAM_BUILD_PATH",
        "member": "Lib/site-packages/demo/native.pyd",
        "occurrences": 1,
    }]
    assert report["result"] == "PASS"


def test_hosted_home_collision_is_exact_wheel_provenance_not_leakage(tmp_path):
    current_user_path = str(Path.home() / "private" / "state").encode("utf-8")
    artifact, root, manifest = _privacy_fixture(
        tmp_path, current_user_path,
        member="Lib/site-packages/demo/native.pyd")
    report = probe.scan_artifact_privacy(
        artifact=artifact, descriptor={}, runtime_manifest=manifest,
        artifact_root=root, evidence_document={})
    assert report["first_party_private_findings"] == 0
    assert report["third_party_build_provenance_observations"]["count"] == 1
    assert report["result"] == "PASS"


def test_probe_verifies_exact_and_relocated_dependency_members(tmp_path):
    payload = b"C:\\Users\\upstream-builder\\native\\source.rs"
    root = tmp_path / "artifact"
    source_member = "pywin32_system32/pywintypes311.dll"
    source_path = root / "Lib/site-packages" / source_member
    source_path.parent.mkdir(parents=True)
    source_path.write_bytes(payload)
    (root / "pywintypes311.dll").write_bytes(payload)
    digest = builder.sha256_bytes(payload)
    wheel_sha = "a" * 64
    base = {
        "dependency": "pywin32",
        "wheel_filename": "pywin32-1.0-cp311-cp311-win_amd64.whl",
        "wheel_sha256": wheel_sha,
        "source_member": source_member,
        "source_member_sha256": digest,
        "materialized_member_sha256": digest,
    }
    manifest = {
        "dependencies": [{
            "normalized_name": "pywin32", "version": "1.0",
            "artifact_filename": base["wheel_filename"],
            "sha256": wheel_sha, "platform_tag": "cp311-cp311-win_amd64",
        }],
        "dependency_member_provenance": [
            {**base,
             "materialized_member": "Lib/site-packages/" + source_member,
             "materialization": "EXACT_BYTES"},
            {**base, "materialized_member": "pywintypes311.dll",
             "materialization": "RELOCATE_EXACT_BYTES"},
        ],
    }
    owners = {"Lib/site-packages/" + source_member: "pywin32"}

    verified, failures = probe._verified_member_provenance(
        root, manifest, owners)

    assert failures == []
    assert set(verified) == {
        "Lib/site-packages/" + source_member, "pywintypes311.dll"}


def test_same_artifact_is_invariant_across_verifier_home_identity(
        tmp_path, monkeypatch):
    payload = b"C:\\Users\\hosted-runner\\native\\source.rs"
    artifact, root, manifest = _privacy_fixture(
        tmp_path, payload, member="Lib/site-packages/demo/native.pyd")
    artifact_sha = builder.sha256_file(artifact)
    monkeypatch.setattr(
        probe, "_private_needles",
        lambda *paths: [b"c:\\users\\local-builder"])
    local = probe.scan_artifact_privacy(
        artifact=artifact, descriptor={}, runtime_manifest=manifest,
        artifact_root=root, evidence_document={})
    monkeypatch.setattr(
        probe, "_private_needles",
        lambda *paths: [b"c:\\users\\hosted-runner"])
    hosted = probe.scan_artifact_privacy(
        artifact=artifact, descriptor={}, runtime_manifest=manifest,
        artifact_root=root, evidence_document={})

    assert builder.sha256_file(artifact) == artifact_sha
    assert local["result"] == hosted["result"] == "PASS"
    assert (local["third_party_build_provenance_observations"]
            == hosted["third_party_build_provenance_observations"])


def test_current_home_injected_after_wheel_install_is_rejected(tmp_path):
    payload = str(Path.home() / "injected" / "state").encode("utf-8")
    artifact, root, manifest = _privacy_fixture(
        tmp_path, payload, member="Lib/site-packages/demo/native.pyd")
    original_sha = builder.sha256_bytes(b"original-wheel-member")
    record = manifest["dependency_member_provenance"][0]
    record["source_member_sha256"] = original_sha
    record["materialized_member_sha256"] = original_sha

    report = probe.scan_artifact_privacy(
        artifact=artifact, descriptor={}, runtime_manifest=manifest,
        artifact_root=root, evidence_document={})

    assert report["dependency_member_provenance"]["result"] == "FAIL"
    assert report["first_party_private_findings"] > 0
    assert report["third_party_build_provenance_observations"]["count"] == 0
    assert report["result"] == "FAIL"


def test_private_native_member_without_member_provenance_is_rejected(tmp_path):
    payload = str(Path.home() / "unproven" / "state").encode("utf-8")
    artifact, root, manifest = _privacy_fixture(
        tmp_path, payload, member="Lib/site-packages/demo/native.pyd",
        include_member_provenance=False)

    report = probe.scan_artifact_privacy(
        artifact=artifact, descriptor={}, runtime_manifest=manifest,
        artifact_root=root, evidence_document={})

    assert report["dependency_member_provenance"]["result"] == "FAIL"
    assert report["first_party_private_findings"] > 0
    assert report["third_party_build_provenance_observations"]["count"] == 0
    assert report["result"] == "FAIL"


@pytest.mark.parametrize(("field", "value"), [
    ("wheel_sha256", "b" * 64),
    ("source_member", "demo/other-native.pyd"),
    ("source_member_sha256", "b" * 64),
    ("materialized_member_sha256", "b" * 64),
    ("dependency", "wrong-owner"),
])
def test_forged_member_provenance_is_rejected(tmp_path, field, value):
    payload = b"C:\\Users\\upstream-builder\\native\\source.rs"
    artifact, root, manifest = _privacy_fixture(
        tmp_path, payload, member="Lib/site-packages/demo/native.pyd")
    manifest["dependency_member_provenance"][0][field] = value

    report = probe.scan_artifact_privacy(
        artifact=artifact, descriptor={}, runtime_manifest=manifest,
        artifact_root=root, evidence_document={})

    assert report["dependency_member_provenance"]["result"] == "FAIL"
    assert report["third_party_build_provenance_observations"]["count"] == 0
    assert report["result"] == "FAIL"


def test_duplicate_member_provenance_is_rejected(tmp_path):
    artifact, root, manifest = _privacy_fixture(
        tmp_path, b"C:\\Users\\upstream-builder\\native\\source.rs",
        member="Lib/site-packages/demo/native.pyd")
    manifest["dependency_member_provenance"].append(
        copy.deepcopy(manifest["dependency_member_provenance"][0]))

    report = probe.scan_artifact_privacy(
        artifact=artifact, descriptor={}, runtime_manifest=manifest,
        artifact_root=root, evidence_document={})

    assert report["dependency_member_provenance"]["result"] == "FAIL"
    assert report["third_party_build_provenance_observations"]["count"] == 0
    assert report["result"] == "FAIL"


def test_first_party_file_cannot_use_dependency_member_provenance(tmp_path):
    member = "console/native.pyd"
    payload = b"C:\\Users\\upstream-builder\\native\\source.rs"
    artifact, root, manifest = _privacy_fixture(
        tmp_path, payload, member=member)

    report = probe.scan_artifact_privacy(
        artifact=artifact, descriptor={}, runtime_manifest=manifest,
        artifact_root=root, evidence_document={})

    assert report["dependency_member_provenance"]["result"] == "FAIL"
    assert report["first_party_private_findings"] > 0
    assert report["third_party_build_provenance_observations"]["count"] == 0
    assert report["result"] == "FAIL"


def test_hash_bound_third_party_documentation_literals_are_reported(tmp_path):
    artifact, root, manifest = _privacy_fixture(
        tmp_path, b"Authorization: Bearer public-documentation-example",
        member="Lib/site-packages/demo/documentation.txt")
    report = probe.scan_artifact_privacy(
        artifact=artifact, descriptor={}, runtime_manifest=manifest,
        artifact_root=root, evidence_document={})
    observations = report["third_party_package_literal_observations"]
    assert observations["count"] == 1
    assert observations["members"] == [{
        "dependency": "demo",
        "classification": "THIRD_PARTY_PACKAGE_LITERAL",
        "member": "Lib/site-packages/demo/documentation.txt",
        "occurrences": 1,
    }]
    assert report["result"] == "PASS"


def test_wrong_source_commit_fails_before_clean_checkout_requirement():
    actual = subprocess.run(
        ["git", "-C", str(REPOSITORY), "rev-parse", "HEAD^{tree}"],
        capture_output=True, text=True, check=True).stdout.strip()
    with pytest.raises(builder.DistributionBuildError, match="wrong source commit"):
        builder._source_identity(REPOSITORY, "0" * 40, actual)
