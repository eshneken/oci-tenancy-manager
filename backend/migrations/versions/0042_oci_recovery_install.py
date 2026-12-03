"""Admit separate initial recovery-password installation with exact durable receipts."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0042_oci_recovery_install"
down_revision = "0041_oci_worker_evidence"
branch_labels = None
depends_on = None
SQL_SHA256 = "cfefe18cee26b14f62230090acbdff44607ae97ed4e8ca4df30cc5011b8f6589"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0042-oci-recovery-password-install.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
