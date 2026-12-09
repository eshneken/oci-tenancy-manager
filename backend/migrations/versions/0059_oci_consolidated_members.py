"""Protect OCI shared membership under the consolidated administrator policy."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0059_oci_consolidated_members"
down_revision = "0058_oci_per_member_policy"
branch_labels = None
depends_on = None
SQL_SHA256 = "c75ca499732c59187a44223ad208d5113cf203de0ca4952213a0da7964fc3b11"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0059-oci-consolidated-member-policy.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
