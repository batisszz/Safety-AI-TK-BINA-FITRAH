"""Pengelola streaming video kamera dan integrasi pipeline AI Safety
untuk disajikan melalui endpoint API (MJPEG stream dan snapshot frame).
"""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Generator, Optional

import cv2
import numpy as np

from ..config import AppConfig, CameraConfig, SourceConfig
from ..events.manager import AlertManager
from ..events.sinks import build_sink
from ..inference.backend import ScriptedBackend, YoloBackend
from ..modules.fall.module import FallModule
from ..modules.safezone.module import SafeZoneModule
from ..service.health import DriftDetector, health_event
from ..service.runner import build_modules, union_crop
from ..service.schedule import ActiveHours
from ..sources.sources import FileSource, open_source
from .camera_controls import MODE_AUTO, MODE_OFF, MODE_ON, camera_controls, normalize_mode
from .camera_schedules import camera_schedules
from ..testing.simulate import class_scenario, gate_scenario
from ..types import Frame, FrameContext
from .alerts import AlertStore, BroadcasterSink, EventBroadcaster
from .annotator import Annotator

logger = logging.getLogger("safety_ai.streamer")

# Lebar maksimal frame yang dikirim ke browser. Deteksi tetap memakai frame
# resolusi penuh; hanya salinan untuk anotasi/JPEG yang dikecilkan.
_STREAM_MAX_WIDTH = max(320, int(os.getenv("SAFETY_AI_STREAM_WIDTH", "640")))
# Batas kecepatan stream MJPEG (memberi jeda ke event loop / klien).
_MJPEG_POLL_SECONDS = 0.05


class CameraStreamer:
    """Mengelola satu kamera dalam background thread: membaca frame, inferensi YOLO,

    evaluasi logika AI (fall/safezone), anotasi visual, dan penyediaan buffer MJPEG.
    """

    def __init__(self, cam: CameraConfig, app: AppConfig, alert_store: AlertStore,
                 broadcaster: EventBroadcaster, run_name: str = "web_stream",
                 models_dir: str = "models", force_file_loop: bool = True):
        self.cam = cam
        self.app = app
        self.alert_store = alert_store
        self.broadcaster = broadcaster
        self.run_name = run_name
        self.models_dir = models_dir
        self.force_file_loop = force_file_loop

        self.modules = build_modules(cam, app)
        self.fall_module: Optional[FallModule] = next((m for m in self.modules if isinstance(m, FallModule)), None)
        self.safezone_module: Optional[SafeZoneModule] = next((m for m in self.modules if isinstance(m, SafeZoneModule)), None)

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._control_lock = threading.Lock()

        self._lock = threading.Lock()
        self._latest_jpeg: Optional[bytes] = None
        self._latest_raw: Optional[np.ndarray] = None
        self._latest_tracks: list = []
        self._frame_count = 0
        self._frame_version = 0
        self._fps_actual = 0.0
        self._infer_latency_ms = 0.0
        self._status_text = "NORMAL"
        self._last_frame_time = 0.0
        self._is_running = False

        # Kontrol manual (Firestore) + jadwal aktif.
        # auto = ikuti jadwal, off = mati manual (mutlak), on = override admin.
        self._base_active_hours = ActiveHours.from_raw(getattr(cam, "active_hours", None))
        self.active_hours = self._base_active_hours
        self._schedule_source = "bawaan"
        self._schedule_meta: dict[str, Any] = {}
        self._mode = MODE_AUTO
        self._enabled = True  # mirror untuk kompatibilitas; false hanya bila mode=off
        self._control_meta: dict[str, Any] = {}
        self._last_control_check = 0.0

        self.backend = None
        self.source = None
        self._init_backend()
        self._init_source(self.cam.source)
        self._init_manager()

    # ------------------------------------------------------------------ ON/OFF & jadwal
    def in_schedule(self) -> bool:
        """True bila tidak ada jadwal atau saat ini berada di dalam jadwal."""
        return self.active_hours is None or self.active_hours.contains()

    def disabled_reason(self) -> str:
        """Alasan kamera tidak aktif: 'manual', 'jadwal', atau '' bila aktif."""
        if self._mode == MODE_OFF:
            return "manual"
        if self._mode == MODE_ON:
            return ""  # override admin mengalahkan jadwal
        if not self.in_schedule():
            return "jadwal"
        return ""

    def is_active(self) -> bool:
        return self.disabled_reason() == ""

    def clear_frames(self) -> None:
        """Hapus buffer supaya tidak ada frame basi yang tetap bisa dilihat."""
        with self._lock:
            self._latest_jpeg = None
            self._latest_raw = None
            self._latest_tracks = []
            self._frame_version += 1

    def _apply_control(self, state: dict[str, Any]) -> None:
        """Terapkan status Firestore ke proses ini dan kosongkan frame saat mati."""
        was_active = self.is_active()
        self._mode = normalize_mode(state.get("mode"), state.get("enabled"))
        self._enabled = self._mode != MODE_OFF
        self._control_meta = {
            "updated_at": state.get("updated_at"),
            "updated_by": state.get("updated_by"),
        }
        if was_active and not self.is_active():
            self.clear_frames()

    def _apply_schedule(self, state: Optional[dict[str, Any]]) -> None:
        """Terapkan jadwal dari Firestore; ``None`` = jadwal bawaan YAML."""
        was_active = self.is_active()
        if state is None:
            self.active_hours = self._base_active_hours
            self._schedule_source = "bawaan"
        elif not state.get("enabled"):
            self.active_hours = None  # sengaja 24 jam
            self._schedule_source = "24 jam"
        else:
            self.active_hours = ActiveHours(
                start=state["start"], end=state["end"],
                timezone=state.get("timezone") or "Asia/Jakarta",
            )
            self._schedule_source = "kustom"
        self._schedule_meta = {
            "updated_at": state.get("updated_at") if state else None,
            "updated_by": state.get("updated_by") if state else None,
        }
        if was_active and not self.is_active():
            self.clear_frames()

    def sync_enabled(self) -> bool:
        """Ambil status manual & jadwal dari cache Firestore (maks 30 detik)."""
        now = time.monotonic()
        if now - self._last_control_check >= 30:
            self._last_control_check = now
            try:
                self._apply_control(camera_controls.get(self.cam.id))
            except Exception as exc:  # jangan sampai kamera mati karena error baca
                logger.debug(f"Gagal sinkron status {self.cam.id}: {exc}")
            try:
                self._apply_schedule(camera_schedules.get(self.cam.id))
            except Exception as exc:  # jadwal rusak tidak boleh mematikan kamera
                logger.debug(f"Gagal sinkron jadwal {self.cam.id}: {exc}")
        return self.is_active()

    def set_schedule(self, *, start: Optional[str] = None, end: Optional[str] = None,
                     enabled: bool = True, updated_by: str = "") -> dict[str, Any]:
        """Simpan jadwal baru, terapkan langsung di proses ini."""
        state = camera_schedules.set(
            self.cam.id, start, end, enabled=enabled, updated_by=updated_by,
        )
        self._apply_schedule(state)
        self._last_control_check = time.monotonic()
        return state

    def reset_schedule(self) -> None:
        """Hapus override jadwal supaya kembali ke jadwal bawaan."""
        camera_schedules.delete(self.cam.id)
        self._apply_schedule(None)
        self._last_control_check = time.monotonic()

    def set_mode(self, mode: str, updated_by: str = "") -> dict[str, Any]:
        """Tulis mode manual ke Firestore dan terapkan langsung di proses ini."""
        state = camera_controls.set(self.cam.id, mode=mode, updated_by=updated_by)
        self._apply_control(state)
        self._last_control_check = time.monotonic()
        return state

    def set_enabled(self, enabled: bool, updated_by: str = "") -> dict[str, Any]:
        """Kompatibilitas klien lama: true = auto, false = mati manual."""
        return self.set_mode(MODE_OFF if not enabled else MODE_AUTO, updated_by)

    def control_info(self) -> dict[str, Any]:
        self.sync_enabled()
        info = {
            "camera_id": self.cam.id,
            "mode": self._mode,
            "enabled": self._enabled,
            "active": self.is_active(),
            "in_schedule": self.in_schedule(),
            "reason": self.disabled_reason(),
            "schedule": self.active_hours.label() if self.active_hours else None,
            "schedule_start": self.active_hours.start if self.active_hours else None,
            "schedule_end": getattr(self.active_hours, "end", None) if self.active_hours else None,
            "schedule_source": getattr(self, "_schedule_source", "bawaan"),
            "schedule_updated_at": getattr(self, "_schedule_meta", {}).get("updated_at"),
            "schedule_updated_by": getattr(self, "_schedule_meta", {}).get("updated_by"),
        }
        info.update(self._control_meta)
        return info

    def _init_backend(self) -> None:
        """Inisialisasi model inferensi (persisten saat ganti sumber)."""
        try:
            self.backend = YoloBackend(self.cam.infer, self.models_dir)
        except Exception as e:
            logger.warning(f"Gagal memuat YoloBackend untuk {self.cam.id}: {e}. Menggunakan ScriptedBackend.")
            if "fall" in self.cam.modules:
                fn, _ = class_scenario()
            else:
                fn, _ = gate_scenario()
            self.backend = ScriptedBackend(fn)

    def _prepare_source_cfg(self, src_cfg: SourceConfig, allow_webcam_fallback: bool = True) -> SourceConfig:
        """Normalisasi path dan fallback aman untuk sumber video."""
        if src_cfg.type == "file" and src_cfg.path:
            p = Path(src_cfg.path)
            if not p.exists():
                cands = [Path("data/raw") / p.name, Path("data") / p.name]
                for c in cands:
                    if c.exists():
                        src_cfg = src_cfg.model_copy(update={"path": str(c)})
                        break

        # Cek ketersediaan webcam server secara aman dan cepat (hanya jika diminta)
        if src_cfg.type == "webcam" and allow_webcam_fallback:
            opened = False
            try:
                backend_flag = cv2.CAP_DSHOW if sys.platform.startswith("win") else cv2.CAP_ANY
                test_cap = cv2.VideoCapture(src_cfg.index, backend_flag)
                opened = test_cap.isOpened()
                test_cap.release()
            except Exception:
                opened = False

            if not opened:
                fallback_path = "data/raw/uji01.mp4" if "fall" in self.cam.modules else "data/raw/simulasi_outdoor_anak.mp4"
                if Path(fallback_path).exists():
                    logger.warning(
                        f"Webcam index {src_cfg.index} tidak tersedia untuk {self.cam.id}. "
                        f"Fallback otomatis ke video uji: {fallback_path}"
                    )
                    src_cfg = SourceConfig(type="file", path=fallback_path, loop=True, realtime=True)

        if src_cfg.type == "file" and self.force_file_loop:
            src_cfg = src_cfg.model_copy(update={"loop": True, "realtime": True})
        return src_cfg

    def _init_source(self, src_cfg: SourceConfig, allow_webcam_fallback: bool = True) -> None:
        """Inisialisasi sumber video dengan toleransi kegagalan."""
        self.cam.source = self._prepare_source_cfg(src_cfg, allow_webcam_fallback=allow_webcam_fallback)
        # infer.fps adalah anggaran kerja MAXIMUM untuk semua sumber, termasuk
        # browser. Sebelumnya sumber browser dipaksa >=15 FPS dan throttle worker
        # dinonaktifkan, sehingga YOLO jalan pada hampir setiap frame — itulah
        # penyebab kamera patah-patah di Railway (CPU 1-2 vCPU tanpa GPU).
        sample_fps = max(1.0, float(self.cam.infer.fps))
        try:
            self.source = open_source(self.cam.source, sample_fps)
        except Exception as e:
            logger.error(f"Gagal membuka source {self.cam.source}: {e}. Memakai synthetic generator.")
            if "fall" in self.cam.modules:
                fn, dur = class_scenario()
            else:
                fn, dur = gate_scenario()
            self.source = None
            self._synthetic_fn = fn

    def get_source_info(self) -> dict[str, Any]:
        """Ringkasan konfigurasi sumber aktif untuk API/UI."""
        src = self.cam.source
        info: dict[str, Any] = {"type": src.type}
        if src.type == "file":
            info["path"] = src.path
            info["filename"] = Path(src.path).name if src.path else None
        elif src.type == "webcam":
            info["index"] = src.index
        elif src.type == "rtsp":
            info["url"] = src.url
            info["rtsp_transport"] = src.rtsp_transport
        elif src.type == "browser":
            info["connected"] = bool(getattr(self.source, "connected", False))
        return info

    def reconfigure_source(self, src_cfg: SourceConfig) -> dict[str, Any]:
        """Ganti sumber kamera saat runtime (stop -> swap -> start)."""
        with self._control_lock:
            was_running = self._is_running
            self.stop()
            # Tutup sink lama agar file handle tidak bocor, lalu siapkan manager baru
            try:
                if hasattr(self, "manager") and self.manager:
                    self.manager.sink.close()
            except Exception:
                pass
            self._init_source(src_cfg, allow_webcam_fallback=False)
            self._init_manager()
            # Reset buffer agar klien tidak melihat frame sumber lama
            with self._lock:
                self._latest_jpeg = None
                self._latest_raw = None
                self._latest_tracks = []
                self._last_frame_time = 0.0
            if was_running:
                self.start()
            return self.get_source_info()

    def _init_manager(self) -> None:
        """Inisialisasi AlertManager dengan sink gabungan Broadcaster + File."""
        run_dir = Path(self.app.output_dir) / self.run_name
        run_dir.mkdir(parents=True, exist_ok=True)

        file_sink = build_sink(self.app.sinks, self.cam.id, self.run_name)
        combined_sink = BroadcasterSink(self.alert_store, self.broadcaster, file_sink)

        source_name = getattr(self.source, "name", "stream")
        self.manager = AlertManager(
            self.app.alerts,
            combined_sink,
            self.app.timezone,
            base_dir=str(run_dir),
            source_name=source_name
        )

    def start(self) -> None:
        """Mulai background processing loop."""
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._worker_loop, name=f"stream-{self.cam.id}", daemon=True)
        self._thread.start()
        self._is_running = True

    def stop(self) -> None:
        """Hentikan background processing loop."""
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._is_running = False
        if hasattr(self, "source") and self.source:
            try:
                self.source.close()
            except Exception:
                pass
        if hasattr(self, "manager") and self.manager:
            try:
                self.manager.sink.close()
            except Exception:
                pass

        # Simpan ringkasan statistik ke outputs/<run>/stats_<camera_id>.json
        try:
            summary_data = {
                "camera_id": self.cam.id,
                "frames": self._frame_count,
                "effective_fps": self._fps_actual,
                "infer_ms_avg": self._infer_latency_ms,
                "alerts": dict(self.manager.stats) if hasattr(self, "manager") else {},
            }
            stats_path = Path(self.app.output_dir) / self.run_name / f"stats_{self.cam.id}.json"
            stats_path.parent.mkdir(parents=True, exist_ok=True)
            stats_path.write_text(json.dumps(summary_data, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _worker_loop(self) -> None:
        fps_target = max(1.0, float(self.cam.infer.fps))
        frame_interval = 1.0 / fps_target

        t_prev = time.perf_counter()
        fps_smooth = fps_target

        while not self._stop_event.is_set():
            # Kamera mati (manual) atau di luar jadwal -> jangan baca frame,
            # jangan jalankan YOLO, dan jangan simpan JPEG. Ini penghematan
            # CPU terbesar sekaligus menjamin tidak ada alert baru.
            if not self.sync_enabled():
                self.clear_frames()
                time.sleep(0.25)
                continue

            t_loop_start = time.perf_counter()

            frame = None
            if self.source:
                try:
                    frame = self.source.read()
                except Exception as e:
                    logger.error(f"Error membaca frame {self.cam.id}: {e}")
                    time.sleep(0.05)
                    continue

                # Jika video file habis dan loop aktif
                if frame is None and getattr(self.source, "finished", False):
                    try:
                        self.source.close()
                        self.source = open_source(self.cam.source, self.cam.infer.fps)
                    except Exception:
                        pass
                    time.sleep(0.05)
                    continue

            # Jika frame masih None (misal menunggu browser push / synthetic fallback)
            if frame is None:
                if self.cam.source.type == "browser":
                    time.sleep(0.02)
                    continue
                if self.source is None:
                    img = np.full((480, 640, 3), 50, dtype=np.uint8)
                    cur_ts = time.time()
                    frame = Frame(image=img, ts=cur_ts, idx=self._frame_count, wall=cur_ts)
                else:
                    time.sleep(0.02)
                    continue

            # Gerbang modul: jalankan YOLO hanya bila ada modul yang memerlukan.
            # SafeZone punya motion gate yang mengabaikan adegan diam; jalur CLI
            # sudah memakainya, sekarang jalur web juga (penghematan besar).
            wants = [m.should_infer(frame) for m in self.modules]
            if wants and not any(wants):
                elapsed = time.perf_counter() - t_loop_start
                time.sleep(max(0.005, frame_interval - elapsed))
                continue

            # Proses inferensi dan modul deteksi
            h, w = frame.image.shape[:2]
            t_infer0 = time.perf_counter()

            crop = union_crop(self.modules, w, h)
            if crop:
                x1, y1, x2, y2 = crop
                img_infer, offset = frame.image[y1:y2, x1:x2], (x1, y1)
            else:
                img_infer, offset = frame.image, (0, 0)

            try:
                tracks = self.backend.infer(img_infer, frame.ts, offset)
            except Exception as e:
                logger.error(f"Inferensi error pada {self.cam.id}: {e}")
                tracks = []

            infer_ms = (time.perf_counter() - t_infer0) * 1000.0

            # Proses logika AI
            ctx = FrameContext(
                camera_id=self.cam.id,
                frame=frame,
                tracks=tracks,
                width=w,
                height=h,
                source_name=getattr(self.source, "name", "")
            )

            events = []
            for m in self.modules:
                try:
                    events += m.process(ctx)
                except Exception as e:
                    logger.error(f"Error modul {m.name}: {e}")

            if events:
                self.manager.handle(events, frame)

            # Hitung FPS aktual
            t_now = time.perf_counter()
            dt = max(1e-4, t_now - t_prev)
            t_prev = t_now
            fps_smooth = 0.9 * fps_smooth + 0.1 * (1.0 / dt)

            # Gambar visual anotasi pada frame
            if self.fall_module:
                annotated = Annotator.draw_fall_detection(
                    frame.image, tracks, self.fall_module,
                    fps=fps_smooth, latency_ms=infer_ms
                )
            elif self.safezone_module:
                annotated = Annotator.draw_safezone_detection(
                    frame.image, tracks, self.safezone_module,
                    fps=fps_smooth, latency_ms=infer_ms
                )
            else:
                annotated = frame.image.copy()

            # Encode ke JPEG dari salinan kecil: anotasi tetap dihitung dari frame
            # penuh, tapi encode + transfer jauh lebih murah.
            stream_frame = annotated
            ah, aw = stream_frame.shape[:2]
            if aw > _STREAM_MAX_WIDTH:
                scale = _STREAM_MAX_WIDTH / aw
                stream_frame = cv2.resize(
                    stream_frame, (_STREAM_MAX_WIDTH, max(1, int(ah * scale))),
                    interpolation=cv2.INTER_AREA,
                )
            success, jpeg_buf = cv2.imencode(
                ".jpg", stream_frame, [int(cv2.IMWRITE_JPEG_QUALITY), 60]
            )
            if success:
                jpeg_bytes = jpeg_buf.tobytes()
                with self._lock:
                    self._latest_jpeg = jpeg_bytes
                    self._latest_raw = frame.image  # resolusi penuh untuk snapshot
                    self._latest_tracks = tracks
                    self._fps_actual = round(fps_smooth, 1)
                    self._infer_latency_ms = round(infer_ms, 1)
                    self._frame_count += 1
                    self._frame_version += 1
                    self._last_frame_time = time.time()

            # Throttle selalu aktif (termasuk browser/RTSP) sesuai infer.fps.
            elapsed = time.perf_counter() - t_loop_start
            time.sleep(max(0.005, frame_interval - elapsed))

    def get_latest_jpeg(self) -> Optional[bytes]:
        if not self.is_active():
            return None
        with self._lock:
            return self._latest_jpeg

    def get_stats(self) -> dict[str, Any]:
        with self._lock:
            tracks_info = []
            for t in self._latest_tracks:
                state_str = "NORMAL"
                if self.fall_module:
                    st = self.fall_module.states.get(t.id)
                    if st and hasattr(st, "fsm"):
                        state_str = st.fsm.state
                elif self.safezone_module:
                    st = self.safezone_module.states.get(t.id)
                    if st:
                        state_str = st.state
                tracks_info.append({"id": t.id, "state": state_str, "cls": t.cls_name})

            return {
                "camera_id": self.cam.id,
                "is_running": self._is_running,
                "fps": self._fps_actual,
                "latency_ms": self._infer_latency_ms,
                "frame_count": self._frame_count,
                "tracks_count": len(self._latest_tracks),
                "tracks": tracks_info,
                "module": self.cam.modules[0] if self.cam.modules else "unknown",
                "source_type": self.cam.source.type,
                "last_active": self._last_frame_time,
                "mode": self._mode,
                "enabled": self._enabled,
                "active": self.is_active(),
                "in_schedule": self.in_schedule(),
                "reason": self.disabled_reason(),
                "schedule": self.active_hours.label() if self.active_hours else None,
                "schedule_start": self.active_hours.start if self.active_hours else None,
                "schedule_end": getattr(self.active_hours, "end", None) if self.active_hours else None,
                "schedule_source": getattr(self, "_schedule_source", "bawaan"),
                "updated_at": self._control_meta.get("updated_at"),
                "updated_by": self._control_meta.get("updated_by"),
            }

    def generate_mjpeg(self) -> Generator[bytes, None, None]:
        """Kirim hanya JPEG baru, maksimal sesuai fps inferensi.

        Sebelumnya generator mengirim ulang buffer yang sama sampai 25x/detik
        per kamera — memboroskan bandwidth, threadpool, dan CPU browser.
        """
        last_version = -1
        while not self._stop_event.is_set():
            if not self.is_active():
                last_version = -1
                time.sleep(_MJPEG_POLL_SECONDS)
                continue
            with self._lock:
                version = self._frame_version
                jpeg = self._latest_jpeg
            if jpeg is not None and version != last_version:
                last_version = version
                yield (b"--frame\r\n"
                       b"Content-Type: image/jpeg\r\n\r\n" + jpeg + b"\r\n")
            time.sleep(_MJPEG_POLL_SECONDS)


class CameraManager:
    """Manajer koleksi semua CameraStreamer dalam aplikasi."""

    def __init__(self, app_config: AppConfig, alert_store: AlertStore, broadcaster: EventBroadcaster,
                 run_name: Optional[str] = None):
        self.app = app_config
        self.store = alert_store
        self.broadcaster = broadcaster
        self.run_name = run_name or datetime.now().strftime("%Y%m%d_%H%M%S")
        self.streamers: dict[str, CameraStreamer] = {}

    def start_all(self) -> None:
        for cam in self.app.cameras:
            if cam.id not in self.streamers:
                streamer = CameraStreamer(cam, self.app, self.store, self.broadcaster, run_name=self.run_name)
                self.streamers[cam.id] = streamer
                streamer.start()
                logger.info(f"Kamera {cam.id} aktif ({cam.modules}) - Output: outputs/{self.run_name}")

    def stop_all(self) -> None:
        for streamer in self.streamers.values():
            streamer.stop()
        self.streamers.clear()

    def get_streamer(self, camera_id: str) -> Optional[CameraStreamer]:
        return self.streamers.get(camera_id)

    def is_active(self, camera_id: str) -> bool:
        streamer = self.get_streamer(camera_id)
        return bool(streamer and streamer.is_active())

    def control_info(self, camera_id: str) -> Optional[dict[str, Any]]:
        streamer = self.get_streamer(camera_id)
        return streamer.control_info() if streamer else None

    def all_control_info(self) -> list[dict[str, Any]]:
        return [s.control_info() for s in self.streamers.values()]

    def set_mode(self, camera_id: str, mode: str,
                 updated_by: str = "") -> Optional[dict[str, Any]]:
        streamer = self.get_streamer(camera_id)
        return streamer.set_mode(mode, updated_by) if streamer else None

    def set_enabled(self, camera_id: str, enabled: bool,
                    updated_by: str = "") -> Optional[dict[str, Any]]:
        streamer = self.get_streamer(camera_id)
        return streamer.set_enabled(enabled, updated_by) if streamer else None

    def set_schedule(self, camera_id: str, *, start: Optional[str] = None,
                     end: Optional[str] = None, enabled: bool = True,
                     updated_by: str = "") -> Optional[dict[str, Any]]:
        streamer = self.get_streamer(camera_id)
        return (streamer.set_schedule(start=start, end=end, enabled=enabled,
                                      updated_by=updated_by) if streamer else None)

    def reset_schedule(self, camera_id: str) -> bool:
        streamer = self.get_streamer(camera_id)
        if not streamer:
            return False
        streamer.reset_schedule()
        return True

    def prime_controls(self) -> None:
        """Muat status ON/OFF dari Firestore sekali saat startup."""
        camera_controls.prime(self.streamers.keys())

    def prime_schedules(self) -> None:
        """Muat jadwal kustom dari Firestore sekali saat startup."""
        camera_schedules.prime(self.streamers.keys())

    def get_all_stats(self) -> list[dict[str, Any]]:
        return [s.get_stats() for s in self.streamers.values()]

    def get_source_info(self, camera_id: str) -> Optional[dict[str, Any]]:
        streamer = self.get_streamer(camera_id)
        if not streamer:
            return None
        return streamer.get_source_info()

    def set_source(self, camera_id: str, source_cfg: SourceConfig) -> Optional[dict[str, Any]]:
        streamer = self.get_streamer(camera_id)
        if not streamer:
            return None
        return streamer.reconfigure_source(source_cfg)

    def push_browser_frame(self, camera_id: str, image: np.ndarray) -> bool:
        streamer = self.get_streamer(camera_id)
        if not streamer or not streamer.source or streamer.cam.source.type != "browser":
            return False
        try:
            streamer.source.push(image)
            return True
        except Exception:
            return False

    def get_roi(self, camera_id: str) -> Optional[dict[str, Any]]:
        streamer = self.get_streamer(camera_id)
        if not streamer or not streamer.safezone_module:
            return None
        p = streamer.safezone_module.p
        return {
            "camera_id": camera_id,
            "safe_polygon": p.safe_polygon,
            "file": p.file,
            "margin_frac": p.margin_frac,
            "warn_frac": p.warn_frac,
        }

    def set_roi(self, camera_id: str, polygon: list) -> Optional[dict[str, Any]]:
        streamer = self.get_streamer(camera_id)
        if not streamer or not streamer.safezone_module:
            return None
        # Update modul yang sedang berjalan
        streamer.safezone_module.p = streamer.safezone_module.p.model_copy(update={"safe_polygon": polygon})
        streamer.safezone_module._poly_cache = {}
        # Simpan ke berkas ROI jika tersedia
        roi_file = streamer.safezone_module.p.file
        if roi_file:
            try:
                roi_path = Path(roi_file)
                if not roi_path.is_absolute():
                    roi_path = Path.cwd() / roi_path
                roi_path.parent.mkdir(parents=True, exist_ok=True)
                roi_path.write_text(json.dumps({"camera_id": camera_id, "safe_polygon": polygon}, indent=2), encoding="utf-8")
            except Exception as e:
                logger.warning(f"Gagal menyimpan ROI {camera_id} ke {roi_file}: {e}")
        return self.get_roi(camera_id)

    def acknowledge_fall(self, track_id: int, now: float) -> None:
        """Meneruskan acknowledge ke semua FallModule."""
        for s in self.streamers.values():
            if s.fall_module:
                s.fall_module.acknowledge(track_id, now)
