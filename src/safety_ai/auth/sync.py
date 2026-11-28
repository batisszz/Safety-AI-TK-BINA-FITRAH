"""Sinkronisasi akun dua arah ke database Firestore SIA.

Safety AI menulis ke koleksi yang sama dengan backend SIA:

- ``_auth_accounts``: kredensial (``passwordHashHex``) + ``customClaims``.
- ``users``: peran, kelas, status verifikasi.
- ``profiles``: nama lengkap.

Dengan begitu akun yang dibuat/diubah di Safety AI dapat dipakai login di
website SIA, dan sebaliknya. Semua operasi bersifat *best effort*: bila
Firestore/jaringan tidak tersedia, pemanggil menyimpannya ke outbox lokal dan
mencoba lagi nanti.
"""
from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timezone
from typing import Any, Optional

from .credentials import map_local_role_to_sia, normalize_identifier

_APP_NAME = "sia_auth"
_APP_LOCK = threading.Lock()


class SiaSyncError(Exception):
    """Gagal menulis ke database SIA."""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _build_credential(settings: Any):
    from firebase_admin import credentials

    if settings.sia_credential_path:
        return credentials.Certificate(settings.sia_credential_path)
    if settings.sia_client_email and settings.sia_private_key:
        return credentials.Certificate(
            {
                "type": "service_account",
                "project_id": settings.sia_project_id or "",
                "private_key": str(settings.sia_private_key).replace("\\n", "\n"),
                "client_email": settings.sia_client_email,
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        )
    raise SiaSyncError(
        "Kredensial Firestore SIA belum dikonfigurasi "
        "(SIA_GOOGLE_APPLICATION_CREDENTIALS atau SIA_FIREBASE_CLIENT_EMAIL/"
        "SIA_FIREBASE_PRIVATE_KEY)"
    )


def get_sia_firestore_client(settings: Any, holder: dict[str, Any]):
    """Buka (atau pakai ulang) klien Firestore project SIA.

    ``holder`` adalah dict milik pemanggil, mis. ``provider._sia_app_holder``.
    """
    from firebase_admin import firestore
    import firebase_admin

    with _APP_LOCK:
        app = holder.get("app")
        if app is not None:
            return firestore.client(app)
        try:
            app = firebase_admin.get_app(_APP_NAME)
        except ValueError:
            cred = _build_credential(settings)
            options = {"projectId": settings.sia_project_id} if settings.sia_project_id else None
            app = firebase_admin.initialize_app(cred, options, name=_APP_NAME)
        holder["app"] = app
        return firestore.client(app)


def _strip_none(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_none(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_strip_none(v) for v in value]
    return value


class SiaAccountDirectory:
    """Tulis/baca akun langsung ke Firestore project SIA."""

    def __init__(self, settings: Any) -> None:
        self.settings = settings
        self._holder: dict[str, Any] = {}

    # ------------------------------------------------------------------ config
    @property
    def available(self) -> bool:
        return bool(
            self.settings.sia_credential_path
            or (self.settings.sia_client_email and self.settings.sia_private_key)
        )

    def _client(self):
        if not self.available:
            raise SiaSyncError(
                "Kredensial Firestore SIA belum dikonfigurasi; sinkronisasi dilewati"
            )
        return get_sia_firestore_client(self.settings, self._holder)

    def close(self) -> None:
        self._holder.clear()

    # ------------------------------------------------------------------ lookups
    def _find_account_sync(self, identifier: str) -> Optional[dict[str, Any]]:
        identifier = str(identifier or "").strip()
        if not identifier:
            return None
        db = self._client()
        lowered = identifier.lower()
        key = normalize_identifier(identifier)
        collections = (
            self.settings.auth_accounts_collection,
            self.settings.users_collection,
        )
        for collection_name in collections:
            ref = db.collection(collection_name)
            queries = []
            if "@" in lowered:
                queries.append(ref.where("email", "==", lowered).limit(1))
            else:
                queries.append(ref.where("username", "==", key).limit(1))
            if collection_name == self.settings.auth_accounts_collection:
                queries.append(ref.where("usernameAliases", "array-contains", key).limit(1))
            for query in queries:
                try:
                    docs = list(query.stream())
                except Exception:
                    docs = []
                for doc in docs:
                    data = doc.to_dict() or {}
                    data.setdefault("uid", doc.id)
                    data.setdefault("user_id", doc.id)
                    data["_collection"] = collection_name
                    return data
        return None

    def _list_accounts_sync(self, limit: int = 1000) -> list[dict[str, Any]]:
        db = self._client()
        items: list[dict[str, Any]] = []
        for doc in (
            db.collection(self.settings.auth_accounts_collection)
            .limit(int(limit))
            .stream()
        ):
            data = doc.to_dict() or {}
            data.setdefault("uid", doc.id)
            items.append(data)
        return items

    async def list_accounts(self, limit: int = 1000) -> list[dict[str, Any]]:
        timeout = float(getattr(self.settings, "sia_timeout_seconds", 5.0) or 5.0) + 20.0
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._list_accounts_sync, limit),
                timeout=timeout,
            )
        except asyncio.TimeoutError as exc:
            raise SiaSyncError("Waktu membaca daftar akun SIA habis") from exc
        except SiaSyncError:
            raise
        except Exception as exc:
            raise SiaSyncError(f"Gagal membaca daftar akun SIA: {exc}") from exc

    async def find_account(self, identifier: str) -> Optional[dict[str, Any]]:
        timeout = float(getattr(self.settings, "sia_timeout_seconds", 5.0) or 5.0) + 5.0
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._find_account_sync, identifier),
                timeout=timeout,
            )
        except asyncio.TimeoutError as exc:
            raise SiaSyncError("Waktu koneksi ke Firestore SIA habis") from exc
        except SiaSyncError:
            raise
        except Exception as exc:
            raise SiaSyncError(f"Gagal membaca akun dari Firestore SIA: {exc}") from exc

    # ------------------------------------------------------------------ writes
    def _upsert_account_sync(
        self,
        *,
        uid: str,
        email: str,
        name: str,
        role: str,
        password_hash: str,
        username: Optional[str] = None,
        username_aliases: Optional[list[str] | tuple[str, ...]] = None,
        is_verified: bool = True,
    ) -> str:
        if not password_hash:
            raise SiaSyncError("password_hash wajib diisi untuk sinkronisasi akun")
        db = self._client()
        email = str(email or "").strip().lower()
        uid = str(uid or "").strip() or email

        # Jika email sudah ada di SIA dengan UID berbeda, adopsi UID tersebut
        # agar tidak membuat dua akun untuk orang yang sama.
        existing = self._find_account_sync(email)
        if existing and existing.get("uid"):
            uid = str(existing["uid"])

        sia_role = map_local_role_to_sia(role)
        class_group = str(getattr(self.settings, "sync_default_class_group", "TK-A") or "TK-A")
        room_id = str(getattr(self.settings, "sync_default_room_id", "room-kelas-a") or "room-kelas-a")
        username_key = normalize_identifier(username) if username else None
        aliases: list[str] = []
        for alias in (username_aliases or []):
            normalized = normalize_identifier(alias)
            if normalized and normalized not in aliases:
                aliases.append(normalized)
        if username_key and username_key not in aliases:
            aliases.insert(0, username_key)

        claims = {
            "role": sia_role,
            "class_group": class_group,
            "room_id": room_id,
            "is_verified": bool(is_verified),
        }
        account_ref = db.collection(self.settings.auth_accounts_collection).document(uid)
        existing_account = account_ref.get()
        if existing_account.exists:
            # Akun sudah ada di SIA: hanya perbarui kredensial. Peran/kelas
            # yang sudah diatur di SIA tidak ditimpa.
            existing_data = existing_account.to_dict() or {}
            account_data: dict[str, Any] = {
                "email": email,
                "passwordHashHex": password_hash,
                "updatedAt": utcnow(),
            }
            if not existing_data.get("customClaims"):
                account_data["customClaims"] = claims
            if username_key and not existing_data.get("username"):
                account_data["username"] = username_key
                account_data["usernameAliases"] = aliases
        else:
            account_data = {
                "uid": uid,
                "email": email,
                "passwordHashHex": password_hash,
                "customClaims": claims,
                "updatedAt": utcnow(),
                "username": username_key,
                "usernameAliases": aliases,
            }
        account_ref.set(_strip_none(account_data), merge=True)

        # Dokumen users/profiles hanya dibuat jika belum ada agar data SIA
        # (mis. username atau relasi anak) tidak tertimpa.
        user_ref = db.collection(self.settings.users_collection).document(uid)
        if not user_ref.get().exists:
            user_ref.set(
                _strip_none(
                    {
                        "user_id": uid,
                        "email": email,
                        "username": username_key,
                        "username_aliases": aliases,
                        "role": sia_role,
                        "class_group": class_group,
                        "room_id": room_id,
                        "is_verified": bool(is_verified),
                        "created_at": utcnow(),
                    }
                )
            )
        else:
            # Jangan menimpa peran yang sudah diatur di SIA (mencegah naik/turun
            # peran yang tidak disengaja). Hanya pastikan verifikasi tersinkron.
            if is_verified:
                user_ref.set({"is_verified": True}, merge=True)

        profile_ref = db.collection(self.settings.profiles_collection).document(uid)
        if not profile_ref.get().exists:
            profile_ref.set(
                _strip_none(
                    {
                        "profile_id": uid,
                        "user_id": uid,
                        "full_name": name or email,
                        "phone_number": "",
                        "class_group": class_group,
                        "room_id": room_id,
                        "nptk": None,
                        "child_id": None,
                        "profile_img": "default.png",
                    }
                )
            )
        return uid

    async def upsert_account(self, **payload: Any) -> str:
        timeout = float(getattr(self.settings, "sia_timeout_seconds", 5.0) or 5.0) + 10.0
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._upsert_account_sync, **payload),
                timeout=timeout,
            )
        except asyncio.TimeoutError as exc:
            raise SiaSyncError("Waktu koneksi ke Firestore SIA habis") from exc
        except SiaSyncError:
            raise
        except Exception as exc:  # firebase_admin / jaringan
            raise SiaSyncError(f"Gagal menulis akun ke Firestore SIA: {exc}") from exc

    def _update_password_sync(self, uid: str, password_hash: str) -> None:
        if not uid:
            raise SiaSyncError("UID SIA tidak diketahui")
        if not password_hash:
            raise SiaSyncError("password_hash wajib diisi")
        db = self._client()
        ref = db.collection(self.settings.auth_accounts_collection).document(str(uid))
        if not ref.get().exists:
            raise SiaSyncError(f"Akun SIA '{uid}' tidak ditemukan")
        ref.set({"passwordHashHex": password_hash, "updatedAt": utcnow()}, merge=True)

    async def update_password(self, uid: str, password_hash: str) -> None:
        timeout = float(getattr(self.settings, "sia_timeout_seconds", 5.0) or 5.0) + 10.0
        try:
            await asyncio.wait_for(
                asyncio.to_thread(self._update_password_sync, uid, password_hash),
                timeout=timeout,
            )
        except asyncio.TimeoutError as exc:
            raise SiaSyncError("Waktu koneksi ke Firestore SIA habis") from exc
        except SiaSyncError:
            raise
        except Exception as exc:
            raise SiaSyncError(f"Gagal memperbarui kata sandi di Firestore SIA: {exc}") from exc
