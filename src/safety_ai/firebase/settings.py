"""Konfigurasi Firebase untuk penyimpanan ``safety_alerts``.

Semua pengaturan dibaca dari environment variable (lihat ``.env.example``).
Firebase dianggap aktif bila ``FIREBASE_ENABLED=true`` atau kredensial tersedia,
kecuali ``FIREBASE_ENABLED=false`` diberikan secara eksplisit.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}
_BACKENDS = {"firestore", "realtime", "both"}


def _get_int(env: Mapping[str, str], name: str, default: int) -> int:
    try:
        return int((env.get(name) or "").strip() or default)
    except ValueError:
        return default


@dataclass(frozen=True)
class FirebaseSettings:
    enabled: bool
    backend: str = "firestore"          # firestore | realtime | both
    collection: str = "safety_alerts"   # nama koleksi Firestore
    rtdb_path: str = "safety_alerts"    # root Realtime Database
    project_id: Optional[str] = None
    database_url: Optional[str] = None
    credential_path: Optional[str] = None   # GOOGLE_APPLICATION_CREDENTIALS
    credential_json: Optional[str] = None   # FIREBASE_SERVICE_ACCOUNT_JSON
    # Cache hasil baca safety_alerts (detik). Dashboard polling tidak perlu
    # meng-query Firestore pada setiap request. 0 = nonaktif.
    alert_cache_seconds: int = 30

    @property
    def use_firestore(self) -> bool:
        return self.backend in ("firestore", "both")

    @property
    def use_realtime(self) -> bool:
        return self.backend in ("realtime", "both")

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> "FirebaseSettings":
        env = environ if environ is not None else os.environ
        cred_path = (env.get("GOOGLE_APPLICATION_CREDENTIALS") or "").strip() or None
        cred_json = (env.get("FIREBASE_SERVICE_ACCOUNT_JSON") or "").strip() or None
        flag = (env.get("FIREBASE_ENABLED") or "").strip().lower()

        credentials_available = bool(cred_json) or bool(cred_path and Path(cred_path).is_file())
        if flag in _FALSE:
            enabled = False
        elif flag in _TRUE:
            enabled = True
        else:
            enabled = credentials_available

        backend = (env.get("FIREBASE_BACKEND") or "firestore").strip().lower()
        if backend not in _BACKENDS:
            raise ValueError(f"FIREBASE_BACKEND tidak dikenal: {backend} (firestore|realtime|both)")

        return cls(
            enabled=enabled,
            backend=backend,
            collection=(env.get("FIREBASE_COLLECTION") or "safety_alerts").strip(),
            rtdb_path=(env.get("FIREBASE_RTDB_PATH") or "safety_alerts").strip().strip("/"),
            project_id=(env.get("FIREBASE_PROJECT_ID") or "").strip() or None,
            database_url=(env.get("FIREBASE_DATABASE_URL") or "").strip() or None,
            credential_path=cred_path,
            credential_json=cred_json,
            alert_cache_seconds=_get_int(env, "FIREBASE_ALERT_CACHE_SECONDS", 300),
        )
