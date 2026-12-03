"""Qualify real OCI management registration, activation and maintenance reservations."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0046_oci_management_guards"
down_revision = "0045_oci_credentials"
branch_labels = None
depends_on = None
SQL_SHA256 = "91fd6abdd280535097954202130950b83973231dd41cbc70e38f45f2f716c67d"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0046-oci-management-guards.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
