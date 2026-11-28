# Database Akun Safety AI (dan integrasi SIA)

Dokumen ini menjelaskan database akun Safety AI. Ada dua skenario:

- **Sekarang (aktif):** Safety AI **berdiri sendiri**. Seluruh akun ada di
  Firestore project **`safety-ai-tkbf`**, koleksi **`auth_accounts`**. Tidak
  memakai SQLite dan tidak memanggil backend SIA yang belum di-deploy.
- **Nanti (saat SIA online):** mode SIA tetap tersedia untuk berbagi akun dua
  arah; detailnya ada di bagian bawah dokumen ini.

## 0. Setup yang aktif sekarang (Firestore-only)

Konfigurasi di `.env`:

```env
AUTH_PROVIDER=firestore
AUTH_FIRESTORE_COLLECTION=auth_accounts
FIREBASE_PROJECT_ID=safety-ai-tkbf
GOOGLE_APPLICATION_CREDENTIALS=D:/Download/safety-ai-service-account.json
AUTH_LOCAL_DB=false
AUTH_SYNC_TO_SIA=false
# Registrasi guru dari halaman login diizinkan, tapi perlu verifikasi admin.
AUTH_ALLOW_REGISTRATION=true
AUTH_REQUIRE_VERIFICATION=true
# Cache akun di memory (detik) agar polling sesi tidak memboroskan kuota baca.
AUTH_FIRESTORE_CACHE_SECONDS=60
```

Kredensial Firebase-nya **sama** dengan yang dipakai `safety_alerts`, jadi tidak
perlu service account baru. Bedanya hanya koleksi yang dipakai (`auth_accounts`,
bukan `safety_alerts`).

### Kuota Firestore / error 429

Dashboard memeriksa ulang sesi pada setiap request API. Karena telemetry
di-poll tiap 2 detik, pemeriksaan ini **di-cache di memory** selama
`AUTH_FIRESTORE_CACHE_SECONDS` (default 60 detik) supaya tidak menghabiskan kuota
baca. Bila Firestore tetap mengembalikan `429 Quota exceeded`:

- akun yang sudah pernah dibaca tetap dipakai maksimal **10 menit** (dashboard
  tidak balik HTTP 500), lalu sistem **fail-closed** sampai Firestore pulih;
- akun yang belum pernah dibaca tetap ditolak — cache tidak mengarang data;
- sinkronisasi alert (`safety_alerts`) dijeda 5 menit sehingga tidak terjadi
  badai retry yang memperparah kuota. Event tetap tersimpan di JSONL lokal.

Bila kuota harian project habis, tunggu reset kuota Firebase atau naikkan paket
Firestore. Naikkan `AUTH_FIRESTORE_CACHE_SECONDS` (mis. `300`) bila ingin
mengurangi baca lebih jauh.

### Membuat akun admin pertama

Registrasi publik **tidak bisa** membuat admin. Buat akun admin lewat CLI:

```powershell
.venv\Scripts\python.exe tools/create_admin.py --email admin@sekolah.id --name "Admin Sekolah"
# kata sandi akan ditanyakan interaktif (minimal 6 karakter)
```

Untuk mereset kata sandi akun yang sudah ada, tambahkan `--force`. Hasilnya
langsung tersimpan di Firestore `auth_accounts` (hash PBKDF2 saja).

### Alur guru baru

1. Di halaman `/login`, klik **Daftar sebagai Guru**, isi nama/email/kata sandi.
2. Akun tersimpan di `auth_accounts` dengan `role: "guru"` dan
   `is_verified: false`. Percobaan login ditolak dengan kode
   `ACCOUNT_NOT_VERIFIED` (HTTP 403).
3. Admin login, buka menu **Manajemen Akun** di dropdown pengguna, lalu klik
   **Verifikasi** pada baris akun tersebut.
4. Guru bisa login. Admin juga bisa membatalkan verifikasi atau menghapus akun.
   Peran/verifikasi dicek ulang dari Firestore pada setiap request, jadi cookie
   lama langsung tidak berlaku setelah akun dicabut/dihapus.

Menu manajemen akun hanya muncul untuk `role: admin`.

### endpoint yang dipakai

| Endpoint | Fungsi |
|---|---|
| `POST /api/auth/login` | Login memakai email/username + kata sandi dari Firestore |
| `POST /api/auth/logout` | Hapus cookie sesi |
| `GET /api/auth/me` | Sesi saat ini (termasuk `is_verified`) |
| `POST /api/auth/register` | Registrasi publik: **selalu guru**, menunggu verifikasi admin |
| `POST /api/auth/password` | Ganti kata sandi (admin/pengguna login) |
| `GET /api/auth/accounts` | Daftar akun tanpa hash (admin) |
| `POST /api/auth/admin/accounts` | Admin membuat akun admin/guru yang langsung aktif |
| `POST /api/auth/admin/accounts/{uid}/verification` | Admin menyetujui (`true`) atau mencabut (`false`) verifikasi |
| `DELETE /api/auth/admin/accounts/{uid}` | Admin menghapus akun (akun sendiri tidak boleh) |
| `GET /api/auth/status` | Status: `mode=firestore`, `backend=firestore`, jumlah akun |

Endpoint `sync` dan `import` memang ada, tetapi dalam mode `firestore`
sinkronisasi SIA nonaktif (`sync_to_sia=false`) sehingga keduanya melaporkan
`enabled: false`. Itu normal.

## 1. Ringkasan (mode SIA, untuk nanti)

Sebelumnya dashboard Safety AI hanya menitipkan autentikasi ke backend SIA
(`AUTH_PROVIDER=sia_api`). Artinya, bila backend SIA mati, tidak ada yang bisa
login. Sekarang ada dua lapis:

| Lapis | Lokasi | Fungsi |
|---|---|---|
| **Database lokal Safety AI** | `data/auth/accounts.db` (SQLite) | Menyimpan salinan akun + hash kata sandi. Dipakai saat SIA tidak bisa dihubungi. |
| **Database SIA** | Firestore project SIA (`_auth_accounts`, `users`, `profiles`) | Sumber akun sekolah. Ditulis balik agar akun buatan Safety AI bisa dipakai di SIA. |

Kata sandi **tidak pernah** disimpan mentah. Yang disimpan hanya hash
`pbkdf2_sha256$<iterasi>$<saltHex>$<digestHex>` yang formatnya sama persis
dengan SIA, sehingga hash bisa diverifikasi di kedua aplikasi.

## 2. Alur login

```
Browser ──POST /api/auth/login──► Safety AI
                                     │
                                     ├─ 1. Coba SIA (API / Firestore)
                                     │      berhasil? ──► simpan/mirror ke SQLite lokal
                                     │      gagal?    ──► verifikasi hash di SQLite lokal
                                     │
Browser ◄── Set-Cookie: sia_session ─┘
```

- **Login lewat SIA berhasil** → akun dan hash kata sandi disalin ke database
  lokal (`accounts`). Login berikutnya tetap bisa diverifikasi lokal.
- **SIA mati / tidak dapat dijangkau** → Safety AI langsung memakai database
  lokal (ada *circuit breaker* `AUTH_SIA_RETRY_SECONDS` agar tidak menunggu
  timeout terus-menerus).
- **SIA menolak kredensial tetapi database lokal cocok** → login diterima
  memakai database lokal. Ini memungkinkan kata sandi yang diubah saat SIA
  offline tetap bisa dipakai, lalu disinkronkan ketika SIA kembali.
- **SSO cookie `tkbf_token`** → bila `/api/auth/me` SIA gagal dan
  `SIA_JWT_SECRET` diisi, token diverifikasi lokal (fallback).

## 3. Alur akun baru / ganti kata sandi (Safety AI → SIA)

`POST /api/auth/register` dan `POST /api/auth/password` menulis ke database
lokal lebih dulu, lalu mencoba menulis ke Firestore SIA:

```
Safety AI ──tulis──► SQLite lokal (selalu berhasil)
     │
     └──tulis──► Firestore SIA:
                   _auth_accounts/{uid}  (passwordHashHex + customClaims)
                   users/{uid}           (role, class_group, is_verified)
                   profiles/{uid}        (full_name)
```

Bila penulisan ke SIA gagal (jaringan/Firestore mati), perubahan masuk ke
tabel `sync_outbox`. Task latar belakang mencoba mengirim ulang setiap 5 menit,
atau admin bisa memicu manual lewat `POST /api/auth/sync`.

Saat server mulai dan kredensial SIA tersedia, Safety AI juga **menyalin seluruh
akun SIA** (`_auth_accounts`, hanya hash kata sandi) ke database lokal. Dengan
begitu guru yang belum pernah membuka dashboard tetap bisa login walau backend
SIA sedang mati. Salinan ulang bisa dipicu manual lewat
`POST /api/auth/import`.

Dengan begitu:

- Akun yang **dibuat di Safety AI** bisa login di website SIA (SIA membaca
  `_auth_accounts.passwordHashHex`).
- Akun yang **sudah ada di SIA** otomatis bisa login di Safety AI (mirror saat
  login pertama).
- **Ganti kata sandi di Safety AI** ikut mengubah hash di Firestore SIA.

> Catatan: SIA juga membuat user di Firebase Authentication saat registrasi
> normal. Safety AI menulis ke `_auth_accounts` (jalur utama verifikasi login
> SIA) sehingga tidak wajib membuat user Firebase Auth. Bila sekolah juga
> memakai reset password lewat Firebase, buat user Firebase Auth lewat panel
> SIA atau backend SIA.

## 4. Konfigurasi

Tambahkan ke `.env` (lihat juga `.env.example`):

```env
# Database lokal
AUTH_LOCAL_DB=true
AUTH_LOCAL_DB_PATH=data/auth/accounts.db

# Sinkronisasi balik ke Firestore SIA
AUTH_SYNC_TO_SIA=true
AUTH_SYNC_ITERATIONS=100000
AUTH_SYNC_CLASS_GROUP=TK-A
AUTH_SYNC_ROOM_ID=room-kelas-a

# Registrasi: false = hanya admin yang login; true = registrasi mandiri
AUTH_ALLOW_REGISTRATION=false

# Timeout & circuit breaker
AUTH_SIA_TIMEOUT_SECONDS=5
AUTH_SIA_RETRY_SECONDS=30
```

Agar penulisan ke SIA aktif, isi kredensial project SIA (bukan project
`safety_alerts`):

```env
SIA_GOOGLE_APPLICATION_CREDENTIALS=/secrets/sia-service-account.json
SIA_FIREBASE_PROJECT_ID=tk-bina-fitrah-dev
# atau tanpa file:
# SIA_FIREBASE_CLIENT_EMAIL=firebase-adminsdk-...@tk-bina-fitrah-dev.iam.gserviceaccount.com
# SIA_FIREBASE_PRIVATE_KEY="-----BEGIN PRIVATE KEY-----\n...\n-----END PRIVATE KEY-----\n"
```

Jika `AUTH_SYNC_TO_SIA=true` tetapi kredensial SIA belum diisi, Safety AI tetap
berjalan normal; perubahan hanya menumpuk di outbox lokal sampai kredensial
dipasang.

## 5. Deploy: tidak lagi bergantung folder lokal

Saat masih di laptop, SIA berjalan dari folder hasil clone
(`D:\Code\Website-TK-Bina-Fitrah-`). Di server produksi folder itu tidak ada,
dan itu tidak masalah karena Safety AI tidak membaca folder tersebut. Yang
dipakai hanya **URL API** dan **kredensial Firestore**:

```env
# Ganti localhost dengan URL backend SIA yang sudah di-deploy
SIA_AUTH_API_URL=https://sia.sekolah.example

# Kredensial Firestore project SIA (sama dengan yang dipakai backend SIA)
SIA_GOOGLE_APPLICATION_CREDENTIALS=/secrets/sia-service-account.json
SIA_FIREBASE_PROJECT_ID=tk-bina-fitrah-dev
```

Selama project ID + service account SIA sama, database akun tetap sama walau
backend SIA berjalan di mesin lain. `data/auth/accounts.db` adalah milik Safety
AI sendiri dan tidak perlu ikut di-deploy (dibuat otomatis saat pertama jalan).

> **Penting:** jangan arahkan `SIA_GOOGLE_APPLICATION_CREDENTIALS` ke service
> account project `safety-ai-tkbf` bila project SIA berbeda. Service account
> harus punya akses ke project SIA (`tk-bina-fitrah-dev`). Bila sekolah memang
> memakai satu project Firebase untuk keduanya, satu service account yang sama
> bisa dipakai untuk `GOOGLE_APPLICATION_CREDENTIALS` dan
> `SIA_GOOGLE_APPLICATION_CREDENTIALS`.

## 6. Endpoint baru

| Endpoint | Akses | Keterangan |
|---|---|---|
| `POST /api/auth/register` | admin (atau publik bila `AUTH_ALLOW_REGISTRATION=true`) | Buat akun lokal + sinkron ke SIA |
| `POST /api/auth/password` | pengguna login | Ganti kata sandi lokal + SIA |
| `POST /api/auth/sync` | admin | Kirim ulang outbox ke SIA |
| `GET /api/auth/status` | admin | Status database lokal, outbox, dan koneksi SIA |
| `GET /api/auth/accounts` | admin | Daftar akun di database lokal (tanpa hash) |

Contoh registrasi oleh admin:

```bash
curl -b cookies.txt -X POST http://localhost:8000/api/auth/register \
  -H "Content-Type: application/json" \
  -d '{"email":"guru.baru@gmail.com","password":"rahasia123","name":"Guru Baru","role":"guru"}'
```

Contoh cek status sinkronisasi:

```bash
curl -b cookies.txt http://localhost:8000/api/auth/status
```

## 7. Keamanan

- Database lokal hanya menyimpan hash PBKDF2, bukan kata sandi mentah.
- File `data/auth/accounts.db` sudah masuk `.gitignore`. Jangan commit.
- Batasi akses file database ke user yang menjalankan server.
- `AUTH_SECRET` tetap wajib diganti di produksi; cookie sesi ditandatangani
  HMAC-SHA256.
- Registrasi mandiri default **mati**. Bila diaktifkan, siapa pun yang bisa
  menjangkau endpoint dapat membuat akun `guru`; gunakan hanya di jaringan
  internal atau tambahkan verifikasi admin.
- Fallback lokal berarti kata sandi lama masih bisa dipakai sampai perubahan
  dari SIA tersinkron. Ini trade-off yang disengaja agar dashboard tetap
  berjalan saat SIA mati. Untuk memaksa SIA sebagai satu-satunya sumber,
  kosongkan `AUTH_LOCAL_DB_PATH` atau set `AUTH_LOCAL_DB=false`.

## 8. Pemecahan masalah

| Gejala | Penyebab / solusi |
|---|---|
| Login gagal saat SIA mati | Pastikan `AUTH_LOCAL_DB=true` dan pengguna pernah berhasil login saat SIA hidup (agar hash tersimpan). |
| `POST /api/auth/sync` melaporkan `enabled: false` | Kredensial Firestore SIA belum diisi; isi `SIA_GOOGLE_APPLICATION_CREDENTIALS` atau `SIA_FIREBASE_CLIENT_EMAIL`/`SIA_FIREBASE_PRIVATE_KEY`. |
| Akun buatan Safety AI tidak bisa login di SIA | Cek `GET /api/auth/status` → `pending_sync`. Jalankan `POST /api/auth/sync`, lalu pastikan service account punya izin tulis ke project SIA. |
| `PermissionDenied` saat sync | Service account bukan milik project SIA atau tidak punya role Firestore yang sesuai. |
| Login terasa lambat saat SIA mati | Turunkan `AUTH_SIA_TIMEOUT_SECONDS`; circuit breaker akan melewati SIA selama `AUTH_SIA_RETRY_SECONDS`. |
| Data lokal ingin di-reset | Hentikan server, hapus `data/auth/accounts.db` (akun akan ter-mirror lagi saat login berikutnya). |
