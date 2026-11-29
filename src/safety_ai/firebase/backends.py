"""Adapter penyimpanan ``safety_alerts`` ke Firebase.

Firestore dipakai sebagai penyimpanan utama (kueri per kamera/status/level).
Realtime Database opsional dipakai sebagai cermin atau sebagai satu-satunya
backend lewat ``FIREBASE_BACKEND=both|realtime``.

``firebase-admin`` diimpor secara malas: mode ``--dry-run`` dan instalasi tanpa
Firebase tetap bisa memakai modul ini.
"""
from __future__ import annotations

import json
import sys
import threading
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Optional, Protocol

from .settings import FirebaseSettings

_BATCH_SIZE = 400  # di bawah batas 500 operasi per WriteBatch Firestore
_RTDB_BATCH = 400


def warn(message: str) -> None:
    print(f"[FIREBASE] {message}", file=sys.stderr, flush=True)


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_ts(value: Any) -> float:
    if not value:
        return 0.0
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (TypeError, ValueError):
        return 0.0


def sort_key(item: Mapping[str, Any]) -> float:
    """Waktu events untuk pengurutan terbaru-dulu (timestamp atau created_at)."""
    return _parse_ts(item.get("timestamp") or item.get("created_at"))


def matches(item: Mapping[str, Any], camera_id: Optional[str] = None,
            alert_type: Optional[str] = None, level: Optional[int] = None,
            status: Optional[str] = None) -> bool:
    """Filter yang sama dengan ``AlertStore.get_all``."""
    if camera_id and item.get("camera_id") != camera_id:
        return False
    if alert_type and item.get("alert_type") != alert_type:
        return False
    if level is not None and item.get("level") != level:
        return False
    if status and item.get("status") != status:
        return False
    return True


def compute_stats(items: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    rows = list(items)
    return {
        "total": len(rows),
        "unresolved": sum(1 for x in rows if x.get("status") == "Unresolved"),
        "fall_alerts": sum(1 for x in rows if "fall" in str(x.get("alert_type", ""))),
        "zone_alerts": sum(1 for x in rows if "zone" in str(x.get("alert_type", ""))),
    }


def normalize_alert(event: Mapping[str, Any], status: str = "Unresolved") -> dict[str, Any]:
    """Ubah event JSON menjadi dokumen ``safety_alerts``.

    ``event_id`` dipakai sebagai ID dokumen sehingga pengiriman ulang tidak
    membuat duplikat. Field asli event tidak diubah (kontrak INTEGRATION.md).
    """
    item = dict(event)
    item["event_id"] = str(item.get("event_id") or "")
    item.setdefault("status", status)
    item.setdefault("created_at", item.get("timestamp") or _utcnow())
    item.setdefault("verified_by", None)
    item.setdefault("verified_at", None)
    item.setdefault("verification_note", None)
    return item


class AlertBackend(Protocol):
    """Antarmuka minimal yang dipakai ``FirebaseAlertStore``."""

    def add(self, item: dict[str, Any]) -> bool: ...
    def add_many(self, items: list[dict[str, Any]]) -> int: ...
    def upsert(self, item: dict[str, Any]) -> None: ...
    def get_all(self, limit: int = 50, **filters: Any) -> list[dict[str, Any]]: ...
    def get_by_id(self, event_id: str) -> Optional[dict[str, Any]]: ...
    def update_status(self, event_id: str, status: str, operator: Optional[str] = None,
                      note: Optional[str] = None) -> Optional[dict[str, Any]]: ...
    def close(self) -> None: ...


def _admin_modules():
    try:
        import firebase_admin
        from firebase_admin import credentials, db, firestore
    except ImportError as exc:
        raise RuntimeError(
            "firebase-admin belum terpasang. Jalankan: pip install firebase-admin"
        ) from exc
    return firebase_admin, credentials, db, firestore


def _get_app(settings: FirebaseSettings):
    firebase_admin, credentials, _, _ = _admin_modules()
    try:
        return firebase_admin.get_app()
    except ValueError:
        pass

    if settings.credential_json:
        cred = credentials.Certificate(json.loads(settings.credential_json))
    elif settings.credential_path:
        cred = credentials.Certificate(settings.credential_path)
    else:
        cred = credentials.ApplicationDefault()

    options: dict[str, str] = {}
    if settings.project_id:
        options["projectId"] = settings.project_id
    if settings.database_url:
        options["databaseURL"] = settings.database_url
    return firebase_admin.initialize_app(cred, options or None)


def _key(event_id: Any) -> str:
    """Kunci dokumen RTDB tidak boleh memuat karakter ``. # $ [ ] /``."""
    key = str(event_id)
    for bad in (".", "#", "$", "[", "]", "/"):
        key = key.replace(bad, "_")
    return key


def _clean_rtdb(value: Any) -> Any:
    """RTDB menghapus key bernilai None, jadi buang field null secara rekursif."""
    if isinstance(value, dict):
        return {str(k): _clean_rtdb(v) for k, v in value.items() if v is not None}
    if isinstance(value, (list, tuple)):
        return [_clean_rtdb(v) for v in value if v is not None]
    return value


class FirestoreBackend:
    """Penyimpanan utama: satu dokumen per ``event_id`` di koleksi safety_alerts."""

    def __init__(self, settings: FirebaseSettings, client: Any = None):
        self.settings = settings
        _, _, _, firestore = _admin_modules()
        app = _get_app(settings) if client is None else None
        self._client = client if client is not None else firestore.client(app=app)
        self._coll = self._client.collection(settings.collection)

    def add(self, item: dict[str, Any]) -> bool:
        ref = self._coll.document(_key(item["event_id"]))
        # create() menolak duplikat tanpa read dulu — menghemat 1 read per alert.
        if hasattr(ref, "create"):
            try:
                ref.create(dict(item))
                return True
            except Exception as exc:
                if "already_exists" in type(exc).__name__.lower() or "already exists" in str(exc).lower():
                    return False
                raise
        # Backend/fake tanpa create(): jalur lama.
        if ref.get().exists:
            return False
        ref.set(dict(item))
        return True

    def add_many(self, items: list[dict[str, Any]]) -> int:
        if not items:
            return 0
        unique: dict[str, dict[str, Any]] = {}
        for item in items:
            unique.setdefault(_key(item["event_id"]), item)
        written = 0
        keys = list(unique)
        for start in range(0, len(keys), _BATCH_SIZE):
            chunk = keys[start:start + _BATCH_SIZE]
            existing = {
                snap.id for snap in self._client.get_all([self._coll.document(k) for k in chunk])
                if snap.exists
            }
            batch = self._client.batch()
            chunk_written = 0
            for key in chunk:
                if key in existing:
                    continue
                batch.set(self._coll.document(key), dict(unique[key]))
                chunk_written += 1
            if chunk_written:
                batch.commit()
                written += chunk_written
        return written

    def upsert(self, item: dict[str, Any]) -> None:
        self._coll.document(_key(item["event_id"])).set(dict(item), merge=True)

    def get_all(self, limit: int = 50, **filters: Any) -> list[dict[str, Any]]:
        query = self._coll
        applied_filters = 0
        for name in ("camera_id", "alert_type", "status"):
            if filters.get(name):
                query = query.where(name, "==", filters[name])
                applied_filters += 1
        if filters.get("level") is not None:
            query = query.where("level", "==", int(filters["level"]))
            applied_filters += 1

        # Batasi read di sisi server. Tanpa ini Firestore meng-stream SELURUH
        # koleksi lalu baru dipotong di Python — itu sumber ~53k read/hari.
        # Query tanpa filter cukup index single-field (dibuat otomatis), jadi
        # tidak perlu composite index. Query berfilter sengaja tanpa order_by
        # agar tidak butuh index tambahan; batas tetap diterapkan.
        n = max(1, int(limit))
        if applied_filters == 0 and hasattr(query, "order_by"):
            try:
                from google.cloud.firestore_v1 import Query as _Query

                query = query.order_by(
                    "created_at", direction=_Query.DESCENDING
                ).limit(n)
            except Exception:  # pragma: no cover - klien/backend alternatif
                pass
        elif hasattr(query, "limit"):
            query = query.limit(n * 4)

        items = [doc.to_dict() or {} for doc in query.stream()]
        items.sort(key=sort_key, reverse=True)
        return items[:n]

    def get_by_id(self, event_id: str) -> Optional[dict[str, Any]]:
        snap = self._coll.document(_key(event_id)).get()
        return snap.to_dict() if snap.exists else None

    def update_status(self, event_id: str, status: str, operator: Optional[str] = None,
                      note: Optional[str] = None) -> Optional[dict[str, Any]]:
        ref = self._coll.document(_key(event_id))
        snap = ref.get()
        if not snap.exists:
            return None
        patch = {
            "status": status,
            "verified_by": operator or "Guru/Operator",
            "verified_at": _utcnow(),
        }
        if note:
            patch["verification_note"] = note
        ref.update(patch)  # update() hanya mengubah field yang disebutkan
        return {**(snap.to_dict() or {}), **patch}

    def close(self) -> None:
        pass  # aplikasi Firebase bersifat global dan dipakai bersama


class RealtimeDatabaseBackend:
    """Backend alternatif/cermin: ``/<rtdb_path>/<event_id>``."""

    def __init__(self, settings: FirebaseSettings, reference: Any = None):
        self.settings = settings
        if reference is None:
            _, _, db, _ = _admin_modules()
            if not settings.database_url:
                raise ValueError("FIREBASE_DATABASE_URL diperlukan untuk Realtime Database")
            reference = db.reference(settings.rtdb_path)
        self._ref = reference
        self._lock = threading.Lock()

    def add(self, item: dict[str, Any]) -> bool:
        with self._lock:
            if self._ref.child(_key(item["event_id"])).get() is not None:
                return False
            self._ref.child(_key(item["event_id"])).set(_clean_rtdb(item))
            return True

    def add_many(self, items: list[dict[str, Any]]) -> int:
        if not items:
            return 0
        unique: dict[str, dict[str, Any]] = {}
        for item in items:
            unique.setdefault(_key(item["event_id"]), item)
        with self._lock:
            current = self._ref.get() or {}
            missing = {k: _clean_rtdb(v) for k, v in unique.items() if k not in current}
            keys = list(missing)
            for start in range(0, len(keys), _RTDB_BATCH):
                chunk = keys[start:start + _RTDB_BATCH]
                self._ref.update({k: missing[k] for k in chunk})
            return len(keys)

    def upsert(self, item: dict[str, Any]) -> None:
        with self._lock:
            self._ref.child(_key(item["event_id"])).update(_clean_rtdb(item))

    def get_all(self, limit: int = 50, **filters: Any) -> list[dict[str, Any]]:
        data = self._ref.get() or {}
        items = [v for v in data.values() if isinstance(v, dict)]
        items = [it for it in items if matches(it, **filters)]
        items.sort(key=sort_key, reverse=True)
        return items[:limit]

    def get_by_id(self, event_id: str) -> Optional[dict[str, Any]]:
        data = self._ref.child(_key(event_id)).get()
        return data if isinstance(data, dict) else None

    def update_status(self, event_id: str, status: str, operator: Optional[str] = None,
                      note: Optional[str] = None) -> Optional[dict[str, Any]]:
        with self._lock:
            child = self._ref.child(_key(event_id))
            data = child.get()
            if not isinstance(data, dict):
                return None
            patch = {
                "status": status,
                "verified_by": operator or "Guru/Operator",
                "verified_at": _utcnow(),
            }
            if note:
                patch["verification_note"] = note
            child.update(_clean_rtdb(patch))
            data.update(patch)
            return data

    def close(self) -> None:
        pass


class CompositeBackend:
    """Tulis ke semua backend; baca dari backend utama (Firestore)."""

    def __init__(self, primary: AlertBackend, mirror: AlertBackend):
        self.primary = primary
        self.mirror = mirror

    def _mirror(self, label: str, fn) -> None:
        try:
            fn()
        except Exception as exc:  # cermin gagal tidak boleh menggagalkan jalur utama
            warn(f"gagal menulis ke backend cermin ({label}): {exc}")

    def add(self, item: dict[str, Any]) -> bool:
        result = self.primary.add(item)
        self._mirror("add", lambda: self.mirror.add(item))
        return result

    def add_many(self, items: list[dict[str, Any]]) -> int:
        result = self.primary.add_many(items)
        self._mirror("add_many", lambda: self.mirror.add_many(items))
        return result

    def upsert(self, item: dict[str, Any]) -> None:
        self.primary.upsert(item)
        self._mirror("upsert", lambda: self.mirror.upsert(item))

    def get_all(self, limit: int = 50, **filters: Any) -> list[dict[str, Any]]:
        return self.primary.get_all(limit=limit, **filters)

    def get_by_id(self, event_id: str) -> Optional[dict[str, Any]]:
        return self.primary.get_by_id(event_id)

    def update_status(self, event_id: str, status: str, operator: Optional[str] = None,
                      note: Optional[str] = None) -> Optional[dict[str, Any]]:
        result = self.primary.update_status(event_id, status, operator, note)
        self._mirror("update_status",
                     lambda: self.mirror.update_status(event_id, status, operator, note))
        return result

    def close(self) -> None:
        for backend in (self.primary, self.mirror):
            try:
                backend.close()
            except Exception:
                pass


def build_backend(settings: FirebaseSettings) -> Optional[AlertBackend]:
    """Buat backend sesuai konfigurasi. ``None`` = Firebase tidak dipakai."""
    backends: list[AlertBackend] = []
    if settings.use_firestore:
        backends.append(FirestoreBackend(settings))
    if settings.use_realtime:
        if settings.database_url:
            backends.append(RealtimeDatabaseBackend(settings))
        else:
            warn("FIREBASE_BACKEND menyertakan realtime tetapi FIREBASE_DATABASE_URL kosong; dilewati")
    if not backends:
        return None
    if len(backends) == 1:
        return backends[0]
    return CompositeBackend(backends[0], backends[1])
