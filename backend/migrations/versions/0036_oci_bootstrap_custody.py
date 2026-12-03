"""Retain exact Vault bootstrap claims without storing private key material."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0036_oci_bootstrap_custody"
down_revision = "0035_oci_creation_step"
branch_labels = None
depends_on = None
SQL_SHA256 = "6f91813e24a937a5f3a22b72683878e8a94c01b8ed6aa7829cdae46455737143"


# Admit the exact bootstrap custody step under the existing uncertain-effect protocol.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0036-oci-bootstrap-custody.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve in-flight uncertain effects; downgrade requires a forward-compatible settlement.
def downgrade() -> None:
    raise RuntimeError("OCI bootstrap custody is forward-only")
