"""Protect individual and fleet baseline rollout assignment transitions."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0056_oci_baseline_rollout"
down_revision = "0055_oci_namespace_recreation"
branch_labels = None
depends_on = None
SQL_SHA256 = "b99fc9633321638c33c2ea8fea297df6c04d5628a927cd8ed72c17ead8aa3337"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0056-oci-baseline-rollout.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
