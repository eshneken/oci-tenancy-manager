"""Trust only the generated fixture certificate in the browser test processes."""

import base64
import hashlib
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat


# Chromium uses a public-key pin; Playwright's Node request context needs its own CA trust.
def browser_tls_environment(certificate: Path) -> dict[str, str]:
    leaf = x509.load_pem_x509_certificate(certificate.read_bytes())
    public_key = leaf.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    pin = base64.b64encode(hashlib.sha256(public_key).digest()).decode("ascii")
    return {"OTM_E2E_TLS_SPKI": pin, "NODE_EXTRA_CA_CERTS": str(certificate)}
