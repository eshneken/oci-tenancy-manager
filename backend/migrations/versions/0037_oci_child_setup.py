"""Retain individual child setup receipts without changing existing simulator execution."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0037_oci_child_setup"
down_revision = "0036_oci_bootstrap_custody"
branch_labels = None
depends_on = None
SQL_SHA256 = "e51e19656f7ec7e0d14f3f33ca581535c8112eb355a13e506aa1b57bb1149ae1"


# Admit closed child setup step families under the existing uncertain-effect protocol.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0037-oci-child-setup.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve in-flight uncertain effects; downgrade requires a forward-compatible settlement.
def downgrade() -> None:
    raise RuntimeError("OCI child setup is forward-only")
