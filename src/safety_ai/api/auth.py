"""Dependency FastAPI untuk melindungi dashboard dan seluruh endpoint API/SSE."""
from __future__ import annotations

from typing import Optional

from fastapi import Depends, HTTPException, Request, Response

from ..auth.models import AuthUser
from ..auth.provider import AuthError, SiaAuthProvider
from ..auth.session import SessionManager
from ..auth.settings import AuthSettings

_auth_settings: Optional[AuthSettings] = None
_session: Optional[SessionManager] = None
_provider: Optional[SiaAuthProvider] = None


def configure_auth(settings: AuthSettings, session: SessionManager, provider: SiaAuthProvider) -> None:
    """Pasang instance autentikasi yang dipakai dependency (dipanggil oleh get_app)."""
    global _auth_settings, _session, _provider
    _auth_settings = settings
    _session = session
    _provider = provider


def _auth_error(detail: str, code: str, status_code: int = 401) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"message": detail, "code": code, "login_url": "/login"},
        headers={"WWW-Authenticate": "Bearer"},
    )


async def current_user(request: Request, response: Response) -> AuthUser:
    """Ambil pengguna dari sesi lokal, atau tukarkan cookie SIA (SSO)."""
    if _session is None or _auth_settings is None or _provider is None:
        raise _auth_error("Autentikasi belum dikonfigurasi", "AUTH_NOT_CONFIGURED", 503)

    user = _session.read_token(request.cookies.get(_session.cookie_name))
    if user is not None:
        return user

    # SSO: tkbf_token dari website SIA dikirim otomatis bila origin sama-site.
    sia_token = request.cookies.get(_auth_settings.sia_cookie_name)
    authorization = request.headers.get("Authorization", "")
    if not sia_token and authorization.lower().startswith("bearer "):
        sia_token = authorization[7:].strip()
    if sia_token:
        try:
            user = await _provider.authenticate_token(sia_token)
        except AuthError:
            user = None
        if user is not None:
            _session.set_cookie(response, _session.create_token(user))
            return user

    raise _auth_error("Silakan masuk untuk mengakses dashboard", "AUTH_REQUIRED")


async def require_auth(user: AuthUser = Depends(current_user)) -> AuthUser:
    """Gerbang untuk semua endpoint API/SSE."""
    return user


async def require_guru_or_admin(user: AuthUser = Depends(current_user)) -> AuthUser:
    """Gerbang eksplisit admin/guru (peran SIA ``teacher`` sudah dipetakan ke ``guru``)."""
    allowed = (_auth_settings.allowed_roles if _auth_settings else frozenset({"admin", "guru"}))
    if user.role not in allowed:
        raise _auth_error("Hanya admin dan guru yang diizinkan", "ROLE_NOT_ALLOWED", 403)
    return user
