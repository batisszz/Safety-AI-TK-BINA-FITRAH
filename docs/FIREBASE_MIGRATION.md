# Migrasi `safety_alerts` ke Firebase

Panduan ini menjelaskan perpindahan penyimpanan alert dari `AlertStore` in-memory
dan file JSONL lokal ke Firebase. Implementasi ada di `src/safety_ai/firebase/`
dan `tools/migrate_alerts.py`.

## 1. Keadaan sebelum migrasi

| Komponen | Peran sebelum migrasi | Sesudah migrasi |
|---|---|---|
| `api/alerts.py::AlertStore` | Riwayat alert in-memory, maks. 500, hilang saat restart | Cache lokal + fallback saat Firebase mati |
| `events/sinks.py::Outbox` | Antrean SQLite untuk HTTP sink | Tetap dipakai, bukan pengganti Firebase |
| `outputs/<run>/events_*.jsonl` | Log event permanen di komputer sekolah | Sumber backfill + cadangan |
| Firebase `safety_alerts` | - | Sumber kebenaran riwayat alert |

Kontrak event JSON di `INTEGRATION.md` **tidak berubah**. Firebase hanya
menambahkan field manajemen (`status`, `verified_by`, `verified_at`,
`verification_note`, `created_at`, `migrated_at`, `migration_source`).

## 2. Bentuk dokumen

Koleksi Firestore: **`safety_alerts`**, ID dokumen = `event_id` (idempoten).

```json
{
  "event_id": "5f1c...-uuid-v4",
  "camera_id": "cam_kelas_a",
  "alert_type": "fall_suspected",
  "level": 1,
  "track_id": 7,
  "confidence": 0.63,
  "timestamp": "2026-11-12T09:00:12+07:00",
  "snapshot_path": null,
  "meta": {"mode": "pose", "stream_ts": 12.16},
  "status": "Unresolved",
  "created_at": "2026-11-12T09:00:12+07:00",
  "verified_by": null,
  "verified_at": null,
  "verification_note": null,
  "migrated_at": "2026-11-22T04:00:00+00:00",
  "migration_source": "outputs/20261120_103815/events_cam_kelas_a.jsonl"
}
```

Nilai `status`: `Unresolved`, `Acknowledged`, `False Alarm`, `Resolved`.
`migrated_at` dan `migration_source` hanya ada pada hasil backfill.

Untuk Realtime Database, strukturnya `/safety_alerts/{event_id}` dengan field
sama, kecuali field bernilai `null` dihilangkan (RTDB tidak menyimpan `null`).

## 3. Siapkan kredensial

```bash
pip install firebase-admin
```

Buat service account di Firebase Console → Project Settings → Service Accounts →
Generate new private key. Simpan file JSON itu **di luar git** (mis.
`C:/secrets/safety-ai-service-account.json`), lalu isi `.env`:

```env
FIREBASE_ENABLED=true
FIREBASE_BACKEND=firestore          # firestore | realtime | both
FIREBASE_PROJECT_ID=safety-ai-tk
FIREBASE_COLLECTION=safety_alerts
GOOGLE_APPLICATION_CREDENTIALS=C:/secrets/safety-ai-service-account.json
# Wajib hanya jika FIREBASE_BACKEND=realtime atau both:
FIREBASE_DATABASE_URL=https://safety-ai-tk-default-rtdb.firebaseio.com
FIREBASE_RTDB_PATH=safety_alerts
```

Alternatif tanpa file: isi `FIREBASE_SERVICE_ACCOUNT_JSON` dengan JSON service
account dalam satu baris. Jangan commit keduanya.

`firebase-admin` diimpor secara malas: server dan perintah `--dry-run` tetap
berjalan tanpa paket ini atau tanpa kredensial. Jika inisialisasi gagal, server
memakai `AlertStore` lokal dan mencetak peringatan `[FIREBASE]` ke stderr.

## 4. Backfill data lama

Langkah 1 — hitung dan periksa calon dokumen (tidak butuh Firebase):

```bash
python tools/migrate_alerts.py --dry-run
```

Dari data yang ada saat ini, perkiraannya: 2.057 event terbaca, 1.351 event
level ≥ 1, 10 di antaranya `system_health` (dilewati secara default) sehingga
1.341 calon `safety_alerts`. `zone_warning` (706 event level 0) juga dilewati.

Langkah 2 — uji 10 dokumen ke project UAT:

```bash
python tools/migrate_alerts.py --limit 10 --backend firestore \
  --collection safety_alerts_uat --report outputs/migrasi_uat.json
```

Langkah 3 — migrasi penuh (idempoten, aman dijalankan ulang):

```bash
python tools/migrate_alerts.py
# atau dengan cermin Realtime Database:
python tools/migrate_alerts.py --backend both
```

Opsi lain:

- `--events "outputs/run1/*.jsonl,outputs/run2/*.jsonl"` — batasi sumber.
- `--min-level 0 --include-system-health` — impor semua event, termasuk log.
- `--overwrite` — timpa dokumen yang sudah ada (hati-hati: status verifikasi
  lokal akan hilang).
- `--report outputs/migrasi.json` — simpan daftar `event_id` yang diproses.

Skrip melewati event tanpa `event_id` dan melakukan deduplikasi by `event_id`.
Secara default yang sudah ada di Firebase **tidak ditimpa**.

## 5. Penulisan live (alert baru)

Jalankan server seperti biasa setelah `.env` terisi:

```bash
python -m safety_ai.api.server --port 8000
```

Alurnya:

```
AlertManager -> BroadcasterSink -> AlertStore (cache, langsung untuk SSE)
                               -> FirebaseWriter (thread, retry 4x) -> Firestore/RTDB
```

- `POST /api/alerts/{event_id}/acknowledge` memperbarui status di Firebase dan
  cache lokal, lalu menyiarkan `alert_updated` lewat SSE seperti sebelumnya.
- Endpoint `GET /api/alerts` menggabungkan cache lokal dan Firebase; Firebase
  yang menang bila `event_id` sama, sehingga status verifikasi tetap konsisten.
- Snapshot tetap disimpan lokal. **Jangan mengunggah foto anak ke cloud**
  (lihat `INTEGRATION.md` bagian privasi). Field `snapshot_path` hanya path.
- Jika Firebase mati, alert tetap masuk JSONL + outbox dan tampil dari cache;
  jalankan kembali `migrate_alerts.py` setelah koneksi pulih untuk backfill.

## 6. Verifikasi

1. Firebase Console → Firestore → `safety_alerts`: cek jumlah dokumen dan
   beberapa contoh `fall_confirmed` / `zone_breach`.
2. Jalankan `python tools/migrate_alerts.py --dry-run` lagi — jumlah calon tetap
   sama, tetapi menjalankan migrasi penuh tidak menambah dokumen baru.
3. Picu alert uji dari dashboard (`⚡ Uji Jatuh`) dan cek dokumen baru muncul.
4. Klik verifikasi pada alert, lalu pastikan `status` berubah di Firebase.
5. `pytest` — seluruh test lama + `tests/test_firebase.py` harus lulus.

## 7. Catatan keamanan

- Pakai service account dengan role minimal (Firebase Admin SDK / Editor pada
  project yang dimaksud), jangan gunakan kunci owner.
- Simpan kunci disecret manager atau file dengan izin terbatas; `.env` dan
  `*.json` kredensial masuk `.gitignore`.
- Batasi aturan Firestore/RTDB agar klien web hanya membaca yang diperlukan.
  Penulisan sebaiknya tetap lewat server (Admin SDK), bukan dari browser.
- `api/server.py` saat ini membuka CORS `*`; sebelum produksi, ganti dengan
  origin dashboard yang diketahui.
