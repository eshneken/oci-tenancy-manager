"""Fence removal of detached Console condition groups with dangling references."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0074_oci_dangling_cleanup"
down_revision = "0073_oci_console_cleanup"
branch_labels = None
depends_on = None
SQL_SHA256 = "045ce929b1e7d7a35d16f49eaf8406cb6a7a8445af7aec6a385bc4af2f6a19dd"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0074-oci-dangling-condition-cleanup.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
