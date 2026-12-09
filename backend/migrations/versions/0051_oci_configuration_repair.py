"""Admit exact existing-object OCI repairs and retain protected read evidence."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0051_oci_configuration_repair"
down_revision = "0050_oci_override_rejection"
branch_labels = None
depends_on = None
SQL_SHA256 = "22298cf84358eea5a78ef53f781d63ed854eacba0ee7f0148ee9aeeaa3bc2766"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0051-oci-configuration-repair.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
