"""Admit verified OCI tag reactivation while retaining its binding."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0053_oci_tag_reactivation"
down_revision = "0052_oci_config_recreation"
branch_labels = None
depends_on = None
SQL_SHA256 = "910f8dd6ea7b3ee435b38088a08454286df9488e088885e07a8b1bb2ae72471b"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0053-oci-tag-reactivation.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
