"""Diagnose Cloudinary config the way the backend sees it.

Run with the venv python from anywhere:
    backend\\venv\\Scripts\\python.exe check_cloudinary.py
Loads backend/.env (NOT ./.env) before importing cloudinary, because the SDK
snapshots env vars at import time.
"""
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / "backend" / ".env")

import cloudinary  # noqa: E402
import cloudinary.api  # noqa: E402

cfg = cloudinary.config()
print("CLOUDINARY_URL set:", bool(os.getenv("CLOUDINARY_URL")))
print("CLOUDINARY_CLOUD_NAME set:", bool(os.getenv("CLOUDINARY_CLOUD_NAME")))
print("CLOUDINARY_API_KEY set:", bool(os.getenv("CLOUDINARY_API_KEY")))
print("CLOUDINARY_API_SECRET set:", bool(os.getenv("CLOUDINARY_API_SECRET")))
print("sdk cloud_name:", repr(cfg.cloud_name))
print("sdk api_key set:", bool(cfg.api_key))
print("sdk api_secret set:", bool(cfg.api_secret))

configured = bool(cfg.cloud_name and cfg.api_key and cfg.api_secret)
print("backend would use Cloudinary:", configured)
if not configured:
    print("=> uploads fall back to LOCAL DISK (/uploads). On Render those files vanish on restart.")

try:
    print("ping:", cloudinary.api.ping())
except Exception as e:
    print("ping failed:", type(e).__name__, str(e)[:200])
