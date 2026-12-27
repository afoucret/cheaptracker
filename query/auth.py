from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
import re
import secrets
from typing import Any, Callable, Mapping

ROLE_ACTIONS = {
    "read": frozenset({"info", "renew", "search"}),
    "admin": frozenset({"admin", "info", "renew", "search"}),
}
ROLES = set(ROLE_ACTIONS)
DEFAULT_TTL_SEC = 900
MAX_TTL_SEC = 3600
DEFAULT_ISSUER = "cheaptracker"
DEFAULT_AUDIENCE = "cheaptracker-api"
JWT_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
BASE64URL_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
MAX_TOKEN_LENGTH = 4096


class AuthError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Principal:
    role: str
    token_id: str | None = None
    issued_at: datetime | None = None
    expires_at: datetime | None = None
    ttl_sec: int | None = None
    actions: frozenset[str] = frozenset()

    def has_action(self, action: str) -> bool:
        return action in self.actions

    def public_dict(self) -> dict[str, Any]:
        return {
            "token_id": self.token_id,
            "role": self.role,
            "actions": sorted(self.actions),
            "issued_at": _format_time(self.issued_at),
            "expires_at": _format_time(self.expires_at),
            "ttl_sec": self.ttl_sec,
        }


class TokenService:
    def __init__(
        self,
        *,
        master_api_key: str,
        default_ttl_sec: int = DEFAULT_TTL_SEC,
        max_ttl_sec: int = MAX_TTL_SEC,
        issuer: str = DEFAULT_ISSUER,
        audience: str = DEFAULT_AUDIENCE,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if len(master_api_key.encode("utf-8")) < 32:
            raise ValueError("MASTER_API_KEY must contain at least 32 bytes")
        if default_ttl_sec < 1 or max_ttl_sec < default_ttl_sec or max_ttl_sec > MAX_TTL_SEC:
            raise ValueError("token TTL configuration is invalid")
        self.master_api_key = master_api_key.encode("utf-8")
        self.default_ttl_sec = default_ttl_sec
        self.max_ttl_sec = max_ttl_sec
        self.issuer = issuer
        self.audience = audience
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    @classmethod
    def from_env(cls) -> TokenService:
        master_api_key = os.environ.get("MASTER_API_KEY", "")
        if not master_api_key:
            raise AuthError(503, "Authentication is not configured")
        try:
            return cls(
                master_api_key=master_api_key,
                default_ttl_sec=int(os.environ.get("TOKEN_TTL_SEC", DEFAULT_TTL_SEC)),
                max_ttl_sec=int(os.environ.get("TOKEN_MAX_TTL_SEC", MAX_TTL_SEC)),
                issuer=os.environ.get("TOKEN_ISSUER", DEFAULT_ISSUER),
                audience=os.environ.get("TOKEN_AUDIENCE", DEFAULT_AUDIENCE),
            )
        except (TypeError, ValueError) as exc:
            raise AuthError(503, "Authentication configuration is invalid") from exc

    def authenticate(self, credential: str) -> Principal:
        if not isinstance(credential, str) or not credential or len(credential) > MAX_TOKEN_LENGTH:
            raise AuthError(401, "Invalid or expired token")
        if hmac.compare_digest(credential.encode("utf-8"), self.master_api_key):
            return Principal(role="master", actions=frozenset({"admin"}))
        return self.verify(credential)

    def verify(self, credential: str) -> Principal:
        try:
            header_part, payload_part, signature_part = credential.split(".")
            signature = _decode_base64url(signature_part)
            expected = hmac.new(
                self.master_api_key,
                f"{header_part}.{payload_part}".encode("ascii"),
                hashlib.sha256,
            ).digest()
            if not hmac.compare_digest(signature, expected):
                raise AuthError(401, "Invalid or expired token")
            header = _decode_json_object(header_part)
            payload = _decode_json_object(payload_part)
            if header != {"alg": "HS256", "typ": "JWT"}:
                raise AuthError(401, "Invalid or expired token")
            return self._validate_claims(payload)
        except AuthError:
            raise
        except (ValueError, TypeError, UnicodeError, json.JSONDecodeError, binascii.Error):
            raise AuthError(401, "Invalid or expired token") from None

    def create_token(
        self,
        principal: Principal,
        *,
        role: Any,
        ttl_sec: Any = None,
    ) -> tuple[str, Principal]:
        if not principal.has_action("admin"):
            raise AuthError(403, "Admin role required")
        if not isinstance(role, str) or role not in ROLES:
            raise AuthError(400, "role must be admin or read")
        ttl = self._ttl(ttl_sec if ttl_sec is not None else self.default_ttl_sec)
        return self._issue(role, ttl)

    def renew_token(self, principal: Principal, *, ttl_sec: Any = None) -> tuple[str, Principal]:
        if principal.role not in ROLES or not principal.has_action("renew") or principal.ttl_sec is None:
            raise AuthError(403, "Only an admin or read token can be renewed")
        ttl = self._ttl(ttl_sec if ttl_sec is not None else principal.ttl_sec)
        return self._issue(principal.role, ttl)

    def _issue(self, role: str, ttl_sec: int) -> tuple[str, Principal]:
        issued_at = self._now()
        issued_epoch = int(issued_at.timestamp())
        expires_epoch = issued_epoch + ttl_sec
        token_id = secrets.token_hex(16)
        header = {"alg": "HS256", "typ": "JWT"}
        payload = {
            "actions": sorted(ROLE_ACTIONS[role]),
            "aud": self.audience,
            "exp": expires_epoch,
            "iat": issued_epoch,
            "iss": self.issuer,
            "jti": token_id,
            "role": role,
        }
        header_part = _encode_json(header)
        payload_part = _encode_json(payload)
        signing_input = f"{header_part}.{payload_part}".encode("ascii")
        signature = hmac.new(self.master_api_key, signing_input, hashlib.sha256).digest()
        credential = f"{header_part}.{payload_part}.{_encode_base64url(signature)}"
        principal = Principal(
            role=role,
            token_id=token_id,
            issued_at=datetime.fromtimestamp(issued_epoch, timezone.utc),
            expires_at=datetime.fromtimestamp(expires_epoch, timezone.utc),
            ttl_sec=ttl_sec,
            actions=ROLE_ACTIONS[role],
        )
        return credential, principal

    def _validate_claims(self, payload: Mapping[str, Any]) -> Principal:
        if payload.get("iss") != self.issuer or payload.get("aud") != self.audience:
            raise AuthError(401, "Invalid or expired token")
        token_id = payload.get("jti")
        role = payload.get("role")
        actions = payload.get("actions")
        issued_epoch = payload.get("iat")
        expires_epoch = payload.get("exp")
        if not isinstance(token_id, str) or not JWT_ID_PATTERN.fullmatch(token_id):
            raise AuthError(401, "Invalid or expired token")
        if not isinstance(role, str) or role not in ROLES:
            raise AuthError(401, "Invalid or expired token")
        if (
            not isinstance(actions, list)
            or any(not isinstance(item, str) for item in actions)
            or len(actions) != len(set(actions))
            or frozenset(actions) != ROLE_ACTIONS[role]
        ):
            raise AuthError(401, "Invalid or expired token")
        if any(isinstance(value, bool) or not isinstance(value, int) for value in (issued_epoch, expires_epoch)):
            raise AuthError(401, "Invalid or expired token")
        now = int(self._now().timestamp())
        ttl = expires_epoch - issued_epoch
        if (
            expires_epoch <= now
            or issued_epoch > now + 30
            or ttl < 1
            or ttl > self.max_ttl_sec
        ):
            raise AuthError(401, "Invalid or expired token")
        return Principal(
            role=role,
            token_id=token_id,
            issued_at=datetime.fromtimestamp(issued_epoch, timezone.utc),
            expires_at=datetime.fromtimestamp(expires_epoch, timezone.utc),
            ttl_sec=ttl,
            actions=ROLE_ACTIONS[role],
        )

    def _now(self) -> datetime:
        value = self.clock()
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def _ttl(self, value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise AuthError(400, "ttl_sec must be an integer")
        if not 1 <= value <= self.max_ttl_sec:
            raise AuthError(400, f"ttl_sec must be between 1 and {self.max_ttl_sec}")
        return value


def _encode_json(value: Mapping[str, Any]) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return _encode_base64url(raw)


def _encode_base64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _decode_base64url(value: str) -> bytes:
    if not value or not BASE64URL_PATTERN.fullmatch(value):
        raise ValueError("invalid base64url value")
    decoded = base64.b64decode(
        value + "=" * (-len(value) % 4),
        altchars=b"-_",
        validate=True,
    )
    if _encode_base64url(decoded) != value:
        raise ValueError("non-canonical base64url value")
    return decoded


def _decode_json_object(value: str) -> Mapping[str, Any]:
    decoded = json.loads(_decode_base64url(value))
    if not isinstance(decoded, Mapping):
        raise ValueError("JWT segment must contain an object")
    return decoded


def _format_time(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
