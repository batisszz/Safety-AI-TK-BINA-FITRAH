"""Sesi berupa cookie HttpOnly bertanda tangan (HMAC-SHA256), tanpa dependensi tambahan.

Cookie otomatis dikirim oleh browser pada permintaan ``fetch`` maupun ``EventSource``
(keduanya memakai ``credentials: include`` / ``withCredentials: true``), sehingga SSE
tetangga API dilindungi oleh sesi yang sama dengan halaman dashboard.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import sys
import time
from typing import Any, Mapping, Optional

from fastapi import Response

from .models import AuthUser, normalize_role

DEFAULT_COOKIE_NAME = "sia_session"
DEFAULT_MAX_AGE = 12 * 60 * 60  # 12 jam
_DEV_SECRET = "safety-ai-development-only-change-me"


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode((text + padding).encode("ascii"))


class SessionManager:
    """Buat/verifikasi token sesi dan kelola cookie HttpOnly."""

    def __init__(
        self,
        secret: str,
        cookie_name: str = DEFAULT_COOKIE_NAME,
        max_age: int = DEFAULT_MAX_AGE,
        allowed_roles: Optional[Mapping[str, Any]] = None,
        secure: bool = False,
        samesite: str = "lax",
    ) -> None:
        if not secret or secret == _DEV_SECRET:
            print(
                "[AUTH] Peringatan: AUTH_SECRET belum diatur. "
                "Sesi memakai kunci pengembangan; jangan dipakai di produksi.",
                file=sys.stderr,
                flush=True,
            )
        self._secret = (secret or _DEV_SECRET).encode("utf-8")
        self.cookie_name = cookie_name or DEFAULT_COOKIE_NAME
        self.max_age = int(max_age) if max_age and int(max_age) > 0 else DEFAULT_MAX_AGE
        self.allowed_roles = frozenset(
            normalize_role(r) for r in (allowed_roles or ("admin", "guru"))
        )
        self.secure = bool(secure)
        self.samesite = (samesite or "lax").lower()
        if self.samesite not in ("lax", "strict", "none"):
            self.samesite = "lax"
        if self.samesite == "none":
            self.secure = True

    def _signature(self, payload_b64: str) -> str:
        digest = hmac.new(self._secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
        return _b64encode(digest)

    def create_token(self, user: AuthUser, now: Optional[float] = None) -> str:
        issued_at = int(now if now is not None else time.time())
        payload = {
            **user.to_dict(),
            "iat": issued_at,
            "exp": issued_at + self.max_age,
        }
        payload_b64 = _b64encode(
            json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        )
        return f"{payload_b64}.{self._signature(payload_b64)}"

    def read_token(self, token: Optional[str], now: Optional[float] = None) -> Optional[AuthUser]:
        """Kembalikan pengguna bila token valid, belum kedaluwarsa, dan perannya diizinkan."""
        if not token or not isinstance(token, str) or "." not in token:
            return None
        payload_b64, signature = token.rsplit(".", 1)
        if not hmac.compare_digest(signature, self._signature(payload_b64)):
            return None
        try:
            payload = json.loads(_b64decode(payload_b64).decode("utf-8"))
        except (ValueError, UnicodeDecodeError, TypeError):
            return None
        if not isinstance(payload, dict):
            return None
        expiry = payload.get("exp")
        if not isinstance(expiry, (int, float)):
            return None
        current = now if now is not None else time.time()
        if current >= expiry:
            return None
        user = AuthUser.from_dict(payload)
        if not user.uid or user.role not in self.allowed_roles:
            return None
        return user

    def set_cookie(self, response: Response, token: str) -> None:
        response.set_cookie(
            key=self.cookie_name,
            value=token,
            max_age=self.max_age,
            path="/",
            httponly=True,
            secure=self.secure,
            samesite=self.samesite,
        )

    def clear_cookie(self, response: Response) -> None:
        response.delete_cookie(
            key=self.cookie_name,
            path="/",
            httponly=True,
            secure=self.secure,
            samesite=self.samesite,
        )
