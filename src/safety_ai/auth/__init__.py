"""Autentikasi dashboard Safety AI (SSO-like dengan SIA TK Bina Fitrah).

Modul ini menyediakan:
- ``AuthUser`` / ``SessionManager``: sesi cookie bertanda tangan (HMAC-SHA256) tanpa dependensi tambahan.
- ``AuthSettings``: konfigurasi lewat environment variable.
- ``LocalAccountStore``: database akun lokal SQLite (fallback saat SIA mati).
- ``SiaAuthProvider``: penyedia identitas SIA + sinkronisasi dua arah.
"""
from __future__ import annotations

from .models import AuthUser
from .session import SessionManager
from .settings import AuthSettings
from .store import LocalAccount, LocalAccountStore

__all__ = [
    "AuthUser",
    "SessionManager",
    "AuthSettings",
    "LocalAccount",
    "LocalAccountStore",
]
