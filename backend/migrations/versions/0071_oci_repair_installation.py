"""Publish verified recovery repair without a password authentication probe."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0071_oci_repair_installation"
down_revision = "0070_oci_repair_current"
branch_labels = None
depends_on = None
SQL_SHA256 = "54982ee04419cedc4112d4dff7fc8df890336269ceab29173f19abaa901b2d04"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0071-oci-repair-installation-proof.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
