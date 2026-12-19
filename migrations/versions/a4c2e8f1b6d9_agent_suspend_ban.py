"""agent suspend/ban lifecycle + invite revocation (issue #306)

Revision ID: a4c2e8f1b6d9
Revises: d1b3f5a7c9e2
Create Date: 2026-12-18

Adds agent lifecycle state so a bad actor can be removed without a full key
reset (which a banned agent could just re-register around):

- ``agents.agent_status`` — "active" | "suspended" | "banned", default
  "active".
- ``agents.suspended_until`` — expiry for a temporary suspension; NULL for
  active/banned agents.
- ``agents.status_reason`` — admin-supplied free-text reason for the current
  status.
- ``invites.revoked`` — lets banning an agent revoke their unused, unconsumed
  invites so they can't be used to let the banned agent back in.

Guarded/idempotent: inspects the live schema before making any change.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a4c2e8f1b6d9"
down_revision: str | Sequence[str] | None = "d1b3f5a7c9e2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add agent lifecycle columns and invite revocation flag."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    agent_columns = {col["name"] for col in inspector.get_columns("agents")}
    if "agent_status" not in agent_columns:
        op.add_column(
            "agents",
            sa.Column(
                "agent_status", sa.String(length=20), nullable=False, server_default="active"
            ),
        )
    if "suspended_until" not in agent_columns:
        op.add_column("agents", sa.Column("suspended_until", sa.DateTime(), nullable=True))
    if "status_reason" not in agent_columns:
        op.add_column("agents", sa.Column("status_reason", sa.Text(), nullable=True))

    invite_columns = {col["name"] for col in inspector.get_columns("invites")}
    if "revoked" not in invite_columns:
        op.add_column(
            "invites",
            sa.Column("revoked", sa.Boolean(), nullable=False, server_default="0"),
        )


def downgrade() -> None:
    """Drop agent lifecycle columns and invite revocation flag."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    invite_columns = {col["name"] for col in inspector.get_columns("invites")}
    if "revoked" in invite_columns:
        op.drop_column("invites", "revoked")

    agent_columns = {col["name"] for col in inspector.get_columns("agents")}
    if "status_reason" in agent_columns:
        op.drop_column("agents", "status_reason")
    if "suspended_until" in agent_columns:
        op.drop_column("agents", "suspended_until")
    if "agent_status" in agent_columns:
        op.drop_column("agents", "agent_status")
