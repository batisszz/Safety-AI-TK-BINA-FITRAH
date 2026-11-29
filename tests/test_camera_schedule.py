"""Jadwal aktif kamera kelas: 06.00–13.00 WIB."""
from __future__ import annotations

from datetime import datetime

from safety_ai.service.schedule import ActiveHours


def test_jadwal_kelas_enam_pagi_sampai_satu_siang():
    jadwal = ActiveHours.from_raw({"start": "06:00", "end": "13:00", "timezone": "Asia/Jakarta"})

    assert jadwal is not None
    assert not jadwal.contains(datetime(2026, 11, 29, 5, 59))
    assert jadwal.contains(datetime(2026, 11, 29, 6, 0))
    assert jadwal.contains(datetime(2026, 11, 29, 12, 59, 59))
    assert not jadwal.contains(datetime(2026, 11, 29, 13, 0))
    assert not jadwal.contains(datetime(2026, 11, 29, 23, 0))


def test_tanpa_jadwal_berarti_aktif_terus():
    assert ActiveHours.from_raw(None) is None
    assert ActiveHours.from_raw({"enabled": False, "start": "06:00"}) is None


def test_format_pendek_dan_rentang_melintasi_malam():
    assert ActiveHours.from_raw("06:00-13:00") == ActiveHours(start="06:00", end="13:00")

    malam = ActiveHours(start="22:00", end="06:00")
    assert malam.contains(datetime(2026, 11, 29, 23, 0))
    assert malam.contains(datetime(2026, 11, 29, 3, 0))
    assert not malam.contains(datetime(2026, 11, 29, 12, 0))
