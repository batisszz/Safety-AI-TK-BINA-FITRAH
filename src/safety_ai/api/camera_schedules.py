"""Jadwal aktif per kamera yang tersimpan di Firestore dan di-cache di memory.

Alasan memakai Firestore (bukan file YAML): jadwal harus bisa diubah dari
dashboard dan tetap berlaku setelah restart/login ulang di Railway yang
filesystem-nya ephemeral.

Bentuk dokumen ``camera_schedules/{camera_id}``::

    {"enabled": true, "start": "07:30", "end": "15:00",
     "timezone": "Asia/Jakarta", "updated_at": ..., "updated_by": ...}

``enabled: false`` berarti kamera sengaja dijalankan 24 jam. Dokumen yang
tidak ada berarti memakai jadwal bawaan dari ``configs/default.yaml``.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Iterable, Optional

from ..auth.store import utcnow

logger = logging.getLogger("safety_ai.camera_schedules")

COLLECTION = "camera_schedules"
CACHE_SECONDS = 60
MAX_STALE_SECONDS = 600
DEFAULT_TIMEZONE = "Asia/Jakarta"
_TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


def valid_time(value: Any) -> bool:
    return isinstance(value, str) and bool(_TIME_RE.fullmatch(value.strip()))


def normalize_schedule(data: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Bentuk kanonik dokumen jadwal; ``None`` = pakai jadwal bawaan."""
    if not data:
        return None

    enabled = data.get("enabled", True)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in {"1", "true", "yes", "on"}
    else:
        enabled = bool(enabled)

    result = {
        "enabled": enabled,
        "start": None,
        "end": None,
        "timezone": str(data.get("timezone") or DEFAULT_TIMEZONE),
        "updated_at": data.get("updated_at"),
        "updated_by": data.get("updated_by"),
    }
    if not enabled:
        return result  # 24 jam tanpa jadwal

    start, end = str(data.get("start") or "").strip(), str(data.get("end") or "").strip()
    if not valid_time(start) or not valid_time(end) or start == end:
        return None
    result["start"], result["end"] = start, end
    return result


class CameraScheduleStore:
    def __init__(self, client: Any = None, *, collection: str = COLLECTION,
                 cache_seconds: int = CACHE_SECONDS):
        self._client = client
        self._collection = collection
        self._cache_seconds = max(0, int(cache_seconds))
        self._cache: dict[str, Optional[dict[str, Any]]] = {}
        self._cached_at: dict[str, float] = {}
        self._lock = threading.RLock()
        self._warned_at = 0.0

    def _coll(self):
        if self._client is None:
            from ..auth.firestore_store import get_auth_firestore_client

            self._client = get_auth_firestore_client()
        return self._client.collection(self._collection)

    def _put(self, camera_id: str, value: Optional[dict[str, Any]]) -> None:
        with self._lock:
            self._cache[camera_id] = value
            self._cached_at[camera_id] = time.monotonic()

    def _warn(self, message: str) -> None:
        now = time.monotonic()
        if now - self._warned_at >= 60:
            self._warned_at = now
            logger.warning(message)

    def get(self, camera_id: str) -> Optional[dict[str, Any]]:
        key = str(camera_id)
        with self._lock:
            if key in self._cache and time.monotonic() - self._cached_at.get(key, 0.0) <= self._cache_seconds:
                value = self._cache[key]
                return dict(value) if value else None

        try:
            snap = self._coll().document(key).get()
            value = normalize_schedule(snap.to_dict() if snap.exists else None)
        except Exception as exc:  # termasuk 429 / resource_exhausted
            with self._lock:
                cached = self._cache.get(key)
                age = time.monotonic() - self._cached_at.get(key, 0.0)
            if key in self._cache and age <= MAX_STALE_SECONDS:
                self._warn(f"[SCHEDULE] Firestore sementara error ({exc}); pakai cache {key}")
                return dict(cached) if cached else None
            self._warn(f"[SCHEDULE] Gagal membaca jadwal {key}: {exc}; pakai jadwal bawaan")
            return None

        self._put(key, value)
        return dict(value) if value else None

    def set(self, camera_id: str, start: Optional[str] = None,
            end: Optional[str] = None, *, enabled: bool = True,
            updated_by: str = "") -> dict[str, Any]:
        value = normalize_schedule({
            "enabled": enabled,
            "start": start,
            "end": end,
            "timezone": DEFAULT_TIMEZONE,
            "updated_at": utcnow(),
            "updated_by": updated_by or "",
        })
        if value is None:
            raise ValueError("Jam mulai dan jam selesai harus valid (HH:MM) dan berbeda")
        self._coll().document(str(camera_id)).set(value)
        self._put(str(camera_id), value)
        return dict(value)

    def delete(self, camera_id: str) -> None:
        """Hapus override supaya kamera kembali ke jadwal bawaan."""
        key = str(camera_id)
        self._coll().document(key).delete()
        self.invalidate(key)

    def invalidate(self, camera_id: str) -> None:
        with self._lock:
            self._cache.pop(str(camera_id), None)
            self._cached_at.pop(str(camera_id), None)

    def prime(self, camera_ids: Iterable[str]) -> None:
        for cid in camera_ids:
            try:
                self.get(cid)
            except Exception as exc:  # pragma: no cover - dicatat saja
                self._warn(f"[SCHEDULE] Gagal memuat jadwal awal {cid}: {exc}")


camera_schedules = CameraScheduleStore()
