"""add clerk_user_id to users

Revision ID: 72e71cf9be98
Revises: d8f2a1c4e7b3
Create Date: 2026-12-13 02:43:12.797669

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '72e71cf9be98'
down_revision: Union[str, Sequence[str], None] = 'd8f2a1c4e7b3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add clerk_user_id column to users table."""
    op.add_column('users', sa.Column('clerk_user_id', sa.String(length=255), nullable=True))
    op.create_index(op.f('ix_users_clerk_user_id'), 'users', ['clerk_user_id'], unique=True)


def downgrade() -> None:
    """Remove clerk_user_id column from users table."""
    op.drop_index(op.f('ix_users_clerk_user_id'), table_name='users')
    op.drop_column('users', 'clerk_user_id')
