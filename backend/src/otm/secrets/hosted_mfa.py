"""Read the hosted recovery administrator's pinned MFA seed from application Vault."""

import re

from pydantic import TypeAdapter

from otm.secrets.contracts import SecretOcid, VaultUnavailable


# The deployment pins one secret OCID. The database selects only its immutable numeric version.
class HostedMfaReader:
    # Reject an invalid or absent configured binding before the app can serve authentication.
    def __init__(self, vault, secret_ocid):
        self.vault = vault
        self.secret_ocid = TypeAdapter(SecretOcid).validate_python(secret_ocid)

    # Never select CURRENT, read another secret, or fall back to laptop MFA custody.
    def get(self, reference):
        prefix = f"oci-vault:{self.secret_ocid}:"
        if not isinstance(reference, str) or not reference.startswith(prefix):
            raise VaultUnavailable("HOSTED_MFA_REFERENCE_INVALID")
        version = reference[len(prefix) :]
        if not re.fullmatch(r"[1-9][0-9]{0,17}", version):
            raise VaultUnavailable("HOSTED_MFA_REFERENCE_INVALID")
        seed = self.vault.version(self.secret_ocid, int(version)).value.get_secret_value()
        if not re.fullmatch(r"[A-Z2-7]{32}", seed):
            raise VaultUnavailable("HOSTED_MFA_VALUE_INVALID")
        return seed
