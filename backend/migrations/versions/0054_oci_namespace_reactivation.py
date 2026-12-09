"""Admit verified OCI namespace reactivation at the existing binding."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0054_oci_namespace_reactivation"
down_revision = "0053_oci_tag_reactivation"
branch_labels = None
depends_on = None
SQL_SHA256 = "6d8a381a60c7ed006ff39c2a6d96e9028bccb0cde8089789a1b82445b3a4d98a"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0054-oci-namespace-reactivation.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
