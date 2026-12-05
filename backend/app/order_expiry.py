"""Expire unpaid orders and release their reserved inventory."""
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models import Order, OrderItem, Product


def expire_unpaid_orders(db: Session, batch_size: int = 100) -> int:
    """Cancel expired unpaid orders once and return their stock atomically."""
    now = datetime.now(timezone.utc)
    expired_count = 0
    expired_ids = [
        row.id
        for row in (
            db.query(Order.id)
            .filter(
                Order.status == "pending",
                Order.payment_status == "unpaid",
                Order.expires_at.isnot(None),
                Order.expires_at <= now,
            )
            .order_by(Order.expires_at)
            .with_for_update(skip_locked=True)
            .limit(batch_size)
            .all()
        )
    ]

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
    db.flush()
    return expired_count


def expire_unpaid_orders_batch() -> int:
    """Open a short lived session for the periodic expiry worker."""
    db = SessionLocal()
    try:
        count = expire_unpaid_orders(db)
        db.commit()
        return count
    finally:
        db.close()
