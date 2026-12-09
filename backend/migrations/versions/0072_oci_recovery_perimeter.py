"""Allow individually fenced retirement of detached recovery network resources."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0072_oci_recovery_perimeter"
down_revision = "0071_oci_repair_installation"
branch_labels = None
depends_on = None
SQL_SHA256 = "550ae4fc0c4d6e5f127d98c01655dfc075e59abe1a35c232a043642101407cf3"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0072-oci-recovery-perimeter.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
