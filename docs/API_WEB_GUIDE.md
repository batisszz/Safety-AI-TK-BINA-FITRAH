# Panduan Integrasi API & Web Dashboard Safety AI

Dokumen ini menjelaskan implementasi API di dalam `safety-ai` serta website monitoring terpisah untuk menampilkan video stream deteksi (Fall Detection dan Safe Zone) beserta penerimaan alert secara real-time.

---

## 1. Arsitektur Sistem

```
+---------------------------------------------------------------------------------+
|                                KOMPUTER LOKAL AI                                |
|                                                                                 |
|  [ Kamera Kelas A ] ----> YOLOv8-Pose + ByteTrack ----> FallModule              |
|  [ Kamera Gerbang ] ----> YOLOv8 + ROI Geometri   ----> SafeZoneModule          |
|                                                              |                  |
|                                                              v                  |
|                                                         AlertManager            |
|                                                              |                  |
|                                                              v                  |
|                                                    BroadcasterSink              |
|                                                              |                  |
|                                      +-----------------------+---------------+  |
|                                      |                                       |  |
|                                      v                                       v  |
|                                 AlertStore (In-Memory)               EventBroadcaster   |
|                                      |                                       |  |
|  +-----------------------------------+---------------------------------------+  |
|  |                           FASTAPI SERVER (safety_ai.api.server)               |
|  |  - GET  /api/cameras/{id}/stream  (Multipart MJPEG Stream)                   |
|  |  - GET  /api/alerts/events        (Server-Sent Events / SSE)                 |
|  |  - GET  /api/alerts               (REST API Riwayat Alert)                   |
|  |  - POST /api/alerts/{id}/ack      (Verifikasi Guru / Acknowledge)            |
|  |  - GET  /api/snapshots/{path}     (Akses Gambar Bukti Insiden)               |
|  |  - Login SIA + cookie HttpOnly (admin/guru), CORS origin terbatas            |
|  |  - POST /api/auth/login, GET /api/auth/me  (SSO via tkbf_token)              |
+--+---------------------------------------------------------------------------+--+
                                       ^
                                       | HTTP / SSE / MJPEG
+--------------------------------------+------------------------------------------+
|                       WEBSITE MONITORING TERPISAH                               |
|                                                                                 |
|  [ Kamera 1: Kelas A (Fall) ]       [ Kamera 2: Gerbang (Safe Zone) ]           |
|  - Live MJPEG Stream                - Live MJPEG Stream                         |
|  - Bounding Box & Skeleton          - Bounding Box & ROI Polygon                |
|  - Status: Normal/Suspected/Fall    - Status: Inside/Warning/Breach             |
|                                                                                 |
|  [ Panel Notifikasi Alert Real-Time ]                                           |
|  - Audio Chime Synthesizer (Web Audio API)                                      |
|  - Card Alert (Tingkat Bahaya, Kamera, Waktu, Snapshot Thumb)                   |
|  - Tombol Tindakan: Verifikasi Valid / Alarm Palsu / Selesai                     |
+---------------------------------------------------------------------------------+
```

---

## 2. Spesifikasi Endpoint API (`safety-ai`)

API berjalan secara default pada port `8000`. CORS dibatasi pada `AUTH_ALLOWED_ORIGINS` dan semua endpoint (termasuk SSE dan MJPEG) memerlukan sesi `admin`/`guru`. Detailnya ada di [`AUTH_SIA_SSO.md`](AUTH_SIA_SSO.md).

### A0. Autentikasi (wajib)

| Endpoint | Method | Keterangan |
|---|---|---|
| `/login` | `GET` | Halaman masuk + tombol **Daftar sebagai Guru** |
| `/api/auth/login` | `POST` | Login dengan akun Safety AI, menetapkan cookie `sia_session` |
| `/api/auth/me` | `GET` | Info sesi (termasuk `is_verified`); menukar cookie SIA bila mode SSO aktif |
| `/api/auth/logout` | `POST` | Menghapus sesi dashboard |
| `/api/auth/register` | `POST` | Registrasi publik: selalu `guru`, menunggu verifikasi admin |
| `/api/auth/accounts` | `GET` | Daftar akun (admin) |
| `/api/auth/admin/accounts` | `POST` | Admin membuat akun admin/guru yang langsung aktif |
| `/api/auth/admin/accounts/{uid}/verification` | `POST` | Admin menyetujui/mencabut verifikasi (`{"verified": true/false}`) |
| `/api/auth/admin/accounts/{uid}` | `DELETE` | Admin menghapus akun |

Frontend memakai `fetch(..., { credentials: "include" })` dan `new EventSource(url, { withCredentials: true })` agar cookie ikut terkirim.

### A. Video Streaming & Frame
| Endpoint | Method | Keterangan |
|---|---|---|
| `/api/cameras` | `GET` | Status, FPS, latency, `mode`, `reason`, `in_schedule`, `schedule_start`, `updated_by`, dan `updated_at` tiap kamera |
| `/api/cameras/controls` | `GET` | Mode kontrol semua kamera dari Firestore |
| `/api/cameras/{camera_id}/control` | `GET` | Mode kontrol satu kamera |
| `/api/cameras/{camera_id}/control` | `POST` | Atur `mode`: `auto` (ikuti jadwal), `off` (mati manual), `on` (override admin di luar jadwal). Field lama `enabled` masih diterima: `false` = `off`, `true` = `auto` |
| `/api/cameras/{camera_id}/schedule` | `POST` | Atur jadwal per kamera: `{"start":"07:30","end":"15:00"}`, `{"always":true}` untuk 24 jam, atau `{"reset":true}` untuk kembali ke jadwal bawaan. Tersimpan di Firestore `camera_schedules` |
| `/api/cameras/{camera_id}/stream` | `GET` | Aliran video MJPEG (`multipart/x-mixed-replace`) dengan anotasi; 403 bila kamera mati |
| `/api/cameras/{camera_id}/frame` | `GET` | Frame JPEG terbaru; 403 bila kamera mati |
| `/api/cameras/{camera_id}/source` | `GET` / `POST` | Lihat/ganti sumber kamera (`file`, `webcam`, `rtsp`, `browser`) |
| `/api/cameras/{camera_id}/roi` | `GET` / `POST` | Lihat/simpan poligon ROI safe zone (kamera gerbang) |
| `/api/sources/videos` | `GET` | Daftar file video di `data/raw` dan `data` untuk sumber & playback |
| `/api/playback/videos/{path}` | `GET` | Putar file rekaman; path dibatasi hanya di dalam `data/raw` atau `data` |

Aturan kontrol kamera:

- Default `auto`: kelas aktif **06.00–13.00 WIB**, gerbang **24 jam**.
- `off` paling mutlak, mengalahkan jadwal maupun `on`; tersimpan di Firestore.
- `on` hanya untuk role `admin`; dipakai untuk menyalakan kelas di luar 06.00–13.00 WIB.
  Jadwal tidak diubah — kamera lain tetap otomatis.
- `POST {"mode":"off"}` mematikan; `{"mode":"auto"}` menghapus override;
  `{"mode":"on"}` menyalakan manual di luar jadwal.
- Respons 403 memakai `detail.code`: `CAMERA_MANUALLY_OFF` atau
  `CAMERA_OUT_OF_SCHEDULE`, disertai pesan alasan. Overlay frame dashboard
  menampilkan alasan yang sama (dimatikan oleh siapa / jadwal kapan kembali aktif).

### B. Alerts & Server-Sent Events (SSE)
| Endpoint | Method | Keterangan |
|---|---|---|
| `/api/alerts/events` | `GET` | SSE stream real-time. Browser mendengarkan event `alert` dan `alert_updated` |
| `/api/alerts` | `GET` | Mengambil riwayat alert (query: `camera_id`, `alert_type`, `level`, `status`, `limit`) |
| `/api/alerts/{event_id}/acknowledge` | `POST` | Memverifikasi alert (`Acknowledged`, `False Alarm`, `Resolved`) dan memanggil `FallModule.acknowledge()` |

> Endpoint uji alert sengaja tidak ada: alert hanya berasal dari deteksi AI nyata.

### C. Snapshot & Sistem
| Endpoint | Method | Keterangan |
|---|---|---|
| `/api/snapshots/{snapshot_path}` | `GET` | Menyajikan berkas JPEG snapshot kejadian |
| `/api/health` | `GET` | Status online, uptime, dan jumlah kamera aktif |
| `/api/stats` | `GET` | Telemetri CPU, memori, FPS per kamera, dan total alert |

---

## 3. Cara Menjalankan

### Opsi 1: Menjalankan Sekaligus (All-in-One — Direkomendasikan)
FastAPI sudah dikonfigurasi untuk menyajikan website statis langsung dari folder `web/`:

```bash
# Aktifkan virtual environment
.venv\Scripts\activate

# Jalankan server
python -m safety_ai.api.server --port 8000
```
Buka browser di: **`http://localhost:8000/`**

---

### Opsi 2: Menjalankan Website Terpisah (Multi-Process)
Jika Anda ingin website dijalankan di server terpisah (misalnya port 3000):

**Terminal 1 — Modul AI & API (`safety-ai`):**
```bash
.venv\Scripts\activate
python -m safety_ai.api.server --port 8000
```

**Terminal 2 — Website Terpisah:**
```bash
# Direkomendasikan: Node server (static + proxy /api/* ke :8000)
node web/server.js
# Ganti target API bila perlu: SAFETY_API_URL=http://127.0.0.1:9000 node web/server.js
```
Buka browser di: **`http://localhost:3000/`**, lalu cek **`http://localhost:3000/api/health`** — harus `200`.

> ⚠️ Jangan pakai `python -m http.server 3000 --directory web` untuk opsi ini:
> server itu hanya menyajikan file statis, jadi `/api/health`, `/api/auth/*`, dan
> `/api/cameras` akan **404**. Endpoint API dimiliki server Python di port 8000.
> Bila server Python belum jalan, `node web/server.js` membalas `503` dengan
> petunjuk menjalankannya, bukan 404.

Website akan otomatis terhubung ke API di `http://localhost:8000`. Jika URL API berbeda, klik tombol **⚙️ API URL** di pojok kanan atas website untuk mengaturnya — pastikan tidak tersimpan `http://localhost:3000` di `localStorage.safety_api_url`, karena itu akan mengarahkan API ke server statis dan memicu 404.

---

## 4. Tampilan 2 Kamera di Website

1. **Kamera 1 (Kelas A — Fall Detection)**:
   - Menampilkan kerangka skeleton pose 17 titik sendi tubuh anak (COCO-17).
   - Bounding box dinamis sesuai status:
     - 🟢 **Hijau (NORMAL)**: Anak berdiri/beraktivitas wajar.
     - 🟡 **Kuning (DROPPING)**: Deteksi kecepatan turun tubuh tinggi.
     - 🟠 **Oranye (SUSPECTED)**: Posisi rendah berlanjut (Level 1 - Notifikasi Guru).
     - 🔴 **Merah (CONFIRMED)**: Tiarap/imobil terkonfirmasi (Level 2 - Bahaya Admin).
   - Telemetri FPS, latency inferensi model `yolov8n-pose`, dan jumlah anak terdeteksi.

2. **Kamera 2 (Gerbang Utama — Safe Zone Detection)**:
   - Menampilkan poligon area aman (arsir hijau transparan).
   - Titik acuan kaki (*foot point*) di bawah setiap anak.
   - Bounding box dinamis:
     - 🟢 **Hijau (INSIDE)**: Berada di dalam batas zona aman.
     - 🟡 **Kuning (WARNING)**: Mendekati margin batas gerbang.
     - 🔴 **Merah (BREACH)**: Melewati batas aman tanpa pendamping dewasa (Level 2).
   - Filter pendamping (*escort filter*): Membedakan anak dan dewasa pada jam antar-jemput.

---

## 5. Fitur Interaktif Web Dashboard

- **Navigasi Halaman**: Tombol ikon di kiri navbar membuka drawer sidebar berisi **Dashboard** dan **Manajemen Akun** (hanya admin). Perpindahan memakai hash `#dashboard` / `#accounts` tanpa reload; drawer tertutup otomatis setelah memilih menu atau menekan Escape.
- **Audio Chime Otomatis**: Menghasilkan suara peringatan lembut untuk Level 1 dan suara alarm bahaya untuk Level 2 menggunakan Web Audio API murni (tanpa file mp3 eksternal).
- **Verifikasi Insiden**: Guru dapat mengklik tombol "Periksa" pada kartu alert untuk melihat snapshot resolusi penuh, memasukkan nama guru piket, catatan penanganan, dan memilih status (*Verifikasi Valid / Alarm Palsu / Selesai*).
- **Kelola Kamera**: Panel kanan dashboard berisi status, mode, jadwal, dan aksi tiap kamera: nyalakan/matikan, **Jadwal**, **Playback**, **Sumber**, serta **ROI Gerbang**. Kartu tanggal/WIB dan kartu statistik (Kelas Pantauan, Anak Terdeteksi) tetap berada di luar panel seperti semula. Status dan jadwal tersimpan di Firestore sehingga tetap berlaku setelah logout/login ulang. Mati manual mengalahkan jadwal; pengguna lain tidak bisa membuka stream/frame kamera yang mati.
- **Jadwal per Kamera**: Tombol **Jadwal** membuka modal dengan dua pilihan: rentang jam mulai/selesai atau 24 jam penuh (tanpa checklist “kembali ke jadwal bawaan”). Default awal: kelas 06.00–13.00 WIB, gerbang 24 jam. API tetap menyediakan `{"reset":true}` untuk kebutuhan administratif. Frame hanya menampilkan video, overlay alasan mati, layar penuh, dan foto — tanpa badge alert di pojok frame.
- **Manajemen Akun**: Satu card berisi daftar akun, ringkasan, dan tombol **Tambah Akun** yang membuka modal terpisah.
- **Umpan Balik Tombol**: Tombol memberikan animasi tekan singkat (turun 1px + scale 0.97) saat diklik atau ditekan Enter/Space. Kecuali tombol akun di navbar: tombol itu membuka dropdown dengan animasi turun/fade dari atas dan panah chevron berputar 180°, bukan animasi tekan. Efek otomatis dimatikan bila sistem mengaktifkan `prefers-reduced-motion`; fokus keyboard dan warna teks tetap mengikuti aturan aksesibilitas.
- **Playback Rekaman**: Memutar file video dari `data/raw` / `data` melalui endpoint yang membatasi akses hanya pada folder tersebut.
