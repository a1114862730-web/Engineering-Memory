"""Verify the same public archives in CI and on both indexes. No upload credentials."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import tomllib
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import urlopen


ROOT = Path(__file__).resolve().parents[2]
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
VERSION = PROJECT["version"]
NAME = PROJECT["name"]
STEM = f"{NAME.replace('-', '_')}-{VERSION}"
WHEEL = STEM + "-py3-none-any.whl"
SOURCE = STEM + ".tar.gz"
REPO = "a1114862730-web/Engineering-Memory"
TAG = "v" + VERSION
RELEASE = f"https://github.com/{REPO}/releases/download/{TAG}"
INDEXES = {"testpypi": "https://test.pypi.org", "pypi": "https://pypi.org"}
SUMS = "SHA256SUMS.txt"


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def output(key, value):
    print(f"{key}={value}", flush=True)
    if "GITHUB_OUTPUT" in os.environ:
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
            print(f"{key}={value}", file=stream)


def verify(directory, expected=None):
    names = {WHEEL, SOURCE} if expected is None else {WHEEL, SOURCE, SUMS}
    require({p.name for p in directory.iterdir()} == names, "unexpected release files")
    require(all(p.is_file() and not p.is_symlink() for p in directory.iterdir()), "invalid file")
    files = {name: digest((directory / name).read_bytes()) for name in (WHEEL, SOURCE)}
    text = "".join(f"{sha}  {name}\n" for name, sha in files.items()).encode()
    if expected is None:
        (directory / SUMS).write_bytes(text)
    else:
        require(expected == digest(text) and (directory / SUMS).read_bytes() == text,
                "artifact differs from approved SHA256SUMS")
    return files, digest(text)


def validate_run(run, commit):
    require(run["event"] == "push" and run["head_branch"] == "master"
            and run["head_sha"] == commit and run["head_repository"]["full_name"] == REPO
            and run["path"] == ".github/workflows/public-regression.yml"
            and run["status"] == "completed" and run["conclusion"] == "success",
            "require a successful public regression push at this master commit")


def github(path):
    return json.loads(subprocess.check_output(["gh", "api", f"repos/{REPO}/{path}"]))


def validate_environment(channel):
    # An environment name in YAML alone can silently create an unprotected target.
    info = github(f"environments/{channel}")
    reviewers = [item["reviewer"]["login"] for rule in info["protection_rules"]
                 if rule["type"] == "required_reviewers" for item in rule["reviewers"]]
    require(reviewers == [REPO.split("/")[0]], "require Owner approval")
    require(info.get("can_admins_bypass") is False, "administrator bypass must be disabled")
    require((info.get("deployment_branch_policy") or {}).get("custom_branch_policies"),
            "require branch restriction")
    rules = github(f"environments/{channel}/deployment-branch-policies")
    require(rules["total_count"] == 1 and
            [(p["type"], p["name"]) for p in rules["branch_policies"]] == [("branch", "master")],
            "only master may deploy")


def preflight(files, manifest, channel):
    run_id = os.environ["CI_RUN"]
    require(re.fullmatch(r"[1-9][0-9]*", run_id), "invalid CI run")
    commit = os.environ["GITHUB_SHA"]
    validate_run(github(f"actions/runs/{run_id}"), commit)
    require(github("commits/master")["sha"] == commit == github(f"commits/{TAG}")["sha"],
            "release tag and master must identify this checkout")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    require(f"{RELEASE}/{WHEEL}#sha256={files[WHEEL]}" in readme, "README install digest")
    if channel == "pypi":
        release = github(f"releases/tags/{TAG}")
        require(release["draft"] is False and release["tag_name"] == TAG
                and release["prerelease"] is True, "expected a public preview release")
        require({a["name"] for a in release["assets"] if a["state"] == "uploaded"}
                == {WHEEL, SOURCE, SUMS}, "incomplete GitHub release")
        for name, sha in {**files, SUMS: manifest}.items():
            check_download(f"{RELEASE}/{name}", sha)
        confirm("testpypi", files)


def index_files(channel):
    try:
        with urlopen(f"{INDEXES[channel]}/pypi/{NAME}/{VERSION}/json", timeout=20) as response:
            record = json.load(response)
    except HTTPError as err:
        if err.code == 404:
            return {}
        raise
    require(record["info"]["name"] == NAME and record["info"]["version"] == VERSION,
            "unexpected project or version")
    items = {file["filename"]: file for file in record["urls"]}
    require(items and len(items) == len(record["urls"]), "empty or ambiguous index record")
    return items


def missing(files, entries):
    for name, entry in entries.items():
        require(name in files and entry["digests"]["sha256"] == files[name]
                and entry["yanked"] is False, "index conflict or yanked file")
    return sorted(files.keys() - entries.keys())


def check_download(url, sha):
    with urlopen(url, timeout=45) as stream:
        require(hashlib.file_digest(stream, "sha256").hexdigest() == sha, "download digest")


def confirm(channel, files):
    for delay in (0, 5, 15, 30, 60):
        time.sleep(delay)
        entries = index_files(channel)
        if not missing(files, entries):
            break
    else:
        raise ValueError("index incomplete, reconcile before retrying")
    for name, item in entries.items():
        url = urlsplit(item["url"])
        host = "test-files.pythonhosted.org" if channel == "testpypi" else "files.pythonhosted.org"
        require(url.scheme == "https" and url.netloc == host, "unexpected file origin")
        check_download(item["url"], files[name])
    print(f"Verified both {channel} downloads")


def install_from_index(channel, directory):
    """Only execute the verified wheel. Never use the test index for dependencies."""
    pip = [sys.executable, "-m", "pip", "--isolated", "--disable-pip-version-check"]
    fetched = Path("fetched")
    fetched.mkdir()
    subprocess.run([*pip, "download", "--no-cache-dir", "--no-deps", "--only-binary=:all:",
                    "--index-url", INDEXES[channel] + "/simple/", "--dest", str(fetched),
                    f"{NAME}=={VERSION}"], check=True)
    require((fetched / WHEEL).read_bytes() == (directory / WHEEL).read_bytes(),
            "pip downloaded a different wheel")
    subprocess.run([*pip, "install", "--index-url", INDEXES["pypi"] + "/simple/",
                    str(fetched / WHEEL)], check=True)
    subprocess.run([*pip, "check"], check=True)
    subprocess.run(["emh", "--help"], check=True)
    subprocess.run([sys.executable, "-B", "tests/test_public_journey.py", "--installed", "-v"],
                   check=True)


def stage(channel, files, directory, destination, resume):
    entries = index_files(channel)
    pending = missing(files, entries)
    if pending and (entries or resume):
        require(resume, "partial upload, inspect project and enable resume explicitly")
        time.sleep(20)
        current = index_files(channel)
        require(entries and current and missing(files, current) == pending,
                "unknown or changing upload outcome, inspect publisher and files")
    if pending:
        destination.mkdir()
        for name in pending:
            shutil.copyfile(directory / name, destination / name)
            print(f"{files[name]}  {name}")
        output("payload", digest("".join(f"{files[n]}  {n}\n" for n in pending).encode()))
    output("upload", "yes" if pending else "no")


if __name__ == "__main__":
    command = sys.argv[1]
    dist = Path("dist")
    if command == "seal":
        _, checksum = verify(dist)
        output("manifest", checksum)
    else:
        files, checksum = verify(dist, os.environ["MANIFEST_SHA"])
        if command == "verify":
            print("Verified release inputs", checksum)
        elif command == "stage":
            channel = os.environ["CHANNEL"]
            require(channel in INDEXES, "unknown index")
            validate_environment(channel)
            preflight(files, checksum, channel)
            stage(channel, files, dist, Path("upload"), os.environ["RESUME"] == "true")
        elif command == "confirm":
            channel = os.environ["CHANNEL"]
            confirm(channel, files)
            install_from_index(channel, dist)
        elif command == "test-install":
            install_from_index("testpypi", dist)
        else:
            raise ValueError("unknown command")
