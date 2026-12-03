"""Retain exact recovery Console writes and bounded password authentication."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0039_oci_recovery_console"
down_revision = "0038_oci_child_observation"
branch_labels = None
depends_on = None
SQL_SHA256 = "de6b4ca70d0608492d55002f708633bcc45e0ad0895ce7630067c8e6f75bd2d3"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0039-oci-recovery-console.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
