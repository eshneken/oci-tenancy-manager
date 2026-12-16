"""Bind automated organization intake to a workspace manual seed."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0083_organization_feed"
down_revision = "0082_oci_onboarding_takeover"
branch_labels = None
depends_on = None
SQL_SHA256 = "76d6a4725b94adeb0c5a1227525d01a12ad525d1dd0f62886703014767f28188"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0083-organization-feed.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("Organization feed migrations are forward-only")
