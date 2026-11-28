"""Unit test untuk lapisan Firebase: konfigurasi, backfill, dan sinkronisasi store."""
from __future__ import annotations

import json

import pytest

from safety_ai.api.alerts import AlertStore
from safety_ai.firebase.backends import (FirestoreBackend, RealtimeDatabaseBackend,
                                          matches, normalize_alert, sort_key,
                                          _clean_rtdb)
from safety_ai.firebase.settings import FirebaseSettings
from safety_ai.firebase.store import FirebaseAlertStore, build_alert_store
from tools.migrate_alerts import collect_alerts


class FakeBackend:
    """Backend palsu untuk menguji antarmuka tanpa firebase-admin/jaringan."""

    def __init__(self):
        self.added: list[dict] = []
        self.upserted: list[dict] = []
        self.statuses: list[tuple] = []
        self.closed = False

    def _all(self):
        merged = {item["event_id"]: item for item in self.added}
        for item in self.upserted:
            merged[item["event_id"]] = item
        return list(merged.values())

    def add(self, item):
        if any(x["event_id"] == item["event_id"] for x in self.added):
            return False
        self.added.append(dict(item))
        return True

    def add_many(self, items):
        return sum(1 for item in items if self.add(item))

    def upsert(self, item):
        self.upserted.append(dict(item))

    def get_all(self, limit=50, **filters):
        items = [it for it in self._all() if matches(it, **filters)]
        return sorted(items, key=sort_key, reverse=True)[:limit]

    def get_by_id(self, event_id):
        return next((dict(it) for it in self._all() if it["event_id"] == event_id), None)

    def update_status(self, event_id, status, operator=None, note=None):
        self.statuses.append((event_id, status, operator, note))
        for item in self.added:
            if item["event_id"] == event_id:
                item["status"] = status
                item["verified_by"] = operator or "Guru/Operator"
                return dict(item)
        return None

    def close(self):
        self.closed = True


def test_settings_from_env():
    plain = FirebaseSettings.from_env({})
    assert plain.enabled is False
    assert plain.backend == "firestore"
    assert plain.collection == "safety_alerts"

    configured = FirebaseSettings.from_env({
        "FIREBASE_ENABLED": "true",
        "FIREBASE_BACKEND": "both",
        "FIREBASE_COLLECTION": "safety_alerts_uat",
        "FIREBASE_DATABASE_URL": "https://demo.firebaseio.com",
        "GOOGLE_APPLICATION_CREDENTIALS": "service-account.json",
    })
    assert configured.enabled
    assert configured.use_firestore and configured.use_realtime
    assert configured.collection == "safety_alerts_uat"
    assert configured.database_url == "https://demo.firebaseio.com"

    disabled = FirebaseSettings.from_env({
        "FIREBASE_ENABLED": "false",
        "FIREBASE_SERVICE_ACCOUNT_JSON": '{"type":"service_account"}',
    })
    assert disabled.enabled is False


def test_normalize_alert_sets_safety_alert_fields():
    doc = normalize_alert({"event_id": "abc", "camera_id": "cam_kelas_a",
                           "alert_type": "fall_confirmed", "level": 2,
                           "timestamp": "2026-11-20T10:00:00+07:00"})
    assert doc["event_id"] == "abc"
    assert doc["status"] == "Unresolved"
    assert doc["created_at"] == "2026-11-20T10:00:00+07:00"
    assert doc["verified_by"] is None
    assert _clean_rtdb({"a": None, "meta": {"b": None, "c": 1}}) == {"meta": {"c": 1}}


def test_collect_alerts_filters_dedupes_and_defaults(tmp_path):
    path = tmp_path / "events_cam.jsonl"
    rows = [
        {"event_id": "a", "camera_id": "cam_kelas_a", "alert_type": "fall_suspected", "level": 1,
         "timestamp": "2026-11-20T10:00:00+07:00"},
        {"event_id": "b", "camera_id": "cam_kelas_a", "alert_type": "fall_confirmed", "level": 2,
         "timestamp": "2026-11-20T10:01:00+07:00"},
        {"event_id": "c", "camera_id": "cam_gerbang", "alert_type": "zone_warning", "level": 0,
         "timestamp": "2026-11-20T10:02:00+07:00"},
        {"event_id": "d", "camera_id": "cam_gerbang", "alert_type": "system_health", "level": 1,
         "timestamp": "2026-11-20T10:03:00+07:00"},
        {"event_id": "a", "camera_id": "cam_kelas_a", "alert_type": "fall_suspected", "level": 1,
         "timestamp": "2026-11-20T10:00:00+07:00"},
    ]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    items, counts = collect_alerts([str(tmp_path / "*.jsonl")])
    assert counts["scanned"] == 5
    assert counts["skipped_level"] == 1
    assert counts["skipped_health"] == 1
    assert counts["duplicates"] == 1
    assert [item["event_id"] for item in items] == ["b", "a"]
    assert all(item["status"] == "Unresolved" for item in items)
    assert all(item["migration_source"].endswith("events_cam.jsonl") for item in items)

    with_health, _ = collect_alerts([str(tmp_path / "*.jsonl")], include_system_health=True)
    assert len(with_health) == 3


def test_firebase_store_add_update_and_read():
    backend = FakeBackend()
    store = FirebaseAlertStore(AlertStore(), backend)

    saved = store.add({"event_id": "ev-1", "camera_id": "cam_kelas_a",
                       "alert_type": "fall_suspected", "level": 1,
                       "timestamp": "2026-11-20T10:00:00+07:00"})
    assert saved["status"] == "Unresolved"
    assert store.flush(2)
    assert len(backend.added) == 1

    updated = store.update_status("ev-1", "Acknowledged", operator="Bu Guru", note="Ditolong")
    assert updated["status"] == "Acknowledged"
    assert store.flush(2)
    assert backend.statuses[0][1] == "Acknowledged"

    assert [it["event_id"] for it in store.get_all(status="Acknowledged")] == ["ev-1"]
    assert store.get_all(camera_id="cam_gerbang") == []
    assert store.stats()["unresolved"] == 0
    store.close()
    assert backend.closed


def test_build_alert_store_uses_local_when_disabled(monkeypatch):
    monkeypatch.setenv("FIREBASE_ENABLED", "false")
    store = build_alert_store()
    assert isinstance(store, AlertStore)
    assert not isinstance(store, FirebaseAlertStore)


class _Snap:
    def __init__(self, data, key):
        self._data = data
        self.id = key

    @property
    def exists(self):
        return self._data is not None

    def to_dict(self):
        return dict(self._data) if self._data is not None else None


class _Doc:
    def __init__(self, store, key):
        self._store = store
        self._key = key

    def get(self, transaction=None):
        return _Snap(self._store.get(self._key), self._key)

    def set(self, data, merge=False):
        old = self._store.get(self._key, {}) if merge else {}
        self._store[self._key] = {**old, **data}

    def update(self, patch):
        self._store[self._key].update(patch)


class _Query:
    def __init__(self, store, filters=None):
        self._store = store
        self._filters = filters or {}

    def document(self, key):
        return _Doc(self._store, key)

    def where(self, field, op, value):
        return _Query(self._store, {**self._filters, field: value})

    def stream(self):
        for key, data in self._store.items():
            if all(data.get(field) == value for field, value in self._filters.items()):
                yield _Snap(data, key)


class _Batch:
    def __init__(self):
        self._ops = []

    def set(self, ref, data, merge=False):
        self._ops.append((ref, data, merge))

    def commit(self):
        for ref, data, merge in self._ops:
            ref.set(data, merge)


class _Client:
    def __init__(self):
        self.store = {}

    def collection(self, name):
        return _Query(self.store)

    def get_all(self, refs):
        return [ref.get() for ref in refs]

    def batch(self):
        return _Batch()


def test_firestore_backend_with_fake_client():
    pytest.importorskip("firebase_admin")
    client = _Client()
    backend = FirestoreBackend(FirebaseSettings(enabled=True), client=client)
    event = normalize_alert({"event_id": "fs-1", "camera_id": "cam_kelas_a",
                             "alert_type": "fall_confirmed", "level": 2,
                             "timestamp": "2026-11-20T10:00:00+07:00"})

    assert backend.add(event) is True
    assert backend.add(event) is False
    duplicate = normalize_alert({**event, "event_id": "fs-2"})
    older = normalize_alert({**event, "event_id": "fs-3", "timestamp": "2026-11-19T10:00:00+07:00"})
    assert backend.add_many([duplicate, older]) == 2

    items = backend.get_all(limit=10)
    assert [it["event_id"] for it in items] == ["fs-1", "fs-2", "fs-3"]
    assert len(backend.get_all(camera_id="cam_gerbang")) == 0
    assert backend.update_status("fs-1", "Acknowledged", "Bu Guru")["status"] == "Acknowledged"
    assert backend.get_by_id("fs-1")["verified_by"] == "Bu Guru"
    assert backend.update_status("missing", "Resolved") is None


class _Ref:
    def __init__(self, root, path=""):
        self.root = root
        self.path = path

    def child(self, key):
        return _Ref(self.root, f"{self.path}/{key}" if self.path else key)

    def get(self):
        node = self.root
        for part in filter(None, self.path.split("/")):
            if not isinstance(node, dict):
                return None
            node = node.get(part)
        return node

    def set(self, value):
        self._parent()[self.path.split("/")[-1]] = value

    def update(self, patch):
        if not self.path:
            self.root.update(patch)
            return
        self._parent()[self.path.split("/")[-1]].update(patch)

    def _parent(self):
        node = self.root
        parts = [p for p in self.path.split("/") if p]
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        return node


def test_realtime_backend_with_fake_reference():
    root = {}
    backend = RealtimeDatabaseBackend(FirebaseSettings(enabled=True), reference=_Ref(root))
    event = normalize_alert({"event_id": "rt-1", "camera_id": "cam_kelas_a",
                             "alert_type": "zone_breach", "level": 2,
                             "timestamp": "2026-11-20T10:00:00+07:00"})
    assert backend.add(event) is True
    assert backend.add(event) is False
    assert backend.add_many([{**event, "event_id": "rt-2"}, {**event, "event_id": "rt-3"}]) == 2
    assert len(backend.get_all(limit=10)) == 3
    assert backend.get_by_id("rt-1")["status"] == "Unresolved"
    assert backend.update_status("rt-1", "Resolved", "Pak Guru")["status"] == "Resolved"
    assert backend.get_by_id("rt-1")["verified_by"] == "Pak Guru"
