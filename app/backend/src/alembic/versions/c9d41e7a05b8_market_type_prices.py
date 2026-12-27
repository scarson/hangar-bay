"""market type prices

One table: what each item type costs to buy at Jita. The hourly price refresh
replaces every row, so there is nothing to backfill, and the downgrade drops
only data the next refresh rebuilds.

Revision ID: c9d41e7a05b8
Revises: f4b7c2d80e15
Create Date: 2026-12-27 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'c9d41e7a05b8'
down_revision: Union[str, None] = 'f4b7c2d80e15'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'market_type_prices',
        sa.Column('type_id', sa.Integer(), autoincrement=False, nullable=False),
        sa.Column('sell_levels', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('sell_volume', sa.BigInteger(), nullable=False),
        sa.Column('sell_order_count', sa.Integer(), nullable=False),
        sa.Column('average_price', sa.Numeric(), nullable=True),
        sa.Column('priced_at', sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint('type_id'),
    )


def downgrade() -> None:
    """Downgrade schema."""
    # A price refresh may hold a lock on the table; fail fast rather than queue behind it.
    op.execute("SET lock_timeout = '30s'")
    op.drop_table('market_type_prices')
