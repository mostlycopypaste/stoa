"""merge agent suspend/ban and arrival audit heads

Revision ID: 7a32930bc5ec
Revises: a4c2e8f1b6d9, e7c2a9b4d6f1
Create Date: 2026-12-19 11:45:13.796024

"""

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "7a32930bc5ec"
down_revision: str | Sequence[str] | None = ("a4c2e8f1b6d9", "e7c2a9b4d6f1")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
