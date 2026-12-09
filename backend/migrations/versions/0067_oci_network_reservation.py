"""Authorize one exact OCI recovery network reservation and evidence-based release."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0067_oci_network_reservation"
down_revision = "0066_oci_recovery_readback"
branch_labels = None
depends_on = None
SQL_SHA256 = "daa66c041ae2c14de8eb8fe198ac10e11dd91b29a326b2b657717196551e868a"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0067-oci-recovery-network-reservation.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
