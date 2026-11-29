"""Resolver playback hanya boleh membuka file video di dalam root yang diizinkan."""
from __future__ import annotations

from pathlib import Path

from safety_ai.api.playback import resolve_playback_path


def test_resolve_playback_path_from_project_relative(tmp_path: Path) -> None:
    root = tmp_path / "data" / "raw"
    root.mkdir(parents=True)
    video = root / "kelas.mp4"
    video.write_bytes(b"fake-video")

    resolved = resolve_playback_path(
        "data/raw/kelas.mp4",
        [root],
        cwd=tmp_path,
    )

    assert resolved == video.resolve()


def test_resolve_playback_path_from_root_relative(tmp_path: Path) -> None:
    root = tmp_path / "data" / "raw"
    root.mkdir(parents=True)
    video = root / "gerbang.mkv"
    video.write_bytes(b"fake-video")

    resolved = resolve_playback_path("gerbang.mkv", [root], cwd=tmp_path)

    assert resolved == video.resolve()


def test_resolve_playback_path_rejects_outside_root(tmp_path: Path) -> None:
    root = tmp_path / "data" / "raw"
    root.mkdir(parents=True)
    outside = tmp_path / "rahasia.mp4"
    outside.write_bytes(b"rahasia")

    assert resolve_playback_path("../rahasia.mp4", [root], cwd=tmp_path) is None
    assert resolve_playback_path(str(outside), [root], cwd=tmp_path) is None
    assert resolve_playback_path("data/raw/script.py", [root], cwd=tmp_path) is None
