"""Tes registrasi guru, verifikasi admin, dan manajemen akun."""
from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from safety_ai.api.auth import configure_auth
from safety_ai.api.auth_routes import router as auth_router
from safety_ai.auth.credentials import hash_sia_password
from safety_ai.auth.provider import AuthError, SiaAuthProvider
from safety_ai.auth.session import SessionManager
from safety_ai.auth.settings import AuthSettings
from safety_ai.auth.store import LocalAccountStore


def make_settings(tmp_path: Path, **overrides) -> AuthSettings:
    values = dict(
        secret="test-secret-yang-cukup-panjang",
        cookie_name="sia_session",
        max_age_seconds=3600,
        cookie_secure=False,
        cookie_samesite="lax",
        allowed_roles=frozenset({"admin", "guru"}),
        provider="local",
        users_collection="users",
        auth_accounts_collection="_auth_accounts",
        profiles_collection="profiles",
        auth_api_url=None,
        sia_cookie_name="tkbf_token",
        sia_jwt_secret="",
        sia_credential_path=None,
        sia_project_id=None,
        sia_client_email=None,
        sia_private_key=None,
        allowed_origins=(),
        local_db_path=str(tmp_path / "accounts.db"),
        sync_to_sia=False,
        allow_registration=True,
        require_verification=True,
    )
    values.update(overrides)
    return AuthSettings(**values)


def build_client(tmp_path: Path, **overrides):
    settings = make_settings(tmp_path, **overrides)
    store = LocalAccountStore(settings.local_db_path)
    store.save_user(
        uid="uid-admin",
        email="admin@sekolah.id",
        name="Admin Sekolah",
        role="admin",
        password_hash=hash_sia_password("admin12345"),
        source="local",
    )
    session = SessionManager(
        secret=settings.secret,
        cookie_name=settings.cookie_name,
        max_age=settings.max_age_seconds,
        allowed_roles=settings.allowed_roles,
    )
    provider = SiaAuthProvider(settings, store=store)
    configure_auth(settings, session, provider)
    app = FastAPI()
    app.include_router(auth_router)
    return TestClient(app), provider, store


def test_public_registration_always_guru_and_waiting_for_verification(tmp_path):
    client, provider, _ = build_client(tmp_path)

    # Peran admin diminta, tetapi registrasi publik tetap membuat guru.
    user = asyncio.run(
        provider.register_password(
            identifier="guru@sekolah.id",
            password="guru12345",
            name="Guru Baru",
            role="admin",
        )
    )
    assert user.role == "guru"
    assert user.is_verified is False

    try:
        asyncio.run(provider.authenticate_password("guru@sekolah.id", "guru12345"))
    except AuthError as exc:
        assert exc.code == "ACCOUNT_NOT_VERIFIED"
        assert exc.status_code == 403
    else:
        raise AssertionError("akun belum terverifikasi tidak boleh login")

    account = provider.store.find_by_email("guru@sekolah.id")
    assert account is not None
    approved = asyncio.run(provider.set_account_verified(account.uid, True))
    assert approved.is_verified is True

    logged_in = asyncio.run(provider.authenticate_password("guru@sekolah.id", "guru12345"))
    assert logged_in.uid == account.uid
    assert logged_in.role == "guru"


def test_admin_can_manage_accounts_from_api(tmp_path):
    client, provider, store = build_client(tmp_path)
    guru_uid = None

    registered = client.post(
        "/api/auth/register",
        json={
            "email": "guru.api@sekolah.id",
            "password": "guru12345",
            "name": "Guru API",
            "role": "admin",
        },
    )
    assert registered.status_code == 200
    assert registered.json()["user"]["role"] == "guru"
    assert registered.json()["user"]["is_verified"] is False
    assert "verifikasi" in registered.json()["message"].lower()
    guru_uid = registered.json()["user"]["uid"]

    # Akun belum terverifikasi ditolak saat login.
    denied = TestClient(client.app).post(
        "/api/auth/login",
        json={"identifier": "guru.api@sekolah.id", "password": "guru12345"},
    )
    assert denied.status_code == 403
    assert denied.json()["detail"]["code"] == "ACCOUNT_NOT_VERIFIED"

    admin = client.post(
        "/api/auth/login",
        json={"identifier": "admin@sekolah.id", "password": "admin12345"},
    )
    assert admin.status_code == 200

    accounts = client.get("/api/auth/accounts")
    assert accounts.status_code == 200
    guru = next(item for item in accounts.json()["items"] if item["uid"] == guru_uid)
    assert guru["is_verified"] is False
    assert "password_hash" not in guru

    verified = client.post(
        f"/api/auth/admin/accounts/{guru_uid}/verification", json={"verified": True}
    )
    assert verified.status_code == 200
    assert verified.json()["user"]["is_verified"] is True

    guru_client = TestClient(client.app)
    allowed = guru_client.post(
        "/api/auth/login",
        json={"identifier": "guru.api@sekolah.id", "password": "guru12345"},
    )
    assert allowed.status_code == 200
    forbidden = guru_client.post(
        "/api/auth/admin/accounts",
        json={
            "email": "admin.tidak.valid@sekolah.id",
            "password": "rahasia123",
            "role": "admin",
        },
    )
    assert forbidden.status_code == 403

    created = client.post(
        "/api/auth/admin/accounts",
        json={
            "email": "admin.kedua@sekolah.id",
            "password": "admin54321",
            "name": "Admin Kedua",
            "role": "admin",
        },
    )
    assert created.status_code == 200
    assert created.json()["user"]["role"] == "admin"
    assert created.json()["user"]["is_verified"] is True

    deleted = client.delete(f"/api/auth/admin/accounts/{guru_uid}")
    assert deleted.status_code == 200
    assert store.find_by_uid(guru_uid) is None

    self_delete = client.delete("/api/auth/admin/accounts/uid-admin")
    assert self_delete.status_code == 400
    assert self_delete.json()["detail"]["code"] == "SELF_DELETE"


def test_verification_is_checked_again_on_each_request(tmp_path):
    client, _, store = build_client(tmp_path)
    account = store.find_by_email("admin@sekolah.id")
    assert account is not None

    assert client.post(
        "/api/auth/login",
        json={"identifier": "admin@sekolah.id", "password": "admin12345"},
    ).status_code == 200

    # Admin mencabut verifikasi akun yang sedang login: cookie lama langsung
    # tidak boleh dipakai lagi.
    revoked = client.post(
        f"/api/auth/admin/accounts/{account.uid}/verification", json={"verified": False}
    )
    assert revoked.status_code == 200
    assert client.get("/api/auth/me").status_code == 403
