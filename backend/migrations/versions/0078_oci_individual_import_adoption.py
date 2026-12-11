"""Allow an individual OCI import to adopt its existing administrator."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0078_oci_individual_adoption"
down_revision = "0077_oci_external_import"
branch_labels = None
depends_on = None
SQL_SHA256 = "152dd2a2a68c28f35e1d8dfd3bb2dba2a330dbf3f685e87a89821e9e199670bb"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0078-oci-individual-import-adoption.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
