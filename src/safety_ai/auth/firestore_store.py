"""Penyimpanan akun Safety AI langsung di Firestore project ``safety-ai-tkbf``.

Modul ini menyediakan ``FirestoreAccountStore`` dengan antarmuka yang sama
seperti ``LocalAccountStore`` sehingga ``SiaAuthProvider`` bisa memakainya
tanpa berubah. Bedanya, tidak ada file SQLite: setiap akun adalah satu dokumen
di koleksi ``auth_accounts`` (nama bisa diubah lewat ``AUTH_FIRESTORE_COLLECTION``).

Kredensial memakai variabel Firebase yang sudah ada:

- ``GOOGLE_APPLICATION_CREDENTIALS`` (path service account), atau
- ``FIREBASE_SERVICE_ACCOUNT_JSON`` (JSON service account), dan
- ``FIREBASE_PROJECT_ID`` (``safety-ai-tkbf``).

Kata sandi tetap disimpan sebagai hash PBKDF2, bukan teks mentah.

Ada cache akun dalam memori (``AUTH_FIRESTORE_CACHE_SECONDS``, default 60
detik). Dashboard memeriksa ulang sesi pada setiap request API; tanpa cache,
polling telemetry 2 detik menghasilkan ribuan read Firestore per hari dan
menyebabkan 429 / kuota habis. Bila Firestore mengembalikan 429, cache dipakai
maksimal 10 menit agar dashboard tidak 500, lalu gagal tertutup (fail-closed)
sampai Firestore pulih. Cache tidak dipakai untuk akun yang belum pernah
terbaca, jadi tidak ada login "otentik" dari data yang tidak ada.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping, Optional

from .credentials import normalize_identifier
from .store import LocalAccount, utcnow

_APP_LOCK = threading.Lock()
_MAX_STALE_SECONDS = 600  # batas cadangan saat kuota habis sebelum fail-closed


def _where(collection: Any, field: str, op: str, value: Any):
    """Buat query where tanpa warning positional deprecation google-cloud."""
    from google.cloud.firestore_v1.base_query import FieldFilter

    return collection.where(filter=FieldFilter(field, op, value))


class FirestoreAuthError(Exception):
    """Gagal mengakses Firestore untuk database akun Safety AI."""


def _firebase_settings():
    from ..firebase.settings import FirebaseSettings

    return FirebaseSettings.from_env()


def get_auth_firestore_client(settings: Any = None, client: Any = None):
    """Ambil klien Firestore dari default Firebase app (dibuat sekali)."""
    if client is not None:
        return client

    import firebase_admin
    from firebase_admin import credentials, firestore

    fb = _firebase_settings()
    with _APP_LOCK:
        try:
            app = firebase_admin.get_app()
        except ValueError:
            if fb.credential_json:
                cred = credentials.Certificate(json.loads(fb.credential_json))
            elif fb.credential_path:
                cred = credentials.Certificate(fb.credential_path)
            else:
                cred = credentials.ApplicationDefault()
            options: dict[str, str] = {}
            if fb.project_id:
                options["projectId"] = fb.project_id
            app = firebase_admin.initialize_app(cred, options or None)
        return firestore.client(app=app)


class FirestoreAccountStore:
    """Database akun Safety AI yang seluruhnya berada di Firestore."""

    def __init__(self, settings: Any, collection: Optional[str] = None, client: Any = None) -> None:
        self.settings = settings
        self.collection_name = (
            collection
            or getattr(settings, "auth_firestore_collection", "auth_accounts")
            or "auth_accounts"
        )
        try:
            self.cache_seconds = max(0, int(getattr(settings, "auth_firestore_cache_seconds", 60)))
        except (TypeError, ValueError):
            self.cache_seconds = 60
        self._client = client

        # Cache dalam proses. Dipakai juga sebagai cadangan saat Firestore kena
        # 429/kuota habis. Tidak ditulis ke disk (hash kata sandi tidak duplikat).
        self._cache_lock = threading.RLock()
        self._accounts: dict[str, LocalAccount] = {}
        self._index: dict[str, str] = {}
        self._cached_at: dict[str, float] = {}
        self._last_error: Optional[str] = None
        self._warned_at = 0.0

    # ------------------------------------------------------------------ config
    @property
    def path(self) -> str:
        """Nama koleksi (dipakai ``status()`` sebagai pengganti path file)."""
        return f"firestore://{self.collection_name}"

    @property
    def available(self) -> bool:
        fb = _firebase_settings()
        return bool(fb.credential_json or (fb.credential_path and Path(fb.credential_path).is_file()))

    def _client_or_raise(self):
        if not self.available and self._client is None:
            raise FirestoreAuthError(
                "Kredensial Firebase Safety AI belum tersedia "
                "(GOOGLE_APPLICATION_CREDENTIALS atau FIREBASE_SERVICE_ACCOUNT_JSON)"
            )
        try:
            return get_auth_firestore_client(self.settings, self._client)
        except Exception as exc:
            raise FirestoreAuthError(f"Gagal membuka Firestore: {exc}") from exc

    def _collection(self):
        return self._client_or_raise().collection(self.collection_name)

    def _ref(self, uid: str):
        return self._collection().document(str(uid))

    @staticmethod
    def _from_data(doc_id: str, data: Mapping[str, Any]) -> Optional[LocalAccount]:
        def text(key: str, default: str = "") -> str:
            return str(data.get(key) or default)

        aliases = data.get("username_aliases") or ()
        if isinstance(aliases, str):
            aliases = (aliases,)
        return LocalAccount(
            uid=text("uid", doc_id) or doc_id,
            email=text("email"),
            name=text("name"),
            role=text("role", "guru") or "guru",
            password_hash=data.get("password_hash"),
            source=text("source", "local") or "local",
            is_verified=bool(data.get("is_verified", True)),
            sia_uid=data.get("sia_uid"),
            username=data.get("username"),
            username_aliases=tuple(str(a) for a in aliases),
            created_at=text("created_at"),
            updated_at=text("updated_at"),
            synced_at=data.get("synced_at"),
        )

    @classmethod
    def _from_snapshot(cls, snapshot: Any) -> Optional[LocalAccount]:
        if snapshot is None or not getattr(snapshot, "exists", False):
            return None
        return cls._from_data(getattr(snapshot, "id", "") or "", snapshot.to_dict() or {})

    @staticmethod
    def _clean(data: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in data.items() if value is not None}

    # ------------------------------------------------------------------ cache
    @staticmethod
    def _email_key(email: str) -> str:
        return f"email:{str(email or '').strip().lower()}"

    @staticmethod
    def _is_quota_error(exc: Exception) -> bool:
        text = f"{type(exc).__name__}: {exc}".lower()
        return (
            "429" in text
            or "quota exceeded" in text
            or "resource_exhausted" in text
            or "resource exhausted" in text
        )

    def _warn_quota(self, exc: Exception) -> None:
        self._last_error = str(exc)
        now = time.monotonic()
        if now - self._warned_at > 60:
            print(
                f"[AUTH] Firestore kuota habis; memakai cache akun sementara: {exc}",
                file=sys.stderr,
                flush=True,
            )
            self._warned_at = now

    def _mark_success(self) -> None:
        self._last_error = None

    def _cache_get(
        self, key: str, *, allow_stale: bool = False, max_stale: Optional[float] = None
    ) -> Optional[LocalAccount]:
        if self.cache_seconds <= 0:
            return None
        with self._cache_lock:
            uid = self._index.get(key)
            if not uid:
                return None
            account = self._accounts.get(uid)
            if account is None:
                return None
            age = time.monotonic() - self._cached_at.get(uid, 0.0)
            if allow_stale:
                if max_stale is not None and age > max_stale:
                    return None
            elif age > self.cache_seconds:
                return None
            return account

    def _cache_put(self, account: Optional[LocalAccount]) -> None:
        if self.cache_seconds <= 0 or account is None:
            return
        uid = account.uid
        with self._cache_lock:
            for key, owner in list(self._index.items()):
                if owner == uid:
                    del self._index[key]
            self._accounts[uid] = account
            self._cached_at[uid] = time.monotonic()
            self._index[f"uid:{uid}"] = uid
            if account.email:
                self._index[self._email_key(account.email)] = uid
            if account.username:
                key = normalize_identifier(account.username)
                if key:
                    self._index[f"username:{key}"] = uid
            for alias in account.username_aliases:
                key = normalize_identifier(alias)
                if key:
                    self._index[f"alias:{key}"] = uid
            self._last_error = None

    def _cache_update(self, uid: str, **changes: Any) -> None:
        if self.cache_seconds <= 0:
            return
        with self._cache_lock:
            account = self._accounts.get(uid)
            if account is None:
                return
            self._accounts[uid] = replace(account, **changes)
            self._cached_at[uid] = time.monotonic()

    def _cache_delete(self, uid: str) -> None:
        with self._cache_lock:
            self._accounts.pop(uid, None)
            self._cached_at.pop(uid, None)
            for key, owner in list(self._index.items()):
                if owner == uid:
                    del self._index[key]

    def _cache_all(self) -> list[LocalAccount]:
        with self._cache_lock:
            return list(self._accounts.values())

    def _quota_stale(self, key: str, exc: Exception) -> Optional[LocalAccount]:
        """Ambil akun dari cache bila kegagalan Firestore karena kuota."""
        if not self._is_quota_error(exc):
            return None
        stale = self._cache_get(key, allow_stale=True, max_stale=_MAX_STALE_SECONDS)
        if stale is not None:
            self._warn_quota(exc)
        return stale

    def _quota_stale_all(self, exc: Exception) -> list[LocalAccount]:
        if not self._is_quota_error(exc):
            return []
        cached = self._cache_all()
        if cached:
            self._warn_quota(exc)
        return cached

    # ------------------------------------------------------------------ reads
    def find_by_uid(self, uid: str) -> Optional[LocalAccount]:
        if not uid:
            return None
        uid = str(uid)
        key = f"uid:{uid}"
        cached = self._cache_get(key)
        if cached is not None:
            return cached
        try:
            account = self._from_snapshot(self._ref(uid).get())
        except Exception as exc:
            err = FirestoreAuthError(f"Gagal membaca akun {uid}: {exc}")
            stale = self._quota_stale(key, err)
            if stale is not None:
                return stale
            raise err from exc
        self._mark_success()
        self._cache_put(account)
        return account

    def find_by_email(self, email: str) -> Optional[LocalAccount]:
        key = self._email_key(email)
        if key == "email:":
            return None
        cached = self._cache_get(key)
        if cached is not None:
            return cached
        try:
            for doc in _where(self._collection(), "email_key", "==", key[6:]).limit(1).stream():
                account = self._from_snapshot(doc)
                self._mark_success()
                self._cache_put(account)
                return account
        except Exception as exc:
            err = FirestoreAuthError(f"Gagal mencari email {key[6:]}: {exc}")
            stale = self._quota_stale(key, err)
            if stale is not None:
                return stale
            raise err from exc
        self._mark_success()
        return None

    def find_by_identifier(self, identifier: str) -> Optional[LocalAccount]:
        """Cari berdasarkan email atau username (termasuk alias)."""
        raw = str(identifier or "").strip()
        if not raw:
            return None
        if "@" in raw:
            return self.find_by_email(raw)

        key = normalize_identifier(raw)
        if not key:
            return None
        username_key = f"username:{key}"
        alias_key = f"alias:{key}"
        for cache_key in (username_key, alias_key):
            cached = self._cache_get(cache_key)
            if cached is not None:
                return cached
        try:
            for doc in _where(self._collection(), "username_key", "==", key).limit(1).stream():
                account = self._from_snapshot(doc)
                self._mark_success()
                self._cache_put(account)
                return account
            for doc in _where(
                self._collection(), "username_aliases", "array_contains", key
            ).limit(1).stream():
                account = self._from_snapshot(doc)
                self._mark_success()
                self._cache_put(account)
                return account
        except Exception as exc:
            err = FirestoreAuthError(f"Gagal mencari username {key}: {exc}")
            if self._is_quota_error(err):
                stale = self._quota_stale(username_key, err) or self._quota_stale(alias_key, err)
                if stale is not None:
                    return stale
            raise err from exc
        self._mark_success()
        return None

    def list_accounts(self, limit: int = 500) -> list[LocalAccount]:
        try:
            docs = self._collection().limit(int(limit)).stream()
            accounts: list[LocalAccount] = []
            for doc in docs:
                account = self._from_snapshot(doc)
                if account is not None:
                    accounts.append(account)
                    self._cache_put(account)
        except Exception as exc:
            err = FirestoreAuthError(f"Gagal membaca daftar akun: {exc}")
            cached = self._quota_stale_all(err)
            if cached:
                return cached[: int(limit)]
            raise err from exc
        self._mark_success()
        return accounts

    # ------------------------------------------------------------------ writes
    def save_user(
        self,
        *,
        uid: str,
        email: str,
        name: str = "",
        role: str = "guru",
        password_hash: Optional[str] = None,
        source: str = "local",
        is_verified: Optional[bool] = None,
        sia_uid: Optional[str] = None,
        username: Optional[str] = None,
        username_aliases: Optional[list[str] | tuple[str, ...]] = None,
        synced_at: Optional[str] = None,
    ) -> LocalAccount:
        """Insert/update akun. UID lama dipertahankan untuk email yang sama."""
        email = str(email or "").strip().lower()
        if not email:
            raise ValueError("email wajib diisi")
        uid = str(uid or "").strip() or email

        try:
            existing = self.find_by_uid(uid) or self.find_by_email(email)
            if existing is not None:
                uid = existing.uid

            now = utcnow()
            username_key = normalize_identifier(username) if username else None
            if username_aliases is not None:
                aliases = tuple(
                    normalize_identifier(a) for a in username_aliases if normalize_identifier(a)
                )
            else:
                aliases = existing.username_aliases if existing else ()

            data = {
                "uid": uid,
                "email": email,
                "email_key": email,
                "username": username if username is not None else (existing.username if existing else None),
                "username_key": username_key,
                "username_aliases": list(aliases),
                "name": name or (existing.name if existing else ""),
                "role": role or (existing.role if existing else "guru"),
                "password_hash": password_hash if password_hash is not None else (
                    existing.password_hash if existing else None
                ),
                "source": source or (existing.source if existing else "local"),
                "is_verified": bool(is_verified) if is_verified is not None else (
                    existing.is_verified if existing else True
                ),
                "sia_uid": sia_uid if sia_uid is not None else (
                    existing.sia_uid if existing else None
                ),
                "created_at": existing.created_at if existing else now,
                "updated_at": now,
                "synced_at": synced_at if synced_at is not None else (
                    existing.synced_at if existing else None
                ),
            }
            self._ref(uid).set(self._clean(data))
            account = self._from_data(uid, data)
            if account is None:  # pragma: no cover - _from_data selalu mengembalikan objek
                raise FirestoreAuthError(f"Gagal membentuk akun {email}")
            self._cache_put(account)
            return account
        except ValueError:
            raise
        except Exception as exc:
            raise FirestoreAuthError(f"Gagal menyimpan akun {email}: {exc}") from exc

    def set_password(self, uid: str, password_hash: str, *, synced_at: Optional[str] = None) -> None:
        now = utcnow()
        try:
            data: dict[str, Any] = {"password_hash": password_hash, "updated_at": now}
            if synced_at is not None:
                data["synced_at"] = synced_at
            self._ref(uid).set(data, merge=True)
        except Exception as exc:
            raise FirestoreAuthError(f"Gagal mengubah kata sandi {uid}: {exc}") from exc
        changes: dict[str, Any] = {"password_hash": password_hash, "updated_at": now}
        if synced_at is not None:
            changes["synced_at"] = synced_at
        self._cache_update(uid, **changes)

    def mark_synced(self, uid: str) -> None:
        now = utcnow()
        try:
            self._ref(uid).set({"synced_at": now, "updated_at": now}, merge=True)
        except Exception as exc:
            raise FirestoreAuthError(f"Gagal menandai sinkron {uid}: {exc}") from exc
        self._cache_update(uid, synced_at=now, updated_at=now)

    def set_sia_uid(self, uid: str, sia_uid: str, *, mark_synced: bool = True) -> None:
        now = utcnow()
        data: dict[str, Any] = {"sia_uid": str(sia_uid), "updated_at": now}
        if mark_synced:
            data["synced_at"] = now
        try:
            self._ref(uid).set(data, merge=True)
        except Exception as exc:
            raise FirestoreAuthError(f"Gagal menyimpan sia_uid {uid}: {exc}") from exc
        changes: dict[str, Any] = {"sia_uid": str(sia_uid), "updated_at": now}
        if mark_synced:
            changes["synced_at"] = now
        self._cache_update(uid, **changes)

    def set_verified(self, uid: str, verified: bool) -> None:
        """Setujui atau batalkan status terverifikasi sebuah akun."""
        now = utcnow()
        try:
            self._ref(uid).set({"is_verified": bool(verified), "updated_at": now}, merge=True)
        except Exception as exc:
            raise FirestoreAuthError(f"Gagal mengubah verifikasi {uid}: {exc}") from exc
        self._cache_update(uid, is_verified=bool(verified), updated_at=now)

    def delete_account(self, uid: str) -> None:
        """Hapus dokumen akun dari Firestore."""
        try:
            self._ref(uid).delete()
        except Exception as exc:
            raise FirestoreAuthError(f"Gagal menghapus akun {uid}: {exc}") from exc
        self._cache_delete(str(uid))

    # Firestore adalah sumber kebenaran, jadi tidak perlu outbox lokal.
    def queue_sync(self, operation: str, payload: dict[str, Any]) -> int:
        return 0

    def pending_sync(self, limit: int = 50) -> list[Any]:
        return []

    def mark_sync_failed(self, item_id: Any, error: str) -> None:
        return None

    def delete_sync(self, item_id: Any) -> None:
        return None

    def stats(self) -> dict[str, Any]:
        try:
            accounts = len(self.list_accounts(limit=10_000))
        except FirestoreAuthError as exc:
            return {"accounts": 0, "pending_sync": 0, "last_sync_error": str(exc)}
        return {
            "accounts": accounts,
            "pending_sync": 0,
            "last_sync_error": self._last_error,
            "cache_seconds": self.cache_seconds,
        }

    def close(self) -> None:
        # Jangan menghapus default Firebase app; dipakai juga oleh safety_alerts.
        return None
