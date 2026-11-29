"""Admin utama tidak boleh di-unverify atau dihapus dari manajemen akun."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from safety_ai.api import auth_routes
from safety_ai.auth.settings import AuthSettings


class _Store:
    def __init__(self, email):
        self.email = email

    def find_by_uid(self, uid):
        return SimpleNamespace(uid=uid, email=self.email)


class _Provider:
    def __init__(self, email):
        self.store = _Store(email)
        self.settings = AuthSettings.from_env()


@pytest.mark.parametrize("email", ["admin@safety.ai.local", "admin@safetyai.local"])
def test_admin_utama_dilindungi(monkeypatch, email):
    monkeypatch.setattr(auth_routes, "_provider", lambda: _Provider(email))
    with pytest.raises(HTTPException) as exc:
        auth_routes._guard_protected_account("uid-admin", "hapus")
    assert exc.value.detail["code"] == "PROTECTED_ADMIN"


def test_akun_guru_bisa_dikelola(monkeypatch):
    monkeypatch.setattr(auth_routes, "_provider", lambda: _Provider("guru@sekolah.id"))
    auth_routes._guard_protected_account("uid-guru", "unverify")


def test_email_admin_utama_dari_env():
    settings = AuthSettings.from_env()
    assert settings.is_protected_email("ADMIN@SAFETY.AI.LOCAL")
    assert not settings.is_protected_email("guru@sekolah.id")
