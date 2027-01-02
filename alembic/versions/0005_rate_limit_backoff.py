"""Add rate_limit_attempts and next_attempt_at columns to agent_runs.

Revision ID: 0005_rate_limit_backoff
Revises: 0004_approvals_and_outbox
Create Date: 2027-01-02 00:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005_rate_limit_backoff"
down_revision: str | None = "0004_approvals_and_outbox"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "agent_runs",
        sa.Column("rate_limit_attempts", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "agent_runs",
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_agent_runs_next_attempt_at", "agent_runs", ["next_attempt_at"])


def downgrade() -> None:
    op.drop_index("ix_agent_runs_next_attempt_at", table_name="agent_runs")
    op.drop_column("agent_runs", "next_attempt_at")
    op.drop_column("agent_runs", "rate_limit_attempts")
