"""Admit the independently receipted recovery-group ownership removal step."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0047_oci_group_ownership"
down_revision = "0046_oci_management_guards"
branch_labels = None
depends_on = None
SQL_SHA256 = "b07e0087da72aeffeea9b954c47f33e69c3ea9f854de5740451ce827f8dfd80f"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0047-oci-console-group-ownership.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
