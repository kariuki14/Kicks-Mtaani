from sqlalchemy import Column, Integer, String, Numeric, Boolean, DateTime, CheckConstraint, ForeignKey, UniqueConstraint, func, LargeBinary, JSON, BigInteger, Index
from sqlalchemy.orm import relationship
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.dialects.postgresql import JSONB
from app.database import Base


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        Index("ix_users_id", "id"),
    )

    id = Column(Integer, primary_key=True)
    email = Column(String(255), unique=True, index=True, nullable=False)
    hashed_password = Column(String(255), nullable=True)  # nullable for Clerk/magic-link users
    clerk_user_id = Column(String(255), unique=True, index=True, nullable=True)  # Clerk user ID
    role = Column(String(50), default="customer", nullable=False)  # "customer" or "admin"
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    # relationships
    # magic_link_tokens has no user_id FK in the migration, so no back_populates
    webauthn_credentials = relationship("WebAuthnCredential", back_populates="user", cascade="all, delete-orphan")
    admin_sessions = relationship("AdminSession", back_populates="user", cascade="all, delete-orphan")
    webauthn_challenges = relationship("WebAuthnChallenge", back_populates="user", cascade="all, delete-orphan")
    auth_events = relationship("AuthEvent", back_populates="user")


class MagicLinkToken(Base):
    __tablename__ = "magic_link_tokens"
    __table_args__ = (
        Index("ix_magic_link_tokens_email_expires", "email", "expires_at"),
    )

    id = Column(Integer, primary_key=True)
    email = Column(String(255), nullable=False, index=True)
    token_hash = Column(String(64), nullable=False, unique=True, index=True)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    used_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class WebAuthnCredential(Base):
    __tablename__ = "webauthn_credentials"
    __table_args__ = (
        Index("ix_webauthn_credentials_user_aaguid", "user_id", "aaguid", unique=True),
    )

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    credential_id = Column(String(512), nullable=False, unique=True, index=True)
    public_key = Column(LargeBinary(), nullable=False)
    sign_count = Column(BigInteger, nullable=False, server_default="0")
    aaguid = Column(String(36), nullable=False, index=True)  # device-bound key identity
    transports = Column(JSON, nullable=False, default=list)
    label = Column(String(128), nullable=False)  # "Primary YubiKey", "Backup YubiKey"
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    last_used_at = Column(DateTime(timezone=True), nullable=True)

    user = relationship("User", back_populates="webauthn_credentials")


class AdminSession(Base):
    __tablename__ = "admin_sessions"

    id = Column(Integer, primary_key=True)
    token_hash = Column(String(64), nullable=False, unique=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    last_seen_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    passkey_verified_at = Column(DateTime(timezone=True), nullable=True)
    ua_hash = Column(String(64), nullable=False)
    ip_address = Column(String(45), nullable=False)
    revoked_at = Column(DateTime(timezone=True), nullable=True)

    user = relationship("User", back_populates="admin_sessions")


class WebAuthnChallenge(Base):
    __tablename__ = "webauthn_challenges"
    __table_args__ = (
        Index("ix_webauthn_challenges_user_purpose", "user_id", "purpose"),
    )

    id = Column(Integer, primary_key=True)
    challenge_hash = Column(String(64), nullable=False, unique=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True)
    purpose = Column(String(32), nullable=False)  # 'register' | 'authenticate' | 'step_up'
    expires_at = Column(DateTime(timezone=True), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    user = relationship("User", back_populates="webauthn_challenges")


class AuthEvent(Base):
    __tablename__ = "auth_events"
    __table_args__ = (
        Index("ix_auth_events_user_created", "user_id", "created_at"),
    )

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    event = Column(String(64), nullable=False, index=True)
    ip_address = Column(String(45), nullable=True)
    ua_hash = Column(String(64), nullable=True)
    detail = Column(JSON, nullable=False, default=dict)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    user = relationship("User", back_populates="auth_events")


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (
        CheckConstraint("price >= 0", name="product_price_non_negative"),
        CheckConstraint("stock_quantity >= 0", name="product_stock_non_negative"),
        Index("ix_products_id", "id"),
    )

    id = Column(Integer, primary_key=True)
    name = Column(String(255), nullable=False, index=True)
    category = Column(String(100), nullable=False, index=True, default="Other")
    subcategory = Column(String(100), nullable=True, index=True)
    price = Column(Numeric(10, 2), nullable=False)
    description = Column(String(2000), nullable=True)
    image_url = Column(String(500), nullable=True)
    size = Column(String(100), nullable=True)
    condition = Column(String(100), nullable=True)
    colorway = Column(String(200), nullable=True)
    stock_quantity = Column(Integer, default=0, server_default="0", nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    @hybrid_property
    def in_stock(self) -> bool:
        return self.stock_quantity > 0

    @in_stock.setter
    def in_stock(self, value: bool):
        if value and self.stock_quantity == 0:
            self.stock_quantity = 1
        elif not value:
            self.stock_quantity = 0

    @in_stock.expression
    def in_stock(cls):
        return cls.stock_quantity > 0

    reviews = relationship("Review", back_populates="product", cascade="all, delete-orphan")


class Review(Base):
    __tablename__ = "reviews"
    __table_args__ = (
        CheckConstraint("rating >= 1 AND rating <= 5", name="review_rating_range"),
        Index("ix_reviews_id", "id"),
    )

    id = Column(Integer, primary_key=True)
    product_id = Column(Integer, ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    rating = Column(Integer, nullable=False)
    comment = Column(String(2000), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    product = relationship("Product", back_populates="reviews")
    user = relationship("User")


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint("total >= 0", name="order_total_non_negative"),
        CheckConstraint("status IN ('pending', 'confirmed', 'cancelled', 'fulfilled')", name="order_status_valid"),
        CheckConstraint(
            "payment_status IN ('unpaid', 'paid', 'refund_pending', 'refunded')",
            name="order_payment_status_valid",
        ),
        UniqueConstraint("payment_reference", name="uq_orders_payment_reference"),
        Index("ix_orders_id", "id"),
    )

    id = Column(Integer, primary_key=True)
    order_number = Column(String(20), unique=True, nullable=False, index=True)
    customer_id = Column(Integer, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True)
    customer_name = Column(String(160), nullable=False)
    phone = Column(String(32), nullable=False)
    delivery_address = Column(String(500), nullable=False)
    notes = Column(String(1000), nullable=True)
    status = Column(String(32), default="pending", nullable=False, index=True)
    payment_status = Column(String(24), default="unpaid", server_default="unpaid", nullable=False)
    payment_reference = Column(String(32), nullable=True)
    paid_at = Column(DateTime(timezone=True), nullable=True)
    expires_at = Column(DateTime(timezone=True), nullable=True, index=True)
    total = Column(Numeric(10, 2), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
    items = relationship("OrderItem", back_populates="order", cascade="all, delete-orphan")
    customer = relationship("User")


class OrderItem(Base):
    __tablename__ = "order_items"
    __table_args__ = (
        CheckConstraint("unit_price >= 0", name="order_item_price_non_negative"),
        CheckConstraint("quantity > 0", name="order_item_quantity_positive"),
        Index("ix_order_items_id", "id"),
    )

    id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True)
    product_id = Column(Integer, ForeignKey("products.id", ondelete="SET NULL"), nullable=True, index=True)
    product_name = Column(String(255), nullable=False)
    size = Column(String(100), nullable=True)
    unit_price = Column(Numeric(10, 2), nullable=False)
    quantity = Column(Integer, nullable=False)
    order = relationship("Order", back_populates="items")
