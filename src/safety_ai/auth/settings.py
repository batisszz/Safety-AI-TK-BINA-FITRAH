"""Konfigurasi autentikasi dashboard dari environment variable / .env."""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping, Optional

from ..config import load_dotenv

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}
_PROVIDERS = {"sia_api", "sia_firestore", "sia_jwt", "local", "firestore"}


@dataclass(frozen=True)
class AuthSettings:
    secret: str
    cookie_name: str
    max_age_seconds: int
    cookie_secure: bool
    cookie_samesite: str
    allowed_roles: frozenset[str]
    provider: str
    users_collection: str
    auth_accounts_collection: str
    profiles_collection: str
    auth_api_url: Optional[str]
    sia_cookie_name: str
    sia_jwt_secret: str
    sia_credential_path: Optional[str]
    sia_project_id: Optional[str]
    sia_client_email: Optional[str]
    sia_private_key: Optional[str]
    allowed_origins: tuple[str, ...]
    # --- Database lokal Safety AI + sinkronisasi dua arah ke SIA ---
    local_db_path: Optional[str] = None
    sync_to_sia: bool = False
    sync_iterations: int = 100_000
    sync_default_class_group: str = "TK-A"
    sync_default_room_id: str = "room-kelas-a"
    allow_registration: bool = False
    sia_timeout_seconds: float = 5.0
    sia_retry_seconds: float = 30.0
    # Mode AUTH_PROVIDER=firestore: koleksi Firestore project Safety AI sendiri.
    auth_firestore_collection: str = "auth_accounts"
    # Registrasi mandiri selalu membuat peran guru. Akun baru menunggu
    # verifikasi admin sebelum bisa login bila nilai ini true.
    require_verification: bool = True
    # Cache akun Firestore (detik) supaya sesi tetap bisa diverifikasi walau
    # Firestore sementara kena 429 / kuota habis. 0 = nonaktif.
    auth_firestore_cache_seconds: int = 300
    # Admin utama bersifat mutlak: tidak bisa dibatalkan verifikasinya dan tidak
    # bisa dihapus dari manajemen akun. Bisa ditimpa lewat AUTH_PROTECTED_EMAILS.
    protected_emails: frozenset[str] = frozenset(
        {"admin@safety.ai.local", "admin@safetyai.local"}
    )

    def is_protected_email(self, email: str) -> bool:
        return (email or "").strip().lower() in self.protected_emails

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> "AuthSettings":
        # load_config() di server juga memuat .env, tetapi modul auth bisa dipakai
        # sendiri (CLI/test), jadi lakukan eksplisit seperti modul firebase.
        if environ is None:
            load_dotenv()
        env = environ if environ is not None else os.environ

        def get(name: str, default: str = "") -> str:
            return str(env.get(name, default) or "").strip()

        roles = tuple(
            r.strip().lower()
            for r in get("AUTH_ALLOWED_ROLES", "admin,guru").split(",")
            if r.strip()
        ) or ("admin", "guru")

        provider = get("AUTH_PROVIDER", "sia_api").lower()
        if provider not in _PROVIDERS:
            raise ValueError(
                f"AUTH_PROVIDER tidak dikenal: {provider} "
                f"(local|firestore|sia_api|sia_firestore|sia_jwt)"
            )

        origins = tuple(
            o.strip()
            for o in get(
                "AUTH_ALLOWED_ORIGINS",
                "http://localhost:3000,http://127.0.0.1:3000,"
                "http://localhost:8000,http://127.0.0.1:8000",
            ).split(",")
            if o.strip()
        )

        # Database lokal aktif secara default; set AUTH_LOCAL_DB=false untuk
        # mematikan (mis. saat unit test yang tidak ingin menyentuh disk).
        local_enabled = get("AUTH_LOCAL_DB", "true").lower() not in _FALSE
        local_db_path = (
            get("AUTH_LOCAL_DB_PATH", "data/auth/accounts.db") or "data/auth/accounts.db"
        ) if local_enabled else None

        def get_int(name: str, default: int) -> int:
            try:
                return int(get(name, str(default)) or default)
            except ValueError:
                return default

        def get_float(name: str, default: float) -> float:
            try:
                return float(get(name, str(default)) or default)
            except ValueError:
                return default

        protected_raw = get(
            "AUTH_PROTECTED_EMAILS",
            "admin@safety.ai.local,admin@safetyai.local",
        )
        protected = frozenset(
            item.strip().lower()
            for item in (protected_raw or "").split(",")
            if item.strip()
        ) or frozenset({"admin@safety.ai.local", "admin@safetyai.local"})

        return cls(
            secret=get("AUTH_SECRET", ""),
            cookie_name=get("AUTH_COOKIE_NAME", "sia_session") or "sia_session",
            max_age_seconds=int(get("AUTH_SESSION_HOURS", "12") or 12) * 3600,
            cookie_secure=get("AUTH_COOKIE_SECURE", "false").lower() in _TRUE,
            cookie_samesite=get("AUTH_COOKIE_SAMESITE", "lax").lower(),
            allowed_roles=frozenset(roles),
            provider=provider,
            users_collection=get("AUTH_USERS_COLLECTION", "users") or "users",
            auth_accounts_collection=(
                get("AUTH_ACCOUNTS_COLLECTION", "_auth_accounts") or "_auth_accounts"
            ),
            profiles_collection=get("AUTH_PROFILES_COLLECTION", "profiles") or "profiles",
            auth_api_url=get("SIA_AUTH_API_URL") or None,
            sia_cookie_name=get("SIA_AUTH_COOKIE_NAME", "tkbf_token") or "tkbf_token",
            sia_jwt_secret=get("SIA_JWT_SECRET", ""),
            sia_credential_path=get("SIA_GOOGLE_APPLICATION_CREDENTIALS") or None,
            sia_project_id=get("SIA_FIREBASE_PROJECT_ID") or None,
            sia_client_email=get("SIA_FIREBASE_CLIENT_EMAIL") or None,
            sia_private_key=get("SIA_FIREBASE_PRIVATE_KEY") or None,
            allowed_origins=origins,
            local_db_path=local_db_path,
            sync_to_sia=get("AUTH_SYNC_TO_SIA", "true").lower() not in _FALSE,
            sync_iterations=get_int("AUTH_SYNC_ITERATIONS", 100_000),
            sync_default_class_group=(
                get("AUTH_SYNC_CLASS_GROUP", "TK-A") or "TK-A"
            ),
            sync_default_room_id=(
                get("AUTH_SYNC_ROOM_ID", "room-kelas-a") or "room-kelas-a"
            ),
            allow_registration=get("AUTH_ALLOW_REGISTRATION", "false").lower() in _TRUE,
            sia_timeout_seconds=get_float("AUTH_SIA_TIMEOUT_SECONDS", 5.0),
            sia_retry_seconds=get_float("AUTH_SIA_RETRY_SECONDS", 30.0),
            auth_firestore_collection=(
                get("AUTH_FIRESTORE_COLLECTION", "auth_accounts") or "auth_accounts"
            ),
            require_verification=get("AUTH_REQUIRE_VERIFICATION", "true").lower() not in _FALSE,
            auth_firestore_cache_seconds=get_int("AUTH_FIRESTORE_CACHE_SECONDS", 300),
            protected_emails=protected,
        )
