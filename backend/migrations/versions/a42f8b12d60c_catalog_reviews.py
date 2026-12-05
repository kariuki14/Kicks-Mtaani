"""Add product subcategories and customer reviews."""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "a42f8b12d60c"
down_revision: Union[str, Sequence[str], None] = "511fe72e7a04"
branch_labels = None
depends_on = None

def upgrade() -> None:
    with op.batch_alter_table("products") as batch_op:
        batch_op.add_column(sa.Column("subcategory", sa.String(length=100), nullable=True))
        batch_op.create_index("ix_products_subcategory", ["subcategory"])
    op.create_table(
        "reviews",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("product_id", sa.Integer(), sa.ForeignKey("products.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("rating", sa.Integer(), nullable=False),
        sa.Column("comment", sa.String(length=2000), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("rating >= 1 AND rating <= 5", name="review_rating_range"),
    )
    op.create_index("ix_reviews_product_id", "reviews", ["product_id"])
    op.create_index("ix_reviews_user_id", "reviews", ["user_id"])
    op.create_index("ix_reviews_id", "reviews", ["id"])

def downgrade() -> None:
    op.drop_index("ix_reviews_id", table_name="reviews")
    op.drop_index("ix_reviews_user_id", table_name="reviews")
    op.drop_index("ix_reviews_product_id", table_name="reviews")
    op.drop_table("reviews")
    with op.batch_alter_table("products") as batch_op:
        batch_op.drop_index("ix_products_subcategory")
        batch_op.drop_column("subcategory")
