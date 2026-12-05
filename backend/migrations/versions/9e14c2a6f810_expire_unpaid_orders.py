"""Add expiry timestamps for pending unpaid orders."""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "9e14c2a6f810"
down_revision: Union[str, Sequence[str], None] = "d4e01a7d19c3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("orders", sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_orders_expires_at", "orders", ["expires_at"], unique=False)

    if op.get_bind().dialect.name == "sqlite":
        op.execute(
            "UPDATE orders SET expires_at = datetime(created_at, '+45 minutes') "
            "WHERE status = 'pending' AND payment_status = 'unpaid'"
        )
    else:
        op.execute(
            "UPDATE orders SET expires_at = created_at + INTERVAL '45 minutes' "
            "WHERE status = 'pending' AND payment_status = 'unpaid'"
        )


def downgrade() -> None:
    op.drop_index("ix_orders_expires_at", table_name="orders")
    op.drop_column("orders", "expires_at")
