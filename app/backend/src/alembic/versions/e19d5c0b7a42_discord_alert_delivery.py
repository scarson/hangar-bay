"""discord webhooks and the per-notification delivery state

One table holding each user's encrypted Discord webhook, and three columns on
notifications that make them the delivery queue. Existing notifications keep a
NULL discord_state, which means "never queued": saving a webhook must not flood
the channel with old alerts.

The columns are nullable or have constant defaults, so no existing row is
rewritten and the previous release runs unchanged against this schema.

Revision ID: e19d5c0b7a42
Revises: a7c44d19e582
Create Date: 2026-12-22 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e19d5c0b7a42'
down_revision: Union[str, None] = 'a7c44d19e582'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # Pre-deploy command on a live database; fail fast rather than queue behind
    # the outgoing instance's matcher transaction.
    op.execute("SET lock_timeout = '30s'")
    op.create_table(
        'discord_webhooks',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('credential_ciphertext', sa.Text(), nullable=False),
        sa.Column('owner_hash', sa.String(length=255), nullable=False),
        sa.Column('id_hint', sa.String(length=4), nullable=False),
        sa.Column('status', sa.String(length=16), server_default='active', nullable=False),
        sa.Column('disabled_reason', sa.String(length=16), nullable=True),
        sa.Column('disabled_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('consecutive_failures', sa.Integer(), server_default='0', nullable=False),
        sa.Column('last_failure', sa.String(length=16), nullable=True),
        sa.Column(
            'next_attempt_at', sa.DateTime(timezone=True),
            server_default=sa.text('now()'), nullable=False,
        ),
        sa.Column('lease_token', sa.Uuid(), nullable=True),
        sa.Column('lease_expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_delivered_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            'created_at', sa.DateTime(timezone=True),
            server_default=sa.text('now()'), nullable=False,
        ),
        sa.Column(
            'updated_at', sa.DateTime(timezone=True),
            server_default=sa.text('now()'), nullable=False,
        ),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('user_id', name='uq_discord_webhooks_user_id'),
        sa.CheckConstraint(
            "status IN ('active', 'disabled')", name='ck_discord_webhooks_status'
        ),
        sa.CheckConstraint(
            "disabled_reason IN ('gone', 'unauthorized', 'rejected')",
            name='ck_discord_webhooks_disabled_reason',
        ),
    )
    op.add_column(
        'notifications', sa.Column('discord_state', sa.String(length=16), nullable=True)
    )
    op.add_column(
        'notifications',
        sa.Column('discord_attempts', sa.Integer(), server_default='0', nullable=False),
    )
    op.add_column(
        'notifications',
        sa.Column('discord_delivered_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.create_check_constraint(
        'ck_notifications_discord_state', 'notifications',
        "discord_state IN ('pending', 'delivered', 'summarized', 'dropped')",
    )
    op.create_index(
        'ix_notifications_discord_pending', 'notifications', ['user_id'],
        unique=False, postgresql_where=sa.text("discord_state = 'pending'"),
    )


def downgrade() -> None:
    """Downgrade schema.

    Deletes every saved webhook. They cannot be recovered: the URL is stored
    nowhere else, so users would have to paste it again after a re-upgrade.
    """
    op.execute("SET lock_timeout = '30s'")
    op.drop_index('ix_notifications_discord_pending', table_name='notifications')
    op.drop_constraint('ck_notifications_discord_state', 'notifications', type_='check')
    op.drop_column('notifications', 'discord_delivered_at')
    op.drop_column('notifications', 'discord_attempts')
    op.drop_column('notifications', 'discord_state')
    op.drop_table('discord_webhooks')
