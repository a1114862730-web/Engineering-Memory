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
from console_runtime import generation_convergence as generations
from console_runtime import windows_installation as windows


VECTOR_BYTES = (b'{"files":[{"path":"a.py","sha256":"e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855","size":0},'
    b'{"path":"b.py","sha256":"2d711642b726b04401627ca9fbac32f5c8530fb1903cc4db02258717921a4881","size":1}],'
    b'"identity_version":"EMH_APPLICATION_SUBTREE_IDENTITY_V1"}\n')
VECTOR_DIGEST = "fa13c8c51fe4554affcd5cdef654cf2acc6395f44c21093b684f50441483f46a"


def test_application_identity_fixed_independent_vector():
    records = json.loads(VECTOR_BYTES)["files"]
    assert hashlib.sha256(VECTOR_BYTES).hexdigest() == VECTOR_DIGEST
    assert artifact.application_identity(records) == {
        "identity_version":"EMH_APPLICATION_SUBTREE_IDENTITY_V1", "file_count":2, "subtree_sha256":VECTOR_DIGEST}
    assert artifact.application_identity(records[::-1])["subtree_sha256"] == VECTOR_DIGEST


@pytest.mark.parametrize("change", ["path", "size", "content", "same-count-replacement"])
def test_application_identity_binds_each_record(change):
    records = json.loads(VECTOR_BYTES)["files"]
    if change == "path": records[0]["path"] = "A.py"
    if change == "size": records[0]["size"] = 1
    if change == "content": records[0]["sha256"] = "0" * 64
    if change == "same-count-replacement": records[0] = {"path":"c.py", "size":1, "sha256":"a"*64}
    assert artifact.application_identity(records)["subtree_sha256"] != VECTOR_DIGEST


@pytest.mark.parametrize("bad", ["empty", "duplicate", "case-collision", "dot", "double-slash", "parent", "absolute",
    "stream", "reserved", "control", "bool-size", "negative-size", "float-size", "string-size", "bad-hash", "self"])
def test_application_records_reject_ambiguous_input(bad):
    records = json.loads(VECTOR_BYTES)["files"]
    if bad == "empty": records=[]
    elif bad == "duplicate": records.append(dict(records[0]))
    elif bad == "case-collision": records[1]["path"]="A.py"
    elif bad in {"bool-size","negative-size","float-size","string-size"}:
        records[0]["size"]={"bool-size":True,"negative-size":-1,"float-size":0.0,"string-size":"0"}[bad]
    elif bad == "bad-hash": records[0]["sha256"]="A"*64
    else:records[0]["path"]={"dot":"a/./b", "double-slash":"a//b", "parent":"../a", "absolute":"/a",
        "stream":"a:b", "reserved":"CON.py", "control":"a\x00b", "self":"runtime-manifest.json"}[bad]
    with pytest.raises(artifact.ArtifactVerificationError):artifact.application_identity(records)


def _application_archive(root, attack=None):
    payload={"python.exe":b"synthetic", "pythonw.exe":b"synthetic", "console/emh.py":b"",
        "console/console_runtime/gateway_lifecycle.py":b"synthetic"}
    files=[{"path":name,"size":len(raw),"sha256":artifact.digest_bytes(raw)} for name,raw in sorted(payload.items())]
    paths=["console/emh.py","console/console_runtime/gateway_lifecycle.py"]
    manifest={"runtime_manifest_version":"EMH_PRIVATE_RUNTIME_MATERIALIZED_V1", "files":files,
        "application_paths":paths,"application_identity":artifact.application_identity([row for row in files if row['path'] in paths])}
    if attack:attack(manifest,payload)
    raw=json.dumps(manifest,sort_keys=True).encode(); archive=root/'extended.zip'
    with zipfile.ZipFile(archive,'w') as packed:
        for name,content in payload.items():packed.writestr(name,content)
        packed.writestr('runtime-manifest.json',raw)
    return archive,artifact.digest_file(archive),artifact.digest_bytes(raw)


@pytest.mark.parametrize("attack", ["count", "bool", "float", "string", "digest", "version", "half", "missing-list",
    "missing-member", "extra-member", "duplicate", "case-collision", "same-count", "changed-bytes", "empty", "null"])
def test_archive_application_extension_is_consumed(tmp_path,attack):
    def mutate(manifest,payload):
        claim=manifest['application_identity'];paths=manifest['application_paths']
        if attack in {'count','bool','float','string'}:claim['file_count']={'count':3,'bool':True,'float':2.0,'string':'2'}[attack]
        elif attack=='digest':claim['subtree_sha256']='0'*64
        elif attack=='version':claim['identity_version']='UNKNOWN'
        elif attack=='half':del claim['subtree_sha256']
        elif attack=='missing-list':del manifest['application_paths']
        elif attack=='missing-member':paths[0]='absent.py'
        elif attack=='extra-member':paths.append('python.exe')
        elif attack=='duplicate':paths.append(paths[0])
        elif attack=='case-collision':paths.append(paths[0].upper())
        elif attack=='same-count':paths[0]='python.exe'
        elif attack=='changed-bytes':payload[paths[0]]=b'changed'
        elif attack=='empty':manifest['application_paths']=[]
        elif attack=='null':manifest['application_identity']=None
    archive,digest,md=_application_archive(tmp_path,mutate)
    # Even permissive legacy compatibility never swallows malformed extensions.
    with pytest.raises(artifact.ArtifactVerificationError):
        artifact.verify_archive(archive,archive_sha256=digest,manifest_sha256=md)


def test_runtime_legacy_and_strict_absence_are_distinct(tiny_artifact):
    archive,digest,md=tiny_artifact
    manifest=artifact.verify_archive(archive,archive_sha256=digest,manifest_sha256=md)
    assert artifact.verify_application_identity(manifest,lambda name:pytest.fail('legacy must not claim new verification')) == {
        'status':'LEGACY_APPLICATION_IDENTITY_NOT_PRESENT'}
    with pytest.raises(artifact.ArtifactVerificationError,match='APPLICATION_IDENTITY_REQUIRED'):
        artifact.verify_archive(archive,archive_sha256=digest,manifest_sha256=md,require_application_identity=True)


@pytest.mark.parametrize("change", ["content", "membership", "identity", "missing-extension", "coherent-rewrite"])
def test_directory_application_verification_and_external_anchor(tmp_path,change):
    archive,digest,md=_application_archive(tmp_path)
    task_root=Path(os.environ['EMH_SC_TEST_ROOT']);root=task_root/'ctl'/('v-'+uuid.uuid4().hex[:8])
    windows.protect_new_directory(root)
    with windows.path_guard(root):pass
    target=artifact.materialize(archive,archive_sha256=digest,manifest_sha256=md,destination_parent=root,require_application_identity=True)
    with windows.path_guard(target):artifact.verify_directory(target,manifest_sha256=md,require_application_identity=True)
    manifest_path=target/'runtime-manifest.json';manifest=json.loads(manifest_path.read_bytes())
    if change=='content':(target/'console/emh.py').write_bytes(b'changed')
    if change=='membership':manifest['application_paths'][0]='python.exe'
    if change=='identity':manifest['application_identity']['file_count']=True
    if change=='missing-extension':
        del manifest['application_paths'];del manifest['application_identity']
    if change=='coherent-rewrite':
        (target/'console/emh.py').write_bytes(b'changed')
        for row in manifest['files']:
            if row['path']=='console/emh.py':row.update(size=7,sha256=artifact.digest_bytes(b'changed'))
        manifest['application_identity']=artifact.application_identity([row for row in manifest['files'] if row['path'] in manifest['application_paths']])
    if change!='content':manifest_path.write_text(json.dumps(manifest))
    with windows.path_guard(target),pytest.raises(artifact.ArtifactVerificationError):
        artifact.verify_directory(target,manifest_sha256=md,require_application_identity=True)
    if change in {'membership','identity','missing-extension'}:
        # Also reach the application gate using this negative fixture's new
        # manifest anchor; the original anchor above remains independently strict.
        with windows.path_guard(target),pytest.raises(artifact.ArtifactVerificationError):
            artifact.verify_directory(target,manifest_sha256=artifact.digest_file(manifest_path),require_application_identity=True)


def test_byte_recomputation_does_not_trust_manifest_agreement():
    records=json.loads(VECTOR_BYTES)['files']
    manifest={'application_paths':[row['path'] for row in records], 'files':records,
        'application_identity':artifact.application_identity(records)}
    with pytest.raises(artifact.ArtifactVerificationError,match='APPLICATION_MEMBER_CHANGED'):
        artifact.verify_application_identity(manifest,lambda name:b'forged',required=True)


def test_generation_contract_is_bound_to_recomputed_application_bytes(tmp_path):
    payload = {
        "python.exe": b"synthetic", "pythonw.exe": b"synthetic",
        "console/emh.py": b"entry",
        "console/console_runtime/gateway_lifecycle.py": b"gateway-lifecycle",
        "console/console_runtime/installation.py": b"installation",
        "console/console_runtime/server.py": b"server",
        "console/console_runtime/resident.py": b"resident",
        "console/console_runtime/tunnel_resident.py": b"tunnel",
    }
    files = [{"path": name, "size": len(raw), "sha256": artifact.digest_bytes(raw)}
             for name, raw in sorted(payload.items())]
    application_paths = sorted(payload)
    identity = artifact.application_identity(files)
    source = {"repository": "Engineering-Memory", "commit": "a" * 40,
              "tree": "b" * 40}
    contract = generations.build_artifact_contract(
        source=source, files=files, application_identity=identity)
    manifest = {"runtime_manifest_version": "EMH_PRIVATE_RUNTIME_MATERIALIZED_V1",
        "source": source, "files": files, "application_paths": application_paths,
        "application_identity": identity, "production_generation_contract": contract}
    raw = json.dumps(manifest, sort_keys=True).encode()
    archive = tmp_path / "generation.zip"
    with zipfile.ZipFile(archive, "w") as packed:
        for name, content in payload.items():
            packed.writestr(name, content)
        packed.writestr("runtime-manifest.json", raw)
    verified = artifact.verify_archive(
        archive, archive_sha256=artifact.digest_file(archive),
        manifest_sha256=artifact.digest_bytes(raw), require_application_identity=True)
    with zipfile.ZipFile(archive) as packed:
        assert artifact.verify_generation_contract(
            verified, packed.read, require_v2=True) == contract
        forged = dict(verified)
        forged["application_identity"] = dict(verified["application_identity"])
        forged["application_identity"]["subtree_sha256"] = "f" * 64
        with pytest.raises(artifact.ArtifactVerificationError):
            artifact.verify_generation_contract(forged, packed.read, require_v2=True)


def test_baseline_v1_reader_accepts_extended_shape_without_claiming_new_check(tmp_path):
    import subprocess,types
    baseline='29f97c0a6677c3b6afd47310638b357b0b3903c3'
    source=subprocess.run(['git','-C',str(Path(__file__).resolve().parents[2]),'show',
        baseline+':console/console_runtime/artifact_verification.py'],capture_output=True,check=True).stdout
    old=types.ModuleType('old_artifact_reader');exec(compile(source,'baseline-artifact-verification','exec'),old.__dict__)
    archive,digest,md=_application_archive(tmp_path)
    result=old.verify_archive(archive,archive_sha256=digest,manifest_sha256=md)
    assert result['application_identity']['file_count']==2
    assert not hasattr(old,'verify_application_identity')
    # This executes old Python reader logic over synthetic bytes, not an old
    # interpreter/runtime binary or any installation/rollback operation.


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
    task_root = Path(os.environ["EMH_SC_TEST_ROOT"]).resolve(strict=True)
    with windows.path_guard(task_root):
        root = task_root / "ctl" / ("v-" + uuid.uuid4().hex)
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
        assert root.resolve(strict=True).parent == task_root / "ctl"
        assert root.name.startswith("v-")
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
    task_root = Path(os.environ["EMH_SC_TEST_ROOT"]).resolve(strict=True)
    with windows.path_guard(task_root):
        root = task_root / "ctl" / ("v-" + uuid.uuid4().hex)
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
        assert root.resolve(strict=True).parent == task_root / "ctl"
        assert root.name.startswith("v-")
        if link.is_symlink():
            link.unlink()
        windows.assert_regular(root)
        shutil.rmtree(root)
