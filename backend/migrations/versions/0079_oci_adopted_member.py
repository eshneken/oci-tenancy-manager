"""Authorize exact OCI removal and transfer for adopted membership rows."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0079_oci_adopted_member"
down_revision = "0078_oci_individual_adoption"
branch_labels = None
depends_on = None
SQL_SHA256 = "20d42e9a04be80bf90987c81dcda64b7599cbbd23af5ba82cd0810d064e9d453"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0079-oci-adopted-member-lifecycle.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
