"""Jembatan antara ``AlertStore`` (cache lokal) dan penyimpanan Firebase.

``FirebaseAlertStore`` mempertahankan antarmuka ``AlertStore`` sehingga
``api/server.py``, streamer, dan website tidak perlu berubah. Penulisan ke
Firebase dilakukan di thread terpisah: jalur deteksi tidak menunggu jaringan,
dan kegagalan sementara dicoba ulang. Riwayat lokal (JSONL/outbox) tetap menjadi
cadangan bila Firebase tidak tersedia.
"""
from __future__ import annotations

import queue
import sys
import threading
import time
from typing import TYPE_CHECKING, Any, Optional, Union

from ..config import load_dotenv
from .backends import (AlertBackend, _utcnow, build_backend, compute_stats,
                       matches, sort_key, warn)
from .settings import FirebaseSettings

if TYPE_CHECKING:  # impor malas: api/__init__ mengimpor server yang mengimpor modul ini
    from ..api.alerts import AlertStore


class FirebaseWriter:
    """Antrean tulis + retry singkat untuk operasi Firebase."""

    _MAX_ATTEMPTS = 4
    _QUOTA_COOLDOWN = 300  # detik; hindari retry yang terus menghabiskan kuota

    def __init__(self, backend: AlertBackend):
        self.backend = backend
        self._queue: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._cooldown_until = 0.0
        self._warned_at = 0.0
        self._thread = threading.Thread(target=self._run, name="firebase-writer", daemon=True)
        self._thread.start()

    @staticmethod
    def _is_quota_error(exc: Exception) -> bool:
        text = f"{type(exc).__name__}: {exc}".lower()
        return (
            "429" in text
            or "quota exceeded" in text
            or "resource_exhausted" in text
            or "resource exhausted" in text
        )

    def _cooling_down(self) -> bool:
        return time.monotonic() < self._cooldown_until

    def _note_quota(self, exc: Exception) -> None:
        self._cooldown_until = time.monotonic() + self._QUOTA_COOLDOWN
        now = time.monotonic()
        if now - self._warned_at > self._QUOTA_COOLDOWN:
            warn(f"kuota Firebase habis; sinkronisasi dijeda {self._QUOTA_COOLDOWN}s: {exc}")
            self._warned_at = now

    def submit(self, op: str, payload: dict[str, Any]) -> None:
        # Event tetap tersimpan di AlertStore lokal (JSONL/outbox). Saat kuota
        # habis, jangan mengantre tulisan yang pasti gagal.
        if self._cooling_down():
            return
        self._queue.put((op, payload, 0))

    def _dispatch(self, op: str, payload: dict[str, Any]) -> None:
        if op == "add":
            self.backend.add(payload)
        elif op == "upsert":
            self.backend.upsert(payload)
        elif op == "status":
            updated = self.backend.update_status(
                payload["event_id"], payload["status"],
                payload.get("operator"), payload.get("note"),
            )
            # Event yang belum sempat terkirim saat status diubah: kirim versi lengkap.
            if updated is None and payload.get("camera_id"):
                self.backend.upsert(payload)
        else:
            warn(f"operasi antrean tidak dikenal: {op}")

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                op, payload, attempt = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                if self._cooling_down():
                    continue  # buang antrean lama, data ada di cache lokal
                self._dispatch(op, payload)
            except Exception as exc:
                if self._is_quota_error(exc):
                    self._note_quota(exc)
                elif attempt + 1 < self._MAX_ATTEMPTS:
                    time.sleep(min(2 ** attempt, 4))
                    self._queue.put((op, payload, attempt + 1))
                else:
                    warn(f"gagal menyinkronkan {op} untuk {payload.get('event_id')}: {exc}")
            finally:
                self._queue.task_done()

    def flush(self, timeout: float = 5.0) -> bool:
        end = time.monotonic() + timeout
        while self._queue.unfinished_tasks and time.monotonic() < end:
            time.sleep(0.02)
        return self._queue.unfinished_tasks == 0

    def close(self) -> None:
        if not self.flush(3.0):
            warn("antrean Firebase belum kosong saat shutdown")
        self._stop.set()
        self._thread.join(timeout=1.0)


class FirebaseAlertStore:
    """Cache lokal + sinkronisasi Firebase dengan antarmuka ``AlertStore``."""

    def __init__(self, local: AlertStore, backend: AlertBackend,
                 *, history_limit: int = 1000):
        self.local = local
        self.backend = backend
        self.history_limit = history_limit
        self.writer = FirebaseWriter(backend)

    def _merged(self, limit: int) -> list[dict[str, Any]]:
        try:
            remote = self.backend.get_all(limit=limit)
        except Exception as exc:
            warn(f"gagal membaca safety_alerts dari Firebase: {exc}")
            remote = []
        local = self.local.get_all(limit=limit)
        merged = {item["event_id"]: item for item in local}
        merged.update({item["event_id"]: item for item in remote})  # Firebase = sumber kebenaran
        return sorted(merged.values(), key=sort_key, reverse=True)[:limit]

    def add(self, event: dict[str, Any]) -> dict[str, Any]:
        item = self.local.add(event)
        self.writer.submit("add", item)
        return item

    def get_all(self, camera_id: Optional[str] = None, alert_type: Optional[str] = None,
                level: Optional[int] = None, status: Optional[str] = None,
                limit: int = 50) -> list[dict[str, Any]]:
        fetch = max(self.history_limit, limit * 4)
        items = self._merged(fetch)
        items = [it for it in items if matches(it, camera_id, alert_type, level, status)]
        return items[:limit]

    def get_by_id(self, event_id: str) -> Optional[dict[str, Any]]:
        try:
            remote = self.backend.get_by_id(event_id)
        except Exception as exc:
            warn(f"gagal membaca alert {event_id}: {exc}")
            remote = None
        return remote or self.local.get_by_id(event_id)

    def update_status(self, event_id: str, status: str, operator: Optional[str] = None,
                      note: Optional[str] = None) -> Optional[dict[str, Any]]:
        local_updated = self.local.update_status(event_id, status, operator, note)
        if local_updated is not None:
            payload = dict(local_updated)  # cache lokal sudah diperbarui AlertStore
        else:
            # Mungkin alert dibuat proses lain dan belum ada di cache lokal.
            try:
                remote = self.backend.get_by_id(event_id)
            except Exception:
                remote = None
            if remote is None:
                return None
            payload = dict(remote)
            payload["status"] = status
            payload["verified_by"] = operator or "Guru/Operator"
            payload["verified_at"] = _utcnow()
            if note:
                payload["verification_note"] = note
            self.local.add(payload)
        self.writer.submit("status", payload)
        return payload

    def stats(self) -> dict[str, Any]:
        return compute_stats(self._merged(500))

    def flush(self, timeout: float = 5.0) -> bool:
        return self.writer.flush(timeout)

    def close(self) -> None:
        self.writer.close()
        try:
            self.backend.close()
        except Exception:
            pass


AlertStoreLike = Union["AlertStore", "FirebaseAlertStore"]


def build_alert_store(local: Optional["AlertStore"] = None) -> AlertStoreLike:
    """Pilih penyimpanan: Firebase bila dikonfigurasi, jika tidak cache lokal saja.

    Kegagalan inisialisasi tidak pernah menjatuhkan server AI — event tetap
    tercatat di JSONL/outbox dan bisa di-backfill kemudian.
    """
    from ..api.alerts import AlertStore

    local = local if local is not None else AlertStore()
    load_dotenv()
    try:
        settings = FirebaseSettings.from_env()
        if not settings.enabled:
            return local
        backend = build_backend(settings)
        if backend is None:
            return local
        return FirebaseAlertStore(local, backend)
    except Exception as exc:
        print(f"[FIREBASE] tidak aktif ({exc}); memakai AlertStore in-memory",
              file=sys.stderr, flush=True)
        return local
