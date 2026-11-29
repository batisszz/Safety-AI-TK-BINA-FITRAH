"""Jadwal kamera tersimpan per camera_id dan langsung dipakai streamer."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

from safety_ai.api import streamer as streamer_mod
from safety_ai.api.camera_schedules import (
    CameraScheduleStore,
    normalize_schedule,
    valid_time,
)
from safety_ai.api.camera_controls import MODE_AUTO
from safety_ai.service.schedule import ActiveHours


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
        current = dict(self._docs.get(self._key) or {})
        current.update(value)
        self._docs[self._key] = current

    def delete(self):
        self._docs.pop(self._key, None)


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


def _streamer():
    s = object.__new__(streamer_mod.CameraStreamer)
    s.cam = SimpleNamespace(id="cam_kelas_a")
    s._base_active_hours = ActiveHours.from_raw({"start": "06:00", "end": "13:00"})
    s.active_hours = s._base_active_hours
    s._schedule_source = "bawaan"
    s._schedule_meta = {}
    s._mode = MODE_AUTO
    s._enabled = True
    s._control_meta = {}
    s._last_control_check = time.monotonic()
    s._lock = threading.Lock()
    s._latest_jpeg = None
    s._latest_raw = None
    s._latest_tracks = []
    s._frame_version = 0
    return s


def test_valid_time_hanya_hh_mm():
    assert valid_time("07:30")
    assert valid_time("23:59")
    assert not valid_time("7:30")
    assert not valid_time("24:00")
    assert not valid_time(None)


def test_normalize_schedule_bedakan_override_dan_reset():
    assert normalize_schedule(None) is None
    assert normalize_schedule({"enabled": "false"})["enabled"] is False
    assert normalize_schedule({"start": "07:30", "end": "15:00"})["start"] == "07:30"
    assert normalize_schedule({"start": "07:30", "end": "07:30"}) is None
    assert normalize_schedule({"start": "bogus", "end": "15:00"}) is None


def test_jadwal_tersimpan_dan_bisa_dihapus():
    client = _Client()
    store = CameraScheduleStore(client)

    assert store.get("cam_kelas_a") is None
    saved = store.set("cam_kelas_a", "07:30", "15:00", updated_by="admin@safety.ai.local")
    assert saved["start"] == "07:30"
    assert store.get("cam_kelas_a")["end"] == "15:00"
    assert store.get("cam_kelas_a")["updated_by"] == "admin@safety.ai.local"

    store.delete("cam_kelas_a")
    assert store.get("cam_kelas_a") is None


def test_cache_dipakai_saat_firestore_error():
    client = _Client()
    store = CameraScheduleStore(client, cache_seconds=60)
    store.set("cam_gerbang", "08:00", "16:00")
    store._coll = lambda: (_ for _ in ()).throw(RuntimeError("kuota habis"))

    assert store.get("cam_gerbang")["start"] == "08:00"


def test_streamer_memakai_jadwal_kustom_dan_info_lengkap():
    s = _streamer()
    s._apply_schedule({"enabled": True, "start": "07:30", "end": "15:00",
                       "timezone": "Asia/Jakarta", "updated_by": "admin@safety.ai.local"})

    info = s.control_info()
    assert info["schedule"] == "07:30–15:00 Asia/Jakarta"
    assert info["schedule_start"] == "07:30"
    assert info["schedule_end"] == "15:00"
    assert info["schedule_source"] == "kustom"
    assert info["schedule_updated_by"] == "admin@safety.ai.local"


def test_streamer_24_jam_then_reset_ke_jadwal_bawaan():
    s = _streamer()
    s._apply_schedule({"enabled": False})
    assert s.active_hours is None
    assert s.control_info()["schedule_source"] == "24 jam"
    assert s.control_info()["in_schedule"] is True

    s._apply_schedule(None)  # sama dengan reset_schedule() setelah delete Firestore
    assert s.active_hours == s._base_active_hours
    assert s.control_info()["schedule"] == "06:00–13:00 Asia/Jakarta"
