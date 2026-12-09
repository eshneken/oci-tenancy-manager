"""Remove users from an accepted OCI child termination with independently fenced deletes."""

import re
from typing import Annotated
from urllib.parse import urlsplit

import oci
from pydantic import Field

from otm.contracts import Contract, Text
from otm.providers.inspection_contracts import TenancyOcid
from otm.providers.oci_write_transport import require_write_transport, write_retry_authority
from otm.providers.read_backoff_oci import (
    SigningPropagationPending,
    retry_refresh_read,
    signing_propagation_failure,
)
from otm.providers.required_user_contracts import DomainOcid, UserOcid

USER_ATTRIBUTES = "id,ocid,domainOcid,tenancyOcid,meta,active,deleteInProgress"
PAGE_CAP = 32


# Store only immutable provider identity plus the observed user revision in the termination plan.
class TerminationUser(Contract):
    tenancy_ocid: TenancyOcid
    domain_ocid: DomainOcid
    scim_id: Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
    user_ocid: UserOcid
    etag: Text

    # Each external delete has a unique directory and user identity within the scoped plan.
    @property
    def key(self):
        return f"{self.domain_ocid}/{self.scim_id}"


# Retain a safe HTTP status for rejected deletes without serializing a provider response.
class TerminationUserDeleteUnverified(ValueError):
    # A malformed or interrupted response may have no trustworthy HTTP status.
    def __init__(self, error):
        super().__init__("OCI_TERMINATION_USER_DELETE_UNVERIFIED")
        status = getattr(error, "status", None)
        self.status = status if type(status) is int and 400 <= status <= 599 else None


# Each OCI page owns bounded retries so throttling never repeats a preceding successful page.
def native_pages(call, guard, *args, **kwargs):
    values, seen, page = [], set(), None
    for _ in range(PAGE_CAP):
        response = retry_refresh_read(
            lambda page=page: call(
                *args,
                **kwargs,
                page=page,
                limit=100,
                retry_strategy=oci.retry.NoneRetryStrategy(),
            ),
            guard,
        )
        if response.status != 200 or not isinstance(response.data, list):
            raise ValueError("OCI_TERMINATION_DOMAIN_INVENTORY_INCOMPLETE")
        values.extend(response.data)
        page = response.headers.get("opc-next-page")
        if not page:
            return values
        if page in seen:
            break
        seen.add(page)
    raise ValueError("OCI_TERMINATION_DOMAIN_INVENTORY_INCOMPLETE")


# A complete SCIM inventory checks the advertised total and carries only requested safe fields.
def scim_pages(call, guard, attributes, **filters):
    rows, total = [], None
    for _ in range(PAGE_CAP):
        start = len(rows) + 1
        response = retry_refresh_read(
            lambda start=start: call(
                attributes=attributes,
                start_index=start,
                count=100,
                **filters,
                retry_strategy=oci.retry.NoneRetryStrategy(),
            ),
            guard,
        )
        page = response.data
        batch = page.resources or []
        if (
            response.status != 200
            or type(page.total_results) is not int
            or page.total_results < 0
            or total is not None
            and page.total_results != total
            or page.start_index not in {None, start}
            or len(rows) + len(batch) > page.total_results
        ):
            raise ValueError("OCI_TERMINATION_USER_INVENTORY_INCOMPLETE")
        total = page.total_results
        rows.extend(batch)
        if len(rows) == total:
            return rows
        if not batch:
            break
    raise ValueError("OCI_TERMINATION_USER_INVENTORY_INCOMPLETE")


# Child inventory and removals use the same immutable home-region signer and exact domain clients.
class OciTerminationUsers:
    # The injected signer is already bound to the original automation account and child.
    def __init__(
        self,
        tenancy_ocid,
        identity,
        make_domain_client,
        preserved,
        guard,
        *,
        transport_guard=require_write_transport,
    ):
        self.tenancy_ocid, self.identity, self.make_domain_client = (
            tenancy_ocid,
            identity,
            make_domain_client,
        )
        self.preserved = frozenset(preserved)
        if len(self.preserved) != 2:
            raise ValueError("OCI_TERMINATION_PROTECTED_USERS_CHANGED")
        self.guard, self.transport_guard = guard, transport_guard
        self.clients = {}

    # Enumerate every visible child compartment to include secondary identity domains.
    def domains(self):
        child = self.tenancy_ocid
        compartments = native_pages(
            self.identity.list_compartments,
            self.guard,
            child,
            compartment_id_in_subtree=True,
            access_level="ANY",
        )
        active = {
            item.id: item.compartment_id
            for item in compartments
            if item.lifecycle_state == "ACTIVE"
        }
        if (
            len({item.id for item in compartments}) != len(compartments)
            or child in active
            or any(item.lifecycle_state not in {"ACTIVE", "DELETED"} for item in compartments)
        ):
            raise ValueError("OCI_TERMINATION_DOMAIN_INVENTORY_INCOMPLETE")
        for compartment in active:
            seen, parent = set(), compartment
            while parent != child:
                if parent in seen or parent not in active:
                    raise ValueError("OCI_TERMINATION_DOMAIN_INVENTORY_INCOMPLETE")
                seen.add(parent)
                parent = active[parent]
        domains = {}
        for compartment in (child, *sorted(active)):
            for domain in native_pages(self.identity.list_domains, self.guard, compartment):
                if domain.compartment_id != compartment or domain.id in domains:
                    raise ValueError("OCI_TERMINATION_DOMAIN_SCOPE_CHANGED")
                domains[domain.id] = domain
        return domains

    # Route each request only to the service endpoint returned by the authenticated child API.
    def client(self, domain):
        endpoint = urlsplit(domain.url)
        if (
            domain.lifecycle_state != "ACTIVE"
            or endpoint.scheme != "https"
            or endpoint.username is not None
            or endpoint.password is not None
            or endpoint.port not in {None, 443}
            or endpoint.path not in {"", "/"}
            or endpoint.query
            or endpoint.fragment
            or not re.fullmatch(
                r"idcs-[a-f0-9]{32}\.identity\.oraclecloud\.com", endpoint.hostname or ""
            )
        ):
            raise ValueError("OCI_TERMINATION_DOMAIN_SCOPE_CHANGED")
        previous = self.clients.get(domain.id)
        if previous is not None:
            if previous[0] != domain.url:
                raise ValueError("OCI_TERMINATION_DOMAIN_SCOPE_CHANGED")
            return previous[1]
        client = self.make_domain_client(domain.url)
        self.clients[domain.id] = domain.url, client
        return client

    # Enabled upstream sign-in can recreate accounts. Hold the purge without editing external IdPs.
    def require_local_signin(self, client):
        native = scim_pages(
            client.list_identity_providers, self.guard, "id,enabled,type", filter="enabled eq true"
        )
        if any(provider.type != "LOCAL" for provider in native):
            raise ValueError("OCI_TERMINATION_FEDERATION_ACTIVE")

        # The SDK's social GET cannot limit attributes. SCIM search is read-only and excludes
        # consumer secrets from the response even if an enabled provider exists.
        def social(*, attributes, retry_strategy, **query):
            return client.search_social_identity_providers(
                social_identity_provider_search_request=(
                    oci.identity_domains.models.SocialIdentityProviderSearchRequest(
                        schemas=["urn:ietf:params:scim:api:messages:2.0:SearchRequest"],
                        attributes=attributes.split(","),
                        **query,
                    )
                ),
                retry_strategy=retry_strategy,
            )

        if scim_pages(social, self.guard, "id,enabled", filter="enabled eq true"):
            raise ValueError("OCI_TERMINATION_FEDERATION_ACTIVE")

    # Collect SCIM accounts with their native OCIDs before mutation or final readback.
    def inventory(self):
        domains = self.domains()
        current = {}
        native_ids = set()
        kept = set()
        for domain_id, domain in domains.items():
            client = self.client(domain)
            self.require_local_signin(client)
            for user in scim_pages(client.list_users, self.guard, USER_ATTRIBUTES):
                if user.tenancy_ocid != self.tenancy_ocid or user.domain_ocid != domain_id:
                    raise ValueError("OCI_TERMINATION_USER_SCOPE_CHANGED")
                item = TerminationUser(
                    tenancy_ocid=user.tenancy_ocid,
                    domain_ocid=domain_id,
                    scim_id=user.id,
                    user_ocid=user.ocid,
                    etag=user.meta.version if user.meta else None,
                )
                if item.key in current or item.user_ocid in native_ids:
                    raise ValueError("OCI_TERMINATION_USER_SCOPE_CHANGED")
                native_ids.add(item.user_ocid)
                identity = item.domain_ocid, item.scim_id, item.user_ocid
                if identity in self.preserved:
                    if not user.active or user.delete_in_progress:
                        raise ValueError("OCI_TERMINATION_PROTECTED_USERS_CHANGED")
                    kept.add(identity)
                elif any(
                    item.scim_id == scim or item.user_ocid == native
                    for _, scim, native in self.preserved
                ):
                    raise ValueError("OCI_TERMINATION_PROTECTED_USERS_CHANGED")
                current[item.key] = item
        if kept != self.preserved:
            raise ValueError("OCI_TERMINATION_PROTECTED_USERS_CHANGED")
        return {
            key: item
            for key, item in current.items()
            if (item.domain_ocid, item.scim_id, item.user_ocid) not in kept
        }

    # Compare the exact current revision before the one fenced, accepted-tenancy force delete.
    def delete(self, item, fence):
        if (
            item.tenancy_ocid != self.tenancy_ocid
            or item.domain_ocid not in self.clients
            or any(
                item.scim_id == scim or item.user_ocid == native
                for _, scim, native in self.preserved
            )
            or item.etag.strip() == "*"
            or "\r" in item.etag
            or "\n" in item.etag
        ):
            raise ValueError("OCI_TERMINATION_USER_SCOPE_CHANGED")
        client = self.clients[item.domain_ocid][1]
        self.transport_guard(client)

        # OCI applies If-Match to cascade members as well as the user. Pin the user in a
        # fresh, scoped SCIM read; the cascade request itself cannot include that header.
        # Force-delete has no conditional header; compare the exact user again after a 429.
        def check_revision():
            response = retry_refresh_read(
                lambda: client.get_user(
                    item.scim_id,
                    attributes=USER_ATTRIBUTES,
                    retry_strategy=oci.retry.NoneRetryStrategy(),
                ),
                self.guard,
            )
            user = response.data
            if (
                response.status != 200
                or user.id != item.scim_id
                or user.ocid != item.user_ocid
                or user.tenancy_ocid != item.tenancy_ocid
                or user.domain_ocid != item.domain_ocid
                or user.delete_in_progress
                or user.meta is None
                or user.meta.version != item.etag
            ):
                raise ValueError("OCI_TERMINATION_USER_REVISION_CHANGED")
            self.guard()

        check_revision()
        fence()
        try:
            # Whole-tenancy consent covers the user's child-side references after OCI accepts.
            with write_retry_authority(check_revision):
                response = client.delete_user(
                    item.scim_id,
                    force_delete=True,
                    retry_strategy=oci.retry.NoneRetryStrategy(),
                )
            if response.status not in {202, 204} or response.data is not None:
                raise ValueError("OCI_TERMINATION_USER_DELETE_UNVERIFIED")
        except Exception as error:
            # The fence remains even for permanent failures. Only temporary errors can poll.
            if signing_propagation_failure(error):
                raise SigningPropagationPending() from None
            raise TerminationUserDeleteUnverified(error) from None
