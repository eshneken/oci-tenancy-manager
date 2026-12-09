"""Protect exact OCI ownership handoff and its worker evidence."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0063_oci_retained_member_remove"
down_revision = "0062_oci_retained_owner_transfer"
branch_labels = None
depends_on = None
SQL_SHA256 = "144a59b9560b2a47d3f5b9c4a153505b487ea1de2d93afa14a46f11bd7c9b1e3"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0063-oci-retained-member-removal.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
