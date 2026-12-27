from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json

import pytest

import query.handler as handler_module
from query.auth import AuthError, TokenService
from query.handler import handler

MASTER_KEY = "master-test-key-with-at-least-32-bytes"


class Clock:
    def __init__(self) -> None:
        self.value = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.value

    def advance(self, seconds: int) -> None:
        self.value += timedelta(seconds=seconds)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def service(clock: Clock) -> TokenService:
    return TokenService(master_api_key=MASTER_KEY, clock=clock)


def mint(service: TokenService, role: str = "read", ttl_sec: int = 60) -> tuple[str, object]:
    master = service.authenticate(MASTER_KEY)
    return service.create_token(master, role=role, ttl_sec=ttl_sec)


def api_event(
    method: str,
    path: str,
    credential: str | None = None,
    body: object = None,
    *,
    base64_body: bool = False,
) -> dict:
    headers = {"Authorization": f"Bearer {credential}"} if credential else {}
    encoded_body = "" if body is None else json.dumps(body)
    if base64_body and body is not None:
        encoded_body = base64.b64encode(encoded_body.encode()).decode()
    return {
        "requestContext": {"http": {"method": method, "path": path}},
        "headers": headers,
        "body": encoded_body,
        "isBase64Encoded": base64_body,
    }


def test_master_mints_short_lived_signed_jwts(service: TokenService) -> None:
    credential, principal = mint(service, "read", 60)
    header_part, payload_part, _ = credential.split(".")
    header = json.loads(base64.urlsafe_b64decode(header_part + "=="))
    payload = json.loads(base64.urlsafe_b64decode(payload_part + "=="))

    assert header == {"alg": "HS256", "typ": "JWT"}
    assert payload["role"] == "read"
    assert payload["actions"] == ["info", "renew", "search"]
    assert payload["exp"] - payload["iat"] == 60
    assert payload["iss"] == "cheaptracker"
    assert payload["aud"] == "cheaptracker-api"
    assert payload["jti"] == principal.token_id
    assert MASTER_KEY not in credential
    assert service.authenticate(credential).role == "read"


def test_admin_can_mint_both_roles_but_read_cannot(service: TokenService) -> None:
    admin_credential, _ = mint(service, "admin")
    admin = service.authenticate(admin_credential)
    read_credential, _ = mint(service, "read")
    read = service.authenticate(read_credential)

    assert admin.has_action("admin") and admin.has_action("info") and admin.has_action("search")
    assert read.has_action("info") and read.has_action("search") and read.has_action("renew")
    assert not read.has_action("admin")
    assert service.create_token(admin, role="admin")[1].role == "admin"
    assert service.create_token(admin, role="read")[1].role == "read"
    with pytest.raises(AuthError) as error:
        service.create_token(read, role="admin")
    assert error.value.status == 403


def test_tampering_wrong_keys_and_expiry_are_rejected(service: TokenService, clock: Clock) -> None:
    credential, _ = mint(service)
    header, payload, signature = credential.split(".")
    tampered_payload = base64.urlsafe_b64encode(
        json.dumps({"role": "admin"}).encode()
    ).rstrip(b"=").decode()
    with pytest.raises(AuthError) as error:
        service.verify(f"{header}.{tampered_payload}.{signature}")
    assert error.value.status == 401

    other = TokenService(master_api_key="another-master-key-with-32-bytes", clock=clock)
    with pytest.raises(AuthError):
        other.verify(credential)

    clock.advance(61)
    with pytest.raises(AuthError) as error:
        service.verify(credential)
    assert error.value.status == 401


def test_algorithm_audience_and_future_tokens_are_rejected(service: TokenService, clock: Clock) -> None:
    now = int(clock.value.timestamp())
    claims = {
        "actions": ["info", "renew", "search"],
        "aud": "cheaptracker-api",
        "exp": now + 60,
        "iat": now,
        "iss": "cheaptracker",
        "jti": "a" * 32,
        "role": "read",
    }
    for header, payload in (
        ({"alg": "none", "typ": "JWT"}, claims),
        ({"alg": "HS256", "typ": "JWT"}, {**claims, "aud": "other"}),
        ({"alg": "HS256", "typ": "JWT"}, {**claims, "actions": ["admin"]}),
        ({"alg": "HS256", "typ": "JWT"}, {**claims, "iat": now + 31, "exp": now + 91}),
    ):
        credential = signed_token(service, header, payload)
        with pytest.raises(AuthError) as error:
            service.verify(credential)
        assert error.value.status == 401


def test_noncanonical_signature_encodings_are_rejected(service: TokenService) -> None:
    credential, _ = mint(service)
    header, payload, signature = credential.split(".")
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    for character in alphabet:
        candidate = signature[:-1] + character
        if candidate == signature:
            continue
        with pytest.raises(AuthError) as error:
            service.verify(f"{header}.{payload}.{candidate}")
        assert error.value.status == 401


def test_missing_master_environment_has_a_controlled_error(monkeypatch) -> None:
    monkeypatch.delenv("MASTER_API_KEY", raising=False)
    with pytest.raises(AuthError) as error:
        TokenService.from_env()
    assert error.value.status == 503


def test_renewal_returns_a_new_jwt_and_old_jwt_keeps_its_original_expiry(
    service: TokenService,
    clock: Clock,
) -> None:
    original, _ = mint(service, "read", 60)
    clock.advance(30)
    principal = service.authenticate(original)
    renewed, renewed_principal = service.renew_token(principal)

    assert renewed != original
    assert renewed_principal.token_id != principal.token_id
    assert renewed_principal.role == "read"
    assert renewed_principal.ttl_sec == 60
    assert service.authenticate(original).role == "read"
    assert service.authenticate(renewed).role == "read"

    clock.advance(31)
    with pytest.raises(AuthError):
        service.authenticate(original)
    assert service.authenticate(renewed).role == "read"

    with pytest.raises(AuthError) as error:
        service.renew_token(service.authenticate(MASTER_KEY))
    assert error.value.status == 403


def test_ttl_limits_and_weak_master_keys_are_rejected(service: TokenService, clock: Clock) -> None:
    master = service.authenticate(MASTER_KEY)
    for ttl in (0, 3601, True, 1.5, "60"):
        with pytest.raises(AuthError) as error:
            service.create_token(master, role="read", ttl_sec=ttl)
        assert error.value.status == 400
    with pytest.raises(ValueError):
        TokenService(master_api_key="short", clock=clock)
    with pytest.raises(ValueError):
        TokenService(master_api_key=MASTER_KEY, default_ttl_sec=100, max_ttl_sec=50, clock=clock)


def test_http_master_admin_search_and_renewal_workflow(service: TokenService, monkeypatch) -> None:
    monkeypatch.setattr(handler_module, "get_auth_service", lambda: service)
    monkeypatch.setattr(handler_module, "search", lambda params: [])

    assert handler(api_event("GET", "/"))["statusCode"] == 401
    assert handler(api_event("GET", "/", MASTER_KEY))["statusCode"] == 403

    created = handler(api_event("POST", "/admin/tokens", MASTER_KEY, {"role": "read", "ttl_sec": 60}))
    assert created["statusCode"] == 201
    search_token = json.loads(created["body"])["token"]
    assert handler(api_event("GET", "/", search_token))["statusCode"] == 200
    assert handler(api_event("POST", "/admin/tokens", search_token, {"role": "admin"}))["statusCode"] == 403

    admin_created = handler(api_event("POST", "/admin/tokens", MASTER_KEY, {"role": "admin"}, base64_body=True))
    admin_token = json.loads(admin_created["body"])["token"]
    admin_search = handler(api_event("POST", "/admin/tokens", admin_token, {"role": "read"}))
    assert admin_search["statusCode"] == 201

    renewed = handler(api_event("POST", "/auth/renew", search_token, {}))
    assert renewed["statusCode"] == 200
    renewed_token = json.loads(renewed["body"])["token"]
    assert renewed_token != search_token
    assert handler(api_event("GET", "/", search_token))["statusCode"] == 200
    assert handler(api_event("GET", "/", renewed_token))["statusCode"] == 200


def test_http_validation_and_method_boundaries(service: TokenService, monkeypatch) -> None:
    monkeypatch.setattr(handler_module, "get_auth_service", lambda: service)
    monkeypatch.setattr(handler_module, "search", lambda params: [])
    credential, _ = mint(service)

    invalid_json = api_event("POST", "/admin/tokens", MASTER_KEY)
    invalid_json["body"] = "not-json"
    assert handler(invalid_json)["statusCode"] == 400
    assert handler(api_event("POST", "/auth/renew", credential, {"role": "admin"}))["statusCode"] == 400
    assert handler(api_event("POST", "/", credential))["statusCode"] == 405
    assert handler(api_event("GET", "/missing", credential))["statusCode"] == 404
    assert handler(api_event("OPTIONS", "/"))["statusCode"] == 204
    assert handler(api_event("GET", "/", credential + "x"))["statusCode"] == 401


def signed_token(service: TokenService, header: dict, payload: dict) -> str:
    def encode(value: dict) -> str:
        raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    header_part = encode(header)
    payload_part = encode(payload)
    signing_input = f"{header_part}.{payload_part}".encode()
    signature = hmac.new(service.master_api_key, signing_input, hashlib.sha256).digest()
    signature_part = base64.urlsafe_b64encode(signature).rstrip(b"=").decode()
    return f"{header_part}.{payload_part}.{signature_part}"
