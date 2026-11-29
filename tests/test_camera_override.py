"""Override manual admin di luar jadwal + alasan kamera mati."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from safety_ai.api import streamer as streamer_mod
from safety_ai.api.camera_controls import MODE_AUTO, MODE_OFF, MODE_ON, resolve_mode
from safety_ai.service.schedule import ActiveHours


def _streamer(active_schedule: bool = False):
    s = object.__new__(streamer_mod.CameraStreamer)
    s.cam = SimpleNamespace(id="cam_kelas_a")
    s.active_hours = SimpleNamespace(
        start="06:00",
        end="13:00",
        label=lambda: "06:00–13:00 Asia/Jakarta",
        contains=lambda: active_schedule,
    )
    s._mode = MODE_AUTO
    s._enabled = True
    s._control_meta = {}
    s._lock = threading.Lock()
    s._latest_jpeg = b"jpeg-lama"
    s._latest_raw = None
    s._latest_tracks = []
    s._frame_version = 3
    s._last_control_check = time.monotonic()
    return s


def test_resolve_mode_admin_saja_boleh_override_on():
    assert resolve_mode(enabled=True, role="guru") == MODE_AUTO
    assert resolve_mode(enabled=False, role="guru") == MODE_OFF
    assert resolve_mode(mode=MODE_ON, role="admin") == MODE_ON

    with pytest.raises(PermissionError):
        resolve_mode(mode=MODE_ON, role="guru")
    with pytest.raises(ValueError):
        resolve_mode(mode="bogus", role="admin")
    with pytest.raises(ValueError):
        resolve_mode()


def test_mode_on_mengalahkan_jadwal_tanpa_mengubah_jadwal():
    s = _streamer(active_schedule=False)

    assert s.in_schedule() is False
    assert s.disabled_reason() == "jadwal"
    assert not s.is_active()

    s._mode = MODE_ON
    assert s.in_schedule() is False  # jadwal tetap apa adanya
    assert s.disabled_reason() == ""
    assert s.is_active()


def test_mode_off_selalu_mutlak():
    s = _streamer(active_schedule=True)

    s._mode = MODE_OFF
    assert s.disabled_reason() == "manual"
    assert not s.is_active()


def test_matikan_lewat_set_mode_menghapus_frame(monkeypatch):
    class FakeControls:
        def set(self, camera_id, enabled=None, updated_by="", *, mode=None):
            return {
                "mode": mode,
                "enabled": mode != MODE_OFF,
                "updated_at": "2026-11-29T10:00:00+00:00",
                "updated_by": updated_by,
            }

    monkeypatch.setattr(streamer_mod, "camera_controls", FakeControls())
    s = _streamer(active_schedule=True)
    assert s._latest_jpeg == b"jpeg-lama"

    state = s.set_mode(MODE_OFF, "guru@sekolah.id")

    assert state["mode"] == MODE_OFF
    assert s._latest_jpeg is None
    assert s._frame_version == 4
    assert s.control_info()["reason"] == "manual"


def test_jadwal_asli_tetap_enam_sampai_tiga_belas():
    jadwal = ActiveHours.from_raw({"start": "06:00", "end": "13:00"})
    assert jadwal is not None
    assert jadwal.label() == "06:00–13:00 Asia/Jakarta"
