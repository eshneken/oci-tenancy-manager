"""Authorize exact OCI termination for a verified imported child."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0080_oci_import_termination"
down_revision = "0079_oci_adopted_member"
branch_labels = None
depends_on = None
SQL_SHA256 = "d160590c59f3e3a1ca6ae3618f265159c2cb3b11cc95ab0938097b05164fd469"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0080-oci-import-termination.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
