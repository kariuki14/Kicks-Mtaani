import os
import hmac
import logging
import bcrypt
import jwt
from jwt import PyJWTError
from datetime import datetime, timedelta, timezone
from typing import Optional
from fastapi import Security, HTTPException, Depends, status
from fastapi.security import OAuth2PasswordBearer
from fastapi.security.api_key import APIKeyHeader
from sqlalchemy.orm import Session
from dotenv import load_dotenv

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
    payload = decode_access_token(token)
    email: Optional[str] = payload.get("sub")
    if not email:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token payload",
            headers={"WWW-Authenticate": "Bearer"},
        )
    user = db.query(User).filter(User.email == email).first()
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
    api_key: Optional[str] = Security(api_key_header),
    token: Optional[str] = Depends(oauth2_scheme),
    db: Session = Depends(get_db)
) -> dict:
    """
    Unified admin verification: accepts EITHER a valid Admin API Key OR an Admin JWT Bearer Token.
    The database is the only source of truth for the role, never the token's own claim.
    """
    # 1. Try API Key
    if _keys_match(api_key, ADMIN_API_KEY):
        return {"auth_type": "api_key", "role": "admin"}

    # 2. Try Bearer JWT
    if token:
        try:
            payload = decode_access_token(token)
            email: Optional[str] = payload.get("sub")
            if email:
                user = db.query(User).filter(User.email == email).first()
                if user and user.is_active and user.role == "admin":
                    return {"auth_type": "jwt", "user_id": user.id, "email": user.email, "role": "admin"}
        except HTTPException:
            pass

    # Neither passed
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Admin authorization required (Provide valid X-API-Key or Admin Bearer Token)",
        headers={"WWW-Authenticate": "Bearer"},
    )