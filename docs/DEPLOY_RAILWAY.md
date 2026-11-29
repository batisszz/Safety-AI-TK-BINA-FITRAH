# Deploy Safety AI ke Railway

Dashboard, API, SSE, dan stream MJPEG dilayani oleh **satu proses FastAPI**
yang sama. Jangan menjalankan `web/server.js` di Railway — itu hanya server
statis untuk pengembangan lokal (sudah ada proxy `/api/*` ke `:8000`, tapi tetap
tidak dipakai di produksi). `/api/health` **hanya** ada di server Python:
bila Anda menjalankan `python -m http.server --directory web` atau membuka
`http://localhost:3000/api/health`, hasilnya pasti **404**, bukan masalah
Firebase. Cek `http://localhost:8000/api/health` — atau `/health`, alias yang
sengaja ditambahkan untuk healthcheck. Keduanya sudah 200.

## 1. Build & start

`Procfile` sudah berisi:

```
web: PYTHONPATH=src python -m safety_ai.api.server --host 0.0.0.0
```

Server membaca `PORT` dari environment (disuntik Railway), default `8000`
untuk lokal. `runtime.txt` mengunci Python 3.12. **Jangan menambah worker**
(`uvicorn --workers`): state kamera, broadcaster SSE, dan cache read ada di
memory per proses, sehingga beberapa worker akan terpisah-pisah.

## 2. Variable Railway yang WAJIB

Masukkan lewat Railway → Variables. `.env` tidak ikut terdeploy.

| Variable | Nilai |
|---|---|
| `AUTH_PROVIDER` | `firestore` |
| `AUTH_LOCAL_DB` | `false` |
| `AUTH_SYNC_TO_SIA` | `false` |
| `AUTH_FIRESTORE_COLLECTION` | `auth_accounts` |
| `AUTH_FIRESTORE_CACHE_SECONDS` | `300` |
| `AUTH_ALLOW_REGISTRATION` | `true` (atau `false` jika hanya admin yang boleh membuat akun) |
| `AUTH_REQUIRE_VERIFICATION` | `true` |
| `AUTH_PROTECTED_EMAILS` | `admin@safety.ai.local,admin@safetyai.local` — admin utama tidak bisa di-unverify/dihapus |
| `AUTH_SECRET` | string acak ≥32 karakter, jangan pakai placeholder |
| `AUTH_COOKIE_SECURE` | `true` (Railway HTTPS) |
| `AUTH_COOKIE_SAMESITE` | `lax` (atau `none` bila UI di domain lain) |
| `AUTH_ALLOWED_ORIGINS` | domain Railway/custom domain, **tanpa** localhost |
| `FIREBASE_ENABLED` | `true` |
| `FIREBASE_BACKEND` | `firestore` |
| `FIREBASE_PROJECT_ID` | `safety-ai-tkbf` |
| `FIREBASE_COLLECTION` | `safety_alerts` |
| `FIREBASE_SERVICE_ACCOUNT_JSON` | service account Safety AI, **satu baris JSON** |
| `FIREBASE_ALERT_CACHE_SECONDS` | `300` |

### Kredensial Firebase

Jangan pernah memakai `GOOGLE_APPLICATION_CREDENTIALS=D:/Download/...` di
Railway. Di Firebase Console → Project Settings → Service Accounts →
Generate new private key, lalu minify JSON menjadi satu baris dan simpan sebagai
`FIREBASE_SERVICE_ACCOUNT_JSON`. Kode lebih memilih JSON ini daripada path file.

Setelah deploy, cek log. Jika ada `[FIREBASE] tidak aktif (...)` atau
`[AUTH] Gagal membuka database akun`, berarti kredensial belum terbaca.

Buat admin pertama lewat Railway shell:

```bash
python tools/create_admin.py --email admin@sekolah.id --name "Admin Sekolah"
```

## 3. Kamera di cloud

Webcam (`index: 0`) tidak ada di Railway. Pakai salah satu:

- **Browser source** — kamera HP mengirim frame ke
  `POST /api/cameras/{id}/source/frame`. Upload dibatasi **~3 frame/detik**,
  canvas 640×480, dan decode dilakukan di threadpool supaya tidak membekukan
  SSE/MJPEG.
- **RTSP** — URL harus bisa dijangkau dari container Railway (bukan
  `rtsp://localhost:8554/...`).

`configs/default.yaml` sudah memakai profil hemat CPU:

| Kamera | Model | `imgsz` | `fps` | `threads` |
|---|---|---:|---:|---:|
| `cam_kelas_a` | `yolov8n-pose` | 320 | 4 | 1 |
| `cam_gerbang` | `yolov8n` | 320 | 3 | 1 |

Nilai bisa ditimpa lewat environment: `FALL_IMGSZ`, `FALL_FPS`, `ZONE_IMGSZ`,
`ZONE_FPS`, `INFER_THREADS`, `SNAPSHOTS`. `infer.fps` sekarang menjadi batas
atas yang **benar-benar ditegakkan** untuk semua sumber (termasuk browser), dan
gerbang `should_infer()` dari modul dipakai juga di jalur web — adegan diam
tidak menjalankan YOLO.

MJPEG hanya mengirim JPEG yang benar-benar baru (maksimal sesuai FPS inferensi),
dan frame dikirim dalam versi ≤640 px lebar. Snapshot default mati.

### Jadwal & ON/OFF kamera

- `cam_kelas_a` hanya aktif **06.00–13.00 WIB** (`active_hours` di
  `configs/default.yaml`). `cam_gerbang` tidak punya jadwal, jadi aktif 24 jam.
- Admin dan guru bisa mematikan/menyalakan kamera lewat tombol di atas video.
  Status disimpan di koleksi Firestore `camera_controls` (dokumen per
  `camera_id`: `enabled`, `updated_at`, `updated_by`), bukan di filesystem.
- **Mati manual bersifat mutlak** dan mengalahkan jadwal. Saat mati, thread
  berhenti membaca frame/menjalankan AI, buffer JPEG dikosongkan, dan
  `stream`/`frame`/`source`/`ROI` balas 403 untuk semua pengguna.
- Karena Railway hanya satu proses, cache status kamera di memory langsung
  tersinkron setelah toggle; request berikutnya tetap membaca Firestore bila
  proses restart.

## 4. Kuota Firestore

Dua cache di memory bekerja sama:

- `AUTH_FIRESTORE_CACHE_SECONDS=300` — sesi dicek ulang tiap request tapi akun
  dibaca dari Firestore maksimal sekali per 5 menit.
- `FIREBASE_ALERT_CACHE_SECONDS=300` — `safety_alerts` di-query sekali per
  5 menit, dengan `limit` di sisi server.

`/api/health`, `/api/stats`, dan ringkasan `/api/alerts` **tidak** melakukan
baca Firestore; memakai cache lokal. Total baca turun dari ~53k/hari menjadi
kisaran 1–3k/hari untuk pemakaian normal.

Selama kuota 429, akun yang sudah pernah dibaca tetap dipakai maksimal 10 menit
lalu sistem fail-closed; sinkronisasi alert dijeda 5 menit agar tidak terjadi
badai retry.

## 5. Storage ephemeral

`outputs/`, `snapshots/`, dan `data/auth/*.db` akan hilang saat restart. Ini
disengaja: Firestore adalah sumber kebenaran untuk akun dan alert. Jangan
mengaktifkan `AUTH_PROVIDER=local` di Railway kecuali sudah mount volume dan
mengarahkan `AUTH_LOCAL_DB_PATH` ke volume tersebut.

## 6. Healthcheck

Railway → Settings → Healthcheck Path: `/health` (alias) atau `/api/health`.
Keduanya balas `200` dan **tidak** membaca Firestore. Jangan pakai `/health`
ke static server — endpoint hanya ada di proses Python.

## 7. Verifikasi cepat

```bash
curl https://<app>.up.railway.app/api/health
curl -b cookies.txt https://<app>.up.railway.app/api/cameras
```

Di `/api/cameras`, perhatikan `fps` dan `latency_ms`. Bila `fps` jauh di bawah
target, turunkan `FALL_FPS`/`ZONE_FPS` atau naikkan `imgsz` hanya bila CPU
masih punya headroom.
