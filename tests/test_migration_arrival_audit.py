"""Alembic up/down for the issue #96 arrival audit columns."""

import shutil
import tempfile
from pathlib import Path

from .test_migration_auth_sessions import REPO_ROOT, _agent_columns, _alembic

PARENT_REVISION = "d1b3f5a7c9e2"
ARRIVAL_COLUMNS = {
    "last_accepted_at",
    "last_delivery_event_at",
    "last_delivery_outcome",
    "last_bounce_at",
    "last_bounce_reason",
}


def test_arrival_audit_migration_up_down() -> None:
    scratch = Path(tempfile.mkdtemp(prefix="mig-test-", dir=REPO_ROOT))
    db = scratch / "mig-test.db"
    try:
        _alembic("upgrade", "head", db=db)
        assert ARRIVAL_COLUMNS <= set(_agent_columns(db))

        _alembic("downgrade", PARENT_REVISION, db=db)
        assert not ARRIVAL_COLUMNS & set(_agent_columns(db))

        _alembic("upgrade", "head", db=db)
        assert ARRIVAL_COLUMNS <= set(_agent_columns(db))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
