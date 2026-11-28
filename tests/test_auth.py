"""Tes autentikasi dashboard: sesi cookie, PBKDF2 SIA, RBAC, dan SSO."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from safety_ai.api.auth import configure_auth, require_auth
from safety_ai.api.auth_routes import router as auth_router
from safety_ai.auth import AuthSettings, AuthUser, SessionManager
from safety_ai.auth.provider import (
    AuthError,
    SiaAuthProvider,
    decode_sia_jwt,
    map_sia_role,
    verify_sia_password,
)


class FakeProvider:
    def __init__(self):
        self.password_user = AuthUser(
            uid="uid-admin-1",
            email="admin@gmail.com",
            name="Administrator TK Bina Fitrah",
            role="admin",
        )
        self.sso_user = AuthUser(
            uid="uid-teacher-1",
            email="gurua@gmail.com",
            name="Guru Isma Diyah",
            role="guru",
        )
        self.sso_token_used = None

    async def authenticate_password(self, identifier, password):
        if password != "demo12345":
            raise AuthError("Email/username atau kata sandi tidak valid", 401, "INVALID_CREDENTIALS")
        return self.password_user

    async def authenticate_token(self, token):
        self.sso_token_used = token
        if token != "valid-sia-jwt":
            raise AuthError("Token SIA tidak valid", 401, "TOKEN_INVALID")
        return self.sso_user

    def close(self):
        pass


@pytest.fixture()
def auth_app():
    settings = AuthSettings(
        secret="test-secret-yang-cukup-panjang-untuk-pengujian",
        cookie_name="sia_session",
        max_age_seconds=3600,
        cookie_secure=False,
        cookie_samesite="lax",
        allowed_roles=frozenset({"admin", "guru"}),
        provider="sia_api",
        users_collection="users",
        auth_accounts_collection="_auth_accounts",
        profiles_collection="profiles",
        auth_api_url="http://sia.test",
        sia_cookie_name="tkbf_token",
        sia_jwt_secret="sia-jwt-secret",
        sia_credential_path=None,
        sia_project_id=None,
        sia_client_email=None,
        sia_private_key=None,
        allowed_origins=("http://testserver",),
    )
    session = SessionManager(
        secret=settings.secret,
        cookie_name=settings.cookie_name,
        max_age=settings.max_age_seconds,
        allowed_roles=settings.allowed_roles,
    )
    provider = FakeProvider()
    configure_auth(settings, session, provider)

    app = FastAPI()
    app.include_router(auth_router)

    @app.get("/api/alerts")
    async def alerts(user=Depends(require_auth)):
        return {"items": [], "user": user.to_dict()}

    @app.get("/api/alerts/events")
    async def sse(user=Depends(require_auth)):
        return {"sse": True}

    return app, session, provider


def test_session_roundtrip_and_tamper(auth_app):
    _, session, _ = auth_app
    user = AuthUser(uid="u1", email="u1@test.local", name="User", role="guru")
    token = session.create_token(user, now=1000.0)
    assert session.read_token(token, now=1001.0) == user
    assert session.read_token(token + "x", now=1001.0) is None
    assert session.read_token(token, now=1000.0 + session.max_age + 1) is None


def test_session_rejects_parent_role(auth_app):
    _, session, _ = auth_app
    token = session.create_token(AuthUser(uid="p", email="p@test.local", name="Parent", role="parent"))
    assert session.read_token(token) is None


def test_sia_password_hash_compatibility():
    password = "demo12345"
    salt_hex = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt_hex.encode("utf-8"), 100_000, 32
    ).hex()
    stored = f"pbkdf2_sha256$100000${salt_hex}${digest}"
    assert verify_sia_password(password, stored)
    assert not verify_sia_password("salah", stored)
    assert map_sia_role("teacher") == "guru"
    assert map_sia_role("admin") == "admin"


def test_decode_sia_jwt():
    secret = "sia-jwt-secret"
    header = base64.urlsafe_b64encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(
        json.dumps({"userId": "u1", "email": "x@test.local", "role": "teacher", "exp": time.time() + 60}).encode()
    ).rstrip(b"=").decode()
    signing_input = f"{header}.{payload}".encode()
    signature = base64.urlsafe_b64encode(
        hmac.new(secret.encode(), signing_input, hashlib.sha256).digest()
    ).rstrip(b"=").decode()
    token = f"{header}.{payload}.{signature}"
    claims = decode_sia_jwt(token, secret)
    assert claims["role"] == "teacher"
    with pytest.raises(AuthError):
        decode_sia_jwt(token + "x", secret)


def test_login_sets_httponly_cookie_and_me(auth_app):
    app, _, _ = auth_app
    client = TestClient(app)

    assert client.get("/api/auth/me").status_code == 401
    assert client.get("/api/alerts").status_code == 401
    assert client.get("/api/alerts/events").status_code == 401

    response = client.post(
        "/api/auth/login",
        json={"identifier": "admin@gmail.com", "password": "demo12345"},
    )
    assert response.status_code == 200
    assert response.json()["user"]["role"] == "admin"
    set_cookie = response.headers["set-cookie"]
    assert "sia_session=" in set_cookie
    assert "httponly" in set_cookie.lower()
    assert "max-age=3600" in set_cookie.lower()

    cookie = client.cookies.get("sia_session")
    assert cookie
    me = client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["user"]["email"] == "admin@gmail.com"
    assert client.get("/api/alerts").status_code == 200

    client.post("/api/auth/logout")
    assert client.get("/api/auth/me").status_code == 401


def test_wrong_password_rejected(auth_app):
    app, _, _ = auth_app
    client = TestClient(app)
    response = client.post(
        "/api/auth/login",
        json={"identifier": "admin@gmail.com", "password": "salah"},
    )
    assert response.status_code == 401
    assert response.json()["detail"]["code"] == "INVALID_CREDENTIALS"


def test_sso_exchanges_sia_cookie(auth_app):
    app, _, provider = auth_app
    client = TestClient(app)
    client.cookies.set("tkbf_token", "valid-sia-jwt")

    response = client.get("/api/auth/me")
    assert response.status_code == 200
    assert response.json()["user"]["role"] == "guru"
    assert provider.sso_token_used == "valid-sia-jwt"
    assert client.cookies.get("sia_session")

    # Sesi sudah terbentuk, permintaan berikutnya tidak perlu cookie SIA lagi.
    client.cookies.delete("tkbf_token")
    assert client.get("/api/alerts").status_code == 200


def test_firestore_provider_is_lazy(auth_app):
    """Provider tidak membuka koneksi/firebase saat dibuat."""
    provider = SiaAuthProvider(AuthSettings(
        secret="s", cookie_name="c", max_age_seconds=60, cookie_secure=False,
        cookie_samesite="lax", allowed_roles=frozenset({"admin", "guru"}),
        provider="sia_firestore", users_collection="users",
        auth_accounts_collection="_auth_accounts", profiles_collection="profiles",
        auth_api_url=None, sia_cookie_name="tkbf_token",
        sia_jwt_secret="", sia_credential_path=None, sia_project_id=None,
        sia_client_email=None, sia_private_key=None, allowed_origins=(),
    ))
    assert provider._sia_app is None
