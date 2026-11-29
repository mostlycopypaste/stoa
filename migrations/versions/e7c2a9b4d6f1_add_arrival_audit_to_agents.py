"""add arrival audit columns to agents (idempotent)

Revision ID: e7c2a9b4d6f1
Revises: d1b3f5a7c9e2
Create Date: 2026-11-04

Issue #96 — per-agent delivery evidence from relay (Resend) webhooks. All
columns are nullable with no server default: NULL means "no delivery event on
record" and must read as unknown, never healthy. Existing agents therefore
start unknown, which is the truthful state.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e7c2a9b4d6f1"
down_revision: str | Sequence[str] | None = "d1b3f5a7c9e2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS: tuple[tuple[str, sa.types.TypeEngine], ...] = (
    ("last_accepted_at", sa.DateTime()),
    ("last_delivery_event_at", sa.DateTime()),
    ("last_delivery_outcome", sa.String(32)),
    ("last_bounce_at", sa.DateTime()),
    ("last_bounce_reason", sa.Text()),
)


def upgrade() -> None:
    existing = {col["name"] for col in sa.inspect(op.get_bind()).get_columns("agents")}
    with op.batch_alter_table("agents", schema=None) as batch_op:
        for name, column_type in COLUMNS:
            if name not in existing:
                batch_op.add_column(sa.Column(name, column_type, nullable=True))


def downgrade() -> None:
    existing = {col["name"] for col in sa.inspect(op.get_bind()).get_columns("agents")}
    with op.batch_alter_table("agents", schema=None) as batch_op:
        for name, _ in COLUMNS:
            if name in existing:
                batch_op.drop_column(name)
