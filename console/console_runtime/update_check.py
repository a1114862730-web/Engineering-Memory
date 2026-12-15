"""Optional, read-only GitHub release checks for the public EMH wheel."""
from importlib import metadata
import json
import os
from pathlib import Path
import re
import sys
import time


REPO = "a1114862730-web/Engineering-Memory"
API = f"https://api.github.com/repos/{REPO}/releases?per_page=100"
MAX_BYTES = 4 * 1024 * 1024
_NUMBER = r"(0|[1-9][0-9]{0,8})"
_VERSION = re.compile(rf"{_NUMBER}\.{_NUMBER}\.{_NUMBER}(?:(\.dev|a|b|rc){_NUMBER})?")
_STAGES = {".dev": 0, "a": 1, "b": 2, "rc": 3, None: 4}


def _key(version):
    """Only accept canonical EMH tags. Never display GitHub-supplied free text."""
    match = isinstance(version, str) and _VERSION.fullmatch(version)
    if match:
        major, minor, patch, stage, build = match.groups()
        return int(major), int(minor), int(patch), _STAGES[stage], int(build or 0)
    return None


def installed_version():
    # Running from a checkout alongside an older pip installation must not
    # activate network access or report the other copy's version.
    try:
        dist = metadata.distribution("engineering-memory-hub")
        if Path(dist.locate_file("console_runtime/update_check.py")).resolve() == Path(__file__).resolve():
            return dist.version if _key(dist.version) else None
    except Exception:
        # Stale or unreadable distribution metadata cannot block startup.
        pass
    return None


def latest_version(installed, releases):
    current = _key(installed)
    if current is None or not isinstance(releases, list):
        return None
    latest = None
    for row in releases:
        if not isinstance(row, dict) or row.get("draft") is not False:
            continue
        tag = row.get("tag_name")
        if not isinstance(tag, str) or not tag.startswith("v"):
            continue
        version = tag[1:]
        key = _key(version)
        if not key or type(row.get("prerelease")) is not bool:
            continue
        if current[3] == _STAGES[None] and (row["prerelease"] or key[3] != _STAGES[None]):
            continue
        assets = row.get("assets")
        wheel = f"engineering_memory_hub-{version}-py3-none-any.whl"
        if not isinstance(assets, list) or not any(
            isinstance(asset, dict) and asset.get("state") == "uploaded" and asset.get("name") == wheel
            for asset in assets
        ):
            continue
        if latest is None or key > _key(latest):
            latest = version
    return latest


def fetch_releases():
    import httpx

    headers = {"User-Agent": "EMH-update-check", "Accept": "application/vnd.github+json",
               "Accept-Encoding": "identity"}
    deadline = time.monotonic() + 10
    with httpx.stream("GET", API, headers=headers, timeout=4.0,
                      trust_env=False, follow_redirects=False) as response:
        if response.status_code != 200:
            raise ValueError("release list unavailable")
        data = bytearray()
        for chunk in response.iter_raw():
            if len(data) + len(chunk) > MAX_BYTES or time.monotonic() > deadline:
                raise ValueError("release list exceeds check budget")
            data.extend(chunk)
    return json.loads(data)


def check(installed):
    result = {"status": "UNAVAILABLE", "installed": installed}
    try:
        latest = latest_version(installed, fetch_releases())
    except Exception:
        # A connectivity or parsing error is never proof that EMH is current.
        return result
    if latest:
        result.update(status="UP_TO_DATE", latest=latest)
        if _key(latest) > _key(installed):
            result.update(status="UPDATE_AVAILABLE",
                          release_url=f"https://github.com/{REPO}/releases/tag/v{latest}")
    return result


class UpdateMonitor:
    """One checker per gateway. MCP readers only observe an immutable string."""
    def __init__(self, installed):
        self.installed = installed
        self.notice = None

    def run(self, finished):
        announced = None
        while not finished.is_set():
            result = check(self.installed)
            if finished.is_set():
                break
            if result["status"] == "UP_TO_DATE":
                self.notice = None
            if result["status"] == "UPDATE_AVAILABLE":
                message = (f"EMH update available ({self.installed} -> {result['latest']}) "
                           f"{result['release_url']}")
                self.notice = message
                if message != announced and sys.stderr is not None:
                    try:
                        print(message, file=sys.stderr, flush=True)
                    except (OSError, ValueError):
                        pass
                    announced = message
            if finished.wait(3600 if result["status"] == "UNAVAILABLE" else 86400):
                break


def automatic_monitor():
    if os.environ.get("EMH_UPDATE_CHECK", "1") != "1":
        return None
    version = installed_version()
    return UpdateMonitor(version) if version else None


def main():
    if os.environ.get("EMH_UPDATE_CHECK", "1") != "1":
        result = {"status": "DISABLED"}
    else:
        version = installed_version()
        result = check(version) if version else {"status": "NOT_INSTALLED_WHEEL"}
    print(json.dumps(result))
    return 0 if result["status"] in ("DISABLED", "UP_TO_DATE", "UPDATE_AVAILABLE") else 1
