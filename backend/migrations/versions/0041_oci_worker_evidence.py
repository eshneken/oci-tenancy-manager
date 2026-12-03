"""Separate OCI worker evidence and registry writes from API admission."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0041_oci_worker_evidence"
down_revision = "0040_oci_pending_registry"
branch_labels = None
depends_on = None
SQL_SHA256 = "91effa997dd4f039b69b8a6ce12c3be4c9ee6143bdbbf372e631e63b66535244"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0041-oci-worker-evidence.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
