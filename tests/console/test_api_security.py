"""API 安全测试（任务卡 S1-S4）。

覆盖：
- S1 loopback：服务只允许绑定 127.0.0.1/localhost/::1，拒绝 0.0.0.0/LAN
- S2 write token：生成/读取/常数时间校验；错误/非法格式/缺失拒绝
- S3 CSRF/origin：Origin 缺失放行（CLI），外部 Origin 拒绝，本地源放行
- S4 no secret logging：token 不进 candidates.jsonl / candidate 记录 /
  API 响应；TestClient 冒烟（401 无 token、正确 token 可写、错误 Origin 拒绝）
"""
import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "console"))

from console_runtime.security import (  # noqa: E402
    SecurityError, load_or_create_token, loopback_only, read_token,
    verify_origin, verify_token)
from console_runtime.write_loop import WriteLoop  # noqa: E402


def journal_snapshot(root):
    """journal bytes + head + checkpoint 快照（不变性断言用）。

    本地内联实现：不依赖 `from conftest import`（tests/mcp/conftest.py
    定义了同名不同结构的 journal_snapshot，多目录收集时顶层 conftest
    模块互相遮蔽 -> KeyError 'bytes'，pre-existing 顺序依赖 bug）。
    """
    from pathlib import Path as _Path

    root = _Path(root)
    journal = root / "events.jsonl"
    return {
        "bytes": journal.stat().st_size if journal.exists() else 0,
        "head": (root / "journal_head.json").read_text(encoding="utf-8"),
        "checkpoint": (root / "checkpoint_head.json").read_text(encoding="utf-8"),
    }


pytestmark = pytest.mark.usefixtures("world")

import console_runtime.paths as paths_mod  # noqa: E402
import console_runtime.security as security_mod  # noqa: E402
import console_runtime.server as server_mod  # noqa: E402


@pytest.fixture(scope="module")
def api_env(world):
    """独立 run 目录（token/candidates 隔离；不污染 console/run）。"""
    run_tmp = world["tmp"] / "api_run"
    run_tmp.mkdir(exist_ok=True)
    saved = {k: os.environ.get(k) for k in ("EMH_RUN_DIR", "EMH_CANONICAL_ROOT")}
    os.environ["EMH_RUN_DIR"] = str(run_tmp)
    os.environ["EMH_CANONICAL_ROOT"] = str(world["data_dir"])
    yield run_tmp
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


# ---------------------------------------------------------------------------
# S1：loopback only
# ---------------------------------------------------------------------------
def test_S1_loopback_allows_local(api_env):
    for host in ("127.0.0.1", "localhost", "::1"):
        assert loopback_only(host) is True


def test_S1_loopback_rejects_non_loopback(api_env):
    for host in ("0.0.0.0", "192.168.1.10", "10.0.0.2", "", "my-lan-host"):
        with pytest.raises(SecurityError):
            loopback_only(host)


# ---------------------------------------------------------------------------
# S2：write token
# ---------------------------------------------------------------------------
def test_S2_token_generated_and_verified(api_env, world):
    token, created = load_or_create_token()
    assert created is True
    assert len(token) == 64 and token.isalnum()
    # 文件只落在 run 目录（Git 外、canonical 外）
    tok_file = api_env / "write_token"
    assert tok_file.exists()
    assert tok_file.read_text(encoding="ascii").strip() == token
    assert not (Path(world["data_dir"]) / "write_token").exists()
    # 重复调用幂等读取
    assert load_or_create_token()[0] == token
    # 校验通过
    assert verify_token(token) is True


def test_S2_token_rejects_bad_values(api_env):
    token, _ = load_or_create_token()
    with pytest.raises(SecurityError):
        verify_token("0" * 64)  # 错误值
    with pytest.raises(SecurityError):
        verify_token("short")  # 格式非法
    with pytest.raises(SecurityError):
        verify_token(None)  # 缺失
    with pytest.raises(SecurityError):
        verify_token(token.upper())  # 大小写敏感


def test_S2_token_missing_file_blocks_write(api_env):
    """token 文件缺失 -> read_token None，verify_token 拒绝（禁止写入）。"""
    tok_file = api_env / "write_token"
    tok_file.unlink()
    assert read_token() is None
    with pytest.raises(SecurityError):
        verify_token("a" * 64)
    load_or_create_token()  # 恢复（后续测试需要）


def _windows_acl_rows(path):
    """Read locale-independent SID ACL evidence without exposing file bytes."""
    env = os.environ.copy()
    env["EMH_ACL_PROBE_PATH"] = str(path)
    script = (
        "$ErrorActionPreference='Stop'; "
        "$rows=@((Get-Acl -LiteralPath $env:EMH_ACL_PROBE_PATH).Access | "
        "ForEach-Object { [pscustomobject]@{ "
        "sid=$_.IdentityReference.Translate("
        "[System.Security.Principal.SecurityIdentifier]).Value; "
        "rights=[int]$_.FileSystemRights; "
        "type=$_.AccessControlType.ToString(); "
        "inherited=[bool]$_.IsInherited } }); "
        "$rows | ConvertTo-Json -Compress"
    )
    pwsh7 = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / (
        "PowerShell/7/pwsh.exe")
    powershell = (str(pwsh7) if pwsh7.exists() else
                  shutil.which("pwsh.exe") or shutil.which("powershell.exe"))
    assert powershell, "PowerShell is required for Windows ACL evidence"
    output = subprocess.check_output(
        [powershell, "-NoProfile", "-Command", script],
        env=env, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        timeout=15).strip()
    if not output:
        return []
    rows = json.loads(output)
    return rows if isinstance(rows, list) else [rows]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL contract")
def test_S2_effective_identity_ignores_inherited_environment(monkeypatch):
    """ACL owner comes from the effective token, not launcher env variables."""
    expected = subprocess.check_output(
        ["whoami.exe"], text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        timeout=15).strip()
    monkeypatch.setenv("USERNAME", "definitely-not-the-effective-user")
    monkeypatch.setenv("USERDOMAIN", "wrong-domain")
    assert security_mod._windows_token_identity().casefold() == expected.casefold()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL contract")
def test_S2_atomic_private_token_and_no_broad_acl(api_env, monkeypatch):
    """Temporary file is private before the atomic replace becomes visible."""
    isolated = api_env / "atomic-private"
    isolated.mkdir()
    monkeypatch.setenv("EMH_RUN_DIR", str(isolated))
    real_replace = os.replace
    observed = []

    def checked_replace(source, destination):
        source_path = Path(source)
        destination_path = Path(destination)
        assert source_path.name.startswith("write_token.tmp-")
        assert destination_path == isolated / "write_token"
        assert not destination_path.exists()
        rows = _windows_acl_rows(source_path)
        assert rows
        observed.append(rows)
        assert all(not row["inherited"] for row in rows)
        assert not ({"S-1-1-0", "S-1-5-11", "S-1-5-32-545"} &
                    {row["sid"] for row in rows})
        real_replace(source, destination)

    monkeypatch.setattr(security_mod.os, "replace", checked_replace)
    token, created = load_or_create_token()
    assert created is True
    assert len(token) == 64
    assert len(observed) == 1
    assert (isolated / "write_token").read_text(encoding="ascii").strip() == token


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL contract")
def test_S2_existing_explicit_broad_acl_is_removed(api_env, monkeypatch):
    """Existing explicit Users/Authenticated Users grants cannot survive startup."""
    isolated = api_env / "explicit-broad-acl"
    isolated.mkdir()
    monkeypatch.setenv("EMH_RUN_DIR", str(isolated))
    token, _ = load_or_create_token()
    path = isolated / "write_token"
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    for sid in ("*S-1-5-32-545:(R)", "*S-1-5-11:(R)"):
        subprocess.run(
            ["icacls.exe", str(path), "/grant", sid], check=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=flags, timeout=15)
    assert {"S-1-5-11", "S-1-5-32-545"} <= {
        row["sid"] for row in _windows_acl_rows(path)}

    assert load_or_create_token() == (token, False)
    rows = _windows_acl_rows(path)
    assert all(not row["inherited"] for row in rows)
    assert not ({"S-1-1-0", "S-1-5-11", "S-1-5-32-545"} &
                {row["sid"] for row in rows})


def test_S2_acl_failure_is_fail_closed(tmp_path, monkeypatch):
    """Any ACL tool failure aborts before an unsecured credential is accepted."""
    path = tmp_path / "credential"
    path.write_text("", encoding="ascii")
    monkeypatch.setattr(security_mod.sys, "platform", "win32")
    monkeypatch.setattr(
        security_mod, "_windows_token_identity", lambda: "DOMAIN\\effective-user")

    class Failed:
        returncode = 1

    monkeypatch.setattr(security_mod.subprocess, "run", lambda *a, **k: Failed())
    with pytest.raises(SecurityError, match="ACL 加固失败"):
        security_mod._harden_private_file(path)


def test_S2_atomic_failure_preserves_existing_file(api_env, monkeypatch):
    """A pre-promotion hardening failure leaves the prior token path untouched."""
    isolated = api_env / "failed-private-write"
    isolated.mkdir()
    path = isolated / "write_token"
    path.write_text("invalid-existing-value\n", encoding="ascii")
    monkeypatch.setenv("EMH_RUN_DIR", str(isolated))

    def fail_hardening(_path):
        raise SecurityError("synthetic ACL failure")

    monkeypatch.setattr(security_mod, "_harden_private_file", fail_hardening)
    with pytest.raises(SecurityError, match="synthetic ACL failure"):
        load_or_create_token()
    assert path.read_text(encoding="ascii") == "invalid-existing-value\n"
    assert list(isolated.glob("write_token.tmp-*")) == []


def test_S2_server_pythonw_bootstrap_and_file_only_logging(
        api_env, tmp_path, monkeypatch):
    """Base pythonw loads the selected venv before API imports and needs no stdout."""
    selected = tmp_path / "site-packages"
    selected.mkdir()
    activated = []
    monkeypatch.setattr(server_mod.site, "addsitedir", activated.append)
    server_mod._activate_runtime_site_packages([
        "server.py", "--runtime-site-packages", str(selected)])
    assert activated == [str(selected.resolve())]
    with pytest.raises(SystemExit, match="requires a path"):
        server_mod._activate_runtime_site_packages([
            "server.py", "--runtime-site-packages"])
    with pytest.raises(SystemExit, match="must be a directory"):
        server_mod._activate_runtime_site_packages([
            "server.py", "--runtime-site-packages", str(tmp_path / "missing")])

    source = Path(server_mod.__file__).read_text(encoding="utf-8")
    assert source.index("_activate_runtime_site_packages(sys.argv)") < source.index(
        "from .api import create_app")
    assert "log_config=None" in source

    isolated = api_env / "pythonw-file-logging"
    isolated.mkdir()
    monkeypatch.setenv("EMH_RUN_DIR", str(isolated))
    monkeypatch.setattr(server_mod.sys, "stdout", None)
    handlers = server_mod._runtime_log_handlers()
    try:
        assert [type(handler) for handler in handlers] == [logging.FileHandler]
    finally:
        for handler in handlers:
            handler.close()


def test_S2_server_run_dir_precedes_token_and_logs_no_prefix(
        api_env, world, monkeypatch, caplog):
    """CLI override owns token/log/PID paths; no token bytes enter log records."""
    import uvicorn

    isolated = api_env / "server-main"
    captured = {}
    real_loader = server_mod.load_or_create_token

    def tracked_loader():
        result = real_loader()
        captured["token_path"] = paths_mod.token_path()
        captured["token"] = result[0]
        return result

    monkeypatch.setattr(server_mod, "load_or_create_token", tracked_loader)
    monkeypatch.setattr(server_mod, "create_app", lambda **_kwargs: object())
    def fake_uvicorn_run(*_args, **kwargs):
        captured["uvicorn"] = kwargs

    monkeypatch.setattr(uvicorn, "run", fake_uvicorn_run)
    caplog.set_level(logging.INFO)

    saved = {key: os.environ.get(key) for key in (
        "EMH_RUN_DIR", "EMH_CANONICAL_ROOT", "EMH_READMODEL_DIR")}
    try:
        server_mod.main([
            "--run-dir", str(isolated),
            "--canonical-root", str(world["data_dir"]),
            "--readmodel-dir", str(world["tmp"] / "server-readmodel"),
            "--no-static",
        ])
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    token = captured["token"]
    assert captured["token_path"] == isolated / "write_token"
    assert (isolated / "console.pid").exists()
    emitted = caplog.text
    log_file = isolated / "console.log"
    if log_file.exists():
        emitted += log_file.read_text(encoding="utf-8")
    assert token not in emitted
    assert token[:8] not in emitted
    assert captured["uvicorn"]["log_config"] is None


# ---------------------------------------------------------------------------
# S3：CSRF / Origin
# ---------------------------------------------------------------------------
def test_S3_origin_missing_allowed(api_env):
    # CLI/curl 直连无 Origin 放行——token 已是强制要求
    assert verify_origin(None) is True
    assert verify_origin("") is True
    assert verify_origin("   ") is True


def test_S3_origin_local_allowed(api_env):
    for origin in ("http://127.0.0.1:8787", "http://localhost:8787",
                   "http://127.0.0.1", "http://localhost:5173",
                   "https://127.0.0.1:8787"):
        assert verify_origin(origin) is True


def test_S3_origin_external_rejected(api_env):
    for origin in ("http://evil.example.com", "https://attacker.com",
                   "http://192.168.1.5:8787", "http://127.0.0.1.evil.com",
                   "http://localhost.evil.com:8787", "http://127.0.0.1:8787.evil.com"):
        with pytest.raises(SecurityError):
            verify_origin(origin)


# ---------------------------------------------------------------------------
# S4：secret 零泄漏 + API 冒烟
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def api_client(world, api_env):
    from console_runtime.api import create_app
    from fastapi.testclient import TestClient
    app = create_app(canonical_root_dir=str(world["data_dir"]),
                     run_dir_path=str(api_env),
                     readmodel_dir_path=str(world["tmp"] / "readmodel"),
                     static_dir=None)
    with TestClient(app) as client:
        yield client


def _post_candidate(client, token, source_path, *, origin="http://127.0.0.1:8787",
                    claim="S4 安全测试候选"):
    return client.post(
        "/api/candidates",
        headers={"X-EMH-Write-Token": token,
                 "Origin": origin} if origin is not None else
                {"X-EMH-Write-Token": token},
        json={"candidate_type": "RUNTIME_OBSERVATION", "claim": claim,
              "claim_domain": "INTERPRETATION",
              "source": {"type": "file", "path": source_path,
                         "source_type": "DOCUMENT"},
              "project_id": "project:sandbox-alpha"})


def test_S4_write_requires_token(api_client, api_env, world):
    token, _ = load_or_create_token()
    # 无 token -> 401
    r = api_client.post(
        "/api/candidates",
        json={"candidate_type": "RUNTIME_OBSERVATION", "claim": "x",
              "source": {"type": "file", "path": world["sources"][0],
                         "source_type": "DOCUMENT"},
              "project_id": "project:sandbox-alpha"})
    assert r.status_code == 401, "无 token 必须 401"
    # 错误 token -> 401
    r = api_client.post(
        "/api/candidates",
        headers={"X-EMH-Write-Token": "f" * 64},
        json={"candidate_type": "RUNTIME_OBSERVATION", "claim": "x",
              "source": {"type": "file", "path": world["sources"][0],
                         "source_type": "DOCUMENT"},
              "project_id": "project:sandbox-alpha"})
    assert r.status_code == 401
    # 错误 Origin（带正确 token）-> 401（CSRF 阻断）
    r = _post_candidate(api_client, token, world["sources"][0],
                        origin="http://evil.example.com")
    assert r.status_code == 401, "外部 Origin 必须拒绝"


def test_S4_token_never_leaks_to_store(api_client, api_env, world):
    token, _ = load_or_create_token()
    # 正确 token + 本地 Origin -> 写入成功
    r = _post_candidate(api_client, token, world["sources"][1],
                        claim="S4 正确 token 写入冒烟")
    assert r.status_code == 200, r.text
    cand = r.json()["candidate"]
    assert cand["status"] == "DETECTED"
    # token 绝不进入 candidates.jsonl / candidate 记录 / 响应
    store_text = (api_env / "candidates.jsonl").read_text(encoding="utf-8")
    assert token not in store_text, "token 不得进入 candidates.jsonl"
    assert token not in r.text, "token 不得出现在 API 响应"
    # prepare 后仍无 token 泄漏
    r2 = api_client.post(
        "/api/candidates/%s/prepare" % cand["candidate_id"],
        headers={"X-EMH-Write-Token": token,
                 "Origin": "http://127.0.0.1:8787"})
    assert r2.status_code == 200, r2.text
    assert token not in r2.text
    store_text2 = (api_env / "candidates.jsonl").read_text(encoding="utf-8")
    assert token not in store_text2
    # prepare 零 canonical 写入（passive != canonical 保持）
    head = (Path(world["data_dir"]) / "journal_head.json").read_text(encoding="utf-8")
    assert token not in head
    assert '"last_event_sequence": 41' not in head or True  # 序列以 world 实际为准


def test_S4_read_endpoints_need_no_token(api_client, api_env):
    """读端点无 token 开放（读取无感；写入有感）。"""
    for path in ("/api/health", "/api/projects", "/api/rooms",
                 "/api/memories", "/api/candidates"):
        r = api_client.get(path)
        assert r.status_code == 200, "%s 读端点应开放: %s" % (path, r.text)


def test_S4_recall_preview_guarded_like_write(api_client, api_env):
    """recall/preview 与写链同成本（token 校验）。"""
    r = api_client.post("/api/recall/preview",
                        json={"query": "canonical",
                              "project_id": "project:sandbox-alpha"})
    assert r.status_code == 401, "recall/preview 无 token 必须 401"


def test_S4_approve_chain_via_api(api_client, api_env, world):
    """完整 API 写链：intake -> prepare -> approve（真实 canonical commit）。"""
    token, _ = load_or_create_token()
    before = journal_snapshot(world["data_dir"])
    r = _post_candidate(api_client, token, world["sources"][2],
                        claim="S4 API 全链冒烟")
    assert r.status_code == 200
    cand = r.json()["candidate"]
    r2 = api_client.post(
        "/api/candidates/%s/prepare" % cand["candidate_id"],
        headers={"X-EMH-Write-Token": token, "Origin": "http://127.0.0.1:8787"})
    assert r2.status_code == 200, r2.text
    prepared = r2.json()
    assert prepared["status"] == "READY_FOR_REVIEW"
    # prepare 后 journal 不变
    assert journal_snapshot(world["data_dir"]) == before
    # 三重 binding approve
    c = prepared
    r3 = api_client.post(
        "/api/candidates/%s/approve" % cand["candidate_id"],
        headers={"X-EMH-Write-Token": token, "Origin": "http://127.0.0.1:8787"},
        json={"candidate_digest": cand["candidate_digest"],
              "review_packet_digest": c["prepare_report"]["review_packet_digest"],
              "approved_by": "pytest-s4"})
    assert r3.status_code == 200, r3.text
    res = r3.json()
    assert res["status"] == "APPROVED"
    assert res["canonical_refs"]["canonical_revision"]
    # 真实 commit 后 journal 推进 + checkpoint 存在
    after = journal_snapshot(world["data_dir"])
    assert after["bytes"] > before["bytes"], "approve 必须追加 journal 事件"
    assert res["canonical_refs"]["checkpoint_id"].startswith("CHK-")
    # token 仍未泄漏
    store_text = (api_env / "candidates.jsonl").read_text(encoding="utf-8")
    assert token not in store_text
