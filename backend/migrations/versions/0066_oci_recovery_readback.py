"""Reopen an OCI recovery rotation with a retained password-write acknowledgment."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0066_oci_recovery_readback"
down_revision = "0065_oci_recovery_preflight"
branch_labels = None
depends_on = None
SQL_SHA256 = "e4285d67a0f5f80f0febbeb20cc0ffb8461d0a990b803c044049d3e98e724250"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0066-oci-recovery-installation-readback.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
