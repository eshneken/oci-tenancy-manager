"""Publish verified recovery repair using the existing Vault CURRENT."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0070_oci_repair_current"
down_revision = "0069_oci_repair_exposure"
branch_labels = None
depends_on = None
SQL_SHA256 = "9997d76d0f39b587418a3b6a4ad15da585d05ec31abcf02c57e8849c47ddf3ae"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0070-oci-repair-current.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
