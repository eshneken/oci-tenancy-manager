"""Admit confirmed OCI recreation and protect replacement bindings."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0052_oci_config_recreation"
down_revision = "0051_oci_configuration_repair"
branch_labels = None
depends_on = None
SQL_SHA256 = "6c3b428caa00104778141aaa26ef0498306f91a524fc9b26090d73f0809e5eac"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0052-oci-configuration-recreation.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
