"""Admit ordered exact-target temporary-access retirement in the existing step journal."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0043_oci_retirement"
down_revision = "0042_oci_recovery_install"
branch_labels = None
depends_on = None
SQL_SHA256 = "1b4f135bfea24527c497b1fb17fd11705906296a5384acf1e4745888cdfbc992"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0043-oci-temporary-retirement.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
