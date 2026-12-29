import logging
import os
import uuid
import time
import threading
import requests
import cloudinary
import cloudinary.uploader
from datetime import datetime, timedelta, timezone
from typing import List, Optional
from urllib.parse import urlparse, unquote
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, UploadFile, File, Request, status
from sqlalchemy.orm import Session, selectinload
from sqlalchemy import func, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.database import get_db
from app.models import Product, User, Review, Order, OrderItem
from app.order_expiry import expire_unpaid_orders
from app.schemas import (
    ProductCreate,
    ProductUpdate,
    ProductResponse,
    UserCreate,
    UserLogin,
    AccountDeletionRequest,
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
    verify_admin_access,
)

router = APIRouter()
MAX_OPEN_UNPAID_ORDERS = 3
logger = logging.getLogger(__name__)


def _send_welcome_email(recipient: str) -> None:
    """Send the published Resend welcome template without affecting signup."""
    api_key = _env_clean("RESEND_API_KEY")
    if not api_key:
        logger.info("Welcome email skipped because RESEND_API_KEY is not configured.")
        return

    template_id = _env_clean("RESEND_WELCOME_TEMPLATE_ID") or "kicks-mtaani-welcome"
    try:
        response = requests.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "from": "Kicks Mtaani <hello@mail.kicksmtaanike.live>",
                "to": [recipient],
                "template": {"id": template_id, "variables": {}},
            },
            timeout=5,
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        logger.warning("Welcome email could not be sent via Resend: %s", exc)


# ─── Cloudinary Configuration ────────────────────────────────────
# The Cloudinary SDK parses CLOUDINARY_URL / CLOUDINARY_* env vars only once,
# when its singleton config is created at import time. Configure explicitly
# here so the result does not depend on import order or on .env being loaded
# before `import cloudinary` runs. "Configured" is judged from the SDK's
# actual config, never from raw env presence alone.
def _env_clean(name: str) -> str:
    return (os.getenv(name) or "").strip().strip("\"'").strip()


def _cloudinary_configured() -> bool:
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
def register_user(
    user_in: UserCreate,
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """Register a new user account."""
    _check_rate_limit(request, max_requests=10, scope="register")
    if not user_in.consent_to_terms_and_privacy:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You must agree to the Terms of Service and Privacy Policy to register"
        )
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
    background_tasks.add_task(_send_welcome_email, new_user.email)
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


def _anonymize_customer_data(db: Session, user: User) -> None:
    """Anonymize retained order records and deactivate a customer account."""
    orders = (
        db.query(Order)
        .filter(Order.customer_id == user.id)
        .with_for_update()
        .all()
    )
    for order in orders:
        if order.status == "pending" and order.payment_status == "unpaid":
            # Conditional transition ensures inventory is released only once,
            # even if expiry or a customer cancellation races with this request.
            cancelled = (
                db.query(Order)
                .filter(
                    Order.id == order.id,
                    Order.status == "pending",
                    Order.payment_status == "unpaid",
                )
                .update({Order.status: "cancelled"}, synchronize_session=False)
            )
            if cancelled:
                for item in order.items:
                    if item.product_id is not None:
                        db.query(Product).filter(Product.id == item.product_id).update(
                            {
                                Product.stock_quantity: Product.stock_quantity + item.quantity,
                                Product.in_stock: True,
                            },
                            synchronize_session=False,
                        )

        # Keep order IDs, item descriptions, totals, and payment status for
        # business records while removing customer contact and delivery data.
        order.customer_name = "(deleted)"
        order.phone = ""
        order.delivery_address = ""
        order.notes = None
        # A payment reference can link an order to an individual transaction.
        order.payment_reference = None

    # Reviews can contain identifying text and should not remain attached to
    # the anonymized customer record.
    db.query(Review).filter(Review.user_id == user.id).delete(
        synchronize_session=False
    )

    user.email = f"deleted-{uuid.uuid4().hex}@example.invalid"
    user.hashed_password = get_password_hash(uuid.uuid4().hex)
    user.is_active = False


@router.delete("/auth/me")
def delete_current_customer_account(
    deletion: AccountDeletionRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Deactivate and anonymize the authenticated customer's account."""
    if current_user.role != "customer":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only customer accounts can be deleted here",
        )
    _check_rate_limit(request, max_requests=5, scope="account-delete")

    user = (
        db.query(User)
        .filter(User.id == current_user.id)
        .with_for_update()
        .first()
    )
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    if not verify_password(deletion.current_password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Password confirmation failed",
        )

    try:
        _anonymize_customer_data(db, user)
        db.commit()
    except Exception:
        db.rollback()
        raise

    return {"message": "Account anonymized successfully"}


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
        data = ProductResponse.model_validate(product).model_dump()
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
    values = product.model_dump()
    quantity = values.pop("stock_quantity", None)
    if quantity is None:
        quantity = 1 if values.get("in_stock", True) else 0
    values["stock_quantity"] = quantity
    values["in_stock"] = quantity > 0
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
    auth: dict = Depends(verify_admin_access),
):
    """Update a product (Admin only: requires Admin API Key or Admin JWT)."""
    product = db.query(Product).filter(Product.id == product_id).first()
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    update_values = updates.model_dump(exclude_unset=True)
    if update_values.get("stock_quantity") is not None:
        update_values["in_stock"] = update_values["stock_quantity"] > 0
    else:
        update_values.pop("stock_quantity", None)
        if "in_stock" in update_values:
            update_values["stock_quantity"] = (
                max(product.stock_quantity, 1) if update_values["in_stock"] else 0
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
        instructions = f"Pay KSh amount to Paybill {paybill} using the order number as the account/reference. Verify payment in your M-Pesa business statement. Confirm within 45 minutes or order cancels and stock is released."
    elif till_number:
        instructions = f"Pay KSh amount to Till {till_number}, then send the M-Pesa confirmation code on WhatsApp. Verify payment in your M-Pesa business statement. Confirm within 45 minutes or order cancels and stock is released."
    else:
        instructions = custom or "Continue in WhatsApp to confirm the current M-Pesa payment details. Verify payment in your M-Pesa business statement. Confirm within 45 minutes or order cancels and stock is released."
    return {
        "method": "manual_mpesa",
        "paybill": paybill or None,
        "till_number": till_number or None,
        "account_name": account_name,
        "instructions": instructions,
        "verified_automatically": False,
    }


@router.post("/mpesa/webhook")
async def mpesa_webhook(request: Request, db: Session = Depends(get_db)):
    """Receive M-Pesa C2B payment callbacks."""
    body = await request.json()
    body_body = body.get("Body", {})
    stkpush = body_body.get("stkpush", {})
    result_code = stkpush.get("ResultCode")
    checkout_request_id = stkpush.get("CheckoutRequestID")
    mpesa_receipt_number = stkpush.get("MpesaReceiptNumber")
    phone = stkpush.get("PhoneNumber")

    if result_code != 0:
        return {"status": "failed", "reason": "Payment failed or cancelled"}

    if not checkout_request_id:
        return {"status": "error", "reason": "Missing CheckoutRequestID"}

    # Reject duplicate callbacks
    existing = db.query(Order).filter(Order.payment_reference == checkout_request_id).first()
    if existing and existing.payment_status == "paid":
        return {"status": "success", "order_id": existing.id}

    # Find order by CheckoutRequestID (stored as payment_reference) or phone
    order = db.query(Order).filter(
        (Order.payment_reference == checkout_request_id) | (Order.phone == phone)
    ).first()

    if not order:
        return {"status": "error", "reason": "Order not found"}

    if order.payment_status == "paid":
        return {"status": "success", "order_id": order.id}

    # Update order: paid & confirmed
    order.payment_status = "paid"
    order.status = "confirmed"
    order.payment_reference = mpesa_receipt_number
    order.paid_at = datetime.now(timezone.utc)

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return {"status": "error", "reason": "Duplicate reference recorded"}

    return {"status": "success", "order_id": order.id}


@router.get("/mpesa/status/{order_id}")
def mpesa_status(order_id: int, db: Session = Depends(get_db)):
    """Customer-facing endpoint to check order payment status."""
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")

    return {
        "order_number": order.order_number,
        "status": order.status,
        "payment_status": order.payment_status,
        "expires_at": order.expires_at.isoformat() if order.expires_at else None,
        "paid_at": order.paid_at.isoformat() if order.paid_at else None,
        "payment_reference": order.payment_reference,
        "total": float(order.total) if order.total else 0.0,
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
        payment_reference=order_in.payment_reference,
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
                        Product.in_stock: Product.stock_quantity - quantity > 0,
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
                    Product.in_stock: True,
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
    auth: dict = Depends(verify_admin_access),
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
    auth: dict = Depends(verify_admin_access),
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
    auth: dict = Depends(verify_admin_access),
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
    auth: dict = Depends(verify_admin_access),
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
    auth: dict = Depends(verify_admin_access),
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
    # Audit log
    logger.info(
        "Payment confirmed by admin: order=%s admin_ip=%s",
        order.id,
        request.client.host if request.client else "unknown",
    )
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
    auth: dict = Depends(verify_admin_access),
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
        # Audit log
        logger.info(
            "Late payment refund recorded by admin: order=%s admin_ip=%s",
            order.id,
            request.client.host if request.client else "unknown",
        )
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
                    Product.in_stock: Product.stock_quantity - quantity > 0,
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
    # Audit log
    logger.info(
        "Late payment re-reserved by admin: order=%s admin_ip=%s",
        order.id,
        request.client.host if request.client else "unknown",
    )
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
    auth: dict = Depends(verify_admin_access),
):
    order = db.query(Order).filter(Order.id == order_id).with_for_update().first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.status != "cancelled" or order.payment_status != "refund_pending":
        raise HTTPException(status_code=409, detail="Only a recorded refund due can be marked refunded")
    order.payment_status = "refunded"
    # Audit log
    logger.info(
        "Order marked refunded by admin: order=%s admin_ip=%s",
        order.id,
        request.client.host if request.client else "unknown",
    )
    db.commit()
    return {"order_number": order.order_number, "payment_status": order.payment_status, "status": order.status}


@router.post("/admin/orders/{order_id}/fulfill")
def fulfill_order(
    order_id: int,
    request: Request,
    db: Session = Depends(get_db),
    _rl: None = Depends(rate_limited),
    auth: dict = Depends(verify_admin_access),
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
    auth: dict = Depends(verify_admin_access),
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
                    Product.in_stock: True,
                },
                synchronize_session=False,
            )
    db.commit()
    return {"order_number": order.order_number, "status": "cancelled"}


@router.get("/terms", include_in_schema=False)
def get_terms():
    """Serve the Terms of Service page."""
    from fastapi.responses import FileResponse
    return FileResponse("docs/terms.html")


@router.get("/privacy", include_in_schema=False)
def get_privacy():
    """Serve the Privacy Policy page."""
    from fastapi.responses import FileResponse
    return FileResponse("docs/privacy.html")


@router.delete("/user/data", status_code=status.HTTP_200_OK)
def delete_user_data(
    user_id: int,
    db: Session = Depends(get_db),
    _auth: dict = Depends(verify_admin_access),
):
    """Admin-requested anonymization for a specific customer account."""
    user = db.query(User).filter(User.id == user_id).with_for_update().first()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    if user.role != "customer":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only customer accounts can be anonymized here",
        )

    try:
        _anonymize_customer_data(db, user)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"message": "Customer account anonymized successfully"}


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
    auth: dict = Depends(verify_admin_access),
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
    auth: dict = Depends(verify_admin_access),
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
