"""Add GIN index for PostgreSQL full-text search on policies.

Revision ID: 0002_policy_fts_index
Revises: 0001_initial_schema
Create Date: 2027-01-01 00:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0002_policy_fts_index"
down_revision: str | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE INDEX ix_policies_search_tsv ON policies USING GIN (
            to_tsvector(
                'english',
                coalesce(title, '') || ' ' ||
                coalesce(category, '') || ' ' ||
                coalesce(slug, '') || ' ' ||
                coalesce(body, '')
            )
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_policies_search_tsv")
