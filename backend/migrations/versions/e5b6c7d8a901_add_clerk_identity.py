"""add Clerk identity to users

Revision ID: e5b6c7d8a901
Revises: b1c4e8a6d201
Create Date: 2026-12-30
"""

from alembic import op
import sqlalchemy as sa


revision = "e5b6c7d8a901"
down_revision = "b1c4e8a6d201"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("users") as batch_op:
        batch_op.alter_column("hashed_password", existing_type=sa.String(length=255), nullable=True)
        batch_op.add_column(sa.Column("clerk_user_id", sa.String(length=64), nullable=True))
        batch_op.create_index(op.f("ix_users_clerk_user_id"), ["clerk_user_id"], unique=True)


def downgrade():
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_index(op.f("ix_users_clerk_user_id"))
        batch_op.drop_column("clerk_user_id")
        batch_op.alter_column("hashed_password", existing_type=sa.String(length=255), nullable=False)
