"""Retain exact OCI create dispatch claims without changing simulated execution."""

import hashlib
from pathlib import Path

from alembic import op

revision = "0035_oci_creation_step"
down_revision = "0034_oci_baseline"
branch_labels = None
depends_on = None
SQL_SHA256 = "cc9a402031b58744d58ab9025a53135c9630ec61d411b9b61901f0995ef5730d"


# Add an isolated OCI step protocol; retain all existing simulator safety constraints.
def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "sql/0035-oci-creation-step.sql"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SQL_SHA256:
        raise RuntimeError("Frozen migration artifact changed")
    op.get_bind().exec_driver_sql(content.decode(), execution_options={"no_parameters": True})


# Preserve in-flight uncertain effects; downgrade requires a forward-compatible settlement.
def downgrade() -> None:
    raise RuntimeError("OCI creation dispatch is forward-only")
