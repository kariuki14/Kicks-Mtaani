#!/usr/bin/env python3
"""
Create or promote an admin user who can log in with email + password.

Admins created here authenticate via POST /api/auth/login and receive a
24-hour JWT that the admin endpoints accept — preferable to sharing the
long-lived ADMIN_API_KEY in browsers.

Usage (from backend/):
    python create_admin.py admin@example.com
Prompts for the password (or reads ADMIN_USER_PASSWORD from the environment).
"""
import getpass
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parent
load_dotenv(BACKEND_DIR / ".env")
sys.path.insert(0, str(BACKEND_DIR))

from app.auth import get_password_hash  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.models import User  # noqa: E402


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: python create_admin.py <email>")
    email = sys.argv[1].strip().lower()

    password = os.getenv("ADMIN_USER_PASSWORD") or getpass.getpass("Password: ")
    if not password:
        password = getpass.getpass("Confirm password: ")
    if len(password) < 8 or len(password.encode("utf-8")) > 72:
        raise SystemExit("Password must be 8+ characters and at most 72 UTF-8 bytes.")

    db = SessionLocal()
    try:
        user = db.query(User).filter(User.email == email).first()
        password_hash = get_password_hash(password)
        if user:
            user.password_hash = password_hash
            user.role = "admin"
            user.is_active = True
            action = "updated (promoted to admin, password reset)"
        else:
            user = User(email=email, password_hash=password_hash, role="admin", is_active=True)
            db.add(user)
            action = "created"
        db.commit()
        print(f"admin user {action}: {email} (id={user.id})")
    finally:
        db.close()


if __name__ == "__main__":
    main()
