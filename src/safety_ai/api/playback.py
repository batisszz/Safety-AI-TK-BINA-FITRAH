"""Resolver aman untuk file rekaman yang diputar lewat web dashboard."""
from __future__ import annotations

from pathlib import Path

VIDEO_SUFFIXES = {".mp4", ".avi", ".mov", ".mkv", ".m4v"}
VIDEO_MEDIA_TYPES = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".avi": "video/x-msvideo",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
}


def resolve_playback_path(
    value: str,
    roots: list[Path],
    cwd: Path | None = None,
) -> Path | None:
    """Kembalikan path video yang benar-benar berada di salah satu root.

    ``value`` bisa berupa path relatif dari root proyek (``data/raw/a.mp4``)
    maupun relatif terhadap root yang diizinkan (``a.mp4``). Path absolut dan
    path yang keluar dari root ditolak.
    """
    raw = Path(value)
    if raw.is_absolute() or not value.strip():
        return None

    base_dir = (cwd or Path.cwd()).resolve()
    bases = [root.resolve() for root in roots]
    candidates = [base_dir / raw]
    candidates.extend(base / raw for base in bases)

    for base in bases:
        for candidate in candidates:
            target = candidate.resolve()
            try:
                target.relative_to(base)
            except ValueError:
                continue
            if target.is_file() and target.suffix.lower() in VIDEO_SUFFIXES:
                return target
    return None
