"""Backfill event JSONL lokal ke Firebase ``safety_alerts``.

Contoh:
  # Lihat apa yang akan diimpor (tanpa Firebase/kredensial)
  python tools/migrate_alerts.py --dry-run

  # Impor sebenarnya setelah .env diisi
  python tools/migrate_alerts.py --backend firestore

  # Uji coba 10 dokumen dulu, lalu cek di Firebase console
  python tools/migrate_alerts.py --limit 10 --report outputs/migrasi_10.json

Event dengan level >= 1 dan alert_type selain ``system_health`` dianggap
``safety_alerts``. ``event_id`` dipakai sebagai ID dokumen sehingga menjalankan
ulang skrip ini tidak membuat duplikat (default: lewati yang sudah ada).
"""
try:
    import _bootstrap  # noqa: F401  (saat dijalankan sebagai script)
except ImportError:
    pass  # diimpor sebagai modul dari tests/
import argparse
import glob
import json
import sys
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from safety_ai.config import load_dotenv
from safety_ai.firebase.backends import (_utcnow, build_backend, normalize_alert,
                                          sort_key, warn)
from safety_ai.firebase.settings import FirebaseSettings


def iter_events(patterns: Iterable[str]) -> Iterable[tuple[Path, int, dict[str, Any]]]:
    for pattern in patterns:
        for path in sorted(glob.glob(pattern, recursive=True)):
            p = Path(path)
            if not p.is_file():
                continue
            with p.open("r", encoding="utf-8") as fh:
                for lineno, line in enumerate(fh, 1):
                    text = line.strip()
                    if not text:
                        continue
                    try:
                        event = json.loads(text)
                    except json.JSONDecodeError as exc:
                        warn(f"baris {lineno} {p} dilewati (JSON rusak: {exc})")
                        continue
                    if isinstance(event, dict):
                        yield p, lineno, event


def collect_alerts(patterns: Iterable[str], *, min_level: int = 1,
                   include_system_health: bool = False, status: str = "Unresolved",
                   limit: int | None = None) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Kumpulkan event yang memenuhi syarat, deduplikat berdasarkan event_id."""
    selected: dict[str, dict[str, Any]] = {}
    counts = {"scanned": 0, "skipped_level": 0, "skipped_health": 0,
              "skipped_invalid": 0, "duplicates": 0}
    for path, _lineno, event in iter_events(patterns):
        counts["scanned"] += 1
        event_id = str(event.get("event_id") or "").strip()
        if not event_id:
            counts["skipped_invalid"] += 1
            continue
        if event.get("alert_type") == "system_health" and not include_system_health:
            counts["skipped_health"] += 1
            continue
        try:
            level = int(event.get("level", 0))
        except (TypeError, ValueError):
            level = 0
        if level < min_level:
            counts["skipped_level"] += 1
            continue
        if event_id in selected:
            counts["duplicates"] += 1
            continue

        doc = normalize_alert(event, status)
        doc["migrated_at"] = _utcnow()
        doc["migration_source"] = path.as_posix()
        selected[event_id] = doc
        if limit is not None and len(selected) >= limit:
            break

    items = sorted(selected.values(), key=sort_key, reverse=True)
    counts["selected"] = len(items)
    return items, counts


def print_summary(counts: dict[str, int], items: list[dict[str, Any]]) -> None:
    print(f"Dibaca              : {counts['scanned']} event")
    print(f"Level < ambang      : {counts['skipped_level']} dilewati")
    print(f"system_health       : {counts['skipped_health']} dilewati")
    print(f"Tanpa event_id      : {counts['skipped_invalid']} dilewati")
    print(f"Duplikat event_id   : {counts['duplicates']} dilewati")
    print(f"Calon safety_alerts : {len(items)}")
    for item in items[:3]:
        print(f"  - {item['event_id']} | {item.get('camera_id')} | "
              f"{item.get('alert_type')} L{item.get('level')} | {item.get('timestamp')}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--events", default="outputs/**/*.jsonl",
                    help="Glob berkas JSONL, pisahkan dengan koma (default: outputs/**/*.jsonl)")
    ap.add_argument("--min-level", type=int, default=1,
                    help="Level minimum yang diimpor (default: 1, safety alert)")
    ap.add_argument("--include-system-health", action="store_true",
                    help="Sertakan event system_health (biasanya bukan safety_alerts)")
    ap.add_argument("--status", default="Unresolved", help="Status awal (default: Unresolved)")
    ap.add_argument("--limit", type=int, default=None, help="Batasi jumlah dokumen (uji coba)")
    ap.add_argument("--dry-run", action="store_true",
                    help="Hanya hitung dan tampilkan contoh, tanpa Firebase")
    ap.add_argument("--backend", choices=["firestore", "realtime", "both"], default=None,
                    help="Timpa FIREBASE_BACKEND dari environment")
    ap.add_argument("--collection", default=None, help="Timpa FIREBASE_COLLECTION")
    ap.add_argument("--database-url", default=None, help="Timpa FIREBASE_DATABASE_URL")
    ap.add_argument("--project-id", default=None, help="Timpa FIREBASE_PROJECT_ID")
    ap.add_argument("--credentials", default=None,
                    help="Path file service account (timpa GOOGLE_APPLICATION_CREDENTIALS)")
    ap.add_argument("--overwrite", action="store_true",
                    help="Timpa dokumen yang sudah ada (default: lewati)")
    ap.add_argument("--batch-size", type=int, default=400, help="Ukuran batch (default: 400)")
    ap.add_argument("--report", default=None, help="Simpan ringkasan JSON ke path ini")
    args = ap.parse_args(argv)

    patterns = [p.strip() for p in args.events.split(",") if p.strip()]
    items, counts = collect_alerts(
        patterns, min_level=args.min_level,
        include_system_health=args.include_system_health,
        status=args.status, limit=args.limit,
    )
    print_summary(counts, items)

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "dry_run": args.dry_run,
        "counts": counts,
        "event_ids": [item["event_id"] for item in items],
    }
    if args.report:
        out = Path(args.report)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Laporan: {out}")

    if args.dry_run:
        print("\nMode dry-run: tidak ada data yang dikirim ke Firebase.")
        return 0
    if not items:
        print("Tidak ada alert untuk dimigrasikan.", file=sys.stderr)
        return 1

    load_dotenv()  # CLI dijalankan langsung: .env tidak dimuat otomatis seperti di server
    overrides: dict[str, Any] = {}
    if args.backend:
        overrides["backend"] = args.backend
    if args.collection:
        overrides["collection"] = args.collection
    if args.database_url:
        overrides["database_url"] = args.database_url
    if args.project_id:
        overrides["project_id"] = args.project_id
    if args.credentials:
        overrides["credential_path"] = args.credentials

    try:
        settings = replace(FirebaseSettings.from_env(), **overrides)
        backend = build_backend(settings)
    except Exception as exc:
        print(f"Gagal menyiapkan Firebase: {exc}", file=sys.stderr)
        return 1
    if backend is None:
        print("Firebase tidak dikonfigurasi (lihat .env.example).", file=sys.stderr)
        return 1

    imported = 0
    try:
        for start in range(0, len(items), max(1, args.batch_size)):
            chunk = items[start:start + max(1, args.batch_size)]
            if args.overwrite:
                for item in chunk:
                    backend.upsert(item)
                imported += len(chunk)
            else:
                imported += backend.add_many(chunk)
            print(f"  {min(start + len(chunk), len(items))}/{len(items)} diproses", flush=True)
    except Exception as exc:
        print(f"Migrasi gagal setelah {imported} dokumen: {exc}", file=sys.stderr)
        return 1
    finally:
        backend.close()

    report["imported"] = imported
    if args.report:
        Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nSelesai: {imported} dokumen safety_alerts ditulis ke Firebase "
          f"(backend={settings.backend}, koleksi={settings.collection}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
