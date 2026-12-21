"""Retain the verified activation owner when publishing a created tenancy."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0085_activation_owner"
down_revision = "0084_hosted_oidc_attempt"
branch_labels = None
depends_on = None
SQL_SHA256 = "d26224346b5944341643d62bd59307cd4037323390a58415ee590c483bb8b030"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0085-activation-owner.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("Owner retention migrations are forward-only")
