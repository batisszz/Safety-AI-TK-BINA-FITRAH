"""Status ON/OFF kamera: tersimpan, di-cache, dan mati manual bersifat mutlak."""
from __future__ import annotations

from safety_ai.api.camera_controls import (
    MODE_AUTO,
    MODE_OFF,
    MODE_ON,
    CameraControlStore,
    normalize_state,
)


class _Snap:
    def __init__(self, data):
        self.exists = data is not None
        self._data = data

    def to_dict(self):
        return self._data


class _Doc:
    def __init__(self, docs, key):
        self._docs = docs
        self._key = key

    def get(self):
        return _Snap(self._docs.get(self._key))

    def set(self, value, merge=False):
        current = {} if merge else {}
        current.update(self._docs.get(self._key) or {})
        current.update(value)
        self._docs[self._key] = current


class _Coll:
    def __init__(self, docs):
        self._docs = docs

    def document(self, key):
        return _Doc(self._docs, str(key))


class _Client:
    def __init__(self):
        self.docs = {}

    def collection(self, name):
        return _Coll(self.docs)


def test_status_tersimpan_dan_dibaca_ulang():
    client = _Client()
    first = CameraControlStore(client)
    second = CameraControlStore(client)

    assert first.get("cam_kelas_a")["enabled"] is True
    assert first.get("cam_kelas_a")["mode"] == MODE_AUTO
    first.set("cam_kelas_a", False, "admin@safety.ai.local")

    state = second.get("cam_kelas_a")
    assert state["enabled"] is False
    assert state["mode"] == MODE_OFF
    assert state["updated_by"] == "admin@safety.ai.local"
    assert state["updated_at"]


def test_set_true_menghapus_override_mati():
    client = _Client()
    store = CameraControlStore(client)
    store.set("cam_gerbang", False, "guru@sekolah.id")
    store.invalidate("cam_gerbang")

    assert store.set("cam_gerbang", True, "admin@safety.ai.local")["enabled"] is True
    store.invalidate("cam_gerbang")
    state = store.get("cam_gerbang")
    assert state["enabled"] is True
    assert state["mode"] == MODE_AUTO


def test_cache_dipakai_tanpa_baca_firestore_ulang():
    client = _Client()
    client.docs["cam_kelas_a"] = {"enabled": True}
    store = CameraControlStore(client, cache_seconds=60)

    assert store.get("cam_kelas_a")["enabled"] is True

    def _fail():
        raise RuntimeError("kuota habis")

    store._coll = _fail
    assert store.get("cam_kelas_a")["enabled"] is True


def test_mode_on_admin_tersimpan_dan_mengalahkan_jadwal():
    client = _Client()
    store = CameraControlStore(client)

    state = store.set("cam_kelas_a", mode=MODE_ON, updated_by="admin@safety.ai.local")
    assert state["mode"] == MODE_ON
    assert state["enabled"] is True

    store.invalidate("cam_kelas_a")
    assert store.get("cam_kelas_a")["mode"] == MODE_ON


def test_normalisasi_string_dan_default():
    assert normalize_state(None)["enabled"] is True
    assert normalize_state(None)["mode"] == MODE_AUTO
    assert normalize_state({"enabled": "false"})["enabled"] is False
    assert normalize_state({"enabled": "false"})["mode"] == MODE_OFF
    assert normalize_state({"enabled": "true"})["enabled"] is True
    assert normalize_state({"mode": MODE_ON, "enabled": False})["mode"] == MODE_ON
