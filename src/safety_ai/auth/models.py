"""Model identitas pengguna yang dipakai lintas dashboard Safety AI."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional

DEFAULT_ALLOWED_ROLES = ("admin", "guru")


def normalize_role(value: Any) -> str:
    """Normalisasi peran SIA menjadi bentuk kanonik (huruf kecil)."""
    return str(value or "").strip().lower()


@dataclass(frozen=True)
class AuthUser:
    """Pengguna yang sudah diautentikasi oleh penyedia identitas SIA."""

    uid: str
    email: str
    name: str
    role: str
    source: str = "sia"
    is_verified: bool = True

    def __post_init__(self) -> None:
        # Role selalu dinormalisasi agar ``Admin``/``ADMIN`` == ``admin``.
        object.__setattr__(self, "role", normalize_role(self.role))
        object.__setattr__(self, "is_verified", bool(self.is_verified))

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def is_guru(self) -> bool:
        return self.role == "guru"

    def to_dict(self) -> dict[str, Any]:
        return {
            "uid": self.uid,
            "email": self.email,
            "name": self.name,
            "role": self.role,
            "source": self.source,
            "is_verified": self.is_verified,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "AuthUser":
        return cls(
            uid=str(data.get("uid") or data.get("id") or data.get("email") or ""),
            email=str(data.get("email") or ""),
            name=str(data.get("name") or data.get("display_name") or data.get("nama") or data.get("email") or ""),
            role=str(data.get("role") or ""),
            source=str(data.get("source") or "sia"),
            is_verified=bool(data.get("is_verified", True)),
        )


def allowed_role(user: AuthUser, allowed_roles: frozenset[str] | set[str]) -> bool:
    return user.role in {normalize_role(r) for r in allowed_roles}
