from pydantic import BaseModel, Field, EmailStr, validator
from typing import Literal, Optional
from decimal import Decimal
from datetime import datetime


# ─── PRODUCT SCHEMAS ─────────────────────────────────────────────
class ProductBase(BaseModel):
    name: str = Field(
        ..., min_length=2, max_length=255, description="Product display name"
    )
    category: str = Field(
        default="Other",
        max_length=100,
        description="Product category (Shoes, Accessories, Other)",
    )
    subcategory: Optional[str] = Field(None, max_length=100)
    price: Decimal = Field(
        ..., gt=0, max_digits=10, decimal_places=2, description="Price in KSh"
    )
    description: Optional[str] = Field(
        None, max_length=2000, description="Product description"
    )
    image_url: Optional[str] = Field(
        None, max_length=500, description="Image URL or path"
    )
    size: Optional[str] = Field(None, max_length=100)
    condition: Optional[str] = Field(None, max_length=100)
    colorway: Optional[str] = Field(None, max_length=200)
    in_stock: bool = Field(True, description="Whether product is in stock")
    stock_quantity: Optional[int] = Field(None, ge=0, description="Available units")


class ProductCreate(ProductBase):
    pass


class ProductUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=2, max_length=255)
    category: Optional[str] = Field(None, max_length=100)
    subcategory: Optional[str] = Field(None, max_length=100)
    price: Optional[Decimal] = Field(None, gt=0, max_digits=10, decimal_places=2)
    description: Optional[str] = Field(None, max_length=2000)
    image_url: Optional[str] = Field(None, max_length=500)
    size: Optional[str] = Field(None, max_length=100)
    condition: Optional[str] = Field(None, max_length=100)
    colorway: Optional[str] = Field(None, max_length=200)
    in_stock: Optional[bool] = None
    stock_quantity: Optional[int] = Field(None, ge=0)


class ProductResponse(ProductBase):
    id: int
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    average_rating: Optional[float] = None
    review_count: int = 0
    stock_quantity: int = 0

    class Config:
        from_attributes = True


class ReviewCreate(BaseModel):
    rating: int = Field(..., ge=1, le=5)
    comment: Optional[str] = Field(None, max_length=2000)


class ReviewResponse(BaseModel):
    id: int
    product_id: int
    user_id: int
    rating: int
    comment: Optional[str] = None
    created_at: Optional[datetime] = None
    class Config:
        from_attributes = True


class OrderItemCreate(BaseModel):
    product_id: int = Field(..., gt=0)
    quantity: int = Field(..., ge=1, le=20)


class OrderCreate(BaseModel):
    customer_name: str = Field(..., min_length=2, max_length=160)
    phone: str = Field(..., min_length=7, max_length=32)
    delivery_address: str = Field(..., min_length=3, max_length=500)
    notes: Optional[str] = Field(None, max_length=1000)
    items: list[OrderItemCreate] = Field(...)
    payment_reference: Optional[str] = Field(None, max_length=32, pattern=r"^[A-Za-z0-9]+$")


class PaymentConfirmation(BaseModel):
    reference: str = Field(..., min_length=6, max_length=32, pattern=r"^[A-Za-z0-9]+$")


class LatePaymentResolution(BaseModel):
    action: Literal["re_reserve", "refund"]
    reference: str = Field(..., min_length=6, max_length=32, pattern=r"^[A-Za-z0-9]+$")


# ─── USER & AUTH SCHEMAS ─────────────────────────────────────────
EMAIL_REGEX = r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$"


class UserBase(BaseModel):
    email: str = Field(
        ..., pattern=EMAIL_REGEX, max_length=255, description="Valid email address"
    )


class UserCreate(UserBase):
    password: str = Field(
        ...,
        min_length=8,
        max_length=72,
        description="Password must be between 8 and 72 characters",
    )
    consent_to_terms_and_privacy: bool = Field(
        ...,
        description="Must agree to Terms of Service and Privacy Policy",
    )
    role: Optional[str] = Field("customer", pattern="^(customer|admin)$")
    @validator("password")

    @classmethod
    def _password_within_bcrypt_byte_limit(cls, value: str) -> str:
        # bcrypt truncates at 72 *bytes*; reject longer UTF-8 passwords here
        # instead of silently hashing a truncated prefix.
        if len(value.encode("utf-8")) > 72:
            raise ValueError("Password must be at most 72 bytes when UTF-8 encoded")
        return value


class UserLogin(BaseModel):
    email: str = Field(..., pattern=EMAIL_REGEX, max_length=255)
    password: str = Field(..., min_length=1, max_length=72)


class AccountDeletionRequest(BaseModel):
    current_password: Optional[str] = Field(None, min_length=1, max_length=72)


class UserResponse(UserBase):
    id: int
    role: str
    is_active: bool
    created_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"
    role: str
    email: str


class TokenData(BaseModel):
    user_id: Optional[int] = None
    email: Optional[str] = None
    role: Optional[str] = None
