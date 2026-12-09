"""Expire unpaid orders and release their reserved inventory."""
from datetime import datetime, timezone

from sqlalchemy.orm import Session
from sqlalchemy import inspect as sa_inspect

from app.database import SessionLocal, engine
from app.models import Order, OrderItem, Product


def _supports_skip_locked() -> bool:
    """Return True only for databases that support SKIP LOCKED (Postgres, MySQL 8+)."""
    return engine.dialect.name not in ("sqlite",)


def expire_unpaid_orders(db: Session, batch_size: int = 100, *, commit: bool = True) -> int:
    """Cancel expired unpaid orders once and return their stock atomically.

    Pass ``commit=False`` when called from within an existing transaction so the
    caller controls the commit boundary.
    """
    now = datetime.now(timezone.utc)
    expired_count = 0
    candidate_q = (
        db.query(Order.id)
        .filter(
            Order.status == "pending",
            Order.payment_status == "unpaid",
            Order.expires_at.isnot(None),
            Order.expires_at <= now,
        )
        .order_by(Order.expires_at)
        .limit(batch_size)
    )
    if _supports_skip_locked():
        candidate_q = candidate_q.with_for_update(skip_locked=True)
    expired_ids = [row.id for row in candidate_q.all()]

    for order_id in expired_ids:
        changed = (
            db.query(Order)
            .filter(
                Order.id == order_id,
                Order.status == "pending",
                Order.payment_status == "unpaid",
                Order.expires_at <= now,
            )
            .update({Order.status: "cancelled"}, synchronize_session=False)
        )
        if not changed:
            continue
        items = (
            db.query(OrderItem.product_id, OrderItem.quantity)
            .filter(OrderItem.order_id == order_id, OrderItem.product_id.isnot(None))
            .all()
        )
        for product_id, quantity in items:
            db.query(Product).filter(Product.id == product_id).update(
                {
                    Product.stock_quantity: Product.stock_quantity + quantity,
                    Product.in_stock: True,
                },
                synchronize_session=False,
            )
        expired_count += 1
    if commit:
        db.commit()
    else:
        db.flush()
    return expired_count


def expire_unpaid_orders_batch() -> int:
    """Open a short lived session for the periodic expiry worker."""
    db = SessionLocal()
    try:
        count = expire_unpaid_orders(db)
        return count
    finally:
        db.close()
