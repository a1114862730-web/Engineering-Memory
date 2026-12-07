"""Explicit, digest-bound legacy host transport; never a generation fallback.

Owner-authorized compatibility with a verified V1 legacy Gateway. Authentication
and child lifetime follow tunnel_resident at 502a751f300bfa45fca57ceec825e96eaa5b4957.
This entry has no Candidate, Canonical, approval or installation mutation API.
"""
import argparse
from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET

from . import artifact_verification as artifacts
from . import tunnel_resident as resident
from . import windows_installation as windows

VERSION = "EMH_EXPLICIT_LEGACY_HOST_TRANSPORT_V1"
PROTECTED_VERSION = "EMH_PROTECTED_LEGACY_HOST_TRANSPORT_V1"
PROTECTED_FIELDS = {"deployment_root", "deployment_manifest", "deployment_manifest_sha256",
                    "gateway_runtime_root", "launcher_path"}
TASK = "EMH-MCP-Tunnel"
TARGET = "http://127.0.0.1:8790/mcp"
FIELDS = {"version", "owner_authorization_ref", "selection_path", "selection_sha256",
          "selection_id", "manifest_sha256", "archive_sha256", "source_root",
          "source_commit", "profile", "profile_path", "profile_sha256", "tunnel_id",
          "runtime_key_file", "actor_credential_target", "tunnel_client", "pythonw",
          "bound_files", "trusted_release", "run_dir"}


class CompatibilityError(RuntimeError):
    pass


class StartupAdmissionError(CompatibilityError):
    def __init__(self, report):
        super().__init__("STARTUP_ADMISSION_REFUSED")
        self.report = report


def require(value, code):
    if not value:
        raise CompatibilityError(code)


def digest(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def load_contract(path, expected_digest):
    require(artifacts.valid_digest(expected_digest), "CONTRACT_DIGEST_REQUIRED")
    require(digest(path) == expected_digest, "CONTRACT_CHANGED")
    c = json.loads(Path(path).read_bytes())
    protected = c.get("version") == PROTECTED_VERSION if isinstance(c, dict) else False
    require(isinstance(c, dict) and set(c) == (FIELDS | PROTECTED_FIELDS if protected else FIELDS)
            and c["version"] in (VERSION, PROTECTED_VERSION),
            "CONTRACT_SHAPE_INVALID")
    require(isinstance(c["owner_authorization_ref"], str) and c["owner_authorization_ref"],
            "OWNER_AUTHORIZATION_REFERENCE_REQUIRED")
    require(c["actor_credential_target"] == "EMH/WEB_CHATGPT", "ACTOR_SOURCE_CHANGED")
    require(resident.PROFILE_PATTERN.fullmatch(c["profile"] or ""), "PROFILE_INVALID")
    if protected:
        root = Path(c["deployment_root"])
        require(root == Path.home() / ".emh-legacy-transport", "DEPLOYMENT_ROOT_CHANGED")
        for key, relative in {"runtime_key_file": "secrets/openai-tunnel-runtime.key",
                              "profile_path": "config/emh-managed.yaml",
                              "source_root": "app", "run_dir": "state",
                              "pythonw": "runtime/pythonw.exe",
                              "tunnel_client": "client/tunnel-client.exe",
                              "launcher_path": "app/launcher.py",
                              "deployment_manifest": "deployment-manifest.json"}.items():
            require(Path(c[key]) == root / relative, "DEPLOYMENT_PATH_CHANGED")
    else:
        require(Path(c["runtime_key_file"]).resolve() == resident.DEFAULT_RUNTIME_KEY_FILE.resolve(),
                "CREDENTIAL_SOURCE_CHANGED")
        require(Path(c["profile_path"]).resolve() ==
                Path.home() / "AppData/Roaming/tunnel-client" / (c["profile"] + ".yaml"),
                "PROFILE_LOCATION_CHANGED")
    require(isinstance(c["bound_files"], list) and c["bound_files"], "FILE_BINDINGS_REQUIRED")
    paths = [item.get("path") for item in c["bound_files"]]
    require(len(set(paths)) == len(paths), "DUPLICATE_FILE_BINDING")
    require({c["tunnel_client"], c["pythonw"]}.issubset(paths), "EXECUTABLE_BINDING_REQUIRED")
    release = c["trusted_release"]
    require(release.get("repository") == "openai/tunnel-client" and
            release.get("tag") == "v0.0.11" and
            artifacts.valid_digest(release.get("archive_sha256")) and
            release.get("executable_sha256") == next(
                x["sha256"] for x in c["bound_files"] if x["path"] == c["tunnel_client"]),
            "RELEASE_PROVENANCE_REQUIRED")
    return c


def verify_selection(c):
    require(digest(c["selection_path"]) == c["selection_sha256"], "SELECTION_CHANGED")
    record = json.loads(Path(c["selection_path"]).read_bytes())
    require(record.get("version") == "EMH_INSTALLATION_SELECTION_V1" and
            record.get("pending") is None, "EXPLICIT_LEGACY_SELECTION_REQUIRED")
    current = record.get("current") or {}
    require(current.get("selection_id") == c["selection_id"] and
            current.get("layout") == "legacy" and current.get("port") == 8790 and
            current.get("task_name") == "EMH-MCP-Gateway", "LEGACY_GATEWAY_IDENTITY_CHANGED")
    require(current.get("artifact") == {"archive_sha256": c["archive_sha256"],
                                        "manifest_sha256": c["manifest_sha256"]},
            "ARTIFACT_ANCHOR_CHANGED")
    require(current["roots"]["runtime_root"] == c.get("gateway_runtime_root", c["run_dir"]),
            "RUNTIME_ROOT_CHANGED")
    root = Path(current["roots"]["install_root"])
    manifest = artifacts.verify_directory(root, manifest_sha256=c["manifest_sha256"])
    require("production_generation_contract" not in manifest, "MODERN_CARRIER_NOT_LEGACY")
    return current


def verify_profile(c):
    require(digest(c["profile_path"]) == c["profile_sha256"], "PROFILE_CHANGED")
    p = json.loads(Path(c["profile_path"]).read_bytes())
    require(p.get("control_plane", {}).get("tunnel_id") == c["tunnel_id"] and
            p["control_plane"].get("base_url") == "https://api.openai.com",
            "REMOTE_IDENTITY_CHANGED")
    require(p.get("mcp", {}).get("server_urls") == [{"channel": "main", "url": TARGET}],
            "FORWARD_TARGET_CHANGED")
    health = p.get("health", {}).get("listen_addr", "")
    require(health.startswith("127.0.0.1:"), "NON_LOOPBACK_HEALTH_FORBIDDEN")
    if c.get("version") == PROTECTED_VERSION:
        require(p["control_plane"].get("api_key") == "file:" + c["runtime_key_file"],
                "CREDENTIAL_REFERENCE_CHANGED")
        require(p["health"].get("url_file") == str(Path(c["run_dir"]) / "health.url"),
                "HEALTH_PATH_CHANGED")


def verify_source(c):
    root = Path(c["source_root"]).resolve()
    require(root == Path(__file__).resolve().parents[2], "SOURCE_ROOT_CHANGED")
    if c.get("version") == PROTECTED_VERSION:
        require(digest(c["deployment_manifest"]) == c["deployment_manifest_sha256"],
                "DEPLOYMENT_MANIFEST_CHANGED")
        manifest = json.loads(Path(c["deployment_manifest"]).read_bytes())
        require(manifest == {"version": PROTECTED_VERSION, "source_commit": c["source_commit"],
                             "files": c["bound_files"]}, "DEPLOYMENT_MANIFEST_BINDING_CHANGED")
        require(Path(sys.executable).parent == Path(c["pythonw"]).parent,
                "INTERPRETER_ORIGIN_CHANGED")
        expected = {Path(item["path"]) for item in c["bound_files"]}
        actual = set()
        for name in ("runtime", "app", "client"):
            actual.update(p for p in (Path(c["deployment_root"]) / name).rglob("*") if p.is_file())
        require(actual == expected, "DEPLOYMENT_CLOSURE_CHANGED")
        return
    def git(*args):
        p = subprocess.run(["git", "--no-optional-locks", "-C", str(root), *args],
                           capture_output=True, text=True, timeout=15, check=True)
        return p.stdout.strip()
    require(git("rev-parse", "HEAD") == c["source_commit"], "SOURCE_COMMIT_CHANGED")
    require(not git("status", "--porcelain", "--untracked-files=all"), "SOURCE_NOT_CLEAN")


def verify_files(c):
    for item in c["bound_files"]:
        require(set(item) == {"path", "sha256"} and artifacts.valid_digest(item["sha256"]),
                "FILE_BINDING_INVALID")
        windows.assert_regular(Path(item["path"]))
        require(digest(item["path"]) == item["sha256"], "COMPONENT_CHANGED")


def verify(c):
    verify_source(c)
    verify_files(c)
    current = verify_selection(c)
    verify_profile(c)
    windows.assert_regular(Path(c["runtime_key_file"]))
    require(Path(c["runtime_key_file"]).is_file(), "RUNTIME_KEY_SOURCE_UNAVAILABLE")
    scheduler = windows.Scheduler()
    task = scheduler.observe("EMH-MCP-Gateway")
    require(task and task["identity"] == current["task_identity"], "GATEWAY_TASK_CHANGED")
    runtime = json.loads((Path(c["selection_path"]).parent / "incarnation.json").read_bytes())
    require(runtime["selection_id"] == c["selection_id"] and
            windows.listener_pids(8790) == [runtime["process"]["pid"]], "GATEWAY_NOT_READY")
    with windows.ProcessHandle(runtime["process"]["pid"]) as process:
        require(process.identity() == runtime["process"] and not process.exited(),
                "GATEWAY_PROCESS_CHANGED")


def startup_paths(c, contract_path=None):
    """Inventory actual input/output paths without consuming secret contents."""
    paths = [Path(c[key]) for key in ("selection_path", "profile_path", "runtime_key_file")]
    paths.extend(Path(item["path"]) for item in c["bound_files"])
    paths.extend([Path(c["selection_path"]).parent / "incarnation.json",
                  Path(c["run_dir"]), Path(c["run_dir"]) / resident.LOG_FILE])
    if contract_path is not None:
        paths.append(Path(contract_path))
    if c.get("version") == PROTECTED_VERSION:
        paths.extend([Path(c["deployment_manifest"]), Path(c["run_dir"]) / "tmp",
                      Path(c["run_dir"]) / "com-cache"])
    # The interpreter's imported libraries are executable input too. Resolve the
    # base interpreter alias; no live filesystem redirect is accepted by guards.
    for directory in (Path(sys.base_prefix).resolve() / "Lib",
                      Path(sys.base_prefix).resolve() / "DLLs",
                      Path(sys.prefix) / "Lib" / "site-packages"):
        if directory.exists():
            paths.append(directory)
    # This reads configuration only, never the referenced credential file.
    require(digest(c["profile_path"]) == c["profile_sha256"], "PROFILE_CHANGED")
    profile = json.loads(Path(c["profile_path"]).read_bytes())
    for section, field in (("health", "url_file"), ("health", "unix_socket"),
                           ("pid", "file"), ("log", "file")):
        value = profile.get(section, {}).get(field)
        if value and value not in ("stdout", "stderr"):
            path = Path(value)
            require(path.is_absolute(), "ABSOLUTE_RUNTIME_PATH_REQUIRED")
            paths.append(path)
    return list(dict.fromkeys(paths))


@contextmanager
def startup_admission(c, contract_path=None):
    """Same fresh, read-only admission for inspect/register/run; hold on use."""
    report = {"paths": [], "identity": "NOT_CHECKED", "runtime_mutation": False}
    with ExitStack() as stack:
        for path in startup_paths(c, contract_path):
            row = {"path": str(path), "status": "PASS"}
            try:
                # Missing output leaves are not created by preflight. Their
                # complete existing ancestry must qualify before later creation.
                guarded = path
                while not guarded.exists():
                    require(guarded.parent != guarded, "PATH_ANCESTRY_UNAVAILABLE")
                    guarded = guarded.parent
                stack.enter_context(windows.path_guard(guarded))
                row["guarded_path"] = str(guarded)
            except Exception as exc:
                row.update(status="REFUSED", error_code=(str(exc) if isinstance(
                    exc, windows.WindowsInstallationError) else type(exc).__name__))
            report["paths"].append(row)
        if any(row["status"] != "PASS" for row in report["paths"]):
            raise StartupAdmissionError(report)
        verify(c)
        report["identity"] = "PASS"
        yield report


def task_xml(original_xml, c, contract_path, contract_digest):
    ns = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
    tree = ET.fromstring(original_xml)
    actions = tree.find(ns + "Actions")
    require(actions is not None and len(actions) == 1 and actions[0].tag == ns + "Exec",
            "TASK_ACTION_SHAPE_CHANGED")
    action = actions[0]
    args = ["-E", "-s", "-B", "-m", "console_runtime.legacy_tunnel_transport", "run",
            "--contract", str(Path(contract_path).resolve()),
            "--contract-sha256", contract_digest]
    if c.get("version") == PROTECTED_VERSION:
        args = ["-E", "-s", "-B", c["launcher_path"], "run", "--contract",
                str(Path(contract_path).resolve()), "--contract-sha256", contract_digest]
    for name, value in (("Command", c["pythonw"]), ("Arguments", subprocess.list2cmdline(args)),
                        ("WorkingDirectory", str(Path(c["source_root"]) / "console"))):
        node = action.find(ns + name)
        if node is None:
            node = ET.SubElement(action, ns + name)
        node.text = value
    return ET.tostring(tree, encoding="unicode")


def register(c, path, contract_digest, expected_identity, backup):
    with startup_admission(c, path):
        return _register_admitted(c, path, contract_digest, expected_identity, backup)


def _register_admitted(c, path, contract_digest, expected_identity, backup):
    scheduler = windows.Scheduler()
    before = scheduler.observe(TASK)
    require(before and before["identity"] == expected_identity and not before["instances"],
            "TASK_NOT_EXACT_AND_QUIESCENT")
    task = scheduler.task(TASK)
    old_xml, old_security = task.Xml, task.GetSecurityDescriptor(5)
    with Path(backup).open("x", encoding="utf-8") as stream:
        json.dump({"xml": old_xml, "security_descriptor": old_security,
                   "identity": expected_identity, "enabled": before["enabled"]}, stream)
    xml = task_xml(old_xml, c, path, contract_digest)
    scheduler.assert_folder_boundary()
    # Only replace this existing task definition. Preserve its security descriptor.
    scheduler.enable(TASK, expected_identity, False)
    require(scheduler.observe(TASK)["identity"] == expected_identity, "TASK_DRIFT")
    scheduler.folder.RegisterTask(TASK, xml, 4, windows.current_sid(), None, 3, old_security)
    after = scheduler.observe(TASK)
    planned = scheduler.plan(xml)
    require(after["definition_identity"] == planned["identity"], "TASK_DEFINITION_READBACK_FAILED")
    require(task.GetSecurityDescriptor(5) == old_security, "TASK_SECURITY_CHANGED")
    scheduler.enable(TASK, after["identity"], before["enabled"])
    return {"task": TASK, "identity": after["identity"], "registered": True}


def child_environment(credential):
    # Profile identity must not be overridden by inherited provider/MCP settings.
    allowed = {"systemroot", "windir", "comspec", "path", "pathext", "temp", "tmp",
               "userprofile", "appdata", "localappdata", "homedrive", "homepath",
               "username", "userdomain", "programdata", "programfiles",
               "programfiles(x86)", "processor_architecture"}
    environment = {key: value for key, value in os.environ.items() if key.lower() in allowed}
    environment[resident.ACTOR_BEARER_ENV] = "Bearer " + credential
    return environment


def run(c, contract_path=None):
    # Never inherit a previous inspect/register PASS; retain fresh guards.
    with startup_admission(c, contract_path):
        credential = resident.read_generic_credential(c["actor_credential_target"])
        environment = child_environment(credential)
        command = [c["tunnel_client"], "run", "--profile", c["profile"],
                   "--control-plane.api-key", "file:" + c["runtime_key_file"],
                   "--mcp.extra-headers", "Authorization: env:" + resident.ACTOR_BEARER_ENV,
                   "--mcp.discovery-extra-headers", "Authorization: env:" + resident.ACTOR_BEARER_ENV]
        if c.get("version") == PROTECTED_VERSION:
            command[2:4] = ["--config", c["profile_path"]]
            environment["TEMP"] = environment["TMP"] = str(Path(c["run_dir"]) / "tmp")
            environment["PATH"] = os.pathsep.join([str(Path(c["pythonw"]).parent),
                str(Path(c["tunnel_client"]).parent), str(Path(os.environ["SystemRoot"]) / "System32")])
        resident._log(c["run_dir"], "EXPLICIT_LEGACY_STARTING", profile=c["profile"])
        resident._bind_current_process_to_kill_on_close_job()
        try:
            process = subprocess.Popen(command, env=environment, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                       close_fds=True)
            try:
                code = process.wait()
            except BaseException:
                resident._terminate_spawned_child(process)
                raise
            resident._log(c["run_dir"], "EXPLICIT_LEGACY_EXITED", returncode=code)
            return code
        finally:
            environment.pop(resident.ACTOR_BEARER_ENV, None)
            credential = None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("inspect", "register", "run"))
    parser.add_argument("--contract", required=True)
    parser.add_argument("--contract-sha256", required=True)
    parser.add_argument("--expected-task-identity")
    parser.add_argument("--backup")
    args = parser.parse_args(argv)
    c = None
    try:
        c = load_contract(args.contract, args.contract_sha256)
        if args.action == "run":
            return run(c, args.contract)
        if args.action == "register":
            require(args.expected_task_identity and args.backup, "REGISTRATION_BINDING_REQUIRED")
            result = register(c, args.contract, args.contract_sha256,
                              args.expected_task_identity, args.backup)
        else:
            with startup_admission(c, args.contract) as report:
                result = {"status": "PASS", "scope": VERSION, "target": TARGET,
                          "admission": report}
        print(json.dumps(result))
        return 0
    except Exception as exc:
        # Never serialize credentials, config values, raw child output or exceptions.
        code = str(exc) if isinstance(exc, CompatibilityError) else type(exc).__name__
        # A failed preflight must not create/append runtime state, especially on
        # a path just refused by admission. Report only to the caller's stream.
        result = {"status": "REFUSED", "error_code": code}
        if isinstance(exc, StartupAdmissionError):
            result["admission"] = exc.report
        print(json.dumps(result))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
