"""Release definitively rejected OCI overrides while preserving verified heads."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0050_oci_override_rejection"
down_revision = "0049_oci_tenancy_overrides"
branch_labels = None
depends_on = None
SQL_SHA256 = "345fe4dbdb9d0f519dda298f4c30c24c066a49284baacdf9cdd0b52de7cd7fea"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0050-oci-override-rejection.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
