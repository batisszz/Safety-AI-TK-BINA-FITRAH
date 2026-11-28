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
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Optional

from .credentials import normalize_identifier
from .store import LocalAccount, utcnow

_APP_LOCK = threading.Lock()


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
        self._client = client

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
        except FirestoreAuthError:
            raise
        except Exception as exc:
            raise FirestoreAuthError(f"Gagal membuka Firestore: {exc}") from exc

    def _collection(self):
        return self._client_or_raise().collection(self.collection_name)

    def _ref(self, uid: str):
        return self._collection().document(str(uid))

    @staticmethod
    def _from_snapshot(snapshot: Any) -> Optional[LocalAccount]:
        if snapshot is None or not getattr(snapshot, "exists", False):
            return None
        data = snapshot.to_dict() or {}
        doc_id = getattr(snapshot, "id", "") or ""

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

    @staticmethod
    def _clean(data: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in data.items() if value is not None}

    # ------------------------------------------------------------------ reads
    def find_by_uid(self, uid: str) -> Optional[LocalAccount]:
        if not uid:
            return None
        try:
            return self._from_snapshot(self._ref(uid).get())
        except FirestoreAuthError:
            raise
        except Exception as exc:
            raise FirestoreAuthError(f"Gagal membaca akun {uid}: {exc}") from exc

    def find_by_email(self, email: str) -> Optional[LocalAccount]:
        key = str(email or "").strip().lower()
        if not key:
            return None
        try:
            for doc in _where(self._collection(), "email_key", "==", key).limit(1).stream():
                return self._from_snapshot(doc)
        except FirestoreAuthError:
            raise
        except Exception as exc:
            raise FirestoreAuthError(f"Gagal mencari email {key}: {exc}") from exc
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
        try:
            for doc in _where(self._collection(), "username_key", "==", key).limit(1).stream():
                return self._from_snapshot(doc)
            for doc in _where(
                self._collection(), "username_aliases", "array_contains", key
            ).limit(1).stream():
                return self._from_snapshot(doc)
        except FirestoreAuthError:
            raise
        except Exception as exc:
            raise FirestoreAuthError(f"Gagal mencari username {key}: {exc}") from exc
        return None

    def list_accounts(self, limit: int = 500) -> list[LocalAccount]:
        try:
            docs = self._collection().limit(int(limit)).stream()
            return [account for doc in docs if (account := self._from_snapshot(doc)) is not None]
        except FirestoreAuthError:
            raise
        except Exception as exc:
            raise FirestoreAuthError(f"Gagal membaca daftar akun: {exc}") from exc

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
            ref = self._ref(uid)
            ref.set(self._clean(data))
            return self._from_snapshot(ref.get())  # type: ignore[return-value]
        except FirestoreAuthError:
            raise
        except ValueError:
            raise
        except Exception as exc:
            raise FirestoreAuthError(f"Gagal menyimpan akun {email}: {exc}") from exc

    def set_password(self, uid: str, password_hash: str, *, synced_at: Optional[str] = None) -> None:
        try:
            data: dict[str, Any] = {"password_hash": password_hash, "updated_at": utcnow()}
            if synced_at is not None:
                data["synced_at"] = synced_at
            self._ref(uid).set(data, merge=True)
        except FirestoreAuthError:
            raise
        except Exception as exc:
            raise FirestoreAuthError(f"Gagal mengubah kata sandi {uid}: {exc}") from exc

    def mark_synced(self, uid: str) -> None:
        now = utcnow()
        try:
            self._ref(uid).set({"synced_at": now, "updated_at": now}, merge=True)
        except FirestoreAuthError:
            raise
        except Exception as exc:
            raise FirestoreAuthError(f"Gagal menandai sinkron {uid}: {exc}") from exc

    def set_sia_uid(self, uid: str, sia_uid: str, *, mark_synced: bool = True) -> None:
        data: dict[str, Any] = {"sia_uid": str(sia_uid), "updated_at": utcnow()}
        if mark_synced:
            data["synced_at"] = utcnow()
        try:
            self._ref(uid).set(data, merge=True)
        except FirestoreAuthError:
            raise
        except Exception as exc:
            raise FirestoreAuthError(f"Gagal menyimpan sia_uid {uid}: {exc}") from exc

    def set_verified(self, uid: str, verified: bool) -> None:
        """Setujui atau batalkan status terverifikasi sebuah akun."""
        try:
            self._ref(uid).set({"is_verified": bool(verified), "updated_at": utcnow()}, merge=True)
        except FirestoreAuthError:
            raise
        except Exception as exc:
            raise FirestoreAuthError(f"Gagal mengubah verifikasi {uid}: {exc}") from exc

    def delete_account(self, uid: str) -> None:
        """Hapus dokumen akun dari Firestore."""
        try:
            self._ref(uid).delete()
        except FirestoreAuthError:
            raise
        except Exception as exc:
            raise FirestoreAuthError(f"Gagal menghapus akun {uid}: {exc}") from exc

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
            return {"accounts": accounts, "pending_sync": 0, "last_sync_error": None}
        except FirestoreAuthError as exc:
            return {"accounts": 0, "pending_sync": 0, "last_sync_error": str(exc)}

    def close(self) -> None:
        # Jangan menghapus default Firebase app; dipakai juga oleh safety_alerts.
        return None
