"""Bind OCI child actions to the exact offboarding person reservation."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0081_oci_offboarding"
down_revision = "0080_oci_import_termination"
branch_labels = None
depends_on = None
SQL_SHA256 = "44e4f5828fc63179574e158e81009dbd67ab4b04e8d4679d221e9b73804fa60f"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0081-oci-offboarding.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
