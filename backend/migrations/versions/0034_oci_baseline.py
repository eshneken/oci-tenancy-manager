"""Allow structurally reviewed OCI baseline recipes without changing existing publications."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0034_oci_baseline"
down_revision = "0033_corporate_grant_audit"
branch_labels = None
depends_on = None
SQL_SHA256 = "cf6494758599dc537f54a4e06d52cf6448d71bd64d0151ffac5d687989c2e3bd"


# Extend publication provenance without rewriting immutable historical versions.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0034-oci-baseline-publication.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve already published OCI recipes; rollback requires forward-compatible recovery.
def downgrade() -> None:
    raise RuntimeError("OCI baseline publication is forward-only")
