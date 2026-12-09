"""Reopen only an expired OCI rotation proved to have stopped before staging."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0065_oci_recovery_preflight"
down_revision = "0064_oci_tenancy_termination"
branch_labels = None
depends_on = None
SQL_SHA256 = "4a43fcd5ad8ca8c36f33bebd0d0915a95246fe8e7efc81018a9cc09221034798"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0065-oci-recovery-preflight.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
