"""Jadwal aktif kamera (jam kerja), terpisah dari kontrol manual ON/OFF.

Aturan: jadwal hanya membatasi kamera yang memang punya jadwal. Kontrol manual
"mati" selalu lebih mutlak dari jadwal — lihat ``api.camera_controls``.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time
from typing import Any, Optional

from ..config import get_tz


def _parse_hm(value: str) -> time:
    text = str(value).strip()
    hour, _, minute = text.partition(":")
    return time(int(hour), int(minute or 0))


@dataclass(frozen=True)
class ActiveHours:
    """Rentang jam aktif, misal 06:00 sampai 13:00 waktu sekolah."""

    start: str = "06:00"
    end: str = "13:00"
    timezone: str = "Asia/Jakarta"

    @classmethod
    def from_raw(cls, raw: Any) -> Optional["ActiveHours"]:
        if raw is None:
            return None
        if isinstance(raw, ActiveHours):
            return raw
        if isinstance(raw, str):
            # Bentuk pendek: "06:00-13:00"
            start, sep, end = raw.partition("-")
            if not sep:
                return None
            return cls(start=start.strip(), end=end.strip())
        if isinstance(raw, dict):
            if not raw.get("enabled", True):
                return None
            return cls(
                start=str(raw.get("start", "06:00")),
                end=str(raw.get("end", "13:00")),
                timezone=str(raw.get("timezone", "Asia/Jakarta")),
            )
        return None

    def contains(self, now: Optional[datetime] = None) -> bool:
        tz = get_tz(self.timezone)
        current = now or datetime.now(tz)
        # Datetime naive (mis. dari test) dianggap sudah dalam zona jadwal.
        if current.tzinfo is None:
            current = current.replace(tzinfo=tz)
        current = current.astimezone(tz).time()
        start, end = _parse_hm(self.start), _parse_hm(self.end)
        if start <= end:
            return start <= current < end
        # Rentang melintasi tengah malam, misal 22:00-06:00.
        return current >= start or current < end

    def label(self) -> str:
        return f"{self.start}–{self.end} {self.timezone}"
