"""Track refunds for manual payments received after an order expires."""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b1c4e8a6d201"
down_revision: Union[str, Sequence[str], None] = "9e14c2a6f810"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Give any unpaid order already pending at deploy time a fresh window to
    # reconcile a customer payment before automatic cancellation can release stock.
    if op.get_bind().dialect.name == "sqlite":
        op.execute(
            "UPDATE orders SET expires_at = datetime('now', '+45 minutes') "
            "WHERE status = 'pending' AND payment_status = 'unpaid'"
        )
    else:
        op.execute(
            "UPDATE orders SET expires_at = now() + INTERVAL '45 minutes' "
            "WHERE status = 'pending' AND payment_status = 'unpaid'"
        )

    with op.batch_alter_table("orders") as batch_op:
        batch_op.drop_constraint("order_payment_status_valid", type_="check")
        batch_op.create_check_constraint(
            "order_payment_status_valid",
            "payment_status IN ('unpaid', 'paid', 'refund_pending', 'refunded')",
        )


def downgrade() -> None:
    op.execute(
        "UPDATE orders SET payment_status = 'paid' "
        "WHERE payment_status IN ('refund_pending', 'refunded')"
    )
    with op.batch_alter_table("orders") as batch_op:
        batch_op.drop_constraint("order_payment_status_valid", type_="check")
        batch_op.create_check_constraint(
            "order_payment_status_valid", "payment_status IN ('unpaid', 'paid')"
        )
