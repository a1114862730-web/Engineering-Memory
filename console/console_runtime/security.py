"""本地写安全：write token / CSRF origin / loopback（GOAL-EMH-9 §23）。

localhost 也不视为完全可信：
- Canonical write endpoint 要求 X-EMH-Write-Token（与 run/write_token 文件
  内容一致）+ 显式 POST + Origin/CSRF 等价校验；
- token 只在 console/run/write_token 落盘：Git 外、不写日志、不写报告、
  不进入 Candidate（§23）；
- 服务只绑定 127.0.0.1（server.py 强制 loopback，本模块提供校验辅助）。
"""
import ctypes
from ctypes import wintypes
import os
import re
import secrets
import subprocess
import sys

from .paths import ensure_run_dir, token_path

TOKEN_HEADER = "X-EMH-Write-Token"
TOKEN_BYTES = 32  # 256-bit -> 64 hex
TOKEN_RE = re.compile(r"^[0-9a-f]{64}$")

_ALLOWED_ORIGIN_RE = re.compile(
    r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$")


class SecurityError(ValueError):
    """安全校验失败（token 缺失/不匹配/origin 非法）。"""


def load_or_create_token():
    """run/write_token：不存在则生成新 token（服务启动时调用）。

    返回 (token, created: bool)。已有合法 token 会在 ACL 重新加固后复用；
    不存在或内容非法时才以原子替换生成新 token。
    """
    ensure_run_dir()
    path = token_path()
    if path.exists():
        # Close inherited/explicit broad access before reading credential bytes.
        _harden_private_file(path)
        try:
            token = path.read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            token = ""
        if TOKEN_RE.match(token):
            return token, False
    token = secrets.token_hex(TOKEN_BYTES)
    temp = path.with_name(
        "%s.tmp-%d-%s" % (path.name, os.getpid(), secrets.token_hex(8)))
    try:
        # Create an empty file first and secure it before credential bytes are
        # written.  The secured temporary file is then atomically promoted.
        fd = os.open(str(temp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        _harden_private_file(temp)
        with open(temp, "w", encoding="ascii", newline="") as handle:
            handle.write(token + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(temp), str(path))
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass
    _harden_private_file(path)
    # A concurrent creator may have won the final replace.  Return the actual
    # current credential rather than a stale in-memory value.
    current = path.read_text(encoding="ascii").strip()
    if not TOKEN_RE.match(current):
        raise SecurityError("write token 原子写入后校验失败，拒绝启动写服务")
    return current, True


def _harden_private_file(path):
    """Make a local credential file owner/admin/SYSTEM-only.

    Windows inherited ACLs are removed mechanically.  No credential bytes are
    passed to the subprocess or diagnostics.
    """
    path = os.fspath(path)
    if sys.platform != "win32":
        os.chmod(path, 0o600)
        return
    identity = _windows_token_identity()
    if not identity:
        raise SecurityError("无法解析当前 Windows identity，拒绝使用未加固 token")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    commands = (
        ("icacls.exe", path, "/inheritance:r"),
        # Remove explicit broad grants as well as inherited grants.  SID form
        # is locale-independent: Everyone, Authenticated Users, BUILTIN\Users.
        ("icacls.exe", path, "/remove:g", "*S-1-1-0", "*S-1-5-11",
         "*S-1-5-32-545"),
        ("icacls.exe", path, "/grant:r", identity + ":(F)",
         "*S-1-5-18:(F)", "*S-1-5-32-544:(F)"),
    )
    try:
        for command in commands:
            proc = subprocess.run(
                command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=flags, timeout=15, check=False)
            if proc.returncode != 0:
                raise SecurityError(
                    "write token ACL 加固失败，拒绝启动写服务")
    except (OSError, subprocess.SubprocessError) as exc:
        raise SecurityError(
            "write token ACL 加固失败，拒绝启动写服务") from exc


def _windows_token_identity():
    """Return DOMAIN\\user for the effective Windows process/thread token.

    Environment variables are intentionally not consulted: controlled or
    sandboxed launchers can preserve a different caller's USERNAME/USERDOMAIN.
    """
    secur32 = ctypes.WinDLL("Secur32.dll")
    get_user = secur32.GetUserNameExW
    get_user.argtypes = [
        wintypes.ULONG, wintypes.LPWSTR, ctypes.POINTER(wintypes.ULONG)]
    get_user.restype = wintypes.BOOLEAN
    name_sam_compatible = 2
    size = wintypes.DWORD(0)
    get_user(name_sam_compatible, None, ctypes.byref(size))
    if size.value <= 1:
        return None
    buffer = ctypes.create_unicode_buffer(size.value)
    if not get_user(name_sam_compatible, buffer, ctypes.byref(size)):
        return None
    return buffer.value


def read_token():
    """读取当前 write token；不存在/非法 -> None（禁止写入）。"""
    path = token_path()
    if not path.exists():
        return None
    try:
        token = path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return None
    return token if TOKEN_RE.match(token) else None


def verify_token(given):
    """给定 header 值与文件 token 机械比对（常数时间）。"""
    expected = read_token()
    if expected is None or given is None:
        raise SecurityError("write token 缺失或未初始化")
    if not isinstance(given, str) or not TOKEN_RE.match(given):
        raise SecurityError("write token 格式非法")
    if not secrets.compare_digest(given, expected):
        raise SecurityError("write token 不匹配（拒绝写入）")
    return True


def verify_origin(origin):
    """CSRF 等价防护：Origin 存在时必须匹配本地服务源。

    缺失 Origin（CLI/curl 直连）放行——token 已是强制要求；浏览器跨站
    请求必然携带 Origin，因此 origin 校验阻断 CSRF 载体。
    """
    if origin is None:
        return True
    if not isinstance(origin, str) or not origin.strip():
        return True  # 空 Origin 同缺失
    if _ALLOWED_ORIGIN_RE.match(origin.strip()):
        return True
    raise SecurityError("Origin 非法（仅允许 127.0.0.1/localhost 本地源）: %r"
                        % origin[:80])


def loopback_only(host):
    """host 绑定校验：仅允许 127.0.0.1 / localhost（拒绝 0.0.0.0 / LAN）。"""
    if host in ("127.0.0.1", "localhost", "::1"):
        return True
    raise SecurityError("服务必须绑定 loopback（拒绝 %r）" % host)
