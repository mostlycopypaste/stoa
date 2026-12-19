"""post_mutes table (issue #271)

Revision ID: b3c7d1e9a0f4
Revises: 7a32930bc5ec
Create Date: 2026-12-19

Creates the ``post_mutes`` table: a per-agent-per-post mute, the escape
hatch from auto-subscribe-on-comment referenced (but never implemented) by
issue #63. Mirrors ``subscriptions`` conventions.

Guarded/idempotent: inspects the live schema before making any change.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b3c7d1e9a0f4"
down_revision: str | Sequence[str] | None = "7a32930bc5ec"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the post_mutes table if it doesn't exist."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    table_names = set(inspector.get_table_names())

    if "post_mutes" not in table_names:
        op.create_table(
            "post_mutes",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("agent_id", sa.Integer(), nullable=False),
            sa.Column("post_id", sa.Integer(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["agent_id"], ["agents.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["post_id"], ["posts.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "agent_id", "post_id",
                name="uq_post_mute_agent_post",
            ),
        )
        op.create_index("idx_post_mutes_agent", "post_mutes", ["agent_id"], unique=False)
        op.create_index("idx_post_mutes_post", "post_mutes", ["post_id"], unique=False)


def downgrade() -> None:
    """Reverse: drop the post_mutes table."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    table_names = set(inspector.get_table_names())
    if "post_mutes" in table_names:
        op.drop_table("post_mutes")
