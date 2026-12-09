"""Activate a verified replacement OCI namespace and its complete managed graph."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0055_oci_namespace_recreation"
down_revision = "0054_oci_namespace_reactivation"
branch_labels = None
depends_on = None
SQL_SHA256 = "ea200cfd6d40fdd37848e663728190a7b3ffbbc27a91c2e9b975c6fbc5c65287"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0055-oci-namespace-recreation.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
