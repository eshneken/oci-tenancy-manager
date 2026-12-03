"""Retain bounded child observation and authenticated handoff receipts."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0038_oci_child_observation"
down_revision = "0037_oci_child_setup"
branch_labels = None
depends_on = None
SQL_SHA256 = "cc4e5507bce5dd0be3ff3dbdc4461c07aa94967426d8c38d7aa2eaec241719cf"


# Admit the two read-only observation steps without expanding mutation step families.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0038-oci-child-observation.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve in-flight uncertain effects; downgrade requires a forward-compatible settlement.
def downgrade() -> None:
    raise RuntimeError("OCI child observation is forward-only")
