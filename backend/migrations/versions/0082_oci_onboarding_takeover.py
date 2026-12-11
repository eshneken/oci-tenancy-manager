"""Recognize immutable OCI onboarding consent across administrator takeovers."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0082_oci_onboarding_takeover"
down_revision = "0081_oci_offboarding"
branch_labels = None
depends_on = None
SQL_SHA256 = "73bfb1cd47e8b15676b9ad56d2414583d7a478b62b115b01bee722de0ba138f8"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0082-oci-onboarding-takeover.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("OCI creation migrations are forward-only")
