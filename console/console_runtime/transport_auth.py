"""Thin MCP transport-authentication adapters.

The module deliberately owns no accounts, Projects, Receipts, or authorization
server behavior.  It converts one explicitly selected transport profile into an
SDK ``AccessToken`` carrier whose verified principal remains request-scoped.
"""
from contextvars import ContextVar
from dataclasses import dataclass
import json
import re
import time
from typing import Protocol
from urllib.parse import urlsplit, urlunsplit

from mcp.server.auth.provider import AccessToken, TokenVerifier
from pydantic import Field

from .actor_registry import ActorRegistry, ActorRegistryError


LEGACY_FIXED = "LEGACY_FIXED"
DUAL = "DUAL"
OAUTH_ONLY = "OAUTH_ONLY"
TRANSPORT_AUTH_MODES = frozenset((LEGACY_FIXED, DUAL, OAUTH_ONLY))

REMOTE_LEGACY = "REMOTE_LEGACY"
REMOTE_OAUTH = "REMOTE_OAUTH"
LOCAL_OPAQUE = "LOCAL_OPAQUE"
LOCAL_OWNER = "LOCAL_OWNER"
LOCAL_MACHINE = "LOCAL_MACHINE"
TRANSPORT_PROFILES = frozenset((
    REMOTE_LEGACY, REMOTE_OAUTH, LOCAL_OPAQUE, LOCAL_OWNER, LOCAL_MACHINE,
))

PROFILE_HEADER = b"x-emh-transport-profile"
_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,511}$")
_profile_context = ContextVar("emh_transport_profile", default=None)


class TransportAuthError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _bounded_identity(value, field):
    if (not isinstance(value, str) or not value or value != value.strip()
            or not _IDENTIFIER.fullmatch(value)):
        raise TransportAuthError(
            "INVALID_VERIFIED_PRINCIPAL", "%s is invalid" % field)
    return value


def normalize_external_issuer(value):
    """Conservatively normalize an exact HTTPS issuer; wildcards are invalid."""
    return _normalize_external_url(value, "INVALID_ISSUER", "issuer")


def _normalize_external_url(value, code, label):
    if (not isinstance(value, str) or not value or value != value.strip()
            or "*" in value
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise TransportAuthError(code, "%s is invalid" % label)
    try:
        parsed = urlsplit(value)
        port = parsed.port
        host = parsed.hostname
    except ValueError as exc:
        raise TransportAuthError(code, "%s is invalid" % label) from exc
    if (parsed.scheme.casefold() != "https" or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment):
        raise TransportAuthError(code, "%s is invalid" % label)
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127
           for char in host):
        raise TransportAuthError(code, "%s is invalid" % label)
    host = host.casefold()
    if ":" in host:
        host = "[%s]" % host
    netloc = host if port in (None, 443) else "%s:%d" % (host, port)
    return urlunsplit(("https", netloc, parsed.path, "", ""))


def normalize_resource(value):
    return _normalize_external_url(value, "INVALID_RESOURCE", "resource")


@dataclass(frozen=True)
class VerifiedTransportPrincipal:
    transport_profile_id: str
    issuer: str
    subject: str
    client_id_or_azp: str
    scopes: tuple[str, ...]
    expires_at: int
    resource: str

    def __post_init__(self):
        if self.transport_profile_id != REMOTE_OAUTH:
            raise TransportAuthError(
                "INVALID_VERIFIED_PRINCIPAL", "external profile is invalid")
        object.__setattr__(self, "issuer", normalize_external_issuer(self.issuer))
        object.__setattr__(self, "subject", _bounded_identity(
            self.subject, "subject"))
        object.__setattr__(self, "client_id_or_azp", _bounded_identity(
            self.client_id_or_azp, "client identity"))
        if (not isinstance(self.scopes, (tuple, list)) or not self.scopes
                or any(not isinstance(item, str) or not item
                       or item != item.strip() for item in self.scopes)):
            raise TransportAuthError(
                "INVALID_VERIFIED_PRINCIPAL", "scopes are invalid")
        object.__setattr__(self, "scopes", tuple(self.scopes))
        if not isinstance(self.expires_at, int):
            raise TransportAuthError(
                "INVALID_VERIFIED_PRINCIPAL", "expiration is invalid")
        object.__setattr__(self, "resource", normalize_resource(self.resource))


class ExternalPrincipalVerifier(Protocol):
    """Production implementation is intentionally deferred to AS selection."""

    async def verify(self, material: str) -> VerifiedTransportPrincipal | None:
        """Return a verified principal without persisting authentication material."""


class LegacyActorAccessToken(AccessToken):
    token: str = Field(repr=False, exclude=True)
    transport_profile_id: str
    actor_id: str


class VerifiedPrincipalAccessToken(AccessToken):
    token: str = Field(repr=False, exclude=True)
    transport_profile_id: str
    issuer: str
    subject: str
    client_id_or_azp: str

    def principal(self):
        return VerifiedTransportPrincipal(
            transport_profile_id=self.transport_profile_id,
            issuer=self.issuer,
            subject=self.subject,
            client_id_or_azp=self.client_id_or_azp,
            scopes=tuple(self.scopes),
            expires_at=self.expires_at,
            resource=self.resource,
        )


class TransportTokenVerifier(TokenVerifier):
    """SDK verifier adapter with explicit, non-fallback profile routing."""

    def __init__(self, *, mode, actor_registry, external_verifier,
                 issuer, resource, required_scope):
        if mode not in (DUAL, OAUTH_ONLY):
            raise TransportAuthError(
                "INVALID_AUTH_MODE", "SDK auth requires DUAL or OAUTH_ONLY")
        if external_verifier is None:
            raise TransportAuthError(
                "EXTERNAL_VERIFIER_REQUIRED", "external verifier is required")
        self.mode = mode
        self.actors = actor_registry
        self.external = external_verifier
        self.issuer = normalize_external_issuer(issuer)
        self.resource = normalize_resource(resource)
        self.required_scope = _bounded_identity(required_scope, "required scope")

    async def verify_token(self, token: str) -> AccessToken | None:
        profile = _profile_context.get()
        if self.mode == DUAL and profile == REMOTE_LEGACY:
            try:
                actor = self.actors.authenticate(token)
            except ActorRegistryError:
                return None
            return LegacyActorAccessToken(
                token=token,
                client_id="EMH_LEGACY_FIXED",
                scopes=[self.required_scope],
                expires_at=None,
                resource=self.resource,
                transport_profile_id=REMOTE_LEGACY,
                actor_id=actor["actor_id"],
            )
        if profile != REMOTE_OAUTH:
            return None
        try:
            principal = await self.external.verify(token)
        except Exception:
            return None
        if not isinstance(principal, VerifiedTransportPrincipal):
            return None
        if (principal.issuer != self.issuer
                or principal.resource != self.resource
                or principal.expires_at <= int(time.time())):
            return None
        return VerifiedPrincipalAccessToken(
            token=token,
            client_id=principal.client_id_or_azp,
            scopes=list(principal.scopes),
            expires_at=principal.expires_at,
            resource=principal.resource,
            transport_profile_id=principal.transport_profile_id,
            issuer=principal.issuer,
            subject=principal.subject,
            client_id_or_azp=principal.client_id_or_azp,
        )


class TransportProfileMiddleware:
    """Set a task-local verifier route before the SDK authentication middleware."""

    def __init__(self, app, mode):
        if mode not in (DUAL, OAUTH_ONLY):
            raise TransportAuthError(
                "INVALID_AUTH_MODE", "profile middleware requires SDK auth mode")
        self.app = app
        self.mode = mode

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        values = [value for key, value in scope.get("headers", ())
                  if key.lower() == PROFILE_HEADER]
        if len(values) > 1:
            await self._reject(send, "AMBIGUOUS_TRANSPORT_PROFILE")
            return
        try:
            supplied = values[0].decode("ascii") if values else None
        except UnicodeDecodeError:
            await self._reject(send, "INVALID_TRANSPORT_PROFILE")
            return
        if self.mode == OAUTH_ONLY:
            if supplied not in (None, REMOTE_OAUTH):
                await self._reject(send, "INVALID_TRANSPORT_PROFILE")
                return
            profile = REMOTE_OAUTH
        else:
            if supplied is None:
                profile = REMOTE_LEGACY
            elif supplied == REMOTE_OAUTH:
                profile = REMOTE_OAUTH
            elif supplied == REMOTE_LEGACY:
                profile = REMOTE_LEGACY
            else:
                await self._reject(send, "INVALID_TRANSPORT_PROFILE")
                return
        marker = _profile_context.set(profile)
        try:
            await self.app(scope, receive, send)
        finally:
            _profile_context.reset(marker)

    @staticmethod
    async def _reject(send, code):
        body = json.dumps({"error": code}, separators=(",", ":")).encode()
        await send({
            "type": "http.response.start", "status": 400,
            "headers": [(b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode())],
        })
        await send({"type": "http.response.body", "body": body})


def validate_auth_mode(mode):
    if mode not in TRANSPORT_AUTH_MODES:
        raise TransportAuthError("INVALID_AUTH_MODE", "auth mode is invalid")
    return mode
