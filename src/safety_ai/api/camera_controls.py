"""Status ON/OFF kamera yang tersimpan di Firestore dan di-cache di memory.

Alasan memakai Firestore (bukan file lokal): Railway memakai filesystem
ephemeral, dan pengaturan harus tetap mati saat user lain login ulang.

Aturan:
- ``mode="auto"`` (default): ikuti jadwal kamera.
- ``mode="off"``: mati manual, **mutlak**, mengalahkan jadwal dan override ON.
- ``mode="on"``: nyala manual, mengalahkan jadwal. Hanya admin yang boleh
  memilih mode ini, misalnya untuk memantau kelas di luar 06.00–13.00 WIB.
  Jadwal otomatis tetap berjalan untuk semua kamera yang tidak di-override.
- Field ``enabled`` dipertahankan untuk klien lama: false = ``off``,
  true = ``auto``. Klien baru sebaiknya mengirim ``mode`` eksplisit.
- Cache memory mencegah `/api/cameras` yang di-poll tiap 2 detik membaca
  Firestore terus-menerus. Saat 429/kuota habis, cache lama dipakai maksimal
  10 menit sebelum jatuh ke nilai default (auto) sambil mencatat peringatan.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Iterable, Optional

from ..auth.store import utcnow

logger = logging.getLogger("safety_ai.camera_controls")

COLLECTION = "camera_controls"
CACHE_SECONDS = 60
MAX_STALE_SECONDS = 600
DEFAULT_ENABLED = True

MODE_AUTO = "auto"
MODE_OFF = "off"
MODE_ON = "on"
VALID_MODES = frozenset({MODE_AUTO, MODE_OFF, MODE_ON})

_TRUE = {"1", "true", "yes", "on"}


def normalize_mode(raw: Any, enabled: Optional[bool] = None) -> str:
    """Ubah nilai lama/baru menjadi salah satu ``VALID_MODES``."""
    if raw is not None:
        value = str(raw).strip().lower()
        if value in VALID_MODES:
            return value
    return MODE_OFF if enabled is False else MODE_AUTO


def resolve_mode(mode: Any = None, enabled: Any = None, *, role: str = "") -> str:
    """Tentukan mode dari request API; ON dikhususkan untuk admin.

    Raises:
        ValueError: mode tidak dikenal atau tidak ada mode/enabled yang dikirim.
        PermissionError: akun non-admin mencoba override ON.
    """
    if mode is not None:
        value = str(mode).strip().lower()
        if value not in VALID_MODES:
            raise ValueError(f"Mode kamera tidak dikenal: {mode}")
        if value == MODE_ON and str(role).strip().lower() != "admin":
            raise PermissionError("Hanya admin yang dapat menyalakan kamera di luar jadwal")
        return value
    if enabled is None:
        raise ValueError("Kirim 'mode' atau 'enabled'")
    # Kompatibilitas klien lama: enabled=true mengembalikan ke jadwal otomatis.
    return MODE_OFF if not bool(enabled) else MODE_AUTO


def normalize_state(data: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Bentuk kanonik dokumen kontrol kamera."""
    data = data or {}
    raw = data.get("enabled", DEFAULT_ENABLED)
    if isinstance(raw, str):
        enabled = raw.strip().lower() in _TRUE
    else:
        enabled = bool(raw)
    mode = normalize_mode(data.get("mode"), enabled)
    return {
        "mode": mode,
        # mirror untuk klien lama; mode "on" tetap dianggap enabled.
        "enabled": mode != MODE_OFF,
        "updated_at": data.get("updated_at"),
        "updated_by": data.get("updated_by"),
    }


class CameraControlStore:
    def __init__(self, client: Any = None, *, collection: str = COLLECTION,
                 cache_seconds: int = CACHE_SECONDS):
        self._client = client
        self._collection = collection
        self._cache_seconds = max(0, int(cache_seconds))
        self._cache: dict[str, dict[str, Any]] = {}
        self._cached_at: dict[str, float] = {}
        self._lock = threading.RLock()
        self._warned_at = 0.0

    def _coll(self):
        if self._client is None:
            # Klien/firebase_admin app dibuat sekali oleh helper auth yang sama.
            from ..auth.firestore_store import get_auth_firestore_client

            self._client = get_auth_firestore_client()
        return self._client.collection(self._collection)

    def _put(self, camera_id: str, value: dict[str, Any]) -> None:
        with self._lock:
            self._cache[camera_id] = value
            self._cached_at[camera_id] = time.monotonic()

    def _warn(self, message: str) -> None:
        now = time.monotonic()
        if now - self._warned_at >= 60:
            self._warned_at = now
            logger.warning(message)

    def get(self, camera_id: str) -> dict[str, Any]:
        key = str(camera_id)
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None and time.monotonic() - self._cached_at.get(key, 0.0) <= self._cache_seconds:
                return dict(cached)

        try:
            snap = self._coll().document(key).get()
            value = normalize_state(snap.to_dict() if snap.exists else None)
        except Exception as exc:  # termasuk 429 / resource_exhausted
            with self._lock:
                cached = self._cache.get(key)
                age = time.monotonic() - self._cached_at.get(key, 0.0)
            if cached is not None and age <= MAX_STALE_SECONDS:
                self._warn(f"[CAMERA] Firestore sementara error ({exc}); pakai status cache {key}")
                return dict(cached)
            self._warn(f"[CAMERA] Gagal membaca status {key}: {exc}; memakai default aktif")
            return normalize_state(None)

        self._put(key, value)
        return dict(value)

    def get_many(self, camera_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        return {str(cid): self.get(cid) for cid in camera_ids}

    def prime(self, camera_ids: Iterable[str]) -> None:
        """Isi cache saat startup supaya request pertama tidak menunggu Firestore."""
        for cid in camera_ids:
            try:
                self.get(cid)
            except Exception as exc:  # pragma: no cover - dicatat saja
                self._warn(f"[CAMERA] Gagal memuat status awal {cid}: {exc}")

    def set(self, camera_id: str, enabled: Optional[bool] = None, updated_by: str = "",
            *, mode: Optional[str] = None) -> dict[str, Any]:
        key = str(camera_id)
        resolved = normalize_mode(mode, enabled)
        value = {
            "mode": resolved,
            "enabled": resolved != MODE_OFF,  # mirror untuk klien lama
            "updated_at": utcnow(),
            "updated_by": updated_by or "",
        }
        # set(merge=True) tidak perlu read dulu -> hemat 1 read Firestore.
        self._coll().document(key).set(value, merge=True)
        self._put(key, value)
        return dict(value)

    def invalidate(self, camera_id: str) -> None:
        with self._lock:
            self._cache.pop(str(camera_id), None)
            self._cached_at.pop(str(camera_id), None)


# Satu instance dipakai server dan streamer supaya perubahan toggle langsung
# terlihat di proses yang sama tanpa menunggu TTL.
camera_controls = CameraControlStore()
