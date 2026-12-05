"""Track manually verified M-Pesa payments and fulfillment."""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d4e01a7d19c3"
down_revision: Union[str, Sequence[str], None] = "c7b7d3e1f4a2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("orders") as batch_op:
        batch_op.add_column(
            sa.Column("payment_status", sa.String(length=24), server_default="unpaid", nullable=False)
        )
        batch_op.add_column(sa.Column("payment_reference", sa.String(length=32), nullable=True))
        batch_op.add_column(sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.create_check_constraint(
            "order_payment_status_valid", "payment_status IN ('unpaid', 'paid')"
        )
        batch_op.create_unique_constraint(
            "uq_orders_payment_reference", ["payment_reference"]
        )


def downgrade() -> None:
    with op.batch_alter_table("orders") as batch_op:
        batch_op.drop_constraint("uq_orders_payment_reference", type_="unique")
        batch_op.drop_constraint("order_payment_status_valid", type_="check")
        batch_op.drop_column("paid_at")
        batch_op.drop_column("payment_reference")
        batch_op.drop_column("payment_status")
