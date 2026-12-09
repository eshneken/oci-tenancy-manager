"""Protect exact OCI ownership handoff and its worker evidence."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0062_oci_retained_owner_transfer"
down_revision = "0061_oci_owner_transfer"
branch_labels = None
depends_on = None
SQL_SHA256 = "2f320bf62dc27578d11e1d3160d92c799bdd56c65b62abb32b74642af8a03f42"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0062-oci-retained-owner-transfer.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
