"""Share short-lived, browser-bound sign-in attempts across API replicas."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0084_hosted_oidc_attempt"
down_revision = "0083_organization_feed"
branch_labels = None
depends_on = None
SQL_SHA256 = "3986356c82198749840ead9f239855707a4d7056cd8090b91fc36eb609bf5b43"


# Apply only the reviewed frozen artifact; code generation cannot change deployed migrations.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0084-hosted-oidc-attempt.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve real identity and workflow history; rollback requires a reviewed forward migration.
def downgrade() -> None:
    raise RuntimeError("Hosted sign-in migrations are forward-only")
