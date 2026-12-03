"""Readable allocation names with explicit legacy compatibility; names never grant secret access."""

import re
from typing import Annotated
from uuid import UUID

from pydantic import Field

# Use the same bounded, canonical tenancy grammar as the qualified child-creation request.
TENANCY_NAME_PATTERN = r"^[a-z](?:[a-z0-9-]{0,48}[a-z0-9])?$"
TenancySecretName = Annotated[str, Field(pattern=TENANCY_NAME_PATTERN)]


# Freeze the approved tenancy name at allocation; retained UUID-only helper names remain unchanged.
def managed_secret_name(identity: UUID, purpose: str, *, tenancy_name: str | None = None) -> str:
    if (
        not isinstance(identity, UUID)
        or not isinstance(purpose, str)
        or purpose not in {"automation-key", "recovery-password", "bootstrap-key"}
    ):
        raise ValueError("MANAGED_SECRET_NAME_INVALID")
    if tenancy_name is None:
        return f"otm-{identity}-{purpose}"
    if not isinstance(tenancy_name, str) or not re.fullmatch(TENANCY_NAME_PATTERN, tenancy_name):
        raise ValueError("MANAGED_SECRET_NAME_INVALID")
    return f"otm-{purpose}-{tenancy_name}"
