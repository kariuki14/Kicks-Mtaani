"""Back up the application database to a timestamped file.

Usage (from backend/):
    python backup_db.py [--keep N]

Behaviour:
- PostgreSQL (DATABASE_URL=postgresql://...): shells out to `pg_dump`
  (must be on PATH) and writes a plain-SQL dump.
- SQLite (DATABASE_URL=sqlite:///...): uses the sqlite3 online-backup API
  (safe while the app is running) and copies the database file.

Backups land in backend/backups/ (override with BACKUP_DIR), are pruned to
the newest N files (default: keep 14), and the directory is git-ignored.
Run this on a schedule (cron / Task Scheduler / Render cron job) — a backup
that was never tested is not a backup, so restore drills matter: verify a
dump by loading it into a scratch database before you need it.
"""
import argparse
import os
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse, unquote

from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parent
load_dotenv(BACKEND_DIR / ".env")

BACKUP_PREFIX = "kicks_mtaani_"


def backup_dir() -> Path:
    path = Path(os.getenv("BACKUP_DIR", str(BACKEND_DIR / "backups")))
    path.mkdir(parents=True, exist_ok=True)
    return path


def prune(directory: Path, keep: int) -> None:
    files = sorted(directory.glob(f"{BACKUP_PREFIX}*"), key=lambda p: p.stat().st_mtime)
    for old in files[:-keep] if keep > 0 else []:
        old.unlink()
        print(f"pruned old backup: {old.name}")


def backup_postgres(url: str, stamp: str) -> Path:
    pg_dump = shutil.which("pg_dump")
    if not pg_dump:
        raise SystemExit(
            "pg_dump not found on PATH. Install PostgreSQL client tools "
            "(provides pg_dump) or run this script where they are available."
        )
    target = backup_dir() / f"{BACKUP_PREFIX}{stamp}.sql"
    # --no-owner/--no-privileges keep the dump restorable on another host/user.
    result = subprocess.run(
        [pg_dump, "--no-owner", "--no-privileges", "--file", str(target), url],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        target.unlink(missing_ok=True)
        raise SystemExit(f"pg_dump failed:\n{result.stderr.strip()}")
    return target


def backup_sqlite(url: str, stamp: str) -> Path:
    parsed = urlparse(url)
    # sqlite:///./file.db -> ./file.db ; sqlite:////abs/path.db -> /abs/path.db
    source = unquote(parsed.path)
    if source.startswith("/") and not os.path.isabs(source):
        source = source[1:]
    source_path = Path(source)
    if not source_path.is_absolute():
        source_path = BACKEND_DIR / source_path
    if not source_path.exists():
        raise SystemExit(f"SQLite database not found: {source_path}")

    target = backup_dir() / f"{BACKUP_PREFIX}{stamp}.db"
    src = sqlite3.connect(f"file:{source_path}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(str(target))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    return target


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keep", type=int, default=14, help="backups to retain (default 14)")
    args = parser.parse_args()

    url = os.getenv("DATABASE_URL", "sqlite:///./kicks_mtaani.db")
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql://", 1)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    if url.startswith("postgresql"):
        target = backup_postgres(url, stamp)
    elif url.startswith("sqlite"):
        target = backup_sqlite(url, stamp)
    else:
        raise SystemExit(f"Unsupported DATABASE_URL scheme: {url.split('://')[0]}")

    size_kb = target.stat().st_size // 1024
    print(f"backup written: {target} ({size_kb} KiB)")
    prune(target.parent, args.keep)


if __name__ == "__main__":
    sys.exit(main())
