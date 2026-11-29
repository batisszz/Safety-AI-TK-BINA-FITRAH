"""Regresi optimisasi: read Firestore dibatasi dan pipeline web tidak overload."""
from __future__ import annotations

from safety_ai.api.alerts import AlertStore
from safety_ai.auth.settings import AuthSettings
from safety_ai.firebase.backends import FirestoreBackend, normalize_alert
from safety_ai.firebase.settings import FirebaseSettings
from safety_ai.firebase.store import FirebaseAlertStore


class _CountingBackend:
    """Backend palsu yang menghitung baca remote."""

    def __init__(self) -> None:
        self.items = [
            normalize_alert({
                "event_id": f"ev-{i}",
                "camera_id": "cam_a",
                "alert_type": "fall_suspected",
                "level": 1,
                "timestamp": f"2026-11-29T10:00:{i:02d}+07:00",
            })
            for i in range(3)
        ]
        self.calls = 0

    def get_all(self, limit=50, **filters):
        self.calls += 1
        return list(self.items[:limit])

    def add(self, item): return True
    def upsert(self, item): return None

    def update_status(self, event_id, status, operator=None, note=None):
        return None

    def close(self): return None


def _event(event_id: str) -> dict:
    return normalize_alert({
        "event_id": event_id,
        "camera_id": "cam_a",
        "alert_type": "fall_suspected",
        "level": 1,
        "timestamp": "2026-11-29T10:00:00+07:00",
    })


def test_remote_alert_cache_menghindari_query_berulang():
    backend = _CountingBackend()
    store = FirebaseAlertStore(AlertStore(), backend, remote_cache_seconds=300)

    assert len(store.get_all(limit=10)) == 3
    assert len(store.get_all(limit=10)) == 3
    assert store.stats()["total"] >= 0
    assert backend.calls == 1  # tiga pemanggilan, satu query Firestore

    # Setelah TTL habis, baru boleh query lagi.
    store._remote_at = 0.0
    store.get_all(limit=10)
    assert backend.calls == 2


def test_stats_tidak_pernah_menyentuh_firestore():
    class _ExplodingBackend(_CountingBackend):
        def get_all(self, limit=50, **filters):
            raise AssertionError("stats() tidak boleh membaca Firestore")

    store = FirebaseAlertStore(AlertStore(), _ExplodingBackend())
    store.local.add(_event("ev-lokal"))
    assert store.stats()["total"] == 1


class _Snap:
    exists = True

    def __init__(self, data, doc_id):
        self._data = data
        self.id = doc_id

    def to_dict(self):
        return self._data


class _LimitedQuery:
    """Fake Firestore query yang mencatat limit dan memotong hasil."""

    def __init__(self, docs):
        self._docs = docs
        self.limit_value = None
        self.ordered_by = None

    def where(self, field, op, value):
        return self

    def order_by(self, field, direction=None):
        self.ordered_by = field
        return self

    def limit(self, n):
        self.limit_value = n
        return self

    def stream(self):
        docs = self._docs
        if self.limit_value is not None:
            docs = docs[: self.limit_value]
        return [_Snap(d, str(i)) for i, d in enumerate(docs)]


class _LimitedClient:
    def __init__(self, docs):
        self.query = _LimitedQuery(docs)

    def collection(self, name):
        return self.query


def test_firestore_get_all_mengirim_limit_ke_server(monkeypatch):
    # FirestoreBackend butuh firebase_admin saat init; fake modulnya.
    import types

    fake_firestore = types.SimpleNamespace(client=lambda app=None: None)
    fake_admin = types.SimpleNamespace(
        get_app=lambda: object(), firestore=fake_firestore,
        credentials=types.SimpleNamespace(), db=types.SimpleNamespace(),
    )
    monkeypatch.setitem(
        __import__("sys").modules, "firebase_admin", fake_admin
    )

    docs = [{"event_id": f"e{i}", "timestamp": "2026-11-29T10:00:00+07:00"} for i in range(20)]
    client = _LimitedClient(docs)
    backend = FirestoreBackend(FirebaseSettings(enabled=True), client=client)

    items = backend.get_all(limit=5)
    assert len(items) == 5
    assert client.query.limit_value == 5
    assert client.query.ordered_by == "created_at"


def test_default_ttl_ramah_kuota():
    settings = FirebaseSettings.from_env({})
    assert settings.alert_cache_seconds == 300
    assert AuthSettings.from_env({}).auth_firestore_cache_seconds == 300
