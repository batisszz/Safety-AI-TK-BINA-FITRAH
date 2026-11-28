"""Regresi: Firestore kena 429 tidak boleh menjatuhkan dashboard dengan 500.

Dua lapis perlindungan yang diuji:

1. ``FirestoreAccountStore`` meng-cache akun sehingga polling sesi tidak
   membaca Firestore terus-menerus, dan memakai cache saat kuota habis.
2. ``FirebaseWriter`` menghentikan retry sinkronisasi alert saat kuota habis.
"""
from __future__ import annotations

import time

from safety_ai.auth.credentials import hash_sia_password
from safety_ai.auth.firestore_store import (FirestoreAccountStore,
                                            FirestoreAuthError)
from safety_ai.auth.settings import AuthSettings
from safety_ai.firebase.backends import AlertBackend
from safety_ai.firebase.store import FirebaseWriter

from test_auth_firestore_store import _Client, make_settings


class _CountingClient:
    """Klien palsu yang menghitung baca dan bisa menyimulasikan 429."""

    def __init__(self) -> None:
        self.inner = _Client()
        self.reads = 0
        self.quota = False

    def collection(self, name: str):
        self.reads += 1
        if self.quota:
            raise RuntimeError("429 Quota exceeded")
        return self.inner.collection(name)


def _seed(store: FirestoreAccountStore, settings: AuthSettings) -> None:
    store.save_user(
        uid="uid-cache",
        email="admin@safetyai.local",
        name="Admin",
        role="admin",
        password_hash=hash_sia_password("sandi12345", settings.sync_iterations),
    )


def test_cache_menghindari_baca_firestore_berulang(tmp_path):
    settings = make_settings(tmp_path)
    client = _CountingClient()
    store = FirestoreAccountStore(settings, client=client)
    _seed(store, settings)

    before = client.reads
    assert store.find_by_uid("uid-cache") is not None
    assert store.find_by_email("admin@safetyai.local") is not None
    assert store.find_by_identifier("admin@safetyai.local") is not None
    # Ketiganya memakai cache yang sama: tidak ada tambahan baca Firestore.
    assert client.reads == before


def test_kuota_memakai_cache_dan_tidak_500(tmp_path):
    settings = make_settings(tmp_path)
    client = _CountingClient()
    store = FirestoreAccountStore(settings, client=client)
    _seed(store, settings)

    # Populasi cache lewat satu baca.
    store.find_by_email("ADMIN@safetyai.local")
    client.quota = True
    # Anggap baca terakhir sudah agak lama, tapi masih di bawah batas 10 menit.
    with store._cache_lock:
        for key in store._cached_at:
            store._cached_at[key] -= 300

    account = store.find_by_uid("uid-cache")
    assert account is not None
    assert account.role == "admin"
    assert store.find_by_email("admin@safetyai.local") is not None
    assert "429" in store._last_error or "Quota" in store._last_error


def test_kuota_tanpa_cache_gagal_tertutup(tmp_path):
    settings = make_settings(tmp_path)
    client = _CountingClient()
    client.quota = True
    store = FirestoreAccountStore(settings, client=client)

    try:
        store.find_by_email("admin@safetyai.local")
    except FirestoreAuthError as exc:
        assert "429" in str(exc)
    else:
        raise AssertionError("akun yang belum pernah dibaca tidak boleh lolos dari cache")


def test_cache_kadaluarsa_setelah_kuota_panjang_gagal_tertutup(tmp_path):
    settings = make_settings(tmp_path)
    client = _CountingClient()
    store = FirestoreAccountStore(settings, client=client)
    _seed(store, settings)
    store.find_by_email("admin@safetyai.local")

    client.quota = True
    with store._cache_lock:
        for key in store._cached_at:
            store._cached_at[key] -= 1200  # 20 menit > batas cadangan

    try:
        store.find_by_uid("uid-cache")
    except FirestoreAuthError as exc:
        assert "429" in str(exc)
    else:
        raise AssertionError("cache terlalu lama tidak boleh dipakai")


def test_daftar_akun_memakai_cache_saat_kuota(tmp_path):
    settings = make_settings(tmp_path)
    client = _CountingClient()
    store = FirestoreAccountStore(settings, client=client)
    _seed(store, settings)
    store.list_accounts()

    client.quota = True
    assert [a.uid for a in store.list_accounts()] == ["uid-cache"]


class _QuotaBackend(AlertBackend):
    def __init__(self) -> None:
        self.calls = 0

    def add(self, item) -> bool:
        self.calls += 1
        raise RuntimeError("429 Quota exceeded")

    def upsert(self, item) -> bool:
        self.calls += 1
        raise RuntimeError("429 Quota exceeded")

    def update_status(self, event_id, status, operator=None, note=None):
        self.calls += 1
        raise RuntimeError("429 Quota exceeded")


def test_writer_mengjeda_saat_kuota_habis():
    backend = _QuotaBackend()
    writer = FirebaseWriter(backend)
    try:
        payload = {"event_id": "ev-kuota", "camera_id": "cam-a"}
        writer.submit("add", payload)
        assert writer.flush(2.0)
        assert backend.calls == 1
        assert writer._cooling_down()

        # Selang 5 menit, submit baru dibuang (tidak menambah retry yang gagal).
        writer.submit("add", payload)
        assert writer.flush(0.5)
        assert backend.calls == 1
    finally:
        writer.close()
