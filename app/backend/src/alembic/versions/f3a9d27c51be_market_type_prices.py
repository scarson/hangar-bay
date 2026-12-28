"""market type prices

One table of Jita sell prices per type, filled by the hourly price refresh. It has
no foreign key to contracts, whose rows are locked for as long as an ingestion run
lasts.

A new table, so the previous release runs unchanged against this schema. The
downgrade drops data that the next refresh rebuilds, so it needs no refusal guard.

Revision ID: f3a9d27c51be
Revises: f4b7c2d80e15
Create Date: 2026-12-27 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'f3a9d27c51be'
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
    op.execute("SET lock_timeout = '30s'")
    op.drop_table('market_type_prices')
