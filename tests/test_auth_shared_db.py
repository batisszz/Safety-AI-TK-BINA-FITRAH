"""Tes database akun lokal Safety AI + sinkronisasi dua arah dengan SIA."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from safety_ai.api.auth import configure_auth
from safety_ai.api.auth_routes import router as auth_router
from safety_ai.auth.credentials import hash_sia_password, verify_sia_password
from safety_ai.auth.models import AuthUser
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
        provider="sia_api",
        users_collection="users",
        auth_accounts_collection="_auth_accounts",
        profiles_collection="profiles",
        auth_api_url="http://sia.test",
        sia_cookie_name="tkbf_token",
        sia_jwt_secret="",
        sia_credential_path=None,
        sia_project_id=None,
        sia_client_email=None,
        sia_private_key=None,
        allowed_origins=("http://testserver",),
        local_db_path=str(tmp_path / "accounts.db"),
        sync_to_sia=False,
    )
    values.update(overrides)
    return AuthSettings(**values)


def test_local_store_roundtrip_and_outbox(tmp_path):
    store = LocalAccountStore(tmp_path / "accounts.db")
    password_hash = hash_sia_password("demo12345")
    account = store.save_user(
        uid="uid_1",
        email="Guru@Example.com",
        name="Guru Contoh",
        role="guru",
        password_hash=password_hash,
        source="local",
        username="guru-contoh",
    )

    assert account.email == "guru@example.com"
    assert account.username == "guru-contoh"
    assert verify_sia_password("demo12345", account.password_hash or "")
    assert not verify_sia_password("salah", account.password_hash or "")

    assert store.find_by_uid("uid_1") is not None
    assert store.find_by_email("GURU@example.com") is not None
    assert store.find_by_identifier("guru contoh") is not None
    assert store.find_by_identifier("guru@example.com") is not None

    # Email sama dengan UID berbeda harus memakai UID lama (tidak duplikat).
    same = store.save_user(uid="uid_lain", email="guru@example.com", name="Nama Baru")
    assert same.uid == "uid_1"
    assert store.stats()["accounts"] == 1

    new_hash = hash_sia_password("baru12345")
    store.set_password("uid_1", new_hash)
    updated = store.find_by_uid("uid_1")
    assert updated is not None
    assert verify_sia_password("baru12345", updated.password_hash or "")
    assert not verify_sia_password("demo12345", updated.password_hash or "")

    store.queue_sync("upsert_account", {"uid": "uid_1", "email": "guru@example.com"})
    pending = store.pending_sync()
    assert len(pending) == 1
    assert pending[0].operation == "upsert_account"
    store.mark_sync_failed(pending[0].id, "jaringan mati")
    assert store.stats()["last_sync_error"] == "jaringan mati"
    store.delete_sync(pending[0].id)
    assert store.stats()["pending_sync"] == 0


def test_provider_mirrors_sia_login_to_local(tmp_path):
    settings = make_settings(tmp_path)
    provider = SiaAuthProvider(settings)

    async def fake_api_login(identifier, password):
        assert identifier == "guru@example.com"
        assert password == "demo12345"
        return AuthUser(
            uid="sia-uid-1",
            email="guru@example.com",
            name="Guru SIA",
            role="guru",
            source="sia",
        )

    provider._api_login = fake_api_login  # type: ignore[assignment]
    user = asyncio.run(provider.authenticate_password("guru@example.com", "demo12345"))

    assert user.uid == "sia-uid-1"
    local = provider.store.find_by_email("guru@example.com") if provider.store else None
    assert local is not None
    assert local.uid == "sia-uid-1"
    assert verify_sia_password("demo12345", local.password_hash or "")


def test_provider_falls_back_to_local_when_sia_is_down(tmp_path):
    settings = make_settings(tmp_path)
    first = SiaAuthProvider(settings)

    async def fake_api_login(identifier, password):
        return AuthUser(
            uid="sia-uid-2",
            email="admin@example.com",
            name="Admin",
            role="admin",
            source="sia",
        )

    first._api_login = fake_api_login  # type: ignore[assignment]
    asyncio.run(first.authenticate_password("admin@example.com", "demo12345"))
    first.close()

    # Provider baru (simulasi server restart) dengan SIA yang mati.
    second = SiaAuthProvider(settings)

    async def offline_api_login(identifier, password):
        raise AuthError("Tidak dapat menghubungi server SIA", 503, "SIA_UNAVAILABLE")

    second._api_login = offline_api_login  # type: ignore[assignment]
    user = asyncio.run(second.authenticate_password("admin@example.com", "demo12345"))

    assert user.uid == "sia-uid-2"
    assert user.role == "admin"
    assert second.status()["local_db"] is True

    # Panggilan berikutnya langsung memakai local tanpa memanggil SIA lagi
    # (circuit breaker).
    async def should_not_be_called(identifier, password):
        raise AssertionError("SIA seharusnya dilewati saat circuit breaker aktif")

    second._api_login = should_not_be_called  # type: ignore[assignment]
    assert asyncio.run(second.authenticate_password("admin@example.com", "demo12345")).uid == "sia-uid-2"


def test_register_queues_sync_when_sia_credentials_missing(tmp_path):
    settings = make_settings(tmp_path, sync_to_sia=True)
    provider = SiaAuthProvider(settings)
    assert provider.directory is not None
    assert provider.directory.available is False

    user = asyncio.run(
        provider.register_password(
            identifier="baru@example.com",
            password="rahasia123",
            name="Guru Baru",
            role="guru",
        )
    )

    assert user.email == "baru@example.com"
    local = provider.store.find_by_email("baru@example.com") if provider.store else None
    assert local is not None
    assert local.password_hash and verify_sia_password("rahasia123", local.password_hash)
    assert provider.store.stats()["pending_sync"] == 1

    result = asyncio.run(provider.sync_pending())
    assert result["enabled"] is False
    assert result["pending"] == 1


def test_change_password_updates_local_and_queues_sync(tmp_path):
    settings = make_settings(tmp_path, sync_to_sia=True)
    provider = SiaAuthProvider(settings)
    # Pastikan jalur verifikasi kata sandi lama tidak memanggil jaringan.
    provider._sia_down_until = time.time() + 60

    user = asyncio.run(
        provider.register_password(
            identifier="ganti@example.com",
            password="lama12345",
            name="Guru Ganti",
            role="guru",
        )
    )
    updated = asyncio.run(provider.change_password(user, "lama12345", "baru12345"))

    local = provider.store.find_by_uid(updated.uid) if provider.store else None
    assert local is not None
    assert verify_sia_password("baru12345", local.password_hash or "")
    assert not verify_sia_password("lama12345", local.password_hash or "")
    # Satu upsert dari registrasi + satu update_password dari ganti sandi.
    assert provider.store.stats()["pending_sync"] == 2

    with pytest.raises(AuthError) as exc_info:
        asyncio.run(provider.change_password(updated, "salah", "lagi12345"))
    assert exc_info.value.code == "INVALID_OLD_PASSWORD"


def test_import_from_sia_seeds_local_database(tmp_path):
    settings = make_settings(tmp_path, sync_to_sia=True)
    provider = SiaAuthProvider(settings)

    class FakeDirectory:
        available = True

        async def list_accounts(self, limit=1000):
            return [
                {
                    "uid": "sia-import-1",
                    "email": "import@example.com",
                    "passwordHashHex": hash_sia_password("import12345"),
                    "customClaims": {"role": "teacher", "is_verified": True},
                    "username": "guru-import",
                }
            ]

        async def upsert_account(self, **payload):
            return payload["uid"]

        async def update_password(self, uid, password_hash):
            return None

        def close(self):
            return None

    provider.directory = FakeDirectory()  # type: ignore[assignment]
    result = asyncio.run(provider.import_from_sia())

    assert result["imported"] == 1
    local = provider.store.find_by_identifier("guru-import") if provider.store else None
    assert local is not None
    assert local.email == "import@example.com"
    assert local.role == "guru"
    assert verify_sia_password("import12345", local.password_hash or "")


def test_auth_routes_register_status_and_change_password(tmp_path):
    settings = make_settings(tmp_path)
    store = LocalAccountStore(settings.local_db_path)
    store.save_user(
        uid="admin-1",
        email="admin@example.com",
        name="Admin Safety AI",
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
    provider._sia_down_until = time.time() + 60
    configure_auth(settings, session, provider)

    app = FastAPI()
    app.include_router(auth_router)
    client = TestClient(app)

    login = client.post(
        "/api/auth/login",
        json={"identifier": "admin@example.com", "password": "admin12345"},
    )
    assert login.status_code == 200

    created = client.post(
        "/api/auth/register",
        json={
            "email": "guru.baru@example.com",
            "password": "guru12345",
            "name": "Guru Baru",
            "role": "guru",
        },
    )
    assert created.status_code == 200
    assert created.json()["user"]["role"] == "guru"

    status = client.get("/api/auth/status")
    assert status.status_code == 200
    assert status.json()["local_db"] is True
    assert status.json()["accounts"] == 2

    accounts = client.get("/api/auth/accounts")
    assert accounts.status_code == 200
    assert len(accounts.json()["items"]) == 2
    assert all("password_hash" not in item for item in accounts.json()["items"])

    changed = client.post(
        "/api/auth/password",
        json={"old_password": "admin12345", "new_password": "admin54321"},
    )
    assert changed.status_code == 200
    assert verify_sia_password(
        "admin54321", store.find_by_email("admin@example.com").password_hash or ""
    )
