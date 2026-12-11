"""
Read-only proof of child bootstrap signer, domain and exact manually supplied human identities.
"""

import hashlib
import hmac
import json
from typing import Annotated

import oci
from pydantic import Field, TypeAdapter, model_validator

from otm.contracts import Contract, Text
from otm.providers.creation_contracts import ChildBinding, ImportedChildBinding
from otm.providers.import_parent_oci import observe_import_parent
from otm.providers.inspection_contracts import InspectionTarget
from otm.providers.onboarding_access_oci import (
    ChildAccessWriter,
    ChildAdministratorTargets,
    canonical_public,
    public_fingerprint,
)
from otm.providers.onboarding_identity_oci import (
    ChildIdentityScope,
    configured_child_identity_writer,
)
from otm.providers.read_backoff_oci import retry_refresh_read
from otm.providers.required_user_contracts import UserOcid

Guid = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]


# The human provides exact child-local account OCIDs, never URLs, passwords, keys or parent
# credentials.
class ChildBootstrapHandoff(Contract):
    tenancy_ocid: str = Field(pattern=r"^ocid1\.tenancy\.oc1\.[a-z0-9-]*\.[a-z0-9]+$")
    bootstrap_user_ocid: UserOcid
    activation_user_ocid: UserOcid | None = None

    # Cleanup candidates must be distinct before any child credential is even constructed.
    @model_validator(mode="after")
    def distinct(self):
        if self.bootstrap_user_ocid == self.activation_user_ocid:
            raise ValueError("DISTINCT_TEMPORARY_USERS_REQUIRED")
        return self


# This typed proof records read-back identity, actual home region and exact built-in access targets.
class ChildBootstrapProof(Contract):
    child: ChildBinding
    scope: ChildIdentityScope
    home_region: Text
    bootstrap_user_ocid: UserOcid
    bootstrap_scim_id: Guid
    activation_user_ocid: UserOcid | None = None
    activation_scim_id: Guid | None = None
    public_key: Annotated[str, Field(max_length=4096)]
    administrator_targets: ChildAdministratorTargets

    # Enforce child/domain/region coherence, distinct accounts and canonical PEM; the inspector
    # separately compares each account and public key against independently read provider evidence.
    @model_validator(mode="after")
    def exact_scope(self):
        if (
            self.child.tenancy_ocid != self.scope.tenancy_ocid
            or self.child.parent_tenancy_ocid != self.scope.parent_tenancy_ocid
            or self.home_region != self.child.requested_home_region
            or self.administrator_targets.scope != self.scope
            or (self.activation_user_ocid is None) != isinstance(self.child, ImportedChildBinding)
            or (self.activation_scim_id is None) != isinstance(self.child, ImportedChildBinding)
            or self.bootstrap_user_ocid == self.activation_user_ocid
            or self.bootstrap_scim_id == self.activation_scim_id
        ):
            raise ValueError("CHILD_BOOTSTRAP_SCOPE_CHANGED")
        canonical_public(self.public_key)
        return self


# Read-only failures never select a parent/recovery signer or establish a cleanup target by email.
class ChildBootstrapBlocked(RuntimeError):
    pass


# List only the explicitly selected child's own domain or subscription resources, without SDK
# retries.
def complete_native(call, *args, read_guard=None, **kwargs):
    values, pages, page = [], set(), None
    for _ in range(32):
        # Import retries only the failed page, retaining earlier independent observations.
        def read(page=page):
            return call(
                *args,
                **kwargs,
                **({"page": page} if page else {}),
                retry_strategy=oci.retry.NoneRetryStrategy(),
            )

        response = retry_refresh_read(read, read_guard) if read_guard is not None else read()
        data = response.data if isinstance(response.data, list) else response.data.items
        if not isinstance(data, list):
            raise ValueError("CHILD_INVENTORY_INCOMPLETE")
        values.extend(data)
        page = response.headers.get("opc-next-page")
        if not page:
            return values
        if page in pages or len(values) > 2048:
            break
        pages.add(page)
    raise ValueError("CHILD_INVENTORY_INCOMPLETE")


# Resolve a single exact SCIM/native pair; a supplied account name is never an identity binding.
def exact_directory_user(users, identifier, *, read_guard=None):
    # Keep native and domain lookups independently retriable for imports.
    def read_user():
        return users.identity.get_user(
            identifier, retry_strategy=oci.retry.NoneRetryStrategy()
        ).data

    native = retry_refresh_read(read_user, read_guard) if read_guard is not None else read_user()
    if (
        native.id != identifier
        or native.compartment_id != users.scope.tenancy_ocid
        or native.lifecycle_state != "ACTIVE"
    ):
        raise ValueError("CHILD_USER_SCOPE_CHANGED")

    # The closed SCIM filter identifies the same verified native OCID.
    def read_scim():
        return users.client.list_users(
            filter="ocid eq " + json.dumps(identifier),
            count=2,
            attributes="id,ocid,tenancyOcid,domainOcid,userName,active,deleteInProgress",
            retry_strategy=oci.retry.NoneRetryStrategy(),
        ).data

    response = retry_refresh_read(read_scim, read_guard) if read_guard is not None else read_scim()
    if (
        type(response.total_results) is int
        and response.total_results == 0
        and not response.resources
    ):
        raise ValueError("CHILD_USER_NOT_VISIBLE")
    if (
        type(response.total_results) is not int
        or response.total_results != 1
        or len(response.resources or []) != 1
    ):
        raise ValueError("CHILD_USER_NOT_UNIQUE")
    user = response.resources[0]
    if (
        native.id != identifier
        or native.compartment_id != users.scope.tenancy_ocid
        or native.lifecycle_state != "ACTIVE"
        or user.ocid != identifier
        or user.tenancy_ocid != users.scope.tenancy_ocid
        or user.domain_ocid != users.scope.domain_ocid
        or user.active is not True
        or user.delete_in_progress not in (None, False)
    ):
        raise ValueError("CHILD_USER_SCOPE_CHANGED")
    return user


# Prove the selected bootstrap account has both exact built-in assignments using GETs only.
# Read capability alone cannot establish membership or the exact effective domain-admin role.
def verify_bootstrap_assignments(users, bootstrap, targets, *, read_guard=None):
    memberships = complete_native(
        users.identity.list_user_group_memberships,
        users.scope.tenancy_ocid,
        user_id=bootstrap.ocid,
        group_id=targets.group_ocid,
        read_guard=read_guard,
    )
    if not memberships:
        raise ValueError("CHILD_BOOTSTRAP_MEMBERSHIP_REQUIRED")
    if len(memberships) != 1 or (
        memberships[0].user_id != bootstrap.ocid
        or memberships[0].group_id != targets.group_ocid
        or memberships[0].compartment_id != users.scope.tenancy_ocid
        or memberships[0].lifecycle_state != "ACTIVE"
    ):
        raise ValueError("CHILD_BOOTSTRAP_MEMBERSHIP_CHANGED")
    # OCI exposes effective administrator roles on the exact user's extension even when
    # Grants filtering returns no rows. Require that exact role, app and user/domain binding.
    from otm.providers.onboarding_identity_oci import USER_EXTENSION

    # Read the effective role directly, including group-inherited administration.
    def read_role():
        return users.client.get_user(
            bootstrap.id,
            attributes="id,ocid,domainOcid,tenancyOcid," + USER_EXTENSION,
            retry_strategy=oci.retry.NoneRetryStrategy(),
        ).data

    selected = retry_refresh_read(read_role, read_guard) if read_guard is not None else read_role()
    extension = selected.urn_ietf_params_scim_schemas_oracle_idcs_extension_user_user
    roles = extension.app_roles if extension is not None else None
    matches = [r for r in (roles or []) if r.value == targets.role_id]
    if (
        selected.id != bootstrap.id
        or selected.ocid != bootstrap.ocid
        or selected.domain_ocid != users.scope.domain_ocid
        or selected.tenancy_ocid != users.scope.tenancy_ocid
    ):
        raise ValueError("CHILD_BOOTSTRAP_DOMAIN_ROLE_CHANGED")
    if not matches:
        raise ValueError("CHILD_BOOTSTRAP_DOMAIN_ROLE_REQUIRED")
    if len(matches) != 1 or matches[0].admin_role is not True or matches[0].app_id != "IDCSAppId":
        raise ValueError("CHILD_BOOTSTRAP_DOMAIN_ROLE_CHANGED")


# Build a child signer only from the retained exact bootstrap secret version; no
# filesystem/profile fallback.
def inspect_child_bootstrap(
    child, handoff, prepared, vault, mail_policy, discovery, *, read_guard=None
):
    try:
        child = TypeAdapter(ChildBinding).validate_python(child)
        handoff = ChildBootstrapHandoff.model_validate(handoff)
        if child.tenancy_ocid != handoff.tenancy_ocid or (
            handoff.activation_user_ocid is None
        ) != isinstance(child, ImportedChildBinding):
            raise ValueError("CHILD_HANDOFF_CHANGED")
        if isinstance(child, ImportedChildBinding):
            if read_guard is None or discovery.parent != child.parent_tenancy_ocid:
                raise ValueError("CHILD_PARENT_CHANGED")
            observed = observe_import_parent(
                discovery.organizations,
                InspectionTarget(
                    organization_id=child.organization_id,
                    parent_tenancy_ocid=child.parent_tenancy_ocid,
                    tenancy_ocid=child.tenancy_ocid,
                ),
                read_guard,
                discovery.clock,
            )
            parent_verified = observed.observed_name == child.observed_name
        else:
            current = discovery.discover()
            matches = [x for x in current.tenancies if x.tenancy_ocid == child.tenancy_ocid]
            parent_verified = (
                current.parent_tenancy_ocid == child.parent_tenancy_ocid
                and current.organization_id == child.organization_id
                and len(matches) == 1
                and matches[0].lifecycle_state == "ACTIVE"
                and matches[0].name == child.observed_name
            )
        if (
            not parent_verified
            or prepared.reference is None
            or prepared.safe_code != "OCI_BOOTSTRAP_VERIFIED"
            or prepared.preparation.operation_id != child.request_key
        ):
            raise ValueError("CHILD_PARENT_CHANGED")

        # Keep exactly one retry owner for each request in imported handoff verification.
        def read(check):
            return retry_refresh_read(check, read_guard) if read_guard is not None else check()

        public = canonical_public(prepared.preparation.public_key.public_pem)
        fingerprint = public_fingerprint(public)
        private = (
            vault.material(prepared.reference, read_guard=read_guard)
            if read_guard is not None
            else vault.material(prepared.reference)
        )
        if not hmac.compare_digest(
            hashlib.sha256(private.get_secret_value().encode()).hexdigest(),
            prepared.preparation.material_digest,
        ):
            raise ValueError("CHILD_BOOTSTRAP_MATERIAL_CHANGED")
        config = dict(
            tenancy=child.tenancy_ocid,
            user=handoff.bootstrap_user_ocid,
            region=child.requested_home_region,
            fingerprint=fingerprint,
            key_content=private.get_secret_value(),
        )
        signer = oci.signer.Signer(
            child.tenancy_ocid,
            handoff.bootstrap_user_ocid,
            fingerprint,
            None,
            private_key_content=private.get_secret_value(),
        )
        options = dict(
            signer=signer,
            timeout=(5, 10),
            retry_strategy=oci.retry.NoneRetryStrategy(),
            log_requests=False,
            circuit_breaker_strategy=oci.circuit_breaker.NoCircuitBreakerStrategy(),
        )
        identity = oci.identity.IdentityClient(config, **options)
        tenancy = read(
            lambda: (
                identity.get_tenancy(
                    child.tenancy_ocid, retry_strategy=oci.retry.NoneRetryStrategy()
                ).data
            )
        )
        regions = complete_native(
            identity.list_region_subscriptions, child.tenancy_ocid, read_guard=read_guard
        )
        homes = [r for r in regions if r.is_home_region is True and r.status == "READY"]
        domains = complete_native(identity.list_domains, child.tenancy_ocid, read_guard=read_guard)
        defaults = [
            d
            for d in domains
            if d.display_name == "Default"
            and d.lifecycle_state == "ACTIVE"
            and d.compartment_id == child.tenancy_ocid
        ]
        if tenancy.id != child.tenancy_ocid or tenancy.name != child.observed_name:
            raise ValueError("CHILD_HOME_OR_DOMAIN_CHANGED")
        pending_homes = [r for r in regions if r.is_home_region is True]
        if (
            not homes
            and len(pending_homes) == 1
            and pending_homes[0].region_name == child.requested_home_region
            and pending_homes[0].region_key == tenancy.home_region_key
            and pending_homes[0].status == "IN_PROGRESS"
        ):
            raise ValueError("CHILD_HOME_NOT_READY")
        if not defaults and not any(d.display_name == "Default" for d in domains):
            raise ValueError("CHILD_DEFAULT_DOMAIN_NOT_READY")
        if (
            tenancy.id != child.tenancy_ocid
            or tenancy.name != child.observed_name
            or len(homes) != 1
            or homes[0].region_name != child.requested_home_region
            or tenancy.home_region_key != homes[0].region_key
            or len(defaults) != 1
        ):
            raise ValueError("CHILD_HOME_OR_DOMAIN_CHANGED")
        scope = ChildIdentityScope(
            parent_tenancy_ocid=child.parent_tenancy_ocid,
            tenancy_ocid=child.tenancy_ocid,
            domain_ocid=defaults[0].id,
        )
        users = configured_child_identity_writer(
            scope,
            signer,
            child.requested_home_region,
            mail_policy,
            client_config=config,
            **(
                {"read_guard": read_guard, "stable_scope": True, "bind_write_retry": False}
                if read_guard is not None
                else {}
            ),
        )
        bootstrap = exact_directory_user(users, handoff.bootstrap_user_ocid, read_guard=read_guard)
        activation = (
            exact_directory_user(users, handoff.activation_user_ocid)
            if handoff.activation_user_ocid is not None
            else None
        )
        if bootstrap.user_name != "otm-bootstrap-" + child.request_key.hex[:12]:
            raise ValueError("CHILD_BOOTSTRAP_ACCOUNT_CHANGED")
        access = (
            ChildAccessWriter(users, read_guard=read_guard)
            if read_guard is not None
            else ChildAccessWriter(users)
        )
        keys = [
            k for k in access._keys(handoff.bootstrap_user_ocid) if k.fingerprint == fingerprint
        ]
        if not keys:
            raise ValueError("CHILD_PUBLIC_KEY_NOT_VISIBLE")
        if (
            len(keys) != 1
            or keys[0].user_id != handoff.bootstrap_user_ocid
            or keys[0].lifecycle_state != "ACTIVE"
            or canonical_public(keys[0].key_value) != public
        ):
            raise ValueError("CHILD_BOOTSTRAP_KEY_CHANGED")
        targets = access.discover()
        if read_guard is None:
            verify_bootstrap_assignments(users, bootstrap, targets)
        else:
            verify_bootstrap_assignments(users, bootstrap, targets, read_guard=read_guard)
        proof = ChildBootstrapProof(
            child=child,
            scope=scope,
            home_region=homes[0].region_name,
            bootstrap_user_ocid=handoff.bootstrap_user_ocid,
            bootstrap_scim_id=bootstrap.id,
            activation_user_ocid=handoff.activation_user_ocid,
            activation_scim_id=activation.id if activation else None,
            public_key=public,
            administrator_targets=targets,
        )
        return proof, users
    except Exception:
        raise ChildBootstrapBlocked("CHILD_BOOTSTRAP_UNVERIFIED") from None
