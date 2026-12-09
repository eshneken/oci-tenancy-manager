"""Admit and verify exact OCI override revisions without relaxing registry ownership."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0049_oci_tenancy_overrides"
down_revision = "0048_oci_user_presence"
branch_labels = None
depends_on = None
SQL_SHA256 = "815224a66740bf8b01eade47d550e7c3febd7fa7e9ecb51c111df81733ac1b87"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0049-oci-tenancy-overrides.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
