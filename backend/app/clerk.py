"""Clerk authentication integration for Kicks Mtaani.

Provides:
- Clerk SDK initialization
- JWT verification middleware for FastAPI
- Webhook handler for user sync
- Admin authorization dependency (Clerk org roles or metadata)
"""

import logging
import os
from typing import Optional

from clerk import Client as ClerkClient
from clerk.errors import ClerkAPIException as ClerkError
from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import User

logger = logging.getLogger(__name__)

# ── Clerk Configuration ────────────────────────────────────────────
CLERK_PUBLISHABLE_KEY = os.getenv("CLERK_PUBLISHABLE_KEY", "").strip()
CLERK_SECRET_KEY = os.getenv("CLERK_SECRET_KEY", "").strip()
CLERK_WEBHOOK_SECRET = os.getenv("CLERK_WEBHOOK_SECRET", "").strip()

if not CLERK_SECRET_KEY:
    logger.warning("CLERK_SECRET_KEY not set — Clerk authentication will not work")

# Initialize Clerk client lazily to avoid event loop issues at import time
_clerk_client = None

def get_clerk_client():
    global _clerk_client
    if _clerk_client is None and CLERK_SECRET_KEY:
        _clerk_client = ClerkClient(CLERK_SECRET_KEY)
    return _clerk_client


# For backward compatibility
clerk_client = None


# ── Current User Dependency ────────────────────────────────────────
def get_current_user_clerk(
    request: Request,
    db: Session = Depends(get_db),
) -> User:
    """
    Verify Clerk session and return the local User record.
    Creates/updates the local user from Clerk data if needed.
    """
    if not clerk_client:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Clerk not configured on server"
        )

    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid Authorization header",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token = auth_header[7:]  # strip "Bearer "

    try:
        # Verify the session token by fetching the session from Clerk
        client = get_clerk_client()
        if not client:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Clerk not configured on server"
            )
        session = client.session.get(token)
        if not session:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired session",
                headers={"WWW-Authenticate": "Bearer"},
            )
        clerk_user_id = session.user_id
    except ClerkError as e:
        logger.warning("Clerk authentication failed: %s", e)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired session",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not clerk_user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session missing user ID"
        )

    # Find or create local user
    user = db.query(User).filter(User.clerk_user_id == clerk_user_id).first()

    if not user:
        # Fetch full user details from Clerk
        try:
            client = get_clerk_client()
            if not client:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Clerk not configured on server"
                )
            clerk_user = client.users.get(user_id=clerk_user_id)
        except ClerkError as e:
            logger.error("Failed to fetch Clerk user %s: %s", clerk_user_id, e)
            raise HTTPException(status_code=404, detail="User not found in Clerk")

        # Create local user
        email = clerk_user.email_addresses[0].email_address if clerk_user.email_addresses else None
        if not email:
            raise HTTPException(status_code=400, detail="User has no email address")

        user = User(
            clerk_user_id=clerk_user_id,
            email=email,
            role="customer",
            is_active=True,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        logger.info("Created local user from Clerk: %s (clerk_id=%s)", email, clerk_user_id)
    else:
        # Sync email if changed
        try:
            client = get_clerk_client()
            if client:
                clerk_user = client.users.get(user_id=clerk_user_id)
                email = clerk_user.email_addresses[0].email_address if clerk_user.email_addresses else None
                if email and user.email != email:
                    user.email = email
                    db.commit()
        except ClerkError:
            pass  # Non-blocking sync

    if not user.is_active:
        raise HTTPException(status_code=403, detail="Account deactivated")

    return user


# ── Admin Authorization ────────────────────────────────────────────
def verify_admin_clerk(
    request: Request,
    current_user: User = Depends(get_current_user_clerk),
    db: Session = Depends(get_db),
) -> dict:
    """
    Verify the current user is an admin.
    Admin status determined by:
    1. Local user.role == 'admin' (source of truth)
    2. Or Clerk organization membership with admin role (future)
    """
    if current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required"
        )

    return {
        "auth_type": "clerk",
        "user_id": current_user.id,
        "email": current_user.email,
        "role": "admin",
        "clerk_user_id": current_user.clerk_user_id,
    }


# ── Webhook Handler ────────────────────────────────────────────────
async def handle_clerk_webhook(
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    """
    Handle Clerk webhooks for user lifecycle events.
    Verify signature using CLERK_WEBHOOK_SECRET via svix.
    Events handled: user.created, user.updated, user.deleted
    """
    if not CLERK_WEBHOOK_SECRET:
        logger.warning("CLERK_WEBHOOK_SECRET not set, skipping verification")
        # In production, require the secret
        # raise HTTPException(status_code=503, detail="Webhook not configured")

    # Read raw body for signature verification
    body = await request.body()
    svix_id = request.headers.get("svix-id")
    svix_timestamp = request.headers.get("svix-timestamp")
    svix_signature = request.headers.get("svix-signature")

    if not (svix_id and svix_timestamp and svix_signature):
        raise HTTPException(status_code=400, detail="Missing svix headers")

    # Verify signature manually (Svix format: HMAC-SHA256 of "msg_id.timestamp.payload")
    if CLERK_WEBHOOK_SECRET:
        try:
            import hmac
            import hashlib
            import base64

            # Parse versioned signatures (format: "v1,<base64_signature> [v2,...]")
            signatures = [s.strip() for s in svix_signature.split(" ") if s.strip()]
            valid = False
            for versioned_sig in signatures:
                if not versioned_sig.startswith("v1,"):
                    continue
                sig_b64 = versioned_sig[3:]  # Remove "v1,"
                try:
                    expected_sig = base64.b64decode(sig_b64)
                except Exception:
                    continue

                # Compute expected signature: HMAC-SHA256(secret, "msg_id.timestamp.payload")
                signed_content = f"{svix_id}.{svix_timestamp}.{body.decode()}".encode()
                computed_sig = hmac.new(
                    CLERK_WEBHOOK_SECRET.encode(),
                    signed_content,
                    hashlib.sha256
                ).digest()

                if hmac.compare_digest(computed_sig, expected_sig):
                    valid = True
                    break

            if not valid:
                logger.warning("Clerk webhook signature verification failed: no matching signature")
                raise HTTPException(status_code=400, detail="Invalid webhook signature")
        except HTTPException:
            raise
        except Exception as e:
            logger.warning("Clerk webhook signature verification error: %s", e)
            raise HTTPException(status_code=400, detail="Invalid webhook signature")

    import json
    payload = json.loads(body)
    event_type = payload.get("type")
    data = payload.get("data", {})

    logger.info("Clerk webhook: %s for user %s", event_type, data.get("id"))

    if event_type == "user.created":
        _sync_user_created(data, db)
    elif event_type == "user.updated":
        _sync_user_updated(data, db)
    elif event_type == "user.deleted":
        _sync_user_deleted(data, db)

    return {"status": "ok"}


def _sync_user_created(data: dict, db: Session):
    clerk_user_id = data.get("id")
    email = data.get("email_addresses", [{}])[0].get("email_address") if data.get("email_addresses") else None
    if not email:
        logger.warning("user.created webhook missing email: %s", data)
        return

    user = User(
        clerk_user_id=clerk_user_id,
        email=email,
        role="customer",
        is_active=True,
    )
    db.add(user)
    db.commit()
    logger.info("Synced Clerk user.created: %s", email)


def _sync_user_updated(data: dict, db: Session):
    clerk_user_id = data.get("id")
    email = data.get("email_addresses", [{}])[0].get("email_address") if data.get("email_addresses") else None

    user = db.query(User).filter(User.clerk_user_id == clerk_user_id).first()
    if user and email:
        user.email = email
        db.commit()
        logger.info("Synced Clerk user.updated: %s", email)


def _sync_user_deleted(data: dict, db: Session):
    clerk_user_id = data.get("id")
    user = db.query(User).filter(User.clerk_user_id == clerk_user_id).first()
    if user:
        user.is_active = False
        db.commit()
        logger.info("Deactivated local user for deleted Clerk user: %s", clerk_user_id)


# ── Helper: Get Clerk User by Email (for admin scripts) ────────────
def get_clerk_user_by_email(email: str) -> Optional[dict]:
    """Fetch Clerk user by email (admin utility)."""
    client = get_clerk_client()
    if not client:
        return None
    try:
        users = client.users.get_user_list(email_address=[email])
        return users[0] if users else None
    except ClerkError:
        return None
