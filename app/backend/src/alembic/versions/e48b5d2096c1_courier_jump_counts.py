"""courier jump counts

Two nullable columns on contracts: stargate jumps by the shortest route, and by
the shortest route that never leaves high-sec. NULL means the count is unknown,
which must stay distinguishable from zero. Adding a nullable column rewrites
nothing. No backfill: ingestion re-upserts every listed contract on every run,
so live couriers fill in on the first run that has a solar-system map.

The downgrade drops derived data that the next run rebuilds, so it needs no
refusal guard.

Revision ID: e48b5d2096c1
Revises: a7c44d19e582
Create Date: 2026-12-22 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e48b5d2096c1'
down_revision: Union[str, None] = 'a7c44d19e582'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # Pre-deploy command on a live database; fail fast rather than queue behind
    # the outgoing instance's ingestion transaction.
    op.execute("SET lock_timeout = '30s'")
    op.add_column('contracts', sa.Column('shortest_jumps', sa.Integer(), nullable=True))
    op.add_column('contracts', sa.Column('high_sec_jumps', sa.Integer(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("SET lock_timeout = '30s'")
    op.drop_column('contracts', 'high_sec_jumps')
    op.drop_column('contracts', 'shortest_jumps')
