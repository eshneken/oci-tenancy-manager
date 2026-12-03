"""Qualify one-send laptop OCI transport without modifying the pinned SDK or signing behavior."""

import os
from urllib.parse import urlsplit

import oci

HEADER_RETRY_SETTING = "OCI_HEADER_PARSING_ERROR_MAX_RETRIES"


# Failure stops before SDK egress; the dispatch owner classifies its existing claim knowledge.
class OciWriteTransportBlocked(RuntimeError):
    pass


# Process startup supplies the zero-replay setting; client construction disables redirect following.
def configure_write_transport(client):
    client.base_client.session.max_redirects = 0
    require_write_transport(client)
    return client


# SDK NoneRetryStrategy alone does not disable header-parsing or authentication-refresh replay.
# Recheck the process, exact endpoint adapter, signer and redirect controls immediately before
# writes.
def require_write_transport(client):
    try:
        base = client.base_client
        endpoint = urlsplit(base.endpoint)
        if (
            os.environ.get(HEADER_RETRY_SETTING) != "0"
            or endpoint.scheme != "https"
            or endpoint.username is not None
            or endpoint.password is not None
            or endpoint.query
            or endpoint.fragment
            or base.session.max_redirects != 0
            or base.is_instance_principal_or_resource_principal_signer() is not False
            or base.session.get_adapter(base.endpoint).max_retries.total != 0
            or not isinstance(client.retry_strategy, oci.retry.NoneRetryStrategy)
        ):
            raise ValueError("OCI_SINGLE_SEND_TRANSPORT_REQUIRED")
    except Exception:
        raise OciWriteTransportBlocked("OCI_SINGLE_SEND_TRANSPORT_REQUIRED") from None
