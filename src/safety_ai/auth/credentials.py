"""Helper kredensial yang kompatibel dengan SIA TK Bina Fitrah.

Semua fungsi di sini bebas dependensi jaringan sehingga bisa dipakai oleh:

- penyedia identitas (``provider.py``) saat login,
- penyimpanan akun lokal (``store.py``) saat fallback offline,
- sinkronisasi dua arah ke Firestore SIA (``sync.py``).

Format hash kata sandi SIA::

    pbkdf2_sha256$<iterasi>$<saltHex>$<digestHex>

Node memakai string salt heksadesimal sebagai *bytes* (bukan hasil decode hex),
jadi Python harus melakukan hal yang sama agar hash bisa saling diverifikasi.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import unicodedata
from typing import Any

# Peran SIA -> peran dashboard Safety AI.
_SIA_ROLE_TO_LOCAL = {"admin": "admin", "teacher": "guru"}
# Peran dashboard Safety AI -> peran SIA.
_LOCAL_ROLE_TO_SIA = {"admin": "admin", "guru": "teacher", "teacher": "teacher"}

_LEGACY_SALT = "tkbf_owasp_pbkdf2_salt_2026"
DEFAULT_ITERATIONS = 100_000


def normalize_identifier(value: str) -> str:
    """Samakan dengan ``normalizeIdentifierKey`` di SIA (NFD + buang aksen)."""
    decomposed = unicodedata.normalize("NFD", str(value or "").strip().lower())
    plain = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return re.sub(r"[^a-z0-9]", "", plain)


def map_sia_role(role: Any) -> str:
    """Petakan peran SIA menjadi peran lokal (``teacher`` -> ``guru``)."""
    key = str(role or "").strip().lower()
    return _SIA_ROLE_TO_LOCAL.get(key, key)


def map_local_role_to_sia(role: Any) -> str:
    """Petakan peran lokal menjadi peran SIA (``guru`` -> ``teacher``)."""
    key = str(role or "").strip().lower()
    return _LOCAL_ROLE_TO_SIA.get(key, key or "teacher")


def hash_sia_password(password: str, iterations: int = DEFAULT_ITERATIONS) -> str:
    """Buat hash kata sandi dengan format yang sama persis dengan SIA.

    Salt acak 16 byte ditulis sebagai string hex, lalu string hex itulah yang
    dipakai sebagai bytes salt (mengikuti implementasi Node ``pbkdf2Sync``).
    """
    iterations = int(iterations or DEFAULT_ITERATIONS)
    if iterations <= 0:
        iterations = DEFAULT_ITERATIONS
    salt_hex = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        str(password).encode("utf-8"),
        salt_hex.encode("utf-8"),
        iterations,
        32,
    )
    return f"pbkdf2_sha256${iterations}${salt_hex}${digest.hex()}"


def verify_sia_password(password: str, stored_hash: str) -> bool:
    """Verifikasi ``pbkdf2_sha256$<iter>$<saltHex>$<digestHex>`` milik SIA.

    Juga mendukung format legacy (salt statis, 1.000 iterasi) agar akun lama
    tetap bisa masuk dan di-upgrade ke format baru.
    """
    stored_hash = str(stored_hash or "")
    try:
        if stored_hash.startswith("pbkdf2_sha256$"):
            parts = stored_hash.split("$")
            if len(parts) != 4:
                return False
            iterations = int(parts[1])
            salt_hex, digest_hex = parts[2], parts[3]
            if iterations <= 0 or not salt_hex or not digest_hex:
                return False
            candidate = hashlib.pbkdf2_hmac(
                "sha256",
                str(password).encode("utf-8"),
                salt_hex.encode("utf-8"),
                iterations,
                32,
            )
            expected = bytes.fromhex(digest_hex)
            return len(candidate) == len(expected) and hmac.compare_digest(candidate, expected)

        expected = bytes.fromhex(stored_hash)
        candidate = hashlib.pbkdf2_hmac(
            "sha256",
            str(password).encode("utf-8"),
            _LEGACY_SALT.encode("utf-8"),
            1000,
            32,
        )
        return len(candidate) == len(expected) and hmac.compare_digest(candidate, expected)
    except (TypeError, ValueError, OverflowError):
        return False
