"""Buat atau reset akun admin Safety AI di database yang sedang aktif.

Contoh:
  python tools/create_admin.py --email admin@sekolah.id --name "Admin Sekolah"
  python tools/create_admin.py --email admin@sekolah.id --force   # reset sandi

Database mengikuti ``AUTH_PROVIDER`` di .env:

- ``firestore`` -> koleksi Firestore project Safety AI (default: ``auth_accounts``)
- mode lainnya -> SQLite ``data/auth/accounts.db``

Kata sandi ditanyakan interaktif (getpass) bila tidak diberikan lewat
``--password``. Yang disimpan hanya hash PBKDF2, bukan kata sandi mentah.
"""
try:
    import _bootstrap  # noqa: F401  (saat dijalankan sebagai script)
except ImportError:
    pass  # diimpor sebagai modul dari tests/
import argparse
import getpass
import sys
import uuid

from safety_ai.auth.credentials import hash_sia_password, map_sia_role
from safety_ai.auth.settings import AuthSettings
from safety_ai.auth.store import LocalAccountStore


def build_store(settings):
    if settings.provider == "firestore":
        from safety_ai.auth.firestore_store import FirestoreAccountStore

        return FirestoreAccountStore(settings)
    return LocalAccountStore(settings.local_db_path)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Buat/reset akun admin Safety AI")
    parser.add_argument("--email", required=True, help="Email akun admin")
    parser.add_argument("--name", default="", help="Nama tampilan (opsional)")
    parser.add_argument("--role", default="admin", help="admin | guru (default: admin)")
    parser.add_argument("--password", default=None, help="Kata sandi (opsional; akan ditanya bila kosong)")
    parser.add_argument("--force", action="store_true", help="Timpa kata sandi akun yang sudah ada")
    args = parser.parse_args(argv)

    settings = AuthSettings.from_env()
    email = str(args.email or "").strip().lower()
    if "@" not in email:
        print("ERROR: email tidak valid", file=sys.stderr)
        return 2

    role = map_sia_role(args.role)
    if role not in settings.allowed_roles:
        print(f"ERROR: peran '{args.role}' tidak diizinkan ({', '.join(sorted(settings.allowed_roles))})", file=sys.stderr)
        return 2

    password = args.password or getpass.getpass("Kata sandi: ")
    if len(password) < 6:
        print("ERROR: kata sandi minimal 6 karakter", file=sys.stderr)
        return 2

    try:
        store = build_store(settings)
        existing = store.find_by_email(email)
        if existing is not None and not args.force:
            print(
                f"ERROR: {email} sudah ada. Tambahkan --force untuk mereset kata sandinya.",
                file=sys.stderr,
            )
            return 1
        uid = existing.uid if existing is not None else f"uid_{uuid.uuid4()}"
        account = store.save_user(
            uid=uid,
            email=email,
            name=args.name or email,
            role=role,
            password_hash=hash_sia_password(password, settings.sync_iterations),
            source="local",
            is_verified=True,
        )
    except Exception as exc:
        print(f"ERROR: gagal menulis akun: {exc}", file=sys.stderr)
        return 1

    print(f"OK: {account.email} ({account.role}) tersimpan di {store.path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
