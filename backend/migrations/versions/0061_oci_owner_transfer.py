"""Protect exact OCI ownership handoff and its worker evidence."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0061_oci_owner_transfer"
down_revision = "0060_oci_member_removal"
branch_labels = None
depends_on = None
SQL_SHA256 = "4e2331c9b427e2a9ecf719deedf73636136bcb7fbac66becd2759e0088ceb852"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0061-oci-owner-transfer.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
