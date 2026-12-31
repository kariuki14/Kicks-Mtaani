import os
import hmac
import logging
import time
import bcrypt
import jwt
import requests
from jwt import PyJWTError, PyJWKClient
from datetime import datetime, timedelta, timezone
from typing import Optional
from fastapi import Security, HTTPException, Depends, Request, status
from fastapi.security import OAuth2PasswordBearer
from fastapi.security.api_key import APIKeyHeader
from sqlalchemy.orm import Session
from dotenv import load_dotenv

from app.client_ip import get_client_ip
from app.database import get_db
from app.models import User

load_dotenv()

logger = logging.getLogger(__name__)

# ─── CONFIGURATION ───────────────────────────────────────────────
ADMIN_API_KEY = os.getenv("ADMIN_API_KEY")
JWT_SECRET_KEY = os.getenv("JWT_SECRET_KEY", "")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24  # 24 hours

# Fail fast: there is no default secret any more, in any environment.
if len(JWT_SECRET_KEY) < 32:
    raise RuntimeError(
        "JWT_SECRET_KEY is missing or too short (minimum 32 characters). "
        "Generate one with: python -c \"import secrets; print(secrets.token_hex(32))\""
    )

if ADMIN_API_KEY and len(ADMIN_API_KEY) < 32:
    logger.warning("ADMIN_API_KEY is shorter than 32 characters; use a longer random key.")

# Security Schemes
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login", auto_error=False)


def _keys_match(provided: Optional[str], expected: Optional[str]) -> bool:
    """Constant-time comparison on bytes (safe for non-ASCII input)."""
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


# ─── PASSWORD HASHING (BCRYPT) ───────────────────────────────────
# bcrypt operates on at most 72 bytes; longer inputs are truncated deterministically.
_BCRYPT_MAX_BYTES = 72


def get_password_hash(password: str) -> str:
    """Hash password using bcrypt (truncated to bcrypt's 72-byte limit)."""
    pw_bytes = password.encode("utf-8")[:_BCRYPT_MAX_BYTES]
    salt = bcrypt.gensalt()
    return bcrypt.hashpw(pw_bytes, salt).decode("utf-8")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify password against bcrypt hash (truncated to bcrypt's 72-byte limit)."""
    try:
        pw_bytes = plain_password.encode("utf-8")[:_BCRYPT_MAX_BYTES]
        return bcrypt.checkpw(pw_bytes, hashed_password.encode("utf-8"))
    except Exception:
        return False


# ─── JWT UTILITIES ───────────────────────────────────────────────
def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    """Create a signed JWT access token."""
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (expires_delta or timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES))
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, JWT_SECRET_KEY, algorithm=ALGORITHM)


def decode_access_token(token: str) -> dict:
    """Decode and validate a JWT access token (signature and expiry are mandatory)."""
    try:
        return jwt.decode(
            token,
            JWT_SECRET_KEY,
            algorithms=[ALGORITHM],
            options={"require": ["exp"]},
        )
    except PyJWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )


# ─── ADMIN AUTH FAILURE LOCKOUT ────────────────────────────────
# In-memory per-IP lockout for repeated admin-auth failures. The public
# admin page invites credential probing, so 10 failures within 10 minutes
# blocks that IP for 15 minutes (on top of the generic rate limiter).
# State is per-process and resets on restart — acceptable for the current
# single-instance deployment; move to a shared store when scaling out.
ADMIN_MAX_FAILURES = 10
ADMIN_FAILURE_WINDOW_SECONDS = 600
ADMIN_LOCKOUT_SECONDS = 900

_admin_failures: dict[str, list[float]] = {}
_admin_lockouts: dict[str, float] = {}


def _reset_admin_lockout_state() -> None:
    _admin_failures.clear()
    _admin_lockouts.clear()


def _check_admin_lockout(ip: str) -> None:
    now = time.time()
    locked_until = _admin_lockouts.get(ip)
    if locked_until and now < locked_until:
        remaining = int(locked_until - now)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many failed admin attempts. Try again in {remaining} seconds.",
            headers={"Retry-After": str(remaining)},
        )
    failures = [t for t in _admin_failures.get(ip, []) if now - t < ADMIN_FAILURE_WINDOW_SECONDS]
    if failures:
        _admin_failures[ip] = failures
    else:
        _admin_failures.pop(ip, None)


def _record_admin_failure(ip: str) -> None:
    now = time.time()
    _check_admin_lockout(ip)  # prune expired timestamps first
    failures = _admin_failures.setdefault(ip, [])
    failures.append(now)
    if len(failures) >= ADMIN_MAX_FAILURES:
        _admin_lockouts[ip] = now + ADMIN_LOCKOUT_SECONDS
        _admin_failures.pop(ip, None)
        logger.warning(
            "Admin auth lockout engaged for %s after %d failures", ip, ADMIN_MAX_FAILURES
        )


# ─── AUTHENTICATION DEPENDENCIES ─────────────────────────────────
def get_current_user(
    token: Optional[str] = Depends(oauth2_scheme),
    db: Session = Depends(get_db)
) -> User:
    """Extract and validate the currently authenticated user from Bearer token."""
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        payload = decode_access_token(token)
        email: Optional[str] = payload.get("sub")
        user = db.query(User).filter(User.email == email).first() if email else None
    except HTTPException:
        payload = _decode_clerk_session(token)
        clerk_user_id = payload["sub"]
        user = db.query(User).filter(User.clerk_user_id == clerk_user_id).first()
        if not user:
            user = _link_clerk_user(db, clerk_user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is deactivated"
        )
    return user


def _decode_clerk_session(token: str) -> dict:
    """Verify a Clerk session token using this instance's published JWKS."""
    jwks_url = (os.getenv("CLERK_JWKS_URL") or "").strip()
    issuer = (os.getenv("CLERK_ISSUER") or "").strip().rstrip("/")
    parties = {value.strip() for value in (os.getenv("CLERK_AUTHORIZED_PARTIES") or "").split(",") if value.strip()}
    if not jwks_url or not issuer or not parties:
        raise HTTPException(status_code=503, detail="Clerk authentication is not configured")
    try:
        signing_key = PyJWKClient(jwks_url, timeout=5).get_signing_key_from_jwt(token).key
        payload = jwt.decode(token, signing_key, algorithms=["RS256"], issuer=issuer, options={"require": ["exp", "sub", "azp"]})
        if payload.get("azp") not in parties:
            raise PyJWTError("Unauthorized party")
        return payload
    except Exception as exc:
        logger.warning("Clerk session verification failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Could not validate credentials", headers={"WWW-Authenticate": "Bearer"})


def _link_clerk_user(db: Session, clerk_user_id: str) -> Optional[User]:
    """Link a verified Clerk identity to an existing account or create a customer."""
    secret = (os.getenv("CLERK_SECRET_KEY") or "").strip()
    if not secret:
        raise HTTPException(status_code=503, detail="Clerk authentication is not configured")
    try:
        response = requests.get(
            f"https://api.clerk.com/v1/users/{clerk_user_id}",
            headers={"Authorization": f"Bearer {secret}"},
            timeout=5,
        )
        response.raise_for_status()
        identity = response.json()
    except requests.RequestException as exc:
        response = getattr(exc, "response", None)
        if response is not None:
            error_codes = []
            try:
                error_codes = [
                    item.get("code")
                    for item in response.json().get("errors", [])
                    if isinstance(item, dict) and item.get("code")
                ]
            except (ValueError, AttributeError):
                pass
            logger.warning(
                "Clerk user lookup failed (status=%s, codes=%s)",
                response.status_code,
                error_codes,
            )
        else:
            logger.warning("Clerk user lookup failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=502, detail="Could not load your Clerk profile")

    primary_id = identity.get("primary_email_address_id")
    email = next((item.get("email_address", "").strip().lower() for item in identity.get("email_addresses", []) if item.get("id") == primary_id and item.get("verification", {}).get("status") == "verified"), "")
    if not email:
        raise HTTPException(status_code=403, detail="Verify your email address in Clerk before continuing")

    user = db.query(User).filter(User.email == email).with_for_update().first()
    if user and user.clerk_user_id and user.clerk_user_id != clerk_user_id:
        raise HTTPException(status_code=409, detail="This email is already linked to another sign-in account")
    if not user:
        user = User(email=email, role="customer", is_active=True)
        db.add(user)
    user.clerk_user_id = clerk_user_id
    if user.role == "customer":
        user.hashed_password = None
    try:
        db.commit()
        db.refresh(user)
    except Exception:
        db.rollback()
        user = db.query(User).filter(User.clerk_user_id == clerk_user_id).first()
        if not user:
            raise
    return user


def verify_api_key(api_key: Optional[str] = Security(api_key_header)) -> str:
    """Validate X-API-Key against server environment configuration."""
    if not ADMIN_API_KEY:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="ADMIN_API_KEY not configured on server"
        )
    if not _keys_match(api_key, ADMIN_API_KEY):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API key"
        )
    return api_key


def verify_admin_access(
    request: Request,
    api_key: Optional[str] = Security(api_key_header),
    token: Optional[str] = Depends(oauth2_scheme),
    db: Session = Depends(get_db)
) -> dict:
    """
    Unified admin verification: accepts EITHER a valid Admin API Key OR an Admin JWT Bearer Token.
    The database is the only source of truth for the role, never the token's own claim.
    """
    client_ip = get_client_ip(request)
    _check_admin_lockout(client_ip)

    # 1. Try API Key
    if _keys_match(api_key, ADMIN_API_KEY):
        _admin_failures.pop(client_ip, None)
        return {"auth_type": "api_key", "role": "admin"}

    # 2. Try Bearer JWT
    if token:
        try:
            payload = decode_access_token(token)
            email: Optional[str] = payload.get("sub")
            if email:
                user = db.query(User).filter(User.email == email).first()
                if user and user.is_active and user.role == "admin":
                    _admin_failures.pop(client_ip, None)
                    return {"auth_type": "jwt", "user_id": user.id, "email": user.email, "role": "admin"}
        except HTTPException:
            pass

    # Neither passed
    _record_admin_failure(client_ip)
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Admin authorization required (Provide valid X-API-Key or Admin Bearer Token)",
        headers={"WWW-Authenticate": "Bearer"},
    )
