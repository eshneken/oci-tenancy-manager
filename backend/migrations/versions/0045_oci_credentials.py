"""Protect real credential mutation checkpoints from API-role forgery."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0045_oci_credentials"
down_revision = "0044_oci_management"
branch_labels = None
depends_on = None
SQL_SHA256 = "ff5477ddc1081202d566f3b2f129e4d80aaf6e6b6e0e319f1139593fd94b6365"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0045-oci-credential-worker-evidence.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
