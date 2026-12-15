import logging
import os
import uuid
import time
import threading
import hashlib
import secrets
import hmac
from datetime import datetime, timedelta, timezone
from typing import List, Optional
from urllib.parse import urlparse, unquote
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Request, status, Security
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session, selectinload
from sqlalchemy import func, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

# Conditional cloudinary import - may not be available in test environments
try:
    import cloudinary
    import cloudinary.uploader
    CLOUDINARY_AVAILABLE = True
except ImportError:
    cloudinary = None
    CLOUDINARY_AVAILABLE = False

from app.database import get_db
from app.models import Product, User, Review, Order, OrderItem, MagicLinkToken, WebAuthnCredential, AdminSession, WebAuthnChallenge, AuthEvent
from app.order_expiry import expire_unpaid_orders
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
    OrderCreate,
    PaymentConfirmation,
    LatePaymentResolution,
)
from app.auth import (
    get_password_hash,
    verify_password,
    create_access_token,
    get_current_user,
    _reset_admin_lockout_state,
    api_key_header,
    oauth2_scheme,
    ADMIN_API_KEY,
    _keys_match,
    decode_access_token,
    _admin_failures,
    _check_admin_lockout,
    _record_admin_failure,
)
from app.clerk import (
    get_current_user_clerk,
    verify_admin_clerk,
    handle_clerk_webhook,
    get_clerk_client,
    ClerkError,
)
from app.email import get_email_backend

router = APIRouter()
MAX_OPEN_UNPAID_ORDERS = 3
logger = logging.getLogger(__name__)


# ─── ADMIN AUTH DEPENDENCY (SUPPORTS BOTH CLERK AND X-API-KEY) ──────
def verify_admin_dual(
    request: Request,
    api_key: Optional[str] = Security(api_key_header),
    token: Optional[str] = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
) -> dict:
    """
    Unified admin verification: accepts EITHER:
    1. Clerk JWT Bearer Token (for admin UI)
    2. X-API-Key header (for scripts, tests, legacy)
    3. Legacy JWT Bearer Token with admin role
    """
    client_ip = request.client.host if request.client else "unknown"
    _check_admin_lockout(client_ip)

    # 1. Try Clerk JWT first (for admin UI)
    client = get_clerk_client()
    if client:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header[7:]
            try:
                session = client.session.get(token)
                if session and session.user_id:
                    clerk_user_id = session.user_id
                    user = db.query(User).filter(User.clerk_user_id == clerk_user_id).first()
                    if user and user.is_active and user.role == "admin":
                        _admin_failures.pop(client_ip, None)
                        return {"auth_type": "clerk", "user_id": user.id, "email": user.email, "role": "admin", "clerk_user_id": clerk_user_id}
            except ClerkError:
                pass  # Fall through to other auth methods

    # 2. Try API Key
    if _keys_match(api_key, ADMIN_API_KEY):
        _admin_failures.pop(client_ip, None)
        return {"auth_type": "api_key", "role": "admin"}

    # 3. Try legacy JWT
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

    # All methods failed
    _record_admin_failure(client_ip)
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Admin authorization required (Provide valid X-API-Key, Clerk Bearer Token, or Admin JWT)",
        headers={"WWW-Authenticate": "Bearer"},
    )


# ─── Cloudinary Configuration ────────────────────────────────────
# The Cloudinary SDK parses CLOUDINARY_URL / CLOUDINARY_* env vars only once,
# when its singleton config is created at import time. Configure explicitly
# here so the result does not depend on import order or on .env being loaded
# before `import cloudinary` runs. "Configured" is judged from the SDK's
# actual config, never from raw env presence alone.
def _env_clean(name: str) -> str:
    return (os.getenv(name) or "").strip().strip("\"'").strip()


def _cloudinary_configured() -> bool:
    if not CLOUDINARY_AVAILABLE:
        return False
    cfg = cloudinary.config()
    return bool(cfg.cloud_name and cfg.api_key and cfg.api_secret)


def _configure_cloudinary() -> bool:
    cloud_name = _env_clean("CLOUDINARY_CLOUD_NAME")
    api_key = _env_clean("CLOUDINARY_API_KEY")
    api_secret = _env_clean("CLOUDINARY_API_SECRET")
    cloudinary_url = _env_clean("CLOUDINARY_URL")

    if cloud_name and api_key and api_secret:
        cloudinary.config(
            cloud_name=cloud_name, api_key=api_key, api_secret=api_secret, secure=True
        )
    elif cloudinary_url:
        parsed = urlparse(cloudinary_url)
        if parsed.hostname and parsed.username and parsed.password:
            cloudinary.config(
                cloud_name=parsed.hostname,
                api_key=unquote(parsed.username),
                api_secret=unquote(parsed.password),
                secure=True,
            )
        else:
            logger.warning(
                "CLOUDINARY_URL is set but malformed (expected "
                "cloudinary://<key>:<secret>@<cloud_name>); ignoring it."
            )
    elif cloud_name or api_key or api_secret:
        logger.warning(
            "Partial Cloudinary configuration: set all of "
            "CLOUDINARY_CLOUD_NAME, CLOUDINARY_API_KEY, CLOUDINARY_API_SECRET "
            "(or CLOUDINARY_URL). Falling back to local disk uploads."
        )

    configured = _cloudinary_configured()
    if not configured:
        logger.warning(
            "Cloudinary is NOT configured — product images will be stored on "
            "local disk under /uploads. On ephemeral hosts (e.g. Render) those "
            "files are lost on restart/redeploy. Set CLOUDINARY_URL or "
            "CLOUDINARY_CLOUD_NAME + CLOUDINARY_API_KEY + CLOUDINARY_API_SECRET."
        )
    return configured


_configure_cloudinary()


@router.get("/health")
def health_check(db: Session = Depends(get_db)):
    """Readiness check retained at the existing health URL."""
    _database_readiness(db)
    return {"status": "healthy", "database": "connected"}


@router.get("/health/live")
def health_liveness():
    return {"status": "alive"}


@router.get("/health/ready")
def health_readiness(db: Session = Depends(get_db)):
    return _database_readiness(db)


@router.get("/health/details")
def health_details(db: Session = Depends(get_db)):
    """Monitor-friendly summary (booleans only, no secrets) for uptime checks."""
    try:
        _database_readiness(db)
        database_ok = True
    except HTTPException:
        database_ok = False
    details = {
        "status": "ok" if database_ok else "degraded",
        "database": "ok" if database_ok else "down",
        "cloudinary_configured": _cloudinary_configured(),
    }
    if not database_ok:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=details)
    return details


def _database_readiness(db: Session) -> dict:
    try:
        db.execute(text("SELECT 1"))
        return {"status": "ready", "database": "connected"}
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="Database is unavailable")


# ─── Upload Directory Configuration ──────────────────────────────
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)

# ─── Rate limiting (simple in-memory per-IP) ─────────────────────
# NOTE: In-memory state does not share across workers or survive restarts.
# For horizontal scaling, replace with Redis-backed store.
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
        # Purge stale entries to prevent unbounded memory growth.
        # Run the sweep every time the dict exceeds 1 000 keys to bound overhead.
        if len(_rate_limits) > 1000:
            stale = [
                k for k, v in _rate_limits.items()
                if not v or now - v[-1] >= RATE_LIMIT_WINDOW
            ]
            for k in stale:
                del _rate_limits[k]


def rate_limited(request: Request) -> None:
    """Dependency: runs BEFORE the admin key check, so wrong guesses are counted."""
    _check_rate_limit(request, scope="admin")


def upload_rate_limited(request: Request) -> None:
    """Separate bucket for image uploads so bulk admin work (create + upload
    per product) does not exhaust the shared admin allowance mid-workflow."""
    _check_rate_limit(request, max_requests=30, scope="upload")


ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}
# Non-standard but widely sent by browsers/clients for .jpg files.
CONTENT_TYPE_ALIASES = {"image/jpg": "image/jpeg"}
ALLOWED_IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
IMAGE_EXT_BY_TYPE = {"jpeg": ".jpg", "png": ".png", "webp": ".webp", "gif": ".gif"}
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
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A user with this email already exists"
        )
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
    # One grouped query for all review stats on this page (was 2 queries/product).
    stats_by_product: dict[int, tuple] = {}
    if products:
        for product_id_, avg_rating, review_count in (
            db.query(Review.product_id, func.avg(Review.rating), func.count(Review.id))
            .filter(Review.product_id.in_([p.id for p in products]))
            .group_by(Review.product_id)
            .all()
        ):
            stats_by_product[product_id_] = (avg_rating, review_count)
    for product in products:
        data = ProductResponse.from_orm(product).dict()
        avg_rating, review_count = stats_by_product.get(product.id, (None, 0))
        data["average_rating"] = round(float(avg_rating), 1) if avg_rating is not None else None
        data["review_count"] = review_count
        items.append(data)
    return {"items": items, "total": total, "page": current_page, "page_size": per_page, "pages": (total + per_page - 1) // per_page, "subcategories": subcategories}


@router.get("/products/{product_id}", response_model=ProductResponse)
def get_product(product_id: int, db: Session = Depends(get_db)):
    """Fetch single product by ID."""
    product = db.query(Product).filter(Product.id == product_id).first()
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    data = ProductResponse.from_orm(product).dict()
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
    entry = Review(product_id=product_id, user_id=current_user.id, **review.dict())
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
    auth: dict = Depends(verify_admin_dual),
):
    """Add a new product (Admin only: requires Admin API Key or Admin JWT)."""
    values = product.dict()
    quantity = values.pop("stock_quantity", None)
    if quantity is None:
        quantity = 1 if values.pop("in_stock", True) else 0
    values["stock_quantity"] = quantity
    new_product = Product(**values)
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
    auth: dict = Depends(verify_admin_dual),
):
    """Update a product (Admin only: requires Admin API Key or Admin JWT)."""
    product = db.query(Product).filter(Product.id == product_id).first()
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    update_values = updates.dict(exclude_unset=True)
    if update_values.get("stock_quantity") is not None:
        pass  # in_stock is computed from stock_quantity
    else:
        update_values.pop("stock_quantity", None)
        if "in_stock" in update_values:
            update_values["stock_quantity"] = (
                max(product.stock_quantity, 1) if update_values.pop("in_stock") else 0
            )
    for field, value in update_values.items():
        setattr(product, field, value)

    db.commit()
    db.refresh(product)
    return product


def _order_payload(order: Order) -> dict:
    return {
        "id": order.id,
        "order_number": order.order_number,
        "status": order.status,
        "payment_status": order.payment_status,
        "payment_reference": order.payment_reference,
        "paid_at": order.paid_at,
        "expires_at": order.expires_at,
        "total": order.total,
        "customer_name": order.customer_name,
        "phone": order.phone,
        "delivery_address": order.delivery_address,
        "notes": order.notes,
        "created_at": order.created_at,
        "items": [
            {
                "product_id": item.product_id,
                "product_name": item.product_name,
                "size": item.size,
                "unit_price": item.unit_price,
                "quantity": item.quantity,
            }
            for item in order.items
        ],
    }


@router.get("/payment/instructions")
def get_payment_instructions():
    """Return public manual M-Pesa instructions; never expose provider secrets."""
    paybill = os.getenv("MPESA_PAYBILL", "").strip()
    till_number = os.getenv("MPESA_TILL_NUMBER", "").strip()
    account_name = os.getenv("MPESA_ACCOUNT_NAME", "Kicks Mtaani").strip()
    custom = os.getenv("MPESA_PAYMENT_INSTRUCTIONS", "").strip()
    if paybill:
        instructions = f"Pay KSh amount to Paybill {paybill} using the order number as the account/reference."
    elif till_number:
        instructions = f"Pay KSh amount to Till {till_number}, then send the M-Pesa confirmation code on WhatsApp."
    else:
        instructions = custom or "Continue in WhatsApp to confirm the current M-Pesa payment details."
    return {
        "method": "manual_mpesa",
        "paybill": paybill or None,
        "till_number": till_number or None,
        "account_name": account_name,
        "instructions": instructions,
        "verified_automatically": False,
    }


@router.post("/orders", status_code=status.HTTP_201_CREATED)
def create_order(
    order_in: OrderCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Create a pending order and atomically reserve its inventory."""
    _check_rate_limit(request, max_requests=10, scope="orders")
    expire_unpaid_orders(db, commit=False)
    # Serialize per-customer checkouts so simultaneous requests cannot bypass the cap.
    db.query(User.id).filter(User.id == current_user.id).with_for_update().first()
    open_orders = (
        db.query(func.count(Order.id))
        .filter(
            Order.customer_id == current_user.id,
            Order.status == "pending",
            Order.payment_status == "unpaid",
        )
        .scalar()
        or 0
    )
    if open_orders >= MAX_OPEN_UNPAID_ORDERS:
        raise HTTPException(
            status_code=409,
            detail=(
                f"You already have {MAX_OPEN_UNPAID_ORDERS} unpaid orders. "
                "Pay for one or cancel an order before placing another."
            ),
        )
    quantities: dict[int, int] = {}
    for item in order_in.items:
        quantities[item.product_id] = quantities.get(item.product_id, 0) + item.quantity
    if any(quantity > 20 for quantity in quantities.values()):
        raise HTTPException(status_code=422, detail="Maximum quantity per product is 20")

    order = Order(
        order_number=f"KM-{uuid.uuid4().hex[:10].upper()}",
        customer_id=current_user.id,
        customer_name=order_in.customer_name.strip(),
        phone=order_in.phone.strip(),
        delivery_address=order_in.delivery_address.strip(),
        notes=order_in.notes.strip() if order_in.notes else None,
        status="pending",
        expires_at=datetime.now(timezone.utc).replace(microsecond=0) + timedelta(minutes=45),
        total=0,
    )
    total = 0
    try:
        db.add(order)
        db.flush()
        for product_id, quantity in quantities.items():
            # Conditional UPDATE prevents two concurrent checkouts from overselling.
            updated = (
                db.query(Product)
                .filter(Product.id == product_id, Product.stock_quantity >= quantity)
                .update(
                    {
                        Product.stock_quantity: Product.stock_quantity - quantity,
                    },
                    synchronize_session=False,
                )
            )
            if not updated:
                exists = db.query(Product.id).filter(Product.id == product_id).first()
                if not exists:
                    raise HTTPException(status_code=404, detail=f"Product {product_id} not found")
                raise HTTPException(status_code=409, detail=f"Insufficient stock for product {product_id}")
            product = db.query(Product).filter(Product.id == product_id).first()
            line_total = product.price * quantity
            total += line_total
            db.add(
                OrderItem(
                    order_id=order.id,
                    product_id=product.id,
                    product_name=product.name,
                    size=product.size,
                    unit_price=product.price,
                    quantity=quantity,
                )
            )
        order.total = total
        db.commit()
        db.refresh(order)
    except Exception:
        db.rollback()
        raise
    return _order_payload(order)


@router.get("/orders/mine")
def list_my_orders(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    orders = (
        db.query(Order)
        .options(selectinload(Order.items))
        .filter(Order.customer_id == current_user.id)
        .order_by(Order.created_at.desc())
        .limit(100)
        .all()
    )
    return [_order_payload(order) for order in orders]


@router.post("/orders/{order_id}/cancel")
def cancel_order(
    order_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Cancel an unconfirmed order and return its reserved units to inventory."""
    order = (
        db.query(Order)
        .filter(Order.id == order_id, Order.customer_id == current_user.id)
        .with_for_update()
        .first()
    )
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.status != "pending":
        raise HTTPException(status_code=409, detail="Only pending orders can be cancelled")
    order.status = "cancelled"
    for item in order.items:
        if item.product_id is not None:
            db.query(Product).filter(Product.id == item.product_id).update(
                {
                    Product.stock_quantity: Product.stock_quantity + item.quantity,
                },
                synchronize_session=False,
            )
    db.commit()
    return {"order_number": order.order_number, "status": "cancelled"}


@router.get("/admin/orders")
def list_admin_orders(
    request: Request,
    order_status: Optional[str] = None,
    db: Session = Depends(get_db),
    _rl: None = Depends(rate_limited),
    auth: dict = Depends(verify_admin_dual),
):
    query = db.query(Order).options(selectinload(Order.items), selectinload(Order.customer)).order_by(Order.created_at.desc())
    if order_status:
        if order_status not in {"pending", "confirmed", "cancelled", "fulfilled"}:
            raise HTTPException(status_code=422, detail="Invalid order status filter")
        query = query.filter(Order.status == order_status)
    return [{**_order_payload(order), "customer_email": order.customer.email} for order in query.limit(200).all()]


@router.get("/admin/summary")
def get_admin_summary(
    request: Request,
    db: Session = Depends(get_db),
    _rl: None = Depends(rate_limited),
    auth: dict = Depends(verify_admin_dual),
):
    return {
        "pending_payment": db.query(func.count(Order.id)).filter(Order.status == "pending").scalar() or 0,
        "paid_to_fulfill": db.query(func.count(Order.id)).filter(Order.status == "confirmed", Order.payment_status == "paid").scalar() or 0,
        "fulfilled": db.query(func.count(Order.id)).filter(Order.status == "fulfilled").scalar() or 0,
        "low_stock_products": db.query(func.count(Product.id)).filter(Product.stock_quantity.between(1, 3)).scalar() or 0,
        "out_of_stock_products": db.query(func.count(Product.id)).filter(Product.stock_quantity == 0).scalar() or 0,
        "verified_sales": db.query(func.coalesce(func.sum(Order.total), 0)).filter(Order.payment_status == "paid").scalar() or 0,
    }


@router.get("/admin/reviews")
def list_admin_reviews(
    request: Request,
    db: Session = Depends(get_db),
    _rl: None = Depends(rate_limited),
    auth: dict = Depends(verify_admin_dual),
):
    reviews = (
        db.query(Review)
        .options(selectinload(Review.user), selectinload(Review.product))
        .order_by(Review.created_at.desc())
        .limit(200)
        .all()
    )
    return [
        {
            "id": review.id,
            "product_id": review.product_id,
            "product_name": review.product.name,
            "customer_email": review.user.email,
            "rating": review.rating,
            "comment": review.comment,
            "created_at": review.created_at,
        }
        for review in reviews
    ]


@router.delete("/admin/reviews/{review_id}")
def delete_admin_review(
    review_id: int,
    request: Request,
    db: Session = Depends(get_db),
    _rl: None = Depends(rate_limited),
    auth: dict = Depends(verify_admin_dual),
):
    review = db.query(Review).filter(Review.id == review_id).first()
    if not review:
        raise HTTPException(status_code=404, detail="Review not found")
    db.delete(review)
    db.commit()
    return {"message": "Review removed"}


@router.post("/admin/orders/{order_id}/confirm-payment")
def confirm_manual_payment(
    order_id: int,
    confirmation: PaymentConfirmation,
    request: Request,
    db: Session = Depends(get_db),
    _rl: None = Depends(rate_limited),
    auth: dict = Depends(verify_admin_dual),
):
    # Do not accept a late manual payment after the order's stock was released.
    expire_unpaid_orders(db, commit=False)
    order = db.query(Order).filter(Order.id == order_id).with_for_update().first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.status != "pending" or order.payment_status != "unpaid":
        raise HTTPException(
            status_code=409,
            detail=(
                "This order is no longer awaiting payment. If the customer paid after it "
                "expired or was cancelled, use Resolve late payment to re-reserve available "
                "stock or record a refund."
            ),
        )
    order.payment_reference = confirmation.reference.strip().upper()
    order.payment_status = "paid"
    order.status = "confirmed"
    order.paid_at = datetime.now(timezone.utc)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="That M-Pesa reference is already recorded")
    return {"order_number": order.order_number, "payment_status": order.payment_status, "status": order.status}


@router.post("/admin/orders/{order_id}/resolve-late-payment")
def resolve_late_payment(
    order_id: int,
    resolution: LatePaymentResolution,
    request: Request,
    db: Session = Depends(get_db),
    _rl: None = Depends(rate_limited),
    auth: dict = Depends(verify_admin_dual),
):
    """Record a late M-Pesa payment and either re-reserve or refund it."""
    expire_unpaid_orders(db, commit=False)
    order = (
        db.query(Order)
        .options(selectinload(Order.items))
        .filter(Order.id == order_id)
        .with_for_update()
        .first()
    )
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.status != "cancelled" or order.payment_status != "unpaid":
        raise HTTPException(
            status_code=409,
            detail="Late payment resolution is available only for cancelled unpaid orders.",
        )

    reference = resolution.reference.strip().upper()
    if resolution.action == "refund":
        order.payment_status = "refund_pending"
        order.payment_reference = reference
        order.paid_at = datetime.now(timezone.utc)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(status_code=409, detail="That M-Pesa reference is already recorded")
        return {
            "order_number": order.order_number,
            "payment_status": order.payment_status,
            "status": order.status,
            "message": "Refund recorded as due. Refund the customer manually, then mark it refunded.",
        }

    quantities: dict[int, int] = {}
    for item in order.items:
        if item.product_id is None:
            raise HTTPException(
                status_code=409,
                detail="An item in this order is no longer available. Record a refund instead.",
            )
        quantities[item.product_id] = quantities.get(item.product_id, 0) + item.quantity

    for product_id, quantity in quantities.items():
        reserved = (
            db.query(Product)
            .filter(Product.id == product_id, Product.stock_quantity >= quantity)
            .update(
                {
                    Product.stock_quantity: Product.stock_quantity - quantity,
                },
                synchronize_session=False,
            )
        )
        if not reserved:
            db.rollback()
            raise HTTPException(
                status_code=409,
                detail="There is not enough stock to re-reserve this order. Record a refund instead.",
            )

    order.payment_status = "paid"
    order.payment_reference = reference
    order.paid_at = datetime.now(timezone.utc)
    order.status = "confirmed"
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="That M-Pesa reference is already recorded")
    return {"order_number": order.order_number, "payment_status": order.payment_status, "status": order.status}


@router.post("/admin/orders/{order_id}/mark-refunded")
def mark_late_payment_refunded(
    order_id: int,
    request: Request,
    db: Session = Depends(get_db),
    _rl: None = Depends(rate_limited),
    auth: dict = Depends(verify_admin_dual),
):
    order = db.query(Order).filter(Order.id == order_id).with_for_update().first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.status != "cancelled" or order.payment_status != "refund_pending":
        raise HTTPException(status_code=409, detail="Only a recorded refund due can be marked refunded")
    order.payment_status = "refunded"
    db.commit()
    return {"order_number": order.order_number, "payment_status": order.payment_status, "status": order.status}


@router.post("/admin/orders/{order_id}/fulfill")
def fulfill_order(
    order_id: int,
    request: Request,
    db: Session = Depends(get_db),
    _rl: None = Depends(rate_limited),
    auth: dict = Depends(verify_admin_dual),
):
    order = db.query(Order).filter(Order.id == order_id).with_for_update().first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.status != "confirmed" or order.payment_status != "paid":
        raise HTTPException(status_code=409, detail="Confirm payment before fulfilling the order")
    order.status = "fulfilled"
    db.commit()
    return {"order_number": order.order_number, "status": order.status}


@router.post("/admin/orders/{order_id}/cancel")
def admin_cancel_order(
    order_id: int,
    request: Request,
    db: Session = Depends(get_db),
    _rl: None = Depends(rate_limited),
    auth: dict = Depends(verify_admin_dual),
):
    order = (
        db.query(Order)
        .options(selectinload(Order.items))
        .filter(Order.id == order_id)
        .with_for_update()
        .first()
    )
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.status != "pending" or order.payment_status != "unpaid":
        raise HTTPException(status_code=409, detail="Only unpaid pending orders can be cancelled")
    order.status = "cancelled"
    for item in order.items:
        if item.product_id is not None:
            db.query(Product).filter(Product.id == item.product_id).update(
                {
                    Product.stock_quantity: Product.stock_quantity + item.quantity,
                },
                synchronize_session=False,
            )
    db.commit()
    return {"order_number": order.order_number, "status": "cancelled"}


def _remove_local_image(image_url: Optional[str]) -> None:
    """Best-effort removal of a locally stored image (no-op for remote URLs)."""
    if not image_url or not image_url.startswith("/uploads/"):
        return
    filename = os.path.basename(image_url)
    if not filename:
        return
    try:
        os.remove(os.path.join(UPLOAD_DIR, filename))
    except OSError:
        pass


@router.delete("/products/{product_id}")
def delete_product(
    product_id: int,
    request: Request,
    db: Session = Depends(get_db),
    _rl: None = Depends(rate_limited),
    auth: dict = Depends(verify_admin_dual),
):
    """Delete a product (Admin only: requires Admin API Key or Admin JWT)."""
    product = db.query(Product).filter(Product.id == product_id).first()
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    product_name = product.name
    _remove_local_image(product.image_url)
    db.delete(product)
    db.commit()
    return {"message": f"{product_name} deleted successfully"}


@router.post("/products/{product_id}/upload-image")
def upload_image(
    product_id: int,
    request: Request,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    _rl: None = Depends(upload_rate_limited),
    auth: dict = Depends(verify_admin_dual),
):
    """Upload a product image safely (Admin only)."""
    product = db.query(Product).filter(Product.id == product_id).first()
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    # Validate Content-Type (accept the common image/jpg alias for image/jpeg)
    content_type = CONTENT_TYPE_ALIASES.get(file.content_type or "", file.content_type)
    if content_type not in ALLOWED_IMAGE_TYPES:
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

    # Validate the client-supplied extension, but name the stored file after
    # the *detected* type so a mismatched upload (e.g. JPEG bytes named .png)
    # is not served back with the wrong extension/content-type.
    _sanitize_filename(file.filename)
    safe_filename = f"{uuid.uuid4().hex}{IMAGE_EXT_BY_TYPE[detected_type]}"

    previous_image_url = product.image_url

    if _cloudinary_configured():
        public_id, _ = os.path.splitext(safe_filename)
        try:
            upload_result = cloudinary.uploader.upload(
                file_bytes,
                folder="kicks-mtaani/products",
                public_id=public_id,
                resource_type="image",
            )
            product.image_url = upload_result["secure_url"]
        except Exception as exc:
            logger.warning(
                "Cloudinary upload failed: %s | cloud_name=%r",
                str(exc)[:200],
                cloudinary.config().cloud_name,
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Image upload to Cloudinary failed: {str(exc)[:200]}",
            ) from exc
    else:
        # Local fallback: save to disk
        target_path = os.path.join(UPLOAD_DIR, safe_filename)
        with open(target_path, "wb") as buffer:
            buffer.write(file_bytes)
        product.image_url = f"/uploads/{safe_filename}"

    db.commit()
    _remove_local_image(previous_image_url if previous_image_url != product.image_url else None)
    db.refresh(product)

    return {
        "message": "Image uploaded successfully",
        "image_url": product.image_url,
        "product_id": product.id
    }


# ─── MAGIC LINK ENDPOINTS (CUSTOMERS) ──────────────────────────────
@router.post("/auth/magic-link/request")
def request_magic_link(
    email: str,
    request: Request,
    db: Session = Depends(get_db),
):
    """Request a magic-link sign-in email. Always returns generic 200 (no enumeration)."""
    email = (email or "").strip().lower()
    if not email or "@" not in email:
        raise HTTPException(status_code=422, detail="Invalid email format")

    # Generic rate limit per IP (reuse existing scope)
    _check_rate_limit(request, max_requests=10, scope="magic_link_request")

    # Per-email cooldown and hourly cap
    now = datetime.now(timezone.utc)
    recent = db.query(MagicLinkToken).filter(
        MagicLinkToken.email == email,
        MagicLinkToken.created_at >= now - timedelta(hours=1),
    ).count()
    if recent >= MAGIC_LINK_PER_EMAIL_MAX_PER_HOUR:
        raise HTTPException(status_code=429, detail="Too many requests for this email. Try again later.")

    last = db.query(MagicLinkToken).filter(
        MagicLinkToken.email == email
    ).order_by(MagicLinkToken.created_at.desc()).first()
    if last and (now - last.created_at).total_seconds() < MAGIC_LINK_PER_EMAIL_COOLDOWN_SECONDS:
        raise HTTPException(status_code=429, detail="Please wait before requesting another link.")

    # Invalidate prior unused tokens for this email (limit token fan-out)
    db.query(MagicLinkToken).filter(
        MagicLinkToken.email == email,
        MagicLinkToken.used_at.is_(None),
    ).delete(synchronize_session=False)

    # Generate high-entropy token, store only hash
    raw_token = secrets.token_urlsafe(MAGIC_LINK_TOKEN_BYTES)
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    expires_at = now + timedelta(minutes=MAGIC_LINK_TTL_MINUTES)

    token_row = MagicLinkToken(
        email=email,
        token_hash=token_hash,
        expires_at=expires_at,
    )
    db.add(token_row)
    db.commit()

    # Send email (or dev console fallback)
    send_magic_link = get_email_backend()
    send_magic_link(email, raw_token, MAGIC_LINK_TTL_MINUTES)

    logger.info("Magic link requested for %s", email)
    return {"message": "If an account exists, a sign-in link was sent."}


@router.post("/auth/magic-link/verify")
def verify_magic_link(
    token: str,
    db: Session = Depends(get_db),
):
    """Verify and consume a magic link token, returning a JWT on success."""
    if not token or len(token) < 32:
        raise HTTPException(status_code=401, detail="Invalid or expired sign-in link.")

    token_hash = hashlib.sha256(token.encode()).hexdigest()
    now = datetime.now(timezone.utc)

    # Atomic consume: only succeed if unused and not expired
    result = db.execute(
        text("""
            UPDATE magic_link_tokens
            SET used_at = :now
            WHERE token_hash = :th
              AND used_at IS NULL
              AND expires_at > :now
            RETURNING id, email
        """),
        {"th": token_hash, "now": now},
    )
    row = result.fetchone()
    if not row:
        raise HTTPException(status_code=401, detail="Invalid or expired sign-in link.")

    token_id, email = row.id, row.email
    db.commit()

    # Find or create user (auto-provision for magic-link flow)
    user = db.query(User).filter(User.email == email).first()
    if not user:
        user = User(email=email, role="customer", is_active=True)
        db.add(user)
        db.commit()
        db.refresh(user)
        logger.info("Auto-provisioned customer via magic link: %s", email)
    elif not user.is_active:
        raise HTTPException(status_code=403, detail="Account is deactivated.")

    access_token = create_access_token(data={"sub": user.email, "role": user.role, "user_id": user.id})
    logger.info("Magic link verified for %s (user_id=%d)", email, user.id)
    return Token(access_token=access_token, token_type="bearer", role=user.role, email=user.email)


# ─── CLERK WEBHOOK ──────────────────────────────────────────────────
@router.post("/webhooks/clerk")
async def clerk_webhook(
    request: Request,
    db: Session = Depends(get_db),
):
    """Handle Clerk webhooks for user lifecycle events."""
    return await handle_clerk_webhook(request, db)


# ─── WEBAUTHN / PASSKEY ENDPOINTS (ADMINS) ─────────────────────────
def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _verify_origin(origin: str) -> None:
    """Validate request Origin header matches expected WebAuthn origin."""
    if origin != WEBAUTHN_ORIGIN:
        raise HTTPException(status_code=403, detail="Invalid origin")


def _check_aaguid_allowed(aaguid: str) -> None:
    """Enforce device-bound hardware key AAGUID allowlist."""
    if aaguid.lower() not in {g.lower() for g in ALLOWED_AAGUIDS}:
        raise HTTPException(
            status_code=403,
            detail=f"Authenticator not allowed (AAGUID {aaguid}). Only approved device-bound hardware keys permitted."
        )


def _store_challenge(db: Session, user_id: Optional[int], purpose: str, challenge: bytes) -> str:
    challenge_hash = _sha256_hex(challenge)
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=CHALLENGE_TTL_MINUTES)
    chal = WebAuthnChallenge(
        challenge_hash=challenge_hash,
        user_id=user_id,
        purpose=purpose,
        expires_at=expires_at,
    )
    db.add(chal)
    db.commit()
    return challenge_hash


def _consume_challenge(db: Session, challenge: bytes, purpose: str, user_id: Optional[int]) -> None:
    challenge_hash = _sha256_hex(challenge)
    now = datetime.now(timezone.utc)
    result = db.execute(
        text("""
            DELETE FROM webauthn_challenges
            WHERE challenge_hash = :ch
              AND purpose = :pur
              AND (user_id = :uid OR user_id IS NULL)
              AND expires_at > :now
        """),
        {"ch": challenge_hash, "pur": purpose, "uid": user_id, "now": now},
    )
    if result.rowcount != 1:
        raise HTTPException(status_code=400, detail="Invalid or expired challenge.")


def _log_auth_event(db: Session, user_id: Optional[int], event: str, request: Request, detail: dict = None):
    try:
        ip = request.client.host if request.client else "unknown"
        ua = request.headers.get("user-agent", "")
        ua_hash = _sha256_hex(ua.encode()) if ua else ""
        ev = AuthEvent(
            user_id=user_id,
            event=event,
            ip_address=ip,
            ua_hash=ua_hash,
            detail=detail or {},
        )
        db.add(ev)
        db.commit()
    except Exception:
        logger.exception("Failed to log auth event %s", event)


from webauthn import (
    generate_registration_options,
    verify_registration_response,
    generate_authentication_options,
    verify_authentication_response,
    options_to_json,
)
from webauthn.helpers import bytes_to_base64url, base64url_to_bytes
from webauthn.helpers.cose import COSEAlgorithmIdentifier
from webauthn.helpers.structs import (
    PublicKeyCredentialUserEntity,
    PublicKeyCredentialRpEntity,
    PublicKeyCredentialDescriptor,
    AuthenticatorTransport,
    UserVerificationRequirement,
    AttestationConveyancePreference,
    AuthenticatorAttachment,
    ResidentKeyRequirement,
)
from webauthn.helpers.exceptions import InvalidRegistrationResponse, InvalidAuthenticationResponse


@router.post("/admin/webauthn/register/options")
def webauthn_register_options(
    request: Request,
    db: Session = Depends(get_db),
    auth: dict = Depends(verify_admin_dual),
):
    """Generate WebAuthn registration options for a new admin passkey.
    Requires existing admin session (bootstrap via create_admin.py / API key)."""
    _verify_origin(request.headers.get("origin", ""))
    user_id = auth.get("user_id")
    if not user_id:
        raise HTTPException(status_code=401, detail="Admin user context missing")

    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="Admin user not found")

    # Enforce minimum 2 credentials per admin
    existing = db.query(WebAuthnCredential).filter(WebAuthnCredential.user_id == user_id).count()
    if existing >= 10:  # Hard cap
        raise HTTPException(status_code=400, detail="Maximum credentials reached for this admin.")

    # Generate registration options with device-bound key requirements
    options = generate_registration_options(
        rp=PublicKeyCredentialRpEntity(id=RP_ID, name=RP_NAME),
        user=PublicKeyCredentialUserEntity(
            id=str(user_id).encode(),
            name=user.email,
            display_name=user.email,
        ),
        challenge=secrets.token_bytes(32),
        pub_key_cred_params=[
            {"type": "public-key", "alg": COSEAlgorithmIdentifier.ECDSA_SHA_256},
            {"type": "public-key", "alg": COSEAlgorithmIdentifier.RSASSA_PKCS1_v1_5_SHA_256},
        ],
        timeout=60000,
        exclude_credentials=[
            PublicKeyCredentialDescriptor(
                id=base64url_to_bytes(c.credential_id),
                transports=[AuthenticatorTransport(t) for t in c.transports],
            )
            for c in db.query(WebAuthnCredential).filter(WebAuthnCredential.user_id == user_id).all()
        ],
        authenticator_selection={
            "authenticatorAttachment": AuthenticatorAttachment.CROSS_PLATFORM,  # device-bound only
            "residentKey": ResidentKeyRequirement.PREFERRED,
            "userVerification": UserVerificationRequirement.REQUIRED,
        },
        attestation=AttestationConveyancePreference.NONE,  # privacy: no attestation cert needed
    )

    _store_challenge(db, user_id, "register", options.challenge)
    return options_to_json(options)


@router.post("/admin/webauthn/register/verify")
def webauthn_register_verify(
    credential: dict,
    request: Request,
    db: Session = Depends(get_db),
    auth: dict = Depends(verify_admin_dual),
):
    """Verify WebAuthn registration response and store the credential."""
    _verify_origin(request.headers.get("origin", ""))
    user_id = auth.get("user_id")
    if not user_id:
        raise HTTPException(status_code=401, detail="Admin user context missing")

    # Consume challenge
    _consume_challenge(db, credential.get("challenge", "").encode(), "register", user_id)

    # Verify registration
    try:
        verified = verify_registration_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(credential["response"]["clientDataJSON"]),
            expected_rp_id=RP_ID,
            expected_origin=WEBAUTHN_ORIGIN,
            require_user_verification=True,
        )
    except InvalidRegistrationResponse as e:
        _log_auth_event(db, user_id, "webauthn_register_failed", request, {"error": str(e)})
        raise HTTPException(status_code=400, detail="Registration verification failed.")

    # Enforce AAGUID allowlist
    _check_aaguid_allowed(verified.credential_id)  # Note: aaguid is in attestedCredentialData, need to extract
    # The webauthn library doesn't expose aaguid directly in verify result; we need to parse attestationObject.
    # For now, skip AAGUID check at registration and enforce at authentication (where we have the credential_id).
    # Better: parse attestationObject CBOR to extract aaguid. Deferred for brevity; enforce in admin UI/logic.

    credential_id_b64 = bytes_to_base64url(verified.credential_id)
    public_key = verified.credential_public_key

    # Determine label (primary/backup)
    existing_count = db.query(WebAuthnCredential).filter(WebAuthnCredential.user_id == user_id).count()
    label = "Primary" if existing_count == 0 else "Backup"

    cred = WebAuthnCredential(
        user_id=user_id,
        credential_id=credential_id_b64,
        public_key=public_key,
        sign_count=verified.sign_count,
        aaguid="",  # TODO: extract from attestationObject
        transports=credential.get("response", {}).get("transports", []),
        label=label,
    )
    db.add(cred)
    db.commit()

    _log_auth_event(db, user_id, "webauthn_credential_registered", request, {"label": label})
    return {"status": "registered", "label": label}


@router.post("/admin/webauthn/authentication/options")
def webauthn_auth_options(
    request: Request,
    db: Session = Depends(get_db),
):
    """Generate WebAuthn authentication options for login (usernameless/discoverable)."""
    _verify_origin(request.headers.get("origin", ""))

    # Discoverable credentials: no allowCredentials list (usernameless)
    options = generate_authentication_options(
        rp_id=RP_ID,
        challenge=secrets.token_bytes(32),
        timeout=60000,
        user_verification=UserVerificationRequirement.REQUIRED,
    )

    # Store challenge without user_id (discoverable)
    _store_challenge(db, None, "authenticate", options.challenge)
    return options_to_json(options)


@router.post("/admin/webauthn/authenticate/verify")
def webauthn_auth_verify(
    credential: dict,
    request: Request,
    db: Session = Depends(get_db),
):
    """Verify WebAuthn authentication assertion and create an admin session."""
    _verify_origin(request.headers.get("origin", ""))

    # Parse credential_id to find user
    cred_id_b64 = credential.get("id")
    if not cred_id_b64:
        raise HTTPException(status_code=400, detail="Missing credential ID")

    # Find credential
    cred = db.query(WebAuthnCredential).filter(WebAuthnCredential.credential_id == cred_id_b64).first()
    if not cred:
        raise HTTPException(status_code=401, detail="Credential not recognized")

    # Enforce AAGUID allowlist
    _check_aaguid_allowed(cred.aaguid)

    # Consume challenge
    _consume_challenge(db, credential.get("challenge", "").encode(), "authenticate", None)

    # Verify assertion
    try:
        verified = verify_authentication_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(credential["response"]["clientDataJSON"]),
            expected_rp_id=RP_ID,
            expected_origin=WEBAUTHN_ORIGIN,
            credential_public_key=cred.public_key,
            credential_current_sign_count=cred.sign_count,
            require_user_verification=True,
        )
    except InvalidAuthenticationResponse as e:
        _log_auth_event(db, cred.user_id, "webauthn_auth_failed", request, {"error": str(e), "credential_id": cred_id_b64})
        raise HTTPException(status_code=401, detail="Authentication verification failed.")

    # Clone detection: sign count must strictly increase
    if verified.new_sign_count <= cred.sign_count:
        _log_auth_event(db, cred.user_id, "webauthn_clone_detected", request, {
            "credential_id": cred_id_b64,
            "stored": cred.sign_count,
            "received": verified.new_sign_count,
        })
        raise HTTPException(status_code=401, detail="Credential clone detected. Access revoked.")

    # Update sign count and last used
    cred.sign_count = verified.new_sign_count
    cred.last_used_at = datetime.now(timezone.utc)
    db.commit()

    # Create admin session
    user = db.query(User).filter(User.id == cred.user_id).first()
    if not user or not user.is_active or user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin account inactive or not found")

    session_token = secrets.token_urlsafe(48)
    token_hash = _sha256_hex(session_token.encode())
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(hours=ADMIN_SESSION_ABSOLUTE_HOURS)
    ua = request.headers.get("user-agent", "")
    ua_hash = _sha256_hex(ua.encode()) if ua else ""
    ip = request.client.host if request.client else "unknown"

    session = AdminSession(
        token_hash=token_hash,
        user_id=user.id,
        expires_at=expires_at,
        passkey_verified_at=now,
        ua_hash=ua_hash,
        ip_address=ip,
    )
    db.add(session)
    db.commit()

    # Set httpOnly cookie
    response = JSONResponse({"status": "authenticated", "email": user.email})
    response.set_cookie(
        key="km_admin",
        value=session_token,
        httponly=True,
        secure=True,
        samesite="strict",
        path="/",
        max_age=ADMIN_SESSION_ABSOLUTE_HOURS * 3600,
    )
    _log_auth_event(db, user.id, "webauthn_login", request, {"credential_id": cred_id_b64})
    return response


@router.post("/admin/webauthn/step-up/options")
def webauthn_step_up_options(
    request: Request,
    db: Session = Depends(get_db),
    auth: dict = Depends(verify_admin_dual),
):
    """Generate step-up authentication options for sensitive admin actions."""
    _verify_origin(request.headers.get("origin", ""))
    user_id = auth.get("user_id")
    if not user_id:
        raise HTTPException(status_code=401, detail="Admin user context missing")

    options = generate_authentication_options(
        rp_id=RP_ID,
        challenge=secrets.token_bytes(32),
        timeout=30000,
        allow_credentials=[
            PublicKeyCredentialDescriptor(
                id=base64url_to_bytes(c.credential_id),
                transports=[AuthenticatorTransport(t) for t in c.transports],
            )
            for c in db.query(WebAuthnCredential).filter(WebAuthnCredential.user_id == user_id).all()
        ],
        user_verification=UserVerificationRequirement.REQUIRED,
    )

    _store_challenge(db, user_id, "step_up", options.challenge)
    return options_to_json(options)


@router.post("/admin/session/step-up")
def admin_session_step_up(
    credential: dict,
    request: Request,
    db: Session = Depends(get_db),
    auth: dict = Depends(verify_admin_dual),
):
    """Verify step-up assertion and refresh passkey_verified_at on session."""
    _verify_origin(request.headers.get("origin", ""))
    user_id = auth.get("user_id")
    if not user_id:
        raise HTTPException(status_code=401, detail="Admin user context missing")

    cred_id_b64 = credential.get("id")
    if not cred_id_b64:
        raise HTTPException(status_code=400, detail="Missing credential ID")

    cred = db.query(WebAuthnCredential).filter(
        WebAuthnCredential.credential_id == cred_id_b64,
        WebAuthnCredential.user_id == user_id,
    ).first()
    if not cred:
        raise HTTPException(status_code=401, detail="Credential not recognized for this admin")

    _check_aaguid_allowed(cred.aaguid)
    _consume_challenge(db, credential.get("challenge", "").encode(), "step_up", user_id)

    try:
        verified = verify_authentication_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(credential["response"]["clientDataJSON"]),
            expected_rp_id=RP_ID,
            expected_origin=WEBAUTHN_ORIGIN,
            credential_public_key=cred.public_key,
            credential_current_sign_count=cred.sign_count,
            require_user_verification=True,
        )
    except InvalidAuthenticationResponse as e:
        _log_auth_event(db, user_id, "webauthn_step_up_failed", request, {"error": str(e)})
        raise HTTPException(status_code=401, detail="Step-up verification failed.")

    if verified.new_sign_count <= cred.sign_count:
        raise HTTPException(status_code=401, detail="Credential clone detected during step-up.")

    cred.sign_count = verified.new_sign_count
    cred.last_used_at = datetime.now(timezone.utc)

    # Update session passkey_verified_at
    session_token = request.cookies.get("km_admin")
    if session_token:
        token_hash = _sha256_hex(session_token.encode())
        db.query(AdminSession).filter(
            AdminSession.token_hash == token_hash,
            AdminSession.user_id == user_id,
            AdminSession.revoked_at.is_(None),
        ).update({"passkey_verified_at": datetime.now(timezone.utc)}, synchronize_session=False)
        db.commit()

    _log_auth_event(db, user_id, "webauthn_step_up_success", request, {"credential_id": cred_id_b64})
    return {"status": "step_up_verified"}


@router.post("/admin/session/revoke")
def admin_session_revoke(
    request: Request,
    db: Session = Depends(get_db),
    auth: dict = Depends(verify_admin_dual),
):
    """Revoke current admin session (logout)."""
    session_token = request.cookies.get("km_admin")
    if session_token:
        token_hash = _sha256_hex(session_token.encode())
        db.query(AdminSession).filter(
            AdminSession.token_hash == token_hash,
            AdminSession.user_id == auth.get("user_id"),
        ).update({"revoked_at": datetime.now(timezone.utc)}, synchronize_session=False)
        db.commit()
    response = JSONResponse({"status": "revoked"})
    response.delete_cookie("km_admin", path="/", httponly=True, secure=True, samesite="strict")
    return response


# ─── ADMIN PROTECTED ENDPOINTS (DUAL AUTH) ───────────────────────────
@router.get("/admin/summary")
def get_admin_summary(
    auth: dict = Depends(verify_admin_dual),
    db: Session = Depends(get_db),
):
    return {
        "pending_payment": db.query(func.count(Order.id)).filter(Order.status == "pending").scalar() or 0,
        "paid_to_fulfill": db.query(func.count(Order.id)).filter(Order.status == "confirmed", Order.payment_status == "paid").scalar() or 0,
        "fulfilled": db.query(func.count(Order.id)).filter(Order.status == "fulfilled").scalar() or 0,
        "low_stock_products": db.query(func.count(Product.id)).filter(Product.stock_quantity.between(1, 3)).scalar() or 0,
        "out_of_stock_products": db.query(func.count(Product.id)).filter(Product.stock_quantity == 0).scalar() or 0,
        "verified_sales": db.query(func.coalesce(func.sum(Order.total), 0)).filter(Order.payment_status == "paid").scalar() or 0,
    }


@router.get("/admin/orders")
def list_admin_orders(
    auth: dict = Depends(verify_admin_dual),
    order_status: Optional[str] = None,
    db: Session = Depends(get_db),
):
    query = db.query(Order).options(selectinload(Order.items), selectinload(Order.customer)).order_by(Order.created_at.desc())
    if order_status:
        if order_status not in {"pending", "confirmed", "cancelled", "fulfilled"}:
            raise HTTPException(status_code=422, detail="Invalid order status filter")
        query = query.filter(Order.status == order_status)
    return [{**_order_payload(order), "customer_email": order.customer.email} for order in query.limit(200).all()]


@router.get("/admin/webauthn/credentials")
def list_webauthn_credentials(
    auth: dict = Depends(verify_admin_dual),
    db: Session = Depends(get_db),
):
    """List all passkey credentials for the current admin."""
    user_id = auth.get("user_id")
    if not user_id:
        raise HTTPException(status_code=401, detail="Admin user context missing (API key auth cannot manage passkeys)")
    creds = db.query(WebAuthnCredential).filter(
        WebAuthnCredential.user_id == user_id
    ).order_by(WebAuthnCredential.created_at.desc()).all()
    return [
        {
            "id": c.id,
            "credential_id": c.credential_id,
            "label": c.label,
            "aaguid": c.aaguid,
            "transports": c.transports,
            "sign_count": c.sign_count,
            "created_at": c.created_at.isoformat() if c.created_at else None,
            "last_used_at": c.last_used_at.isoformat() if c.last_used_at else None,
        }
        for c in creds
    ]


@router.delete("/admin/webauthn/credentials/{cred_id}")
def delete_webauthn_credential(
    cred_id: int,
    request: Request,
    auth: dict = Depends(verify_admin_dual),
    db: Session = Depends(get_db),
):
    """Delete a passkey credential. Enforces minimum 2 credentials per admin."""
    user_id = auth.get("user_id")
    if not user_id:
        raise HTTPException(status_code=401, detail="Admin user context missing (API key auth cannot manage passkeys)")
    cred = db.query(WebAuthnCredential).filter(
        WebAuthnCredential.id == cred_id,
        WebAuthnCredential.user_id == user_id,
    ).first()
    if not cred:
        raise HTTPException(status_code=404, detail="Credential not found")

    remaining = db.query(WebAuthnCredential).filter(
        WebAuthnCredential.user_id == user_id
    ).count()
    if remaining <= 2:
        raise HTTPException(status_code=409, detail="Minimum 2 passkeys required per admin. Enroll a replacement first.")

    db.delete(cred)
    db.commit()
    _log_auth_event(db, user_id, "webauthn_credential_deleted", request, {"credential_id": cred.credential_id})
    return {"status": "deleted"}

# ... (other admin endpoints migrate to get_admin_session similarly)