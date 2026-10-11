"""Legacy transport admission never falls through from modern admission."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "console"))
from console_runtime import legacy_tunnel_transport as legacy


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    selection = tmp_path / "selection.json"
    profile = tmp_path / "profile.json"
    record = {"version": "EMH_INSTALLATION_SELECTION_V1", "pending": None,
              "current": {"selection_id": "old", "layout": "legacy", "port": 8790,
                          "task_name": "EMH-MCP-Gateway", "artifact": {
                              "archive_sha256": "a" * 64, "manifest_sha256": "b" * 64},
                          "roots": {"runtime_root": str(tmp_path), "install_root": str(tmp_path)}}}
    selection.write_text(json.dumps(record))
    config = {"control_plane": {"tunnel_id": "existing", "base_url": "https://api.openai.com"},
              "mcp": {"server_urls": [{"channel": "main", "url": legacy.TARGET}]},
              "health": {"listen_addr": "127.0.0.1:0"}}
    profile.write_text(json.dumps(config))
    c = {"selection_path": str(selection), "selection_sha256": legacy.digest(selection),
         "selection_id": "old", "archive_sha256": "a" * 64,
         "manifest_sha256": "b" * 64, "run_dir": str(tmp_path),
         "profile_path": str(profile), "profile_sha256": legacy.digest(profile),
         "tunnel_id": "existing"}
    monkeypatch.setattr(legacy.artifacts, "verify_directory", lambda *a, **k: {})
    return c, record, config


def test_exact_legacy_selection_and_target_admitted(fixture):
    c, _, _ = fixture
    legacy.verify_selection(c)
    legacy.verify_profile(c)


@pytest.mark.parametrize("change", ["modern", "pending", "other_selection", "port", "manifest"])
def test_selection_cannot_cross_authority_boundary(fixture, change):
    c, record, _ = fixture
    if change == "modern":
        record["version"] = "EMH_INSTALLATION_SELECTION_V3"
    elif change == "pending":
        record["pending"] = {"kind": "start"}
    elif change == "other_selection":
        record["current"]["selection_id"] = "new"
    elif change == "port":
        record["current"]["port"] = 8787
    else:
        record["current"]["artifact"]["manifest_sha256"] = "c" * 64
    Path(c["selection_path"]).write_text(json.dumps(record))
    c["selection_sha256"] = legacy.digest(c["selection_path"])
    with pytest.raises(legacy.CompatibilityError):
        legacy.verify_selection(c)


def test_modern_generation_never_uses_legacy(fixture, monkeypatch):
    c, _, _ = fixture
    monkeypatch.setattr(legacy.artifacts, "verify_directory",
                        lambda *a, **k: {"production_generation_contract": {}})
    with pytest.raises(legacy.CompatibilityError, match="MODERN_CARRIER_NOT_LEGACY"):
        legacy.verify_selection(c)


@pytest.mark.parametrize("change", ["target", "second_service", "tunnel", "control_plane", "health"])
def test_config_change_never_expands_transport(fixture, change):
    c, _, config = fixture
    if change == "target":
        config["mcp"]["server_urls"][0]["url"] = "http://127.0.0.1:8787/mcp"
    elif change == "second_service":
        config["mcp"]["server_urls"].append({"channel": "extra", "url": legacy.TARGET})
    elif change == "tunnel":
        config["control_plane"]["tunnel_id"] = "new"
    elif change == "control_plane":
        config["control_plane"]["base_url"] = "https://example.invalid"
    else:
        config["health"]["listen_addr"] = "0.0.0.0:8080"
    Path(c["profile_path"]).write_text(json.dumps(config))
    c["profile_sha256"] = legacy.digest(c["profile_path"])
    with pytest.raises(legacy.CompatibilityError):
        legacy.verify_profile(c)


def test_original_digest_catches_changed_profile(fixture):
    c, _, _ = fixture
    Path(c["profile_path"]).write_text("{}")
    with pytest.raises(legacy.CompatibilityError, match="PROFILE_CHANGED"):
        legacy.verify_profile(c)


def test_contract_mismatch_fails_before_parsing(tmp_path):
    path = tmp_path / "contract.json"
    path.write_text("not json")
    with pytest.raises(legacy.CompatibilityError, match="CONTRACT_CHANGED"):
        legacy.load_contract(path, "0" * 64)


def test_validation_failure_never_reads_credential_or_spawns(fixture, monkeypatch):
    c, _, _ = fixture
    c["bound_files"] = []
    c["runtime_key_file"] = c["profile_path"]
    from contextlib import nullcontext
    monkeypatch.setattr(legacy.windows, "path_guard", lambda p: nullcontext())
    monkeypatch.setattr(legacy, "verify", lambda c: (_ for _ in ()).throw(legacy.CompatibilityError("changed")))
    def forbidden(*a, **k):
        pytest.fail("credential or spawn reached after refusal")
    monkeypatch.setattr(legacy.resident, "read_generic_credential", forbidden)
    monkeypatch.setattr(legacy.subprocess, "Popen", forbidden)
    with pytest.raises(legacy.CompatibilityError, match="changed"):
        legacy.run(c)


def test_task_generator_changes_only_action(tmp_path):
    ns = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
    xml = '<Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task"><Principals><Principal id="Owner"/></Principals><Settings><Enabled>true</Enabled></Settings><Actions><Exec><Command>old</Command><Arguments>old</Arguments><WorkingDirectory>old</WorkingDirectory></Exec></Actions></Task>'
    c = {"pythonw": str(tmp_path / "pythonw.exe"), "source_root": str(tmp_path)}
    result = ET.fromstring(legacy.task_xml(xml, c, tmp_path / "contract.json", "a" * 64))
    original = ET.fromstring(xml)
    for part in ("Principals", "Settings"):
        assert ET.tostring(result.find(ns + part)) == ET.tostring(original.find(ns + part))
    args = result.find(".//" + ns + "Arguments").text
    assert "-E -s -B -m console_runtime.legacy_tunnel_transport run" in args
    assert "--contract-sha256" in args
    assert "generation" not in args


def test_real_module_help_needs_no_credentials():
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run([sys.executable, "-E", "-s", "-B", "-m",
                             "console_runtime.legacy_tunnel_transport", "--help"],
                            cwd=root / "console", capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert "--contract-sha256" in result.stdout


def test_environment_cannot_override_identity_or_inject_another_credential(monkeypatch):
    for key in ("CONTROL_PLANE_API_KEY", "OPENAI_API_KEY", "MCP_SERVER_URLS",
                "CONTROL_PLANE_TUNNEL_ID", "PYTHONPATH", "HTTP_PROXY"):
        monkeypatch.setenv(key, "untrusted")
    environment = legacy.child_environment("synthetic-only")
    assert environment[legacy.resident.ACTOR_BEARER_ENV] == "Bearer synthetic-only"
    assert not any(value == "untrusted" for value in environment.values())


@pytest.fixture
def admission_world(fixture, monkeypatch):
    """In-memory Windows ACLs; never change real path ACLs or task definitions."""
    from contextlib import contextmanager
    import win32security as security
    c, _, _ = fixture
    c.update(bound_files=[], runtime_key_file=c['profile_path'])
    paths = [Path(c['profile_path']), Path(c['run_dir']) / 'second-input']
    paths[1].write_text('synthetic')
    owner = legacy.windows.current_sid()
    good = security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        'O:%sD:P(A;;FA;;;%s)' % (owner, owner), 1)
    bad = security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        'O:%sD:P(A;;FA;;;%s)(A;;FA;;;AU)' % (owner, owner), 1)
    descriptors = {str(p): good for p in paths}
    monkeypatch.setattr(security, 'GetNamedSecurityInfo', lambda path, *a: descriptors[path])
    entered = []
    @contextmanager
    def guard(path):
        entered.append(str(path))
        legacy.windows.assert_acl(path)
        yield
    monkeypatch.setattr(legacy.windows, 'path_guard', guard)
    monkeypatch.setattr(legacy, 'startup_paths', lambda c, p=None: paths)
    monkeypatch.setattr(legacy, 'verify', lambda c: legacy.verify_profile(c))
    return c, paths, descriptors, good, bad, entered


def test_inspect_collects_all_refusals_without_state_write(admission_world, monkeypatch, capsys):
    c, paths, descriptors, _, bad, _ = admission_world
    for path in paths:
        descriptors[str(path)] = bad
    monkeypatch.setattr(legacy, 'load_contract', lambda *a: c)
    monkeypatch.setattr(legacy.resident, '_log', lambda *a, **k: pytest.fail('runtime write'))
    assert legacy.main(['inspect', '--contract', 'synthetic', '--contract-sha256', 'a'*64]) == 2
    result = json.loads(capsys.readouterr().out)
    assert len(result['admission']['paths']) == 2
    assert all(x['error_code'] == 'CROSS_USER_WRITABLE_PATH' for x in result['admission']['paths'])
    assert result['admission']['runtime_mutation'] is False


def test_qualified_paths_pass_original_guard(admission_world):
    c, paths, _, _, _, entered = admission_world
    with legacy.startup_admission(c) as report:
        assert report['identity'] == 'PASS'
        assert all(x['status'] == 'PASS' for x in report['paths'])
    assert entered == [str(p) for p in paths]


def test_bad_path_refuses_registration_before_backup_or_task_access(admission_world, monkeypatch, tmp_path):
    c, paths, descriptors, _, bad, _ = admission_world
    descriptors[str(paths[0])] = bad
    monkeypatch.setattr(legacy.windows, 'Scheduler', lambda: pytest.fail('task access before admission'))
    backup = tmp_path / 'must-not-exist.json'
    with pytest.raises(legacy.StartupAdmissionError):
        legacy.register(c, 'synthetic', 'a'*64, 'old', backup)
    assert not backup.exists()


@pytest.mark.parametrize('drift', ['path_acl', 'profile_bytes', 'identity'])
def test_run_rechecks_after_successful_registration(admission_world, monkeypatch, drift):
    c, paths, descriptors, _, bad, _ = admission_world
    # Isolate scheduler mutation but run the real shared registration admission.
    monkeypatch.setattr(legacy, '_register_admitted', lambda *a: {'registered': True})
    assert legacy.register(c, 'synthetic', 'a'*64, 'old', 'unused')['registered']
    if drift == 'path_acl':
        descriptors[str(paths[0])] = bad
    elif drift == 'profile_bytes':
        Path(c['profile_path']).write_text('{}')
    else:
        monkeypatch.setattr(legacy, 'verify', lambda c: (_ for _ in ()).throw(
            legacy.CompatibilityError('GATEWAY_PROCESS_CHANGED')))
    def forbidden(*a, **k):
        pytest.fail('credential/spawn/log reached after drift')
    monkeypatch.setattr(legacy.resident, 'read_generic_credential', forbidden)
    monkeypatch.setattr(legacy.resident, '_log', forbidden)
    monkeypatch.setattr(legacy.subprocess, 'Popen', forbidden)
    with pytest.raises(legacy.CompatibilityError):
        legacy.run(c)


def test_real_inventory_includes_outputs_contract_and_missing_leaf(fixture, tmp_path):
    c, _, config = fixture
    config['health']['url_file'] = str(tmp_path / 'absent-health.url')
    config['pid'] = {'file': str(tmp_path / 'absent.pid')}
    Path(c['profile_path']).write_text(json.dumps(config))
    c.update(profile_sha256=legacy.digest(c['profile_path']),
             runtime_key_file=str(tmp_path / 'key'), bound_files=[])
    paths = legacy.startup_paths(c, tmp_path / 'contract.json')
    for name in ['absent-health.url', 'absent.pid', 'contract.json', 'incarnation.json', legacy.resident.LOG_FILE]:
        assert tmp_path / name in paths
    assert not (tmp_path / 'absent-health.url').exists()


def test_missing_output_guard_uses_existing_parent_without_creation(fixture, monkeypatch, tmp_path):
    from contextlib import contextmanager
    c, _, _ = fixture
    leaf = tmp_path / 'not-created' / 'health.url'
    observed = []
    @contextmanager
    def guard(path):
        observed.append(path)
        yield
    monkeypatch.setattr(legacy, 'startup_paths', lambda *a: [leaf])
    monkeypatch.setattr(legacy.windows, 'path_guard', guard)
    monkeypatch.setattr(legacy, 'verify', lambda c: None)
    with legacy.startup_admission(c):
        pass
    assert observed == [tmp_path]
    assert not leaf.parent.exists()


@pytest.mark.parametrize('flags,rejected', [(0, True), (3, True), (11, False), (19, True)])
def test_original_acl_predicate_distinguishes_inherit_only(monkeypatch, flags, rejected):
    import win32security as security
    owner = legacy.windows.current_sid()
    descriptor = security.SECURITY_DESCRIPTOR()
    descriptor.SetSecurityDescriptorOwner(security.ConvertStringSidToSid(owner), False)
    acl = security.ACL()
    acl.AddAccessAllowedAceEx(security.ACL_REVISION, flags, 0x1f01ff,
                             security.ConvertStringSidToSid('S-1-5-11'))
    descriptor.SetSecurityDescriptorDacl(True, acl, False)
    monkeypatch.setattr(security, 'GetNamedSecurityInfo', lambda *a: descriptor)
    if rejected:
        with pytest.raises(legacy.windows.WindowsInstallationError, match='CROSS_USER_WRITABLE_PATH'):
            legacy.windows.assert_acl(Path('synthetic'), ancestor=True)
    else:
        legacy.windows.assert_acl(Path('synthetic'), ancestor=True)


def protected_contract():
    root = Path.home() / '.emh-legacy-transport'
    c = dict.fromkeys(legacy.FIELDS | legacy.PROTECTED_FIELDS, None)
    c.update(version=legacy.PROTECTED_VERSION, owner_authorization_ref='synthetic-owner',
             deployment_root=str(root), actor_credential_target='EMH/WEB_CHATGPT',
             profile='emh-managed')
    for key, rel in {'runtime_key_file':'secrets/openai-tunnel-runtime.key',
                     'profile_path':'config/emh-managed.yaml', 'source_root':'app',
                     'run_dir':'state','pythonw':'runtime/pythonw.exe',
                     'tunnel_client':'client/tunnel-client.exe','launcher_path':'app/launcher.py',
                     'deployment_manifest':'deployment-manifest.json'}.items():
        c[key] = str(root / rel)
    c['bound_files'] = [{'path':c[k], 'sha256':'a'*64} for k in ['pythonw','tunnel_client']]
    c['trusted_release'] = {'repository':'openai/tunnel-client','tag':'v0.0.11',
                            'archive_sha256':'b'*64,'executable_sha256':'a'*64}
    return c


def test_protected_contract_explicitly_binds_new_paths(tmp_path):
    c = protected_contract()
    p = tmp_path / 'contract.json'; p.write_text(json.dumps(c))
    assert legacy.load_contract(p, legacy.digest(p)) == c


@pytest.mark.parametrize('key', ['deployment_root','runtime_key_file','profile_path','run_dir',
                               'pythonw','source_root','tunnel_client','launcher_path'])
def test_protected_contract_never_falls_back_to_external_paths(tmp_path, key):
    c = protected_contract(); c[key] = str(tmp_path / 'outside')
    p = tmp_path / 'contract.json'; p.write_text(json.dumps(c))
    with pytest.raises(legacy.CompatibilityError):
        legacy.load_contract(p, legacy.digest(p))


def test_protected_manifest_closure_rejects_extra_code(tmp_path, monkeypatch):
    root = tmp_path
    for name in ['runtime','app','client']:
        (root/name).mkdir()
    module = root/'app/console/console_runtime/legacy_tunnel_transport.py'
    module.parent.mkdir(parents=True);module.write_text('synthetic')
    c = {'version':legacy.PROTECTED_VERSION,'source_root':str(root/'app'),
         'source_commit':'1'*40,'deployment_root':str(root),'pythonw':str(root/'runtime/pythonw.exe'),
         'deployment_manifest':str(root/'manifest.json'),
         'bound_files':[{'path':str(module),'sha256':legacy.digest(module)}]}
    Path(c['deployment_manifest']).write_text(json.dumps({'version':legacy.PROTECTED_VERSION,
        'source_commit':c['source_commit'],'files':c['bound_files']}))
    c['deployment_manifest_sha256']=legacy.digest(c['deployment_manifest'])
    monkeypatch.setattr(legacy,'__file__',str(module))
    monkeypatch.setattr(legacy.sys,'executable',str(root/'runtime/python.exe'))
    legacy.verify_source(c)
    (root/'app/extra.py').write_text('unlisted')
    with pytest.raises(legacy.CompatibilityError,match='DEPLOYMENT_CLOSURE_CHANGED'):
        legacy.verify_source(c)
