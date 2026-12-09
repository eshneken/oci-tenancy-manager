"""Protect exact OCI shared membership reservations and worker evidence."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0057_oci_shared_members"
down_revision = "0056_oci_baseline_rollout"
branch_labels = None
depends_on = None
SQL_SHA256 = "02d385ee2973f25e0fdb1f34e1aff08b4aefbe0d0671f955a34306dc0f8f3f25"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0057-oci-shared-members.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
