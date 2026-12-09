"""Admit presence checks through registered OCI automation connections."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0048_oci_user_presence"
down_revision = "0047_oci_group_ownership"
branch_labels = None
depends_on = None
SQL_SHA256 = "733c9bb437cc32f16aeea73256e555ef7af8fcda9f632b95ef2029c9a212d1e4"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0048-oci-user-presence.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
