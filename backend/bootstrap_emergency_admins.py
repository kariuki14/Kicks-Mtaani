#!/usr/bin/env python3
"""
Bootstrap emergency admin accounts for break-glass access.

Creates two cloud-only emergency admin accounts:
  - bg-admin-01@kicksmtaanike.live
  - bg-admin-02@kicksmtaanike.live

Each account:
  - Role: admin
  - Password: randomly generated 32-char string (printed once, store in secure vault)
  - No WebAuthn credentials enrolled by default — break-glass access uses password + JWT
  - Credentials should be stored in a password manager / vault with access limited to
    designated personnel (not committed to git, not in .env)

Usage:
    python bootstrap_emergency_admins.py [--dry-run]

Run once during initial setup or after disaster recovery. The generated passwords
must be immediately recorded in a secure offline vault.
"""
import argparse
import getpass
import os
import secrets
import sys
from pathlib import Path

from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parent
load_dotenv(BACKEND_DIR / ".env")
sys.path.insert(0, str(BACKEND_DIR))

from app.auth import get_password_hash  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.models import User  # noqa: E402


EMERGENCY_ACCOUNTS = [
    "bg-admin-01@kicksmtaanike.live",
    "bg-admin-02@kicksmtaanike.live",
]
PASSWORD_LENGTH = 32  # 32 chars = 256 bits entropy


def generate_password() -> str:
    """Generate a cryptographically strong password."""
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789!@#$%^&*"
    return "".join(secrets.choice(alphabet) for _ in range(PASSWORD_LENGTH))


def main() -> None:
    parser = argparse.ArgumentParser(description="Bootstrap emergency admin accounts")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be done without writing")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        created = []
        for email in EMERGENCY_ACCOUNTS:
            user = db.query(User).filter(User.email == email).first()
            if user:
                print(f"[SKIP] {email} already exists (id={user.id})")
                continue

            password = generate_password()
            password_hash = get_password_hash(password)

            if not args.dry_run:
                user = User(
                    email=email,
                    password_hash=password_hash,
                    role="admin",
                    is_active=True,
                )
                db.add(user)
                db.commit()
                db.refresh(user)
                print(f"[CREATED] {email} (id={user.id})")
            else:
                print(f"[DRY-RUN] Would create {email}")

            created.append((email, password))

        if not created:
            print("No new emergency accounts created.")
            return

        print("\n" + "=" * 70)
        print("EMERGENCY ADMIN CREDENTIALS — STORE IMMEDIATELY IN SECURE VAULT")
        print("=" * 70)
        for email, password in created:
            print(f"  Email:    {email}")
            print(f"  Password: {password}")
            print()
        print("=" * 70)
        print("WARNING: These passwords are shown ONCE. Record them in a secure")
        print("offline password manager / vault. Do not commit to git or .env.")
        print("Access should be limited to designated break-glass personnel only.")
        print("=" * 70)

        if args.dry_run:
            print("\n[DRY-RUN] No changes written to database.")

    finally:
        db.close()


if __name__ == "__main__":
    main()
