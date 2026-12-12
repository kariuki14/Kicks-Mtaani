"""dual_auth: magic_link_tokens, webauthn_credentials (AAGUID), admin_sessions, webauthn_challenges, auth_events, users.nullable_password

Revision ID: d8f2a1c4e7b3
Revises: b1c4e8a6d201
Create Date: 2026-12-12 09:30:00.000000

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import JSONB

revision = 'd8f2a1c4e7b3'
down_revision = 'b1c4e8a6d201'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ── magic_link_tokens ──────────────────────────────────────────
    op.create_table(
        'magic_link_tokens',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('email', sa.String(length=255), nullable=False, index=True),
        sa.Column('token_hash', sa.String(length=64), nullable=False, unique=True, index=True),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('used_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text('CURRENT_TIMESTAMP')),
    )
    op.create_index('ix_magic_link_tokens_email_expires',
                    'magic_link_tokens', ['email', 'expires_at'])

    # ── webauthn_credentials (with AAGUID) ─────────────────────────
    op.create_table(
        'webauthn_credentials',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'),
                  nullable=False, index=True),
        sa.Column('credential_id', sa.String(length=512), nullable=False, unique=True, index=True),
        sa.Column('public_key', sa.LargeBinary(), nullable=False),
        sa.Column('sign_count', sa.BigInteger(), nullable=False, server_default='0'),
        sa.Column('aaguid', sa.String(length=36), nullable=False, index=True),  # device-bound key identity
        sa.Column('transports', sa.JSON(), nullable=False, server_default='[]'),
        sa.Column('label', sa.String(length=128), nullable=False),  # "Primary YubiKey", "Backup YubiKey"
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text('CURRENT_TIMESTAMP')),
        sa.Column('last_used_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index('ix_webauthn_credentials_user_aaguid',
                    'webauthn_credentials', ['user_id', 'aaguid'], unique=True)

    # ── admin_sessions (server-side, revocable, pinned) ────────────
    op.create_table(
        'admin_sessions',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('token_hash', sa.String(length=64), nullable=False, unique=True, index=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'),
                  nullable=False, index=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text('CURRENT_TIMESTAMP')),
        sa.Column('last_seen_at', sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text('CURRENT_TIMESTAMP')),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('passkey_verified_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('ua_hash', sa.String(length=64), nullable=False),
        sa.Column('ip_address', sa.String(length=45), nullable=False),
        sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
    )

    # ── webauthn_challenges (short-lived, server-side) ─────────────
    op.create_table(
        'webauthn_challenges',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('challenge_hash', sa.String(length=64), nullable=False, unique=True, index=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'),
                  nullable=True, index=True),  # null for login (discoverable)
        sa.Column('purpose', sa.String(length=32), nullable=False),  # 'register' | 'authenticate' | 'step_up'
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text('CURRENT_TIMESTAMP')),
    )
    op.create_index('ix_webauthn_challenges_user_purpose',
                    'webauthn_challenges', ['user_id', 'purpose'])

    # ── auth_events (audit log) ────────────────────────────────────
    op.create_table(
        'auth_events',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL'),
                  nullable=True, index=True),
        sa.Column('event', sa.String(length=64), nullable=False, index=True),
        sa.Column('ip_address', sa.String(length=45), nullable=True),
        sa.Column('ua_hash', sa.String(length=64), nullable=True),
        sa.Column('detail', sa.JSON(), nullable=False, server_default='{}'),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text('CURRENT_TIMESTAMP')),
    )
    op.create_index('ix_auth_events_user_created',
                    'auth_events', ['user_id', 'created_at'])

    # ── users: make password_hash nullable for magic-link auto-provision ─────
    # Use batch_alter_table for SQLite compatibility (recreates table)
    with op.batch_alter_table('users') as batch_op:
        batch_op.alter_column('hashed_password',
                              existing_type=sa.String(length=255),
                              nullable=True)

    # ── enforce 2 credentials per admin + allowlisted AAGUIDs at app layer ────
    # (constraints enforced in application code, not DB)


def downgrade() -> None:
    op.drop_table('auth_events')
    op.drop_table('webauthn_challenges')
    op.drop_table('admin_sessions')
    op.drop_table('webauthn_credentials')
    op.drop_table('magic_link_tokens')
    op.alter_column('users', 'password_hash', nullable=False)
