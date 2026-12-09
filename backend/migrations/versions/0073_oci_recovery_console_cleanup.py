"""Persist fenced retirement of the detached recovery Console graph."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0073_oci_console_cleanup"
down_revision = "0072_oci_recovery_perimeter"
branch_labels = None
depends_on = None
SQL_SHA256 = "3fff01bb01560cb024a357eb947b7c6c878c5de295e50e1b4a1cae9c1a1287ba"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0073-oci-recovery-console-cleanup.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
