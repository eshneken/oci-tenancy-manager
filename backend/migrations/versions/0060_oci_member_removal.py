"""Protect exact OCI shared-member retirement and its worker evidence."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0060_oci_member_removal"
down_revision = "0059_oci_consolidated_members"
branch_labels = None
depends_on = None
SQL_SHA256 = "6578b0992f6e3e3266c3f1ad455e6c07e152e1ad1251ec9b9d0e6e3f84dfa3ac"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0060-oci-shared-member-removal.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
