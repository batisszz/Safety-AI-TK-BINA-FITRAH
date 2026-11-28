"""Penyedia identitas SIA TK Bina Fitrah + database lokal Safety AI.

Mode ``AUTH_PROVIDER``:

- ``firestore``: **mode mandiri Safety AI**. Semua akun disimpan penuh di
  Firestore project Safety AI (koleksi ``auth_accounts``), tanpa SQLite dan
  tanpa memanggil backend SIA. Cocok untuk deployment sekarang.
- ``local``: mode mandiri dengan database SQLite lokal (``data/auth/accounts.db``).
- ``sia_api`` (default): autentikasi lewat REST API SIA (``POST /api/auth/login``,
  ``GET /api/auth/me``). Tidak memerlukan kredensial Firestore SIA, dan cocok
  untuk SSO karena cookie ``tkbf_token`` diteruskan server-ke-server.
- ``sia_firestore``: baca langsung koleksi ``_auth_accounts``, ``users``, dan
  ``profiles`` di Firebase project SIA dengan service account tersendiri.
  Verifikasi kata sandi memakai PBKDF2-HMAC-SHA256 yang sama dengan SIA.
- ``sia_jwt``: validasi JWT ``tkbf_token`` secara lokal dengan ``SIA_JWT_SECRET``
  yang sama dengan SIA (tanpa panggilan jaringan).

Di semua mode, Safety AI menyimpan salinan akun di database lokal (SQLite).
Akun yang berhasil login lewat SIA dicatat ke database lokal, dan akun yang
dibuat/diubah di Safety AI ditulis balik ke Firestore SIA (lihat ``sync.py``).
Bila server SIA mati, login tetap bisa memakai database lokal.

Peran SIA ``teacher`` dipetakan menjadi ``guru`` di dashboard Safety AI.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import sys
import time
import uuid
from typing import Any, Mapping, Optional

from .credentials import (
    hash_sia_password,
    map_sia_role,
    normalize_identifier,
    verify_sia_password,
)
from .firestore_store import FirestoreAccountStore
from .models import AuthUser
from .settings import AuthSettings
from .store import LocalAccount, LocalAccountStore, utcnow
from .sync import SiaAccountDirectory, SiaSyncError, get_sia_firestore_client

# Kode error yang menandakan SIA tidak dapat dijangkau / tidak siap, sehingga
# provider boleh langsung memakai database lokal tanpa menunggu timeout lagi.
_SIA_OFFLINE_CODES = frozenset(
    {
        "SIA_UNAVAILABLE",
        "SIA_BAD_RESPONSE",
        "SIA_DB_ERROR",
        "SIA_CREDENTIALS_MISSING",
        "SIA_URL_MISSING",
        "SSO_NOT_CONFIGURED",
    }
)


class AuthError(Exception):
    """Kesalahan autentikasi dengan status HTTP yang jelas."""

    def __init__(self, message: str, status_code: int = 401, code: str = "AUTH_FAILED") -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


def _b64url_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode((text + padding).encode("ascii"))


def decode_sia_jwt(token: str, secret: str) -> dict[str, Any]:
    """Verifikasi JWT HS256 milik SIA dengan HMAC stdlib (tanpa PyJWT)."""
    if not secret:
        raise AuthError("SIA_JWT_SECRET belum dikonfigurasi untuk SSO", 503, "SSO_NOT_CONFIGURED")
    parts = str(token or "").split(".")
    if len(parts) != 3:
        raise AuthError("Token SIA tidak valid", 401, "TOKEN_INVALID")
    signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")
    expected = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    try:
        signature = _b64url_decode(parts[2])
        header = json.loads(_b64url_decode(parts[0]).decode("utf-8"))
        payload = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, TypeError):
        raise AuthError("Token SIA tidak valid", 401, "TOKEN_INVALID") from None
    if not hmac.compare_digest(signature, expected):
        raise AuthError("Tanda tangan token SIA tidak valid", 401, "TOKEN_INVALID")
    if header.get("alg") != "HS256":
        raise AuthError("Algoritma token SIA tidak didukung", 401, "TOKEN_INVALID")
    expiry = payload.get("exp")
    if isinstance(expiry, (int, float)) and time.time() >= float(expiry):
        raise AuthError("Sesi SIA telah kedaluwarsa", 401, "TOKEN_EXPIRED")
    return payload


def _unwrap(payload: Any) -> dict[str, Any]:
    """Buka bungkus respons standar SIA ``{success, message, data}``."""
    if not isinstance(payload, dict):
        return {}
    data = payload.get("data")
    return dict(data) if isinstance(data, dict) else dict(payload)


def _extract_user(data: Mapping[str, Any], source: str = "sia") -> AuthUser:
    user_doc = data.get("user") if isinstance(data.get("user"), Mapping) else data
    profile = data.get("profile") if isinstance(data.get("profile"), Mapping) else {}
    role = map_sia_role(user_doc.get("role"))
    raw_verified = user_doc.get("is_verified", user_doc.get("isVerified", True))
    if isinstance(raw_verified, str):
        is_verified = raw_verified.strip().lower() not in ("false", "0", "no", "")
    else:
        is_verified = bool(raw_verified)
    if role not in ("admin", "guru"):
        raise AuthError(
            "Akses dashboard hanya untuk peran admin dan guru",
            403,
            "ROLE_NOT_ALLOWED",
        )
    if not is_verified:
        raise AuthError(
            "Akun Anda belum diverifikasi oleh Administrator sekolah",
            403,
            "ACCOUNT_NOT_VERIFIED",
        )
    email = str(user_doc.get("email") or "")
    full_name = (
        profile.get("full_name")
        or user_doc.get("full_name")
        or user_doc.get("nama")
        or email
    )
    return AuthUser(
        uid=str(user_doc.get("user_id") or user_doc.get("userId") or user_doc.get("uid") or email),
        email=email,
        name=str(full_name or email),
        role=role,
        source=source,
        is_verified=is_verified,
    )


class SiaAuthProvider:
    """Fasade autentikasi SIA + database lokal Safety AI."""

    def __init__(self, settings: AuthSettings, store: Optional[LocalAccountStore] = None) -> None:
        self.settings = settings
        self.mode = settings.provider
        self._sia_app_holder: dict[str, Any] = {}
        self._sia_down_until = 0.0
        self.store = store
        if self.store is None:
            try:
                if self.mode == "firestore":
                    self.store = FirestoreAccountStore(settings)
                elif settings.local_db_path:
                    self.store = LocalAccountStore(settings.local_db_path)
            except Exception as exc:  # pragma: no cover - lingkungan bermasalah
                print(f"[AUTH] Gagal membuka database akun: {exc}", file=sys.stderr, flush=True)
                self.store = None
        # Sinkronisasi SIA hanya relevan pada mode yang memakai SIA. Mode mandiri
        # (local/firestore) menyimpan akun sepenuhnya di database Safety AI.
        self.directory = (
            SiaAccountDirectory(settings)
            if settings.sync_to_sia and self.mode in ("sia_api", "sia_firestore")
            else None
        )

    @property
    def _sia_app(self) -> Any:
        """Kompatibilitas dengan kode/tes lama yang membaca ``_sia_app``."""
        return self._sia_app_holder.get("app")

    # ------------------------------------------------------------------ public
    async def authenticate_password(self, identifier: str, password: str) -> AuthUser:
        identifier = str(identifier or "").strip()
        if not identifier or not password:
            raise AuthError("Email/username dan kata sandi wajib diisi", 400, "MISSING_CREDENTIALS")

        local = self.store.find_by_identifier(identifier) if self.store else None

        # Mode mandiri Safety AI: semua akun ada di database sendiri (SQLite atau
        # Firestore project Safety AI), tanpa memanggil backend SIA.
        if self.mode in ("local", "firestore"):
            return self._local_login_or_raise(
                local,
                password,
                AuthError(
                    "Email/username atau kata sandi tidak valid",
                    401,
                    "INVALID_CREDENTIALS",
                ),
            )

        if self.mode in ("sia_api", "sia_firestore"):
            if self._sia_is_offline():
                return self._local_login_or_raise(local, password, self._offline_error())
            try:
                if self.mode == "sia_api":
                    user = await self._api_login(identifier, password)
                else:
                    user = await self._firestore_login(identifier, password)
            except AuthError as exc:
                self._note_sia_error(exc)
                return self._local_login_or_raise(local, password, exc)
            self._note_sia_success()
            self._remember_login(user, password, identifier)
            return user

        # sia_jwt: tidak ada endpoint password di SIA, gunakan database lokal.
        return self._local_login_or_raise(
            local,
            password,
            AuthError(
                "Mode AUTH_PROVIDER ini tidak mendukung login dengan kata sandi",
                503,
                "PASSWORD_LOGIN_UNAVAILABLE",
            ),
        )

    async def authenticate_token(self, token: str) -> AuthUser:
        """Autentikasi dari JWT ``tkbf_token`` (jalur SSO dari website SIA)."""
        token = str(token or "").strip()
        if not token:
            raise AuthError("Token SIA tidak ditemukan", 401, "TOKEN_MISSING")

        if self.mode in ("local", "firestore"):
            raise AuthError(
                "Mode mandiri Safety AI tidak menyediakan SSO cookie SIA",
                503,
                "SSO_NOT_CONFIGURED",
            )

        if self.mode == "sia_api":
            if self._sia_is_offline():
                user = self._user_from_sia_jwt_or_raise(token)
                self._remember_identity(user)
                return user
            try:
                user = await self._api_me(token)
            except AuthError as exc:
                self._note_sia_error(exc)
                # Bila backend SIA mati tetapi JWT_SECRET tersedia, verifikasi
                # token secara lokal agar SSO tetap berjalan.
                user = self._user_from_sia_jwt_or_raise(token, original=exc)
                self._remember_identity(user)
                return user
            self._note_sia_success()
            self._remember_identity(user)
            return user

        claims = decode_sia_jwt(token, self.settings.sia_jwt_secret)
        if self.mode == "sia_firestore":
            uid = str(claims.get("userId") or claims.get("user_id") or "")
            email = str(claims.get("email") or "")
            if not uid and not email:
                raise AuthError("Klaim token SIA tidak lengkap", 401, "TOKEN_INVALID")
            try:
                user = await self._firestore_user(uid, email)
            except AuthError as exc:
                self._note_sia_error(exc)
                user = self._local_user_or_raise(uid, email, exc)
            else:
                self._note_sia_success()
            self._remember_identity(user)
            return user

        user = self._user_from_claims(claims, source="sia-jwt")
        self._remember_identity(user)
        return user

    async def register_password(
        self,
        *,
        identifier: str,
        password: str,
        name: str = "",
        role: str = "guru",
        username: Optional[str] = None,
    ) -> AuthUser:
        """Registrasi mandiri: selalu guru dan menunggu verifikasi admin.

        Argumen ``role`` diterima untuk kompatibilitas klien lama tetapi
        diabaikan, supaya publik tidak bisa membuat akun ``admin``.
        """
        return await self._create_account(
            identifier=identifier,
            password=password,
            name=name,
            role="guru",
            username=username,
            verified=not self.settings.require_verification,
            public=True,
        )

    async def create_account(
        self,
        *,
        identifier: str,
        password: str,
        name: str = "",
        role: str = "guru",
        username: Optional[str] = None,
    ) -> AuthUser:
        """Buat akun oleh admin: peran bisa dipilih dan langsung terverifikasi."""
        return await self._create_account(
            identifier=identifier,
            password=password,
            name=name,
            role=role,
            username=username,
            verified=True,
            public=False,
        )

    async def _create_account(
        self,
        *,
        identifier: str,
        password: str,
        name: str,
        role: str,
        username: Optional[str],
        verified: bool,
        public: bool,
    ) -> AuthUser:
        if self.store is None:
            raise AuthError(
                "Database akun Safety AI belum dikonfigurasi",
                503,
                "LOCAL_DB_MISSING",
            )
        email = str(identifier or "").strip().lower()
        if "@" not in email:
            raise AuthError("Registrasi memerlukan alamat email", 400, "EMAIL_REQUIRED")
        if len(str(password or "")) < 6:
            raise AuthError("Kata sandi minimal 6 karakter", 400, "WEAK_PASSWORD")
        local_role = map_sia_role(role)
        if local_role not in self.settings.allowed_roles:
            raise AuthError("Peran harus admin atau guru", 400, "ROLE_NOT_ALLOWED")
        if public and local_role != "guru":
            raise AuthError(
                "Registrasi mandiri hanya tersedia untuk peran guru",
                403,
                "ROLE_NOT_ALLOWED",
            )
        if self.store.find_by_identifier(email):
            raise AuthError(
                "Akun dengan email tersebut sudah ada di Safety AI",
                409,
                "ACCOUNT_EXISTS",
            )

        if self.directory and self.directory.available:
            try:
                existing = await self.directory.find_account(email)
            except SiaSyncError:
                existing = None
            if existing:
                raise AuthError(
                    "Email sudah terdaftar di SIA; silakan login memakai akun tersebut",
                    409,
                    "EMAIL_ALREADY_EXISTS",
                )

        password_hash = hash_sia_password(password, self.settings.sync_iterations)
        account = self.store.save_user(
            uid=f"uid_{uuid.uuid4()}",
            email=email,
            name=name or email,
            role=local_role,
            password_hash=password_hash,
            source="local",
            is_verified=verified,
            username=username,
        )
        await self._sync_account(account)
        return account.to_auth_user()

    async def set_account_verified(self, uid: str, verified: bool) -> AuthUser:
        """Admin menyetujui atau membatalkan verifikasi akun guru."""
        if self.store is None:
            raise AuthError("Database akun belum tersedia", 503, "LOCAL_DB_MISSING")
        account = self.store.find_by_uid(uid)
        if account is None:
            raise AuthError("Akun tidak ditemukan", 404, "ACCOUNT_NOT_FOUND")
        self.store.set_verified(uid, verified)
        updated = self.store.find_by_uid(uid) or account
        await self._sync_account(updated)
        return updated.to_auth_user()

    async def delete_account(self, uid: str) -> None:
        """Admin menghapus akun."""
        if self.store is None:
            raise AuthError("Database akun belum tersedia", 503, "LOCAL_DB_MISSING")
        if self.store.find_by_uid(uid) is None:
            raise AuthError("Akun tidak ditemukan", 404, "ACCOUNT_NOT_FOUND")
        self.store.delete_account(uid)

    async def change_password(
        self,
        user: AuthUser,
        old_password: str,
        new_password: str,
    ) -> AuthUser:
        """Ganti kata sandi di database lokal dan Firestore SIA."""
        if self.store is None:
            raise AuthError(
                "Database lokal Safety AI belum dikonfigurasi (AUTH_LOCAL_DB_PATH)",
                503,
                "LOCAL_DB_MISSING",
            )
        if len(str(new_password or "")) < 6:
            raise AuthError("Kata sandi baru minimal 6 karakter", 400, "WEAK_PASSWORD")

        account = self.store.find_by_uid(user.uid) or self.store.find_by_email(user.email)
        if account is None:
            raise AuthError("Akun tidak ditemukan di database lokal", 404, "ACCOUNT_NOT_FOUND")

        old_ok = bool(
            account.password_hash and verify_sia_password(old_password, account.password_hash)
        )
        if not old_ok and self.mode in ("sia_api", "sia_firestore"):
            try:
                verified = await self.authenticate_password(account.email, old_password)
            except AuthError:
                old_ok = False
            else:
                old_ok = (
                    verified.uid == account.uid
                    or verified.email.lower() == account.email.lower()
                )
        if not old_ok:
            raise AuthError("Kata sandi lama tidak sesuai", 401, "INVALID_OLD_PASSWORD")

        new_hash = hash_sia_password(new_password, self.settings.sync_iterations)
        self.store.set_password(account.uid, new_hash)
        updated = self.store.find_by_uid(account.uid) or account

        sia_uid = updated.sia_uid or updated.uid
        if self.directory is not None:
            payload = {"uid": updated.uid, "sia_uid": sia_uid, "password_hash": new_hash}
            if not self.directory.available:
                self.store.queue_sync("update_password", payload)
            else:
                try:
                    await self.directory.update_password(sia_uid, new_hash)
                    self.store.mark_synced(updated.uid)
                except SiaSyncError as exc:
                    print(
                        f"[AUTH] Sinkronisasi kata sandi tertunda: {exc}",
                        file=sys.stderr,
                        flush=True,
                    )
                    self.store.queue_sync("update_password", payload)
        return updated.to_auth_user()

    async def sync_pending(self) -> dict[str, Any]:
        """Kirim ulang perubahan lokal yang tertunda ke Firestore SIA."""
        if self.store is None:
            return {"enabled": False, "processed": 0, "failed": 0, "pending": 0}
        if not self.directory or not self.directory.available:
            return {
                "enabled": False,
                "processed": 0,
                "failed": 0,
                "pending": self.store.stats()["pending_sync"],
                "reason": "Kredensial Firestore SIA belum dikonfigurasi",
            }

        processed = 0
        failed = 0
        for item in self.store.pending_sync():
            try:
                if item.operation == "upsert_account":
                    sia_uid = await self.directory.upsert_account(**item.payload)
                    local_uid = str(item.payload.get("uid") or "")
                    if local_uid:
                        self.store.set_sia_uid(local_uid, sia_uid)
                elif item.operation == "update_password":
                    local_uid = str(item.payload.get("uid") or "")
                    # Resolusi ulang: outbox "upsert_account" sebelumnya bisa
                    # saja mengadopsi UID SIA yang berbeda dari UID lokal.
                    account = self.store.find_by_uid(local_uid) if local_uid else None
                    sia_uid = (account.sia_uid if account else None) or str(
                        item.payload.get("sia_uid") or ""
                    )
                    await self.directory.update_password(
                        sia_uid,
                        str(item.payload.get("password_hash") or ""),
                    )
                    if local_uid:
                        self.store.mark_synced(local_uid)
                else:
                    raise SiaSyncError(f"Operasi outbox tidak dikenal: {item.operation}")
            except Exception as exc:
                failed += 1
                self.store.mark_sync_failed(item.id, str(exc))
            else:
                processed += 1
                self.store.delete_sync(item.id)

        return {
            "enabled": True,
            "processed": processed,
            "failed": failed,
            "pending": self.store.stats()["pending_sync"],
        }

    async def import_from_sia(self, limit: int = 1000) -> dict[str, Any]:
        """Salin akun SIA ke database lokal agar bisa dipakai saat SIA mati.

        Hanya hash kata sandi yang disalin (tanpa kata sandi mentah), sehingga
        pengguna yang belum pernah login ke Safety AI tetap bisa masuk secara
        offline.
        """
        if self.store is None:
            return {"enabled": False, "imported": 0, "total": 0}
        if not self.directory or not self.directory.available:
            return {
                "enabled": False,
                "imported": 0,
                "total": 0,
                "reason": "Kredensial Firestore SIA belum dikonfigurasi",
            }
        try:
            accounts = await self.directory.list_accounts(limit=limit)
        except SiaSyncError as exc:
            return {"enabled": True, "imported": 0, "total": 0, "error": str(exc)}

        imported = 0
        for data in accounts:
            uid = str(data.get("uid") or "")
            email = str(data.get("email") or "").strip().lower()
            password_hash = str(data.get("passwordHashHex") or "")
            if not uid or not email or not password_hash:
                continue
            claims = data.get("customClaims")
            claims = claims if isinstance(claims, dict) else {}
            role = map_sia_role(claims.get("role") or data.get("role") or "teacher")
            raw_verified = claims.get("is_verified", data.get("is_verified", True))
            if isinstance(raw_verified, str):
                is_verified = raw_verified.strip().lower() not in ("false", "0", "no", "")
            else:
                is_verified = bool(raw_verified)
            aliases = data.get("usernameAliases")
            try:
                self.store.save_user(
                    uid=uid,
                    email=email,
                    name=email,
                    role=role,
                    password_hash=password_hash,
                    source="sia-firestore",
                    is_verified=is_verified,
                    username=data.get("username"),
                    username_aliases=aliases if isinstance(aliases, (list, tuple)) else None,
                    synced_at=utcnow(),
                )
                imported += 1
            except Exception as exc:  # pragma: no cover - data SIA tidak valid
                print(f"[AUTH] Lewati akun SIA '{email}': {exc}", file=sys.stderr, flush=True)
        return {"enabled": True, "imported": imported, "total": len(accounts)}

    async def sync_loop(self, interval: float = 300.0) -> None:
        """Task latar belakang: seed dari SIA lalu kirim outbox secara berkala."""
        first_run = True
        while True:
            try:
                if first_run:
                    await self.import_from_sia()
                    first_run = False
                await self.sync_pending()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - hanya logging
                print(f"[AUTH] Sinkronisasi SIA gagal: {exc}", file=sys.stderr, flush=True)
            await asyncio.sleep(max(30.0, float(interval)))

    def status(self) -> dict[str, Any]:
        stats = self.store.stats() if self.store else {
            "accounts": 0,
            "pending_sync": 0,
            "last_sync_error": None,
        }
        if isinstance(self.store, FirestoreAccountStore):
            backend = "firestore"
        elif isinstance(self.store, LocalAccountStore):
            backend = "sqlite"
        else:
            backend = None
        return {
            "mode": self.mode,
            "backend": backend,
            "local_db": isinstance(self.store, LocalAccountStore),
            "local_db_path": str(self.store.path) if self.store else None,
            "sync_to_sia": bool(self.directory and self.directory.available),
            "sia_offline": self._sia_is_offline(),
            **stats,
        }

    def close(self) -> None:
        if self.directory is not None:
            self.directory.close()
        self._sia_app_holder.clear()

    # ------------------------------------------------------------------ local
    def _local_login_or_raise(
        self,
        local: Optional[LocalAccount],
        password: str,
        original: AuthError,
    ) -> AuthUser:
        if local is not None and local.password_hash:
            if verify_sia_password(password, local.password_hash):
                if not local.is_verified:
                    raise AuthError(
                        "Akun Anda belum diverifikasi oleh Administrator sekolah",
                        403,
                        "ACCOUNT_NOT_VERIFIED",
                    )
                if local.role not in self.settings.allowed_roles:
                    raise AuthError(
                        "Akses dashboard hanya untuk peran admin dan guru",
                        403,
                        "ROLE_NOT_ALLOWED",
                    )
                # Akun yang dibuat di Safety AI tetapi belum terkirim ke SIA
                # dicoba dikirim ulang di latar belakang (tidak memperlambat login).
                if local.source == "local" or local.synced_at is None:
                    self._schedule_account_sync(local)
                return local.to_auth_user()
            # Akun lokal ada tetapi kata sandi salah: jangan tampilkan pesan
            # "SIA mati" yang menyesatkan.
            raise AuthError(
                "Email/username atau kata sandi tidak valid",
                401,
                "INVALID_CREDENTIALS",
            )
        raise original

    def _local_user_or_raise(self, uid: str, email: str, original: AuthError) -> AuthUser:
        if self.store:
            local = (
                (self.store.find_by_uid(uid) if uid else None)
                or (self.store.find_by_email(email) if email else None)
            )
            if local is not None:
                return local.to_auth_user()
        raise original

    def _remember_login(self, user: AuthUser, password: str, identifier: str = "") -> None:
        """Simpan/mirror akun SIA ke database lokal beserta hash kata sandinya."""
        if self.store is None:
            return
        try:
            # Bila pengguna login memakai username (bukan email), simpan juga
            # agar fallback lokal bisa dicari dengan username yang sama.
            username = identifier if identifier and "@" not in identifier else None
            self.store.save_user(
                uid=user.uid,
                email=user.email,
                name=user.name,
                role=user.role,
                password_hash=hash_sia_password(password, self.settings.sync_iterations),
                source=user.source or "sia",
                is_verified=True,
                username=username,
                synced_at=utcnow(),
            )
        except Exception as exc:  # pragma: no cover - hanya logging
            print(f"[AUTH] Gagal menyimpan akun ke database lokal: {exc}", file=sys.stderr, flush=True)

    def _remember_identity(self, user: AuthUser) -> None:
        """Mirror identitas dari SSO (tanpa mengubah hash kata sandi lama)."""
        if self.store is None:
            return
        try:
            existing = self.store.find_by_uid(user.uid) or self.store.find_by_email(user.email)
            self.store.save_user(
                uid=existing.uid if existing else user.uid,
                email=user.email,
                name=user.name,
                role=user.role,
                source=user.source or "sia",
                is_verified=True,
                synced_at=utcnow(),
            )
        except Exception as exc:  # pragma: no cover - hanya logging
            print(f"[AUTH] Gagal menyimpan identitas SSO: {exc}", file=sys.stderr, flush=True)

    async def _sync_account(self, account: LocalAccount) -> Optional[str]:
        """Tulis akun lokal ke Firestore SIA, atau masukkan ke outbox."""
        if not self.directory or not self.directory.available:
            self._queue_account_sync(account)
            return None
        try:
            sia_uid = await self.directory.upsert_account(**account.to_sync_payload())
        except Exception as exc:
            print(f"[AUTH] Sinkronisasi akun ke SIA tertunda: {exc}", file=sys.stderr, flush=True)
            self._queue_account_sync(account)
            return None
        if self.store is not None:
            self.store.set_sia_uid(account.uid, sia_uid)
            self.store.mark_synced(account.uid)
        return sia_uid

    def _queue_account_sync(self, account: LocalAccount) -> None:
        if self.store is not None:
            self.store.queue_sync("upsert_account", account.to_sync_payload())

    def _schedule_account_sync(self, account: LocalAccount) -> None:
        if not self.directory or not self.directory.available:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _run() -> None:
            try:
                await self._sync_account(account)
            except Exception:  # pragma: no cover - sudah ditangani di dalam
                pass

        loop.create_task(_run())

    # ------------------------------------------------------------------ offline
    def _offline_error(self) -> AuthError:
        return AuthError(
            "Server SIA sedang tidak dapat dihubungi; memakai database lokal",
            503,
            "SIA_UNAVAILABLE",
        )

    def _sia_is_offline(self) -> bool:
        return time.time() < self._sia_down_until

    def _note_sia_error(self, exc: AuthError) -> None:
        if exc.code in _SIA_OFFLINE_CODES:
            self._sia_down_until = time.time() + max(
                0.0, float(self.settings.sia_retry_seconds or 30.0)
            )

    def _note_sia_success(self) -> None:
        self._sia_down_until = 0.0

    def _user_from_claims(self, claims: Mapping[str, Any], source: str) -> AuthUser:
        return _extract_user(
            {
                "user": {
                    "user_id": claims.get("userId") or claims.get("user_id"),
                    "email": claims.get("email"),
                    "role": claims.get("role"),
                    "is_verified": claims.get("isVerified", claims.get("is_verified", True)),
                }
            },
            source=source,
        )

    def _user_from_sia_jwt_or_raise(
        self, token: str, original: Optional[AuthError] = None
    ) -> AuthUser:
        if not self.settings.sia_jwt_secret:
            if original is not None:
                raise original
            raise AuthError(
                "SIA_JWT_SECRET belum dikonfigurasi untuk fallback SSO",
                503,
                "SSO_NOT_CONFIGURED",
            )
        claims = decode_sia_jwt(token, self.settings.sia_jwt_secret)
        return self._user_from_claims(claims, source="sia-jwt")

    # ------------------------------------------------------------------ sia_api
    def _api_base(self) -> str:
        base = (self.settings.auth_api_url or "").strip().rstrip("/")
        if not base:
            raise AuthError(
                "SIA_AUTH_API_URL belum dikonfigurasi (AUTH_PROVIDER=sia_api)",
                503,
                "SIA_URL_MISSING",
            )
        return base

    def _api_timeout(self) -> float:
        return max(1.0, float(self.settings.sia_timeout_seconds or 5.0))

    async def _api_login(self, identifier: str, password: str) -> AuthUser:
        import httpx

        try:
            async with httpx.AsyncClient(timeout=self._api_timeout()) as client:
                response = await client.post(
                    f"{self._api_base()}/api/auth/login",
                    json={"identifier": identifier, "password": password},
                    headers={"Accept": "application/json"},
                )
        except Exception as exc:  # httpx.HTTPError and network errors
            raise AuthError(
                f"Tidak dapat menghubungi server SIA: {exc.__class__.__name__}",
                503,
                "SIA_UNAVAILABLE",
            ) from exc
        if response.status_code >= 400:
            raise AuthError(self._api_error_message(response), 401, "INVALID_CREDENTIALS")
        try:
            data = _unwrap(response.json())
        except ValueError:
            raise AuthError("Respons login SIA tidak valid", 502, "SIA_BAD_RESPONSE") from None
        if not data.get("token") and not data.get("user"):
            raise AuthError("Respons login SIA tidak lengkap", 502, "SIA_BAD_RESPONSE")
        return _extract_user(data)

    async def _api_me(self, token: str) -> AuthUser:
        import httpx

        try:
            async with httpx.AsyncClient(timeout=self._api_timeout()) as client:
                response = await client.get(
                    f"{self._api_base()}/api/auth/me",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/json",
                    },
                )
        except Exception as exc:
            raise AuthError(
                f"Tidak dapat menghubungi server SIA: {exc.__class__.__name__}",
                503,
                "SIA_UNAVAILABLE",
            ) from exc
        if response.status_code >= 400:
            raise AuthError("Sesi SIA tidak valid atau telah berakhir", 401, "TOKEN_INVALID")
        try:
            return _extract_user(_unwrap(response.json()), source="sia-sso")
        except ValueError:
            raise AuthError("Respons SIA /auth/me tidak valid", 502, "SIA_BAD_RESPONSE") from None

    @staticmethod
    def _api_error_message(response: Any) -> str:
        try:
            body = response.json()
            error = body.get("error") if isinstance(body, dict) else None
            if isinstance(error, dict) and error.get("message"):
                return str(error["message"])
            if isinstance(body, dict) and body.get("message"):
                return str(body["message"])
        except ValueError:
            pass
        return "Email/username atau kata sandi tidak valid"

    # ------------------------------------------------------------- sia_firestore
    def _firestore_client(self):
        return get_sia_firestore_client(self.settings, self._sia_app_holder)

    def _find_auth_account_sync(self, identifier: str) -> Optional[dict[str, Any]]:
        db = self._firestore_client()
        ref = db.collection(self.settings.auth_accounts_collection)
        lowered = identifier.lower()
        key = normalize_identifier(identifier)
        if "@" in lowered:
            queries = [
                ref.where("email", "==", lowered),
                ref.where("usernameAliases", "array-contains", lowered),
            ]
        else:
            queries = [
                ref.where("username", "==", key),
                ref.where("usernameAliases", "array-contains", key),
            ]
        for query in queries:
            for doc in query.limit(1).stream():
                data = doc.to_dict() or {}
                data.setdefault("uid", doc.id)
                return data
        return None

    def _find_user_sync(self, uid: str, email: str = "") -> Optional[dict[str, Any]]:
        db = self._firestore_client()
        users = db.collection(self.settings.users_collection)
        if uid:
            doc = users.document(uid).get()
            if doc.exists:
                data = doc.to_dict() or {}
                data.setdefault("user_id", doc.id)
                return data
        for query in (
            users.where("user_id", "==", uid).limit(1) if uid else None,
            users.where("email", "==", email.lower()).limit(1) if email else None,
        ):
            if query is None:
                continue
            for doc in query.stream():
                data = doc.to_dict() or {}
                data.setdefault("user_id", doc.id)
                return data
        return None

    def _find_profile_sync(self, uid: str) -> dict[str, Any]:
        if not uid:
            return {}
        db = self._firestore_client()
        for doc in (
            db.collection(self.settings.profiles_collection)
            .where("user_id", "==", uid)
            .limit(1)
            .stream()
        ):
            return doc.to_dict() or {}
        return {}

    async def _firestore_user(self, uid: str, email: str = "") -> AuthUser:
        try:
            user_doc, profile = await asyncio.gather(
                asyncio.to_thread(self._find_user_sync, uid, email),
                asyncio.to_thread(self._find_profile_sync, uid),
            )
        except AuthError:
            raise
        except Exception as exc:
            print(f"[AUTH] Gagal membaca Firestore SIA: {exc}", file=sys.stderr, flush=True)
            raise AuthError("Gagal membaca data pengguna SIA", 502, "SIA_DB_ERROR") from exc
        if not user_doc:
            raise AuthError("Pengguna tidak ditemukan di database SIA", 401, "USER_NOT_FOUND")
        return _extract_user({"user": user_doc, "profile": profile}, source="sia-firestore")

    async def _firestore_login(self, identifier: str, password: str) -> AuthUser:
        try:
            account = await asyncio.to_thread(self._find_auth_account_sync, identifier)
        except AuthError:
            raise
        except Exception as exc:
            print(f"[AUTH] Gagal membaca kredensial SIA: {exc}", file=sys.stderr, flush=True)
            raise AuthError("Gagal membaca kredensial SIA", 502, "SIA_DB_ERROR") from exc
        if not account or not verify_sia_password(password, account.get("passwordHashHex", "")):
            raise AuthError("Email/username atau kata sandi tidak valid", 401, "INVALID_CREDENTIALS")
        uid = str(account.get("uid") or "")
        email = str(account.get("email") or "")
        return await self._firestore_user(uid, email)
