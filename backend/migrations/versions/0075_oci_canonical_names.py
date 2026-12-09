"""Record fenced canonical names for replacement OCI Console resources."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0075_oci_canonical_names"
down_revision = "0074_oci_dangling_cleanup"
branch_labels = None
depends_on = None
SQL_SHA256 = "e384b9250d4ca2aa98adf6195b074d67f5e094cfaed76c5f0500bda86976d592"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0075-oci-canonical-console-names.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
