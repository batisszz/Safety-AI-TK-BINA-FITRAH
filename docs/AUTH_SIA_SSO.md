# Autentikasi Dashboard Safety AI — Integrasi SIA TK Bina Fitrah

Dashboard Safety AI memiliki akun sendiri. Saat ini SIA belum di-deploy, jadi
yang **aktif dipakai** adalah `AUTH_PROVIDER=firestore`: seluruh akun disimpan
di Firestore project `safety-ai-tkbf` (koleksi `auth_accounts`), tanpa SQLite
dan tanpa memanggil backend SIA.

Jika SIA sudah online, mode `sia_api` / `sia_firestore` bisa dipakai untuk
berbagi akun dua arah (akun SIA ↔ Safety AI) dan login tetap jalan walau SIA
mati lewat database lokal. Detail lengkap ada di
[`AUTH_SHARED_DATABASE.md`](AUTH_SHARED_DATABASE.md).

## 1. Fakta sistem SIA yang dipakai

Sumber: repository `Website-TK-Bina-Fitrah-` (backend Express + Firestore, frontend React).

| Hal | Nilai |
|---|---|
| Koleksi pengguna | `users` (`user_id`, `email`, `username`, `username_aliases`, `role`, `is_verified`, …) |
| Kredensial | `_auth_accounts` (`uid`, `email`, `username`, `usernameAliases`, `passwordHashHex`) |
| Profil | `profiles` (`user_id`, `full_name`, …) |
| Peran | `admin`, `teacher`, `parent` — **`teacher` = guru** |
| Hash kata sandi | `pbkdf2_sha256$<iterasi>$<saltHex>$<digestHex>` (100.000 iterasi, salt 16 byte, 32 byte digest) + format legacy (salt statis, 1000 iterasi) |
| Cookie sesi SIA | `tkbf_token`, JWT HS256, HttpOnly, SameSite=Lax, 24 jam |
| Endpoint SIA | `POST /api/auth/login`, `GET /api/auth/me`, `POST /api/auth/logout` |

Peran `parent` **ditolak** oleh dashboard. Peran `teacher` ditampilkan sebagai `guru`.

## 2. Mode integrasi

Pilih lewat `AUTH_PROVIDER`:

### `firestore` (aktif sekarang)

Akun Safety AI disimpan penuh di Firestore `safety-ai-tkbf`, koleksi
`auth_accounts`. Tidak ada SQLite dan tidak ada panggilan ke SIA. Buat akun
admin pertama dengan `python tools/create_admin.py --email ...`. Guru mendaftar
sendiri lewat halaman `/login`, lalu menunggu verifikasi admin di menu
**Manajemen Akun**.

### `local` (opsional)

Akun disimpan di SQLite `data/auth/accounts.db`, juga tanpa SIA.

### `sia_api` (untuk nanti, setelah SIA di-deploy)

Dashboard tidak perlu kredensial Firestore SIA. Saat login, permintaan diteruskan ke `POST /api/auth/login` milik SIA; SIA yang memverifikasi kata sandi dan mengembalikan JWT.

```env
AUTH_PROVIDER=sia_api
SIA_AUTH_API_URL=http://localhost:3000
```

Alur:

```
Browser ──POST /api/auth/login (email, kata sandi)──► Safety AI
                                                     │
                                                     ├─POST /api/auth/login──► SIA backend
                                                     │◄── { token, user } ─────
                                                     │
Browser ◄── Set-Cookie: sia_session (HttpOnly) ──────┘
```

Jika browser sudah memiliki cookie `tkbf_token` dari website SIA (origin sama-site), `GET /api/auth/me` pada Safety AI meneruskannya ke `GET /api/auth/me` SIA dan **menukarnya otomatis** menjadi `sia_session`. Ini jalur SSO tanpa meminta kata sandi lagi.

### `sia_firestore` (shared database)

Safety AI membaca langsung Firestore project SIA dengan service account tersendiri dan memverifikasi PBKDF2 sendiri (kompatibel penuh dengan hash SIA).

```env
AUTH_PROVIDER=sia_firestore
SIA_GOOGLE_APPLICATION_CREDENTIALS=C:/secrets/sia-service-account.json
# atau:
# SIA_FIREBASE_CLIENT_EMAIL=...
# SIA_FIREBASE_PRIVATE_KEY="-----BEGIN PRIVATE KEY-----\n...\n-----END PRIVATE KEY-----\n"
SIA_FIREBASE_PROJECT_ID=tk-bina-fitrah-dev
```

> Project Firebase Safety AI (`safety-ai-tkbf`) **berbeda** dengan project SIA. Kredensial `GOOGLE_APPLICATION_CREDENTIALS` yang dipakai untuk `safety_alerts` tidak dapat membaca `users`/`_auth_accounts` SIA.

### `sia_jwt` (validasi lokal)

Safety AI memverifikasi tanda tangan `tkbf_token` dengan `JWT_SECRET` yang sama seperti SIA. Tidak ada panggilan jaringan, cocok bila backend SIA tidak dapat dijangkau dari server AI. Peran diambil dari klaim JWT, jadi perubahan peran di Firestore baru terasa setelah token SIA diperbarui.

```env
AUTH_PROVIDER=sia_jwt
SIA_JWT_SECRET=<nilai JWT_SECRET di backend SIA>
```

Mode ini hanya mendukung SSO dari `tkbf_token`; untuk login dengan kata sandi tetap gunakan `sia_api` atau `sia_firestore`.

## 3. Konfigurasi sesi dashboard

```env
AUTH_SECRET=ganti-dengan-rahasia-sesi-acak-minimal-32-karakter
AUTH_COOKIE_NAME=sia_session
AUTH_SESSION_HOURS=12
AUTH_COOKIE_SECURE=false          # true bila sudah HTTPS
AUTH_COOKIE_SAMESITE=lax
AUTH_ALLOWED_ROLES=admin,guru
AUTH_ALLOWED_ORIGINS=http://localhost:3000,http://localhost:8000
```

- `AUTH_SECRET` wajib diganti di produksi. Tanpa itu, server hanya mencetak peringatan dan memakai kunci pengembangan.
- Karena memakai cookie, CORS tidak lagi `*`. Tambahkan origin website SIA/dashboard ke `AUTH_ALLOWED_ORIGINS`.
- Port tidak memengaruhi cookie/SameSite, sehingga `localhost:3000` → `localhost:8000` tetap dianggap sama-site. Untuk produksi, taruh kedua aplikasi di domain yang sama (`sia.sekolah...` dan `ai.sekolah...` atau di bawah satu reverse proxy).

## 4. Endpoint

| Endpoint | Keterangan |
|---|---|
| `GET /login` | Halaman masuk (publik) |
| `POST /api/auth/login` | Verifikasi kredensial SIA (fallback database lokal), menetapkan `sia_session` |
| `POST /api/auth/logout` | Menghapus `sia_session` (tidak mencabut sesi SIA) |
| `GET /api/auth/me` | Sesi saat ini; juga menjadi jalur pertukaran SSO `tkbf_token` |
| `POST /api/auth/register` | Buat akun lokal + sinkron ke SIA (admin, atau publik bila diizinkan) |
| `POST /api/auth/password` | Ganti kata sandi lokal + SIA |
| `POST /api/auth/sync` | Kirim ulang outbox sinkronisasi (admin) |
| `POST /api/auth/import` | Salin seluruh akun SIA ke database lokal (admin) |
| `GET /api/auth/status` | Status database lokal & sinkronisasi (admin) |
| `GET /api/auth/accounts` | Daftar akun lokal tanpa hash (admin) |
| `GET /` , `/index.html` | Dashboard; tanpa sesi → 303 ke `/login?next=/` |
| `GET /api/health`, `/docs` | Publik untuk monitoring |
| Semua `/api/…` lainnya | Dilindungi (termasuk `/api/alerts/events` SSE, MJPEG, ROI, snapshot) |

Contoh:

```bash
curl -i -c cookies.txt -X POST http://localhost:8000/api/auth/login \
  -H "Content-Type: application/json" \
  -d '{"identifier":"admin@gmail.com","password":"demo12345"}'

curl -b cookies.txt http://localhost:8000/api/auth/me
curl -b cookies.txt http://localhost:8000/api/alerts/events   # SSE
```

Ketika API diakses dari origin lain, frontend memakai `credentials: "include"` pada `fetch` dan `withCredentials: true` pada `EventSource` (sudah diterapkan di `web/js/app.js`).

## 5. Verifikasi cepat

```bash
pytest tests/test_auth.py -q
```

Tes mencakup: pembuatan/verifikasi token sesi, penolakan peran `parent`, kompatibilitas hash PBKDF2 SIA, verifikasi JWT HS256, cookie HttpOnly, RBAC pada REST dan SSE, serta pertukaran SSO `tkbf_token`.

## 6. Pemecahan masalah

| Gejala | Penyebab / solusi |
|---|---|
| `SIA_AUTH_API_URL belum dikonfigurasi` | Isi `SIA_AUTH_API_URL` saat `AUTH_PROVIDER=sia_api`. |
| `Kredensial Firestore SIA belum dikonfigurasi` | Isi `SIA_GOOGLE_APPLICATION_CREDENTIALS` atau pasangan `SIA_FIREBASE_CLIENT_EMAIL`/`SIA_FIREBASE_PRIVATE_KEY`. |
| `Akses dashboard hanya untuk peran admin dan guru` | Akun login berperan `parent`; gunakan akun `admin` atau `teacher`. |
| `Akun Anda belum diverifikasi` | `is_verified` false di Firestore `users`; verifikasi lewat panel admin SIA. |
| SSE langsung terputus (401) | Cookie belum dikirim; pastikan `withCredentials: true` dan origin terdaftar di `AUTH_ALLOWED_ORIGINS`. |
| Login SIA berhasil, dashboard tetap ke `/login` | Pastikan kedua aplikasi masih sama-site dan cookie `tkbf_token` terkirim ke Host yang sama; periksa `SIA_AUTH_COOKIE_NAME`. |
| Peringatan `AUTH_SECRET belum diatur` | Tambahkan `AUTH_SECRET` ke `.env` dan restart server. |
