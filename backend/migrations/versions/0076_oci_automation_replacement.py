"""Publish a verified OCI automation identity replacement with preserved key custody."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0076_oci_automation_replacement"
down_revision = "0075_oci_canonical_names"
branch_labels = None
depends_on = None
SQL_SHA256 = "36f6e15cab60a11de05b7036bf04fe5d4651275c5d3d038eca0f0583afdd7dae"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0076-oci-automation-replacement.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
