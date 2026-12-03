"""
Read-only proof of child bootstrap signer, domain and exact manually supplied human identities.
"""

import hashlib
import hmac
import json
from typing import Annotated

import oci
from pydantic import Field, model_validator

from otm.contracts import Contract, Text
from otm.providers.creation_contracts import CreatedChildBinding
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
from otm.providers.required_user_contracts import UserOcid

Guid = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]


# The human provides exact child-local account OCIDs, never URLs, passwords, keys or parent
# credentials.
class ChildBootstrapHandoff(Contract):
    tenancy_ocid: str = Field(pattern=r"^ocid1\.tenancy\.oc1\.[a-z0-9-]*\.[a-z0-9]+$")
    bootstrap_user_ocid: UserOcid
    activation_user_ocid: UserOcid

    # Cleanup candidates must be distinct before any child credential is even constructed.
    @model_validator(mode="after")
    def distinct(self):
        if self.bootstrap_user_ocid == self.activation_user_ocid:
            raise ValueError("DISTINCT_TEMPORARY_USERS_REQUIRED")
        return self


# This typed proof records read-back identity, actual home region and exact built-in access targets.
class ChildBootstrapProof(Contract):
    child: CreatedChildBinding
    scope: ChildIdentityScope
    home_region: Text
    bootstrap_user_ocid: UserOcid
    bootstrap_scim_id: Guid
    activation_user_ocid: UserOcid
    activation_scim_id: Guid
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
def complete_native(call, *args, **kwargs):
    values, pages, page = [], set(), None
    for _ in range(32):
        response = call(
            *args,
            **kwargs,
            **({"page": page} if page else {}),
            retry_strategy=oci.retry.NoneRetryStrategy(),
        )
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
def exact_directory_user(users, identifier):
    native = users.identity.get_user(identifier, retry_strategy=oci.retry.NoneRetryStrategy()).data
    if (
        native.id != identifier
        or native.compartment_id != users.scope.tenancy_ocid
        or native.lifecycle_state != "ACTIVE"
    ):
        raise ValueError("CHILD_USER_SCOPE_CHANGED")
    response = users.client.list_users(
        filter="ocid eq " + json.dumps(identifier),
        count=2,
        attributes="id,ocid,tenancyOcid,domainOcid,userName,active,deleteInProgress",
        retry_strategy=oci.retry.NoneRetryStrategy(),
    ).data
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
def verify_bootstrap_assignments(users, bootstrap, targets):
    memberships = complete_native(
        users.identity.list_user_group_memberships,
        users.scope.tenancy_ocid,
        user_id=bootstrap.ocid,
        group_id=targets.group_ocid,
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

    selected = users.client.get_user(
        bootstrap.id,
        attributes="id,ocid,domainOcid,tenancyOcid," + USER_EXTENSION,
        retry_strategy=oci.retry.NoneRetryStrategy(),
    ).data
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
def inspect_child_bootstrap(child, handoff, prepared, vault, mail_policy, discovery):
    try:
        child = CreatedChildBinding.model_validate(child)
        handoff = ChildBootstrapHandoff.model_validate(handoff)
        if child.tenancy_ocid != handoff.tenancy_ocid:
            raise ValueError("CHILD_HANDOFF_CHANGED")
        current = discovery.discover()
        matches = [x for x in current.tenancies if x.tenancy_ocid == child.tenancy_ocid]
        if (
            current.parent_tenancy_ocid != child.parent_tenancy_ocid
            or current.organization_id != child.organization_id
            or len(matches) != 1
            or matches[0].lifecycle_state != "ACTIVE"
            or matches[0].name != child.observed_name
            or prepared.reference is None
            or prepared.safe_code != "OCI_BOOTSTRAP_VERIFIED"
            or prepared.preparation.operation_id != child.request_key
        ):
            raise ValueError("CHILD_PARENT_CHANGED")
        public = canonical_public(prepared.preparation.public_key.public_pem)
        fingerprint = public_fingerprint(public)
        private = vault.material(prepared.reference)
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
        tenancy = identity.get_tenancy(
            child.tenancy_ocid, retry_strategy=oci.retry.NoneRetryStrategy()
        ).data
        regions = complete_native(identity.list_region_subscriptions, child.tenancy_ocid)
        homes = [r for r in regions if r.is_home_region is True and r.status == "READY"]
        domains = complete_native(identity.list_domains, child.tenancy_ocid)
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
            scope, signer, child.requested_home_region, mail_policy, client_config=config
        )
        bootstrap = exact_directory_user(users, handoff.bootstrap_user_ocid)
        activation = exact_directory_user(users, handoff.activation_user_ocid)
        if bootstrap.user_name != "otm-bootstrap-" + child.request_key.hex[:12]:
            raise ValueError("CHILD_BOOTSTRAP_ACCOUNT_CHANGED")
        access = ChildAccessWriter(users)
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
        verify_bootstrap_assignments(users, bootstrap, targets)
        proof = ChildBootstrapProof(
            child=child,
            scope=scope,
            home_region=homes[0].region_name,
            bootstrap_user_ocid=handoff.bootstrap_user_ocid,
            bootstrap_scim_id=bootstrap.id,
            activation_user_ocid=handoff.activation_user_ocid,
            activation_scim_id=activation.id,
            public_key=public,
            administrator_targets=targets,
        )
        return proof, users
    except Exception:
        raise ChildBootstrapBlocked("CHILD_BOOTSTRAP_UNVERIFIED") from None
