"""Endpoint login/logout/sesi + registrasi & sinkronisasi akun Safety AI."""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from ..auth.models import AuthUser
from ..auth.provider import AuthError, SiaAuthProvider
from ..auth.session import SessionManager
from .auth import current_user

router = APIRouter(tags=["auth"])


class LoginRequest(BaseModel):
    identifier: str = Field(default="", description="Email atau username dari SIA")
    email: Optional[str] = Field(default=None, description="Alias untuk identifier")
    username: Optional[str] = Field(default=None, description="Alias untuk identifier")
    password: str = Field(..., description="Kata sandi SIA")


class RegisterRequest(BaseModel):
    identifier: str = Field(default="", description="Email akun baru")
    email: Optional[str] = Field(default=None, description="Alias untuk identifier")
    password: str = Field(..., description="Kata sandi minimal 6 karakter")
    name: str = Field(default="", description="Nama lengkap")
    role: str = Field(default="guru", description="Diabaikan; registrasi publik selalu guru")
    username: Optional[str] = Field(default=None, description="Username opsional untuk SIA")


class PasswordChangeRequest(BaseModel):
    old_password: str = Field(..., description="Kata sandi saat ini")
    new_password: str = Field(..., description="Kata sandi baru minimal 6 karakter")


class AdminCreateRequest(BaseModel):
    email: str = Field(..., description="Email akun yang dibuat admin")
    password: str = Field(..., description="Kata sandi minimal 6 karakter")
    name: str = Field(default="", description="Nama lengkap")
    role: str = Field(default="guru", description="admin | guru")
    username: Optional[str] = Field(default=None, description="Username opsional")


class VerificationRequest(BaseModel):
    verified: bool = Field(..., description="true = setujui, false = cabut verifikasi")


def _provider() -> SiaAuthProvider:
    from .auth import _provider

    if _provider is None:
        raise HTTPException(status_code=503, detail={"message": "Autentikasi belum siap", "code": "AUTH_NOT_CONFIGURED"})
    return _provider


def _session() -> SessionManager:
    from .auth import _session

    if _session is None:
        raise HTTPException(status_code=503, detail={"message": "Autentikasi belum siap", "code": "AUTH_NOT_CONFIGURED"})
    return _session


def _optional_user(request: Request) -> Optional[AuthUser]:
    """Baca sesi bila ada, tanpa mewajibkan login (untuk registrasi bootstrap)."""
    from .auth import _session

    if _session is None:
        return None
    return _session.read_token(request.cookies.get(_session.cookie_name))


def _http_error(exc: AuthError) -> HTTPException:
    return HTTPException(
        status_code=exc.status_code,
        detail={"message": exc.message, "code": exc.code},
    )


def _require_admin(user: AuthUser) -> None:
    if user.role != "admin":
        raise HTTPException(
            status_code=403,
            detail={"message": "Hanya admin yang diizinkan", "code": "ROLE_NOT_ALLOWED"},
        )


def _is_protected_account(uid: str) -> bool:
    provider = _provider()
    account = provider.store.find_by_uid(uid) if provider.store else None
    email = getattr(account, "email", "") or ""
    return provider.settings.is_protected_email(email)


def _guard_protected_account(uid: str, action: str) -> None:
    if _is_protected_account(uid):
        raise HTTPException(
            status_code=400,
            detail={
                "message": f"Admin utama tidak boleh di{action}",
                "code": "PROTECTED_ADMIN",
            },
        )


@router.post("/api/auth/login", summary="Masuk memakai akun SIA (admin/guru)")
async def login(payload: LoginRequest, response: Response):
    identifier = (payload.identifier or payload.email or payload.username or "").strip()
    try:
        user = await _provider().authenticate_password(identifier, payload.password)
    except AuthError as exc:
        raise _http_error(exc) from exc
    session = _session()
    session.set_cookie(response, session.create_token(user))
    return {"status": "success", "user": user.to_dict()}


@router.post("/api/auth/logout", summary="Keluar dari dashboard Safety AI")
async def logout(response: Response):
    _session().clear_cookie(response)
    return {"status": "success"}


@router.get("/api/auth/me", summary="Sesi dashboard saat ini (juga dipakai untuk SSO)")
async def me(request: Request, response: Response, user=Depends(current_user)):
    return {"authenticated": True, "user": user.to_dict()}


@router.post("/api/auth/register", summary="Registrasi mandiri guru (menunggu verifikasi admin)")
async def register(payload: RegisterRequest, request: Request):
    """Registrasi publik untuk peran **guru**.

    Akun yang dibuat di sini selalu belum terverifikasi bila
    ``AUTH_REQUIRE_VERIFICATION=true``, sehingga belum bisa login sampai admin
    menyetujuinya. Peran ``admin`` tidak bisa dibuat lewat endpoint ini.
    """
    from .auth import _auth_settings

    settings = _auth_settings
    if settings is None:
        raise HTTPException(
            status_code=503,
            detail={"message": "Autentikasi belum siap", "code": "AUTH_NOT_CONFIGURED"},
        )
    if not settings.allow_registration:
        actor = _optional_user(request)
        if actor is None:
            raise HTTPException(
                status_code=401,
                detail={"message": "Silakan masuk sebagai admin", "code": "AUTH_REQUIRED"},
            )
        _require_admin(actor)

    identifier = (payload.identifier or payload.email or "").strip()
    try:
        user = await _provider().register_password(
            identifier=identifier,
            password=payload.password,
            name=payload.name,
            role=payload.role,
            username=payload.username,
        )
    except AuthError as exc:
        raise _http_error(exc) from exc
    return {
        "status": "success",
        "message": (
            "Akun guru dibuat. Silakan tunggu verifikasi dari administrator sekolah."
            if not user.is_verified
            else "Akun berhasil dibuat."
        ),
        "user": user.to_dict(),
    }


@router.post("/api/auth/admin/accounts", summary="Admin membuat akun admin/guru")
async def admin_create_account(payload: AdminCreateRequest, user=Depends(current_user)):
    _require_admin(user)
    try:
        created = await _provider().create_account(
            identifier=payload.email,
            password=payload.password,
            name=payload.name,
            role=payload.role,
            username=payload.username,
        )
    except AuthError as exc:
        raise _http_error(exc) from exc
    return {"status": "success", "user": created.to_dict()}


@router.post(
    "/api/auth/admin/accounts/{uid}/verification",
    summary="Admin menyetujui atau mencabut verifikasi akun",
)
async def admin_set_verification(
    uid: str, payload: VerificationRequest, user=Depends(current_user)
):
    _require_admin(user)
    if not payload.verified:
        _guard_protected_account(uid, "unverify")
    try:
        updated = await _provider().set_account_verified(uid, payload.verified)
    except AuthError as exc:
        raise _http_error(exc) from exc
    return {"status": "success", "user": updated.to_dict()}


@router.delete("/api/auth/admin/accounts/{uid}", summary="Admin menghapus akun")
async def admin_delete_account(uid: str, user=Depends(current_user)):
    _require_admin(user)
    if uid == user.uid:
        raise HTTPException(
            status_code=400,
            detail={"message": "Tidak dapat menghapus akun sendiri", "code": "SELF_DELETE"},
        )
    _guard_protected_account(uid, "hapus")
    try:
        await _provider().delete_account(uid)
    except AuthError as exc:
        raise _http_error(exc) from exc
    return {"status": "success", "uid": uid}


@router.post("/api/auth/password", summary="Ganti kata sandi (lokal + SIA)")
async def change_password(payload: PasswordChangeRequest, user=Depends(current_user)):
    try:
        updated = await _provider().change_password(
            user, payload.old_password, payload.new_password
        )
    except AuthError as exc:
        raise _http_error(exc) from exc
    return {"status": "success", "user": updated.to_dict()}


@router.post("/api/auth/sync", summary="Kirim ulang perubahan akun yang tertunda ke SIA")
async def sync_accounts(user=Depends(current_user)):
    _require_admin(user)
    result = await _provider().sync_pending()
    return {"status": "success", **result, "auth": _provider().status()}


@router.post("/api/auth/import", summary="Salin akun SIA ke database lokal (seed offline)")
async def import_from_sia(user=Depends(current_user)):
    _require_admin(user)
    result = await _provider().import_from_sia()
    return {"status": "success", **result, "auth": _provider().status()}


@router.get("/api/auth/status", summary="Status database lokal & sinkronisasi SIA")
async def auth_status(user=Depends(current_user)):
    _require_admin(user)
    return _provider().status()


@router.get("/api/auth/accounts", summary="Daftar akun di database lokal Safety AI")
async def list_local_accounts(user=Depends(current_user)):
    _require_admin(user)
    provider = _provider()
    if provider.store is None:
        return {"items": []}
    return {"items": [account.to_public_dict() for account in provider.store.list_accounts()]}
