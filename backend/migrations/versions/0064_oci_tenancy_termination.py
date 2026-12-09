"""Bind native termination to exact created-child and worker evidence."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0064_oci_tenancy_termination"
down_revision = "0063_oci_retained_member_remove"
branch_labels = None
depends_on = None
SQL_SHA256 = "c7bfc08521e624b2a37684b554908985343d7ac8b7f9246a6e1f965fabc51e68"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0064-oci-tenancy-termination.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
