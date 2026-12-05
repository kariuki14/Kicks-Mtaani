import os
import shutil
import uuid
import time
import requests
import threading
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Request, status
from sqlalchemy.orm import Session
from sqlalchemy import func

from app.database import get_db
from app.models import Product, User, Review
from app.schemas import (
    ProductCreate,
    ProductUpdate,
    ProductResponse,
    UserCreate,
    UserLogin,
    UserResponse,
    Token,
    ReviewCreate,
    ReviewResponse,
)
from app.auth import (
    get_password_hash,
    verify_password,
    create_access_token,
    get_current_user,
    verify_admin_access,
)

router = APIRouter()

@router.get("/health")
def health_check():
    """Service health check endpoint."""
    return {"status": "healthy"}

# ─── Upload Directory Configuration ──────────────────────────────
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)

# ─── Rate limiting (simple in-memory per-IP) ─────────────────────
_rate_limits: dict[str, list[float]] = {}
_rate_lock = threading.Lock()
RATE_LIMIT_WINDOW = 60       # seconds
RATE_LIMIT_MAX = 60          # requests per window


def _check_rate_limit(
    request: Request,
    max_requests: int = RATE_LIMIT_MAX,
    scope: str = "default",
) -> None:
    client_ip = request.client.host if request.client else "unknown"
    key = f"{scope}:{client_ip}"
    now = time.time()
    with _rate_lock:
        recent = [t for t in _rate_limits.get(key, []) if now - t < RATE_LIMIT_WINDOW]
        if len(recent) >= max_requests:
            _rate_limits[key] = recent
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many requests. Please slow down and try again later.",
            )
        recent.append(now)
        _rate_limits[key] = recent
        # Occasionally drop entries whose requests have all expired
        if len(_rate_limits) > 5000:
            for k in [k for k, v in _rate_limits.items() if not v or now - v[-1] >= RATE_LIMIT_WINDOW]:
                del _rate_limits[k]


def rate_limited(request: Request) -> None:
    """Dependency: runs BEFORE the admin key check, so wrong guesses are counted."""
    _check_rate_limit(request, scope="admin")


ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}
ALLOWED_IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
MAX_FILE_SIZE = 5 * 1024 * 1024  # 5 MB


def _sanitize_filename(filename: str | None) -> str:
    """Generate a collision-resistant, path-traversal-free UUID filename."""
    if not filename:
        raise HTTPException(status_code=400, detail="Invalid filename")
    basename = os.path.basename(filename)
    _, ext = os.path.splitext(basename)
    ext_lower = ext.lower()
    if ext_lower not in ALLOWED_IMAGE_EXT:
        raise HTTPException(
            status_code=400,
            detail=f"File extension '{ext}' not allowed. Allowed: {sorted(list(ALLOWED_IMAGE_EXT))}"
        )
    return f"{uuid.uuid4().hex}{ext_lower}"


# ─── AUTHENTICATION ROUTES ───────────────────────────────────────
@router.post("/auth/register", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
def register_user(user_in: UserCreate, request: Request, db: Session = Depends(get_db)):
    """Register a new user account."""
    _check_rate_limit(request, max_requests=10, scope="register")
    existing_user = db.query(User).filter(User.email == user_in.email.lower()).first()
    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A user with this email already exists"
        )
    
    # SECURITY FIX: Disabled auto-admin to prevent privilege escalation attacks
    # Admin users must be created manually via database or secure seed script
    assigned_role = "customer"  # Always assign customer role on registration

    new_user = User(
        email=user_in.email.lower(),
        hashed_password=get_password_hash(user_in.password),
        role=assigned_role,
        is_active=True,
    )
    db.add(new_user)
    db.commit()
    db.refresh(new_user)
    return new_user


@router.post("/auth/login", response_model=Token)
def login_user(login_data: UserLogin, request: Request, db: Session = Depends(get_db)):
    """Authenticate with email & password to receive a JWT access token."""
    _check_rate_limit(request, max_requests=15, scope="login")
    user = db.query(User).filter(User.email == login_data.email.lower()).first()
    if not user or not verify_password(login_data.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is inactive"
        )

    access_token = create_access_token(
        data={"sub": user.email, "role": user.role, "user_id": user.id}
    )
    return Token(
        access_token=access_token,
        token_type="bearer",
        role=user.role,
        email=user.email,
    )


@router.get("/auth/me", response_model=UserResponse)
def get_current_user_profile(current_user: User = Depends(get_current_user)):
    """Get profile details of the authenticated user."""
    return current_user


# ─── PRODUCTS (PUBLIC) ───────────────────────────────────────────
@router.get("/products")
def get_products(
    in_stock_only: bool = False,
    category: Optional[str] = None,
    subcategory: Optional[str] = None,
    search: Optional[str] = None,
    skip: int = 0,
    limit: int = 12,
    page: Optional[int] = None,
    page_size: Optional[int] = None,
    db: Session = Depends(get_db)
):
    """Fetch list of products with optional category filter."""
    query = db.query(Product)
    if in_stock_only:
        query = query.filter(Product.in_stock == True)
    if category:
        query = query.filter(Product.category == category)
    subcategory_query = query
    subcategories = [row[0] for row in subcategory_query.with_entities(Product.subcategory).filter(Product.subcategory.isnot(None)).distinct().order_by(Product.subcategory).all()]
    if subcategory:
        query = query.filter(Product.subcategory == subcategory)
    if search:
        term = f"%{search.strip()}%"
        query = query.filter(Product.name.ilike(term) | Product.description.ilike(term) | Product.category.ilike(term) | Product.subcategory.ilike(term))
    total = query.count()
    per_page = max(1, min(page_size or limit, 100))
    current_page = max(1, page or (skip // per_page + 1))
    products = query.order_by(Product.id.desc()).offset((current_page - 1) * per_page if page is not None else skip).limit(per_page).all()
    items = []
    for product in products:
        data = ProductResponse.model_validate(product).model_dump()
        stats = db.query(func.avg(Review.rating), func.count(Review.id)).filter(Review.product_id == product.id).first()
        data["average_rating"] = round(float(stats[0]), 1) if stats[0] is not None else None
        data["review_count"] = stats[1]
        items.append(data)
    return {"items": items, "total": total, "page": current_page, "page_size": per_page, "pages": (total + per_page - 1) // per_page, "subcategories": subcategories}


@router.get("/products/{product_id}", response_model=ProductResponse)
def get_product(product_id: int, db: Session = Depends(get_db)):
    """Fetch single product by ID."""
    product = db.query(Product).filter(Product.id == product_id).first()
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    data = ProductResponse.model_validate(product).model_dump()
    stats = db.query(func.avg(Review.rating), func.count(Review.id)).filter(Review.product_id == product.id).first()
    data["average_rating"] = round(float(stats[0]), 1) if stats[0] is not None else None
    data["review_count"] = stats[1]
    return data


@router.get("/products/{product_id}/reviews", response_model=List[ReviewResponse])
def get_product_reviews(product_id: int, db: Session = Depends(get_db)):
    if not db.query(Product.id).filter(Product.id == product_id).first():
        raise HTTPException(status_code=404, detail="Product not found")
    return db.query(Review).filter(Review.product_id == product_id).order_by(Review.created_at.desc()).all()


@router.post("/products/{product_id}/reviews", response_model=ReviewResponse, status_code=status.HTTP_201_CREATED)
def create_product_review(product_id: int, review: ReviewCreate, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if not db.query(Product.id).filter(Product.id == product_id).first():
        raise HTTPException(status_code=404, detail="Product not found")
    existing = db.query(Review).filter(Review.product_id == product_id, Review.user_id == current_user.id).first()
    if existing:
        raise HTTPException(status_code=409, detail="You have already reviewed this product")
    entry = Review(product_id=product_id, user_id=current_user.id, **review.model_dump())
    db.add(entry)
    db.commit()
    db.refresh(entry)
    return entry


# ─── PRODUCTS (PROTECTED - ADMIN ONLY) ───────────────────────────
@router.post("/products", response_model=ProductResponse, status_code=status.HTTP_201_CREATED)
def create_product(
    product: ProductCreate,
    request: Request,
    db: Session = Depends(get_db),
    _rl: None = Depends(rate_limited),
    auth: dict = Depends(verify_admin_access),
):
    """Add a new product (Admin only: requires Admin API Key or Admin JWT)."""
    new_product = Product(**product.model_dump())
    db.add(new_product)
    db.commit()
    db.refresh(new_product)
    return new_product


@router.put("/products/{product_id}", response_model=ProductResponse)
def update_product(
    product_id: int,
    updates: ProductUpdate,
    request: Request,
    db: Session = Depends(get_db),
    _rl: None = Depends(rate_limited),
    auth: dict = Depends(verify_admin_access),
):
    """Update a product (Admin only: requires Admin API Key or Admin JWT)."""
    product = db.query(Product).filter(Product.id == product_id).first()
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    for field, value in updates.model_dump(exclude_unset=True).items():
        setattr(product, field, value)

    db.commit()
    db.refresh(product)
    return product


@router.delete("/products/{product_id}")
def delete_product(
    product_id: int,
    request: Request,
    db: Session = Depends(get_db),
    _rl: None = Depends(rate_limited),
    auth: dict = Depends(verify_admin_access),
):
    """Delete a product (Admin only: requires Admin API Key or Admin JWT)."""
    product = db.query(Product).filter(Product.id == product_id).first()
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    product_name = product.name
    db.delete(product)
    db.commit()
    return {"message": f"{product_name} deleted successfully"}


@router.post("/products/{product_id}/upload-image")
def upload_image(
    product_id: int,
    request: Request,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    _rl: None = Depends(rate_limited),
    auth: dict = Depends(verify_admin_access),
):
    """Upload a product image safely (Admin only)."""
    product = db.query(Product).filter(Product.id == product_id).first()
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    # Validate Content-Type
    if file.content_type not in ALLOWED_IMAGE_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid content-type '{file.content_type}'. Allowed: {sorted(list(ALLOWED_IMAGE_TYPES))}"
        )

    # SECURITY FIX: Validate file content using magic bytes to prevent malicious file uploads
    file_bytes = file.file.read(MAX_FILE_SIZE + 1)
    if len(file_bytes) > MAX_FILE_SIZE:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"File exceeds maximum allowed size of {MAX_FILE_SIZE // (1024 * 1024)}MB"
        )
    
    # Verify file is actually an image using magic bytes (imghdr removed in Python 3.13+)
    file.file.seek(0)
    
    # Magic bytes for image formats: https://en.wikipedia.org/wiki/List_of_file_signatures
    def detect_image_type(data: bytes) -> str | None:
        """Detect image type from magic bytes."""
        if len(data) < 12:
            return None
        # JPEG: FF D8 FF
        if data[:3] == b'\xff\xd8\xff':
            return 'jpeg'
        # PNG: 89 50 4E 47 0D 0A 1A 0A
        if data[:8] == b'\x89PNG\r\n\x1a\n':
            return 'png'
        # GIF: GIF87a or GIF89a
        if data[:6] in (b'GIF87a', b'GIF89a'):
            return 'gif'
        # WebP: RIFF....WEBP
        if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
            return 'webp'
        return None
    
    detected_type = detect_image_type(file_bytes[:512])
    if not detected_type or detected_type not in ['jpeg', 'png', 'webp', 'gif']:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"File content is not a valid image. Detected: {detected_type or 'unknown'}"
        )
    
        # Sanitize and generate safe unique filename
    safe_filename = _sanitize_filename(file.filename)

    supabase_url = os.getenv("SUPABASE_URL", "").rstrip("/")
    supabase_key = os.getenv("SUPABASE_SECRET_KEY", "")
    bucket = os.getenv("SUPABASE_BUCKET", "product-images")

    if supabase_url and supabase_key:
        # Permanent storage: Supabase Storage (file_bytes was read and validated above)
        headers = {
            "apikey": supabase_key,
            "Content-Type": file.content_type,
            "x-upsert": "true",
        }
        if supabase_key.startswith("eyJ"):  # legacy JWT-style keys also need Bearer
            headers["Authorization"] = f"Bearer {supabase_key}"
        res = requests.post(
            f"{supabase_url}/storage/v1/object/{bucket}/{safe_filename}",
            headers=headers,
            data=file_bytes,
            timeout=30,
        )
        if not res.ok:
            print(f"Supabase upload failed: {res.status_code} {res.text}", flush=True)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Image storage upload failed",
            )
        product.image_url = f"{supabase_url}/storage/v1/object/public/{bucket}/{safe_filename}"
    else:
        # Local fallback: save to disk
        target_path = os.path.join(UPLOAD_DIR, safe_filename)
        with open(target_path, "wb") as buffer:
            buffer.write(file_bytes)
        product.image_url = f"/uploads/{safe_filename}"

    db.commit()
    db.refresh(product)

    return {
        "message": "Image uploaded successfully",
        "image_url": product.image_url,
        "product_id": product.id
    }
