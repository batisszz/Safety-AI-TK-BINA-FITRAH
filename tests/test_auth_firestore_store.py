"""Tes database akun Safety AI yang penuh di Firestore (tanpa jaringan)."""
from __future__ import annotations

import asyncio
from pathlib import Path

from safety_ai.auth.credentials import hash_sia_password, verify_sia_password
from safety_ai.auth.firestore_store import FirestoreAccountStore
from safety_ai.auth.provider import SiaAuthProvider
from safety_ai.auth.settings import AuthSettings


def make_settings(tmp_path: Path, **overrides) -> AuthSettings:
    values = dict(
        secret="test-secret-yang-cukup-panjang",
        cookie_name="sia_session",
        max_age_seconds=3600,
        cookie_secure=False,
        cookie_samesite="lax",
        allowed_roles=frozenset({"admin", "guru"}),
        provider="firestore",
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
    )
    values.update(overrides)
    return AuthSettings(**values)


class _Missing:
    exists = False

    def __init__(self, doc_id: str) -> None:
        self.id = doc_id


class _Snapshot:
    exists = True

    def __init__(self, doc_id: str, data: dict) -> None:
        self.id = doc_id
        self._data = dict(data)

    def to_dict(self) -> dict:
        return dict(self._data)


class _DocRef:
    def __init__(self, collection: "_Collection", doc_id: str) -> None:
        self._collection = collection
        self.id = doc_id

    def get(self):
        data = self._collection.docs.get(self.id)
        return _Snapshot(self.id, data) if data is not None else _Missing(self.id)

    def set(self, data: dict, merge: bool = False) -> None:
        current = dict(self._collection.docs.get(self.id, {})) if merge else {}
        current.update(data)
        self._collection.docs[self.id] = current


class _Query:
    def __init__(self, collection: "_Collection", filters=()) -> None:
        self._collection = collection
        self._filters = list(filters)
        self._limit = None

    def limit(self, count: int) -> "_Query":
        self._limit = int(count)
        return self

    def stream(self):
        rows = []
        for doc_id, data in self._collection.docs.items():
            matched = True
            for field, op, value in self._filters:
                actual = data.get(field)
                if op == "==":
                    matched = actual == value
                elif op == "array_contains":
                    matched = isinstance(actual, (list, tuple)) and value in actual
                else:
                    matched = False
                if not matched:
                    break
            if matched:
                rows.append(_Snapshot(doc_id, data))
        if self._limit is not None:
            rows = rows[: self._limit]
        return rows


class _Collection:
    def __init__(self) -> None:
        self.docs: dict[str, dict] = {}

    def document(self, doc_id: str) -> _DocRef:
        return _DocRef(self, str(doc_id))

    def where(self, *args, **kwargs) -> _Query:
        condition = kwargs.get("filter")
        if condition is not None:
            filt = (condition.field_path, condition.op_string, condition.value)
        else:
            filt = (args[0], args[1], args[2])
        return _Query(self, [filt])

    def limit(self, count: int) -> _Query:
        return _Query(self).limit(count)

    def stream(self):
        return _Query(self).stream()


class _Client:
    def __init__(self) -> None:
        self._collection = _Collection()

    def collection(self, name: str) -> _Collection:
        assert name == "auth_accounts"
        return self._collection


def test_firestore_store_roundtrip_and_provider_login(tmp_path):
    settings: AuthSettings = make_settings(tmp_path, provider="firestore")
    store = FirestoreAccountStore(settings, client=_Client())

    account = store.save_user(
        uid="uid_firestore_1",
        email="Guru@Example.com",
        name="Guru Firestore",
        role="guru",
        password_hash=hash_sia_password("sandi12345", settings.sync_iterations),
        source="local",
        username="guru-fs",
        username_aliases=["alias-fs"],
    )
    assert account.email == "guru@example.com"

    assert store.find_by_email("GURU@example.com") is not None
    assert store.find_by_identifier("guru@example.com") is not None
    assert store.find_by_identifier("guru fs") is not None
    assert store.find_by_identifier("alias fs") is not None
    assert store.find_by_uid("uid_firestore_1") is not None

    # Email yang sama tidak membuat dokumen baru.
    same = store.save_user(uid="uid_lain", email="guru@example.com", name="Nama Berubah")
    assert same.uid == "uid_firestore_1"
    assert len(store.list_accounts()) == 1

    provider = SiaAuthProvider(settings, store=store)
    assert provider.directory is None
    user = asyncio.run(provider.authenticate_password("guru@example.com", "sandi12345"))
    assert user.uid == "uid_firestore_1"
    assert user.role == "guru"
    assert user.source == "local"

    try:
        asyncio.run(provider.authenticate_password("guru@example.com", "salah"))
    except Exception as exc:
        assert getattr(exc, "code", None) == "INVALID_CREDENTIALS"
    else:
        raise AssertionError("kata sandi salah seharusnya ditolak")

    new_hash = hash_sia_password("sandi67890", settings.sync_iterations)
    store.set_password("uid_firestore_1", new_hash)
    updated = store.find_by_uid("uid_firestore_1")
    assert updated is not None
    assert verify_sia_password("sandi67890", updated.password_hash or "")
    assert not verify_sia_password("sandi12345", updated.password_hash or "")
    assert provider.status()["backend"] == "firestore"
    assert provider.status()["accounts"] == 1
    assert provider.status()["pending_sync"] == 0
