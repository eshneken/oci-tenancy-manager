"""Bind external OCI import to verified attachment and explicit adoption evidence."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0077_oci_external_import"
down_revision = "0076_oci_automation_replacement"
branch_labels = None
depends_on = None
SQL_SHA256 = "29b89acc6f61e1a304d8ebf289ce970a39d9de3a86d43026fc99dd2e7bb31646"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0077-oci-external-import.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
