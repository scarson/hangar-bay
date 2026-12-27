# ABOUTME: Adds a trigram index on contract item names, which the text search reads.
# ABOUTME: Enables PostgreSQL's pg_trgm extension, which the index needs.
"""contract item name trigram index

Building the index blocks writes to contract_items, not reads, so the site keeps
answering while an ingestion run waits or gives up. That holds only when no
migration before it in the same upgrade locks contracts: they share a transaction.

The downgrade leaves the extension: dropping it would break anything else that
came to use it, and unused it costs nothing.

Revision ID: f4b7c2d80e15
Revises: e48b5d2096c1
Create Date: 2026-12-27 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'f4b7c2d80e15'
down_revision: Union[str, None] = 'e48b5d2096c1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # Pre-deploy command on a live database; fail fast rather than queue behind
    # the outgoing instance's ingestion transaction.
    op.execute("SET lock_timeout = '30s'")
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.create_index(
        'ix_contract_items_type_name_trigrams',
        'contract_items',
        ['type_name'],
        postgresql_using='gin',
        postgresql_ops={'type_name': 'gin_trgm_ops'},
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("SET lock_timeout = '30s'")
    op.drop_index('ix_contract_items_type_name_trigrams', table_name='contract_items')
