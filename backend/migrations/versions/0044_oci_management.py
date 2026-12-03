"""Admit explicit OCI management connections independently of simulation."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0044_oci_management"
down_revision = "0043_oci_retirement"
branch_labels = None
depends_on = None
SQL_SHA256 = "27d25fed9fd8e6ab10d5ffc816f36753dbfeeaf31d99b1fb757c430adb23487b"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0044-oci-managed-connection.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
