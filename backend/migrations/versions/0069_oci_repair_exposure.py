"""Permit verified OCI recovery replacement during an exposed password window."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0069_oci_repair_exposure"
down_revision = "0068_oci_recovery_replacement"
branch_labels = None
depends_on = None
SQL_SHA256 = "daf73ec087085be990bf8f4c6dacefe2a4b84296263ec10ca4c910ac7ae4857b"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0069-oci-repair-exposure.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
