"""Register independently observed real children as pending with a reserved owner."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0040_oci_pending_registry"
down_revision = "0039_oci_recovery_console"
branch_labels = None
depends_on = None
SQL_SHA256 = "084882af2320e12f4cf5daba83aeb530de0b9c27ee3b647d0f898391d13191f2"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0040-oci-pending-registry.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
