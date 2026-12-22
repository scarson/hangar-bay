"""contracts.item_fetch_attempts and contracts.next_item_fetch_at

When a contract's items are next due to be fetched, and how many attempts in a row have
failed. Enrichment will write both, so that a contract that keeps failing waits longer
after each attempt and stops using up the time of every run.

Every stored contract starts with no attempts and is due at once. Neither statement
rewrites the table: one column is nullable and the other has a constant default. A release
that knows neither column can still insert, because the server fills in both.

Revision ID: b83f6a1c9d27
Revises: a7c44d19e582
Create Date: 2026-12-22 21:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "b83f6a1c9d27"
down_revision: Union[str, None] = "a7c44d19e582"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # Pre-deploy command on a live database; fail fast rather than queue behind
    # the outgoing instance's ingestion transaction.
    op.execute("SET lock_timeout = '30s'")
    op.add_column(
        "contracts",
        sa.Column(
            "item_fetch_attempts", sa.Integer(), server_default="0", nullable=False
        ),
    )
    op.add_column(
        "contracts",
        sa.Column("next_item_fetch_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("SET lock_timeout = '30s'")
    op.drop_column("contracts", "next_item_fetch_at")
    op.drop_column("contracts", "item_fetch_attempts")
