"""Database akun lokal Safety AI (SQLite, tanpa dependensi tambahan).

Database ini adalah *sumber kedua* yang membuat dashboard tetap bisa dipakai
saat backend SIA sedang mati. Isinya:

- ``accounts``: identitas pengguna + hash kata sandi kompatibel SIA.
- ``sync_outbox``: antrean perubahan yang belum berhasil dikirim ke SIA
  (mis. saat jaringan/Firestore sedang tidak tersedia).

Hanya hash PBKDF2 yang disimpan, bukan kata sandi mentah.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from .credentials import normalize_identifier
from .models import AuthUser

_SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    uid               TEXT PRIMARY KEY,
    email             TEXT NOT NULL,
    email_key         TEXT NOT NULL,
    username          TEXT,
    username_key      TEXT,
    username_aliases  TEXT NOT NULL DEFAULT '[]',
    name              TEXT NOT NULL DEFAULT '',
    role              TEXT NOT NULL DEFAULT 'guru',
    password_hash     TEXT,
    source            TEXT NOT NULL DEFAULT 'local',
    is_verified       INTEGER NOT NULL DEFAULT 1,
    sia_uid           TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    synced_at         TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_accounts_email_key
    ON accounts(email_key);
CREATE INDEX IF NOT EXISTS idx_accounts_username_key
    ON accounts(username_key);

CREATE TABLE IF NOT EXISTS sync_outbox (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    operation   TEXT NOT NULL,
    payload     TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    attempts    INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT
);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class LocalAccount:
    """Satu baris tabel ``accounts``."""

    uid: str
    email: str
    name: str = ""
    role: str = "guru"
    password_hash: Optional[str] = None
    source: str = "local"
    is_verified: bool = True
    sia_uid: Optional[str] = None
    username: Optional[str] = None
    username_aliases: tuple[str, ...] = field(default_factory=tuple)
    created_at: str = ""
    updated_at: str = ""
    synced_at: Optional[str] = None

    def to_auth_user(self) -> AuthUser:
        return AuthUser(
            uid=self.uid,
            email=self.email,
            name=self.name or self.email,
            role=self.role,
            source=self.source or "local",
            is_verified=self.is_verified,
        )

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "uid": self.uid,
            "email": self.email,
            "name": self.name,
            "role": self.role,
            "source": self.source,
            "is_verified": self.is_verified,
            "sia_uid": self.sia_uid,
            "username": self.username,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "synced_at": self.synced_at,
            "has_password": bool(self.password_hash),
        }

    def to_sync_payload(self) -> dict[str, Any]:
        """Payload yang aman disimpan di outbox (hanya hash, tanpa kata sandi)."""
        return {
            "uid": self.uid,
            "email": self.email,
            "name": self.name,
            "role": self.role,
            "password_hash": self.password_hash,
            "username": self.username,
            "username_aliases": list(self.username_aliases),
            "is_verified": self.is_verified,
        }


@dataclass(frozen=True)
class LocalSyncItem:
    id: int
    operation: str
    payload: dict[str, Any]
    attempts: int = 0
    last_error: Optional[str] = None


class LocalAccountStore:
    """Penyimpanan akun lokal berbasis SQLite yang aman dipakai multi-thread."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).expanduser()
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    # ------------------------------------------------------------------ internal
    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.path), timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock, self._connection() as conn:
            if str(self.path) != ":memory:":
                conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA)

    @staticmethod
    def _row_to_account(row: sqlite3.Row) -> LocalAccount:
        try:
            aliases = tuple(json.loads(row["username_aliases"] or "[]"))
        except (TypeError, ValueError):
            aliases = ()
        return LocalAccount(
            uid=str(row["uid"]),
            email=str(row["email"]),
            name=str(row["name"] or ""),
            role=str(row["role"] or "guru"),
            password_hash=row["password_hash"],
            source=str(row["source"] or "local"),
            is_verified=bool(row["is_verified"]),
            sia_uid=row["sia_uid"],
            username=row["username"],
            username_aliases=aliases,
            created_at=str(row["created_at"] or ""),
            updated_at=str(row["updated_at"] or ""),
            synced_at=row["synced_at"],
        )

    # ------------------------------------------------------------------ lookups
    def find_by_uid(self, uid: str) -> Optional[LocalAccount]:
        if not uid:
            return None
        with self._lock, self._connection() as conn:
            row = conn.execute("SELECT * FROM accounts WHERE uid = ?", (str(uid),)).fetchone()
        return self._row_to_account(row) if row else None

    def find_by_email(self, email: str) -> Optional[LocalAccount]:
        key = str(email or "").strip().lower()
        if not key:
            return None
        with self._lock, self._connection() as conn:
            row = conn.execute("SELECT * FROM accounts WHERE email_key = ?", (key,)).fetchone()
        return self._row_to_account(row) if row else None

    def find_by_identifier(self, identifier: str) -> Optional[LocalAccount]:
        """Cari berdasarkan email atau username (termasuk alias)."""
        raw = str(identifier or "").strip()
        if not raw:
            return None
        if "@" in raw:
            return self.find_by_email(raw)

        key = normalize_identifier(raw)
        if not key:
            return None
        with self._lock, self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM accounts WHERE username_key = ? LIMIT 1", (key,)
            ).fetchone()
            if row:
                return self._row_to_account(row)
            # Alias disimpan sebagai JSON; pencarian exact pada string JSON cukup
            # untuk jumlah akun sekolah yang kecil.
            rows = conn.execute(
                "SELECT * FROM accounts WHERE username_aliases LIKE ?", (f'%"{key}"%',)
            ).fetchall()
        for candidate in rows:
            account = self._row_to_account(candidate)
            if key in account.username_aliases:
                return account
        return None

    # ------------------------------------------------------------------ writes
    def save_user(
        self,
        *,
        uid: str,
        email: str,
        name: str = "",
        role: str = "guru",
        password_hash: Optional[str] = None,
        source: str = "local",
        is_verified: Optional[bool] = None,
        sia_uid: Optional[str] = None,
        username: Optional[str] = None,
        username_aliases: Optional[list[str] | tuple[str, ...]] = None,
        synced_at: Optional[str] = None,
    ) -> LocalAccount:
        """Insert/update akun. UID yang sudah ada untuk email yang sama dipertahankan."""
        email = str(email or "").strip().lower()
        if not email:
            raise ValueError("email wajib diisi")
        uid = str(uid or "").strip() or email

        now = utcnow()
        with self._lock, self._connection() as conn:
            existing_row = conn.execute(
                "SELECT * FROM accounts WHERE uid = ? OR email_key = ? LIMIT 1",
                (uid, email),
            ).fetchone()
            existing = self._row_to_account(existing_row) if existing_row else None

            # Jika email sudah terdaftar dengan UID lain, pakai UID lama agar
            # tidak ada dua baris untuk orang yang sama.
            if existing is not None:
                uid = existing.uid

            username_key = normalize_identifier(username) if username else None
            aliases: tuple[str, ...]
            if username_aliases is not None:
                aliases = tuple(
                    normalize_identifier(a) for a in username_aliases if normalize_identifier(a)
                )
            elif existing is not None:
                aliases = existing.username_aliases
            else:
                aliases = ()

            merged_password = password_hash if password_hash is not None else (
                existing.password_hash if existing else None
            )
            merged_verified = (
                bool(is_verified)
                if is_verified is not None
                else (existing.is_verified if existing else True)
            )
            merged_synced_at = synced_at if synced_at is not None else (
                existing.synced_at if existing else None
            )
            merged_sia_uid = sia_uid if sia_uid is not None else (
                existing.sia_uid if existing else None
            )
            merged_username = username if username is not None else (
                existing.username if existing else None
            )
            merged_source = source or (existing.source if existing else "local")
            merged_name = name or (existing.name if existing else "")
            merged_role = role or (existing.role if existing else "guru")

            if existing is None:
                conn.execute(
                    """
                    INSERT INTO accounts (
                        uid, email, email_key, username, username_key,
                        username_aliases, name, role, password_hash, source,
                        is_verified, sia_uid, created_at, updated_at, synced_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        uid, email, email, merged_username, username_key,
                        json.dumps(list(aliases)), merged_name, merged_role,
                        merged_password, merged_source, int(merged_verified),
                        merged_sia_uid, now, now, merged_synced_at,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE accounts SET
                        email = ?, email_key = ?, username = ?, username_key = ?,
                        username_aliases = ?, name = ?, role = ?, password_hash = ?,
                        source = ?, is_verified = ?, sia_uid = ?, updated_at = ?,
                        synced_at = ?
                    WHERE uid = ?
                    """,
                    (
                        email, email, merged_username, username_key,
                        json.dumps(list(aliases)), merged_name, merged_role,
                        merged_password, merged_source, int(merged_verified),
                        merged_sia_uid, now, merged_synced_at, uid,
                    ),
                )
            row = conn.execute("SELECT * FROM accounts WHERE uid = ?", (uid,)).fetchone()
        return self._row_to_account(row)

    def set_password(self, uid: str, password_hash: str, *, synced_at: Optional[str] = None) -> None:
        with self._lock, self._connection() as conn:
            if synced_at is None:
                conn.execute(
                    "UPDATE accounts SET password_hash = ?, updated_at = ? WHERE uid = ?",
                    (password_hash, utcnow(), str(uid)),
                )
            else:
                conn.execute(
                    "UPDATE accounts SET password_hash = ?, updated_at = ?, synced_at = ? WHERE uid = ?",
                    (password_hash, utcnow(), synced_at, str(uid)),
                )

    def set_sia_uid(self, uid: str, sia_uid: str, *, mark_synced: bool = True) -> None:
        now = utcnow()
        with self._lock, self._connection() as conn:
            if mark_synced:
                conn.execute(
                    "UPDATE accounts SET sia_uid = ?, synced_at = ?, updated_at = ? WHERE uid = ?",
                    (str(sia_uid), now, now, str(uid)),
                )
            else:
                conn.execute(
                    "UPDATE accounts SET sia_uid = ?, updated_at = ? WHERE uid = ?",
                    (str(sia_uid), now, str(uid)),
                )

    def mark_synced(self, uid: str) -> None:
        now = utcnow()
        with self._lock, self._connection() as conn:
            conn.execute(
                "UPDATE accounts SET synced_at = ?, updated_at = ? WHERE uid = ?",
                (now, now, str(uid)),
            )

    def set_verified(self, uid: str, verified: bool) -> None:
        """Setujui atau batalkan status terverifikasi sebuah akun."""
        with self._lock, self._connection() as conn:
            conn.execute(
                "UPDATE accounts SET is_verified = ?, updated_at = ? WHERE uid = ?",
                (int(bool(verified)), utcnow(), str(uid)),
            )

    def delete_account(self, uid: str) -> None:
        """Hapus akun (dan antrean sinkronisasi yang terkait)."""
        with self._lock, self._connection() as conn:
            conn.execute("DELETE FROM accounts WHERE uid = ?", (str(uid),))

    def list_accounts(self, limit: int = 500) -> list[LocalAccount]:
        with self._lock, self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM accounts ORDER BY updated_at DESC LIMIT ?", (int(limit),)
            ).fetchall()
        return [self._row_to_account(row) for row in rows]

    # ------------------------------------------------------------------ outbox
    def queue_sync(self, operation: str, payload: dict[str, Any]) -> int:
        with self._lock, self._connection() as conn:
            cursor = conn.execute(
                "INSERT INTO sync_outbox (operation, payload, created_at) VALUES (?, ?, ?)",
                (str(operation), json.dumps(payload, ensure_ascii=False), utcnow()),
            )
            return int(cursor.lastrowid)

    def pending_sync(self, limit: int = 50) -> list[LocalSyncItem]:
        with self._lock, self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM sync_outbox ORDER BY id ASC LIMIT ?", (int(limit),)
            ).fetchall()
        items: list[LocalSyncItem] = []
        for row in rows:
            try:
                payload = json.loads(row["payload"] or "{}")
            except (TypeError, ValueError):
                payload = {}
            items.append(
                LocalSyncItem(
                    id=int(row["id"]),
                    operation=str(row["operation"]),
                    payload=payload,
                    attempts=int(row["attempts"] or 0),
                    last_error=row["last_error"],
                )
            )
        return items

    def delete_sync(self, item_id: int) -> None:
        with self._lock, self._connection() as conn:
            conn.execute("DELETE FROM sync_outbox WHERE id = ?", (int(item_id),))

    def mark_sync_failed(self, item_id: int, error: str) -> None:
        with self._lock, self._connection() as conn:
            conn.execute(
                "UPDATE sync_outbox SET attempts = attempts + 1, last_error = ? WHERE id = ?",
                (str(error)[:500], int(item_id)),
            )

    def stats(self) -> dict[str, Any]:
        with self._lock, self._connection() as conn:
            accounts = int(conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0])
            pending = int(conn.execute("SELECT COUNT(*) FROM sync_outbox").fetchone()[0])
            last_error_row = conn.execute(
                "SELECT last_error FROM sync_outbox WHERE last_error IS NOT NULL "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return {
            "accounts": accounts,
            "pending_sync": pending,
            "last_sync_error": last_error_row[0] if last_error_row else None,
        }
