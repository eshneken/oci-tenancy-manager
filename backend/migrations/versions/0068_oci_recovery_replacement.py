"""Authorize evidence-bound OCI recovery identity replacement."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0068_oci_recovery_replacement"
down_revision = "0067_oci_network_reservation"
branch_labels = None
depends_on = None
SQL_SHA256 = "5d0d13ae5d7863164e32ce095170a6e206d065f8fcd9e4a6e9b488242e78b554"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0068-oci-recovery-replacement.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
