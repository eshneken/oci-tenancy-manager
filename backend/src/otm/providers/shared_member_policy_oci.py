"""Reconcile child-root policies containing exact scoped grants for managed members."""

from collections import defaultdict
from uuid import uuid5

import oci
from pydantic import TypeAdapter

from otm.providers.oci_write_transport import require_write_transport
from otm.providers.read_backoff_oci import retry_refresh_read
from otm.providers.required_user_contracts import UserOcid
from otm.secrets.contracts import CompartmentOcid

NAME = "otm-shared-member-access"
DESCRIPTION = "Workload access for shared tenancy members."
MEMBER_DESCRIPTION = "Resource management access for one shared tenancy member."
# OCI requires at least one statement on update. This expired condition grants no access.
VACANT_STATEMENTS = (
    "Allow any-user to inspect compartments in tenancy "
    "where request.utc-timestamp before '2020-04-01T00:00:00Z'",
)
FAMILIES = ("instance-family", "virtual-network-family", "volume-family", "object-family")
_USER = TypeAdapter(UserOcid)
_COMPARTMENT = TypeAdapter(CompartmentOcid)


# Use the immutable association so display-name changes and duplicate names cannot retarget grants.
def member_policy_name(association_id):
    return "otm-shared-member-" + association_id.hex


# Bind a per-member policy to one exact human and an explicitly selected non-root compartment.
def member_statements(user, compartment):
    member = _USER.validate_python(user)
    scope = _COMPARTMENT.validate_python(compartment)
    return (
        f"Allow any-user to manage all-resources in compartment id {scope} "
        f"where request.user.id = '{member}'",
    )


# Keep exactly one statement for each member in the common policy object.
def consolidated_statements(grants):
    distinct = sorted(set(grants))
    if len(distinct) > 50:
        raise ValueError("OCI_SHARED_POLICY_LIMIT")
    return tuple(member_statements(user, compartment)[0] for user, compartment in distinct)


# Group members by compartment so shared access consumes only one set of statements per scope.
def workload_statements(grants):
    scopes = defaultdict(set)
    for user, compartment in grants:
        scopes[_COMPARTMENT.validate_python(compartment)].add(_USER.validate_python(user))
    if len(scopes) * len(FAMILIES) > 50:
        raise ValueError("OCI_SHARED_POLICY_LIMIT")
    statements = []
    for compartment, users in sorted(scopes.items()):
        identities = [f"request.user.id = '{user}'" for user in sorted(users)]
        condition = identities[0] if len(users) == 1 else "any {" + ", ".join(identities) + "}"
        statements.extend(
            f"Allow any-user to manage {family} in compartment id {compartment} where {condition}"
            for family in FAMILIES
        )
    return tuple(statements)


# Check the immutable binding independently of the policy content expected before or after a write.
def _read_policy(identity, child, identifier, *, name=NAME, description=DESCRIPTION):
    response = identity.get_policy(identifier, retry_strategy=oci.retry.NoneRetryStrategy())
    policy = response.data
    if (
        policy.id != identifier
        or policy.compartment_id != child
        or policy.name != name
        or policy.description != description
    ):
        raise ValueError("OCI_SHARED_POLICY_BINDING_CHANGED")
    if policy.lifecycle_state == "CREATING":
        raise ValueError("OCI_SHARED_POLICY_PENDING")
    if policy.lifecycle_state != "ACTIVE":
        raise ValueError("OCI_SHARED_POLICY_BINDING_CHANGED")
    return tuple(policy.statements), response.headers.get("etag")


# Require the most recent verified body and an OCI ETag before replacing any shared grants.
def preflight_policy(identity, child, identifier, expected, guard):
    if identifier is None:
        if expected:
            raise ValueError("OCI_SHARED_POLICY_BINDING_CHANGED")
        return None
    statements, etag = retry_refresh_read(lambda: _read_policy(identity, child, identifier), guard)
    if set(statements) != set(expected) or len(statements) != len(expected) or not etag:
        raise ValueError("OCI_SHARED_POLICY_CONTENT_CHANGED")
    return etag


# A stale verified predecessor may propagate; unknown statements stop reconciliation immediately.
def verify_policy(
    identity,
    child,
    identifier,
    expected,
    previous,
    guard,
    *,
    name=NAME,
    description=DESCRIPTION,
    acknowledged_create=False,
):
    # Retry only this GET and never an accepted CreatePolicy or UpdatePolicy.
    def verify():
        statements, _ = _read_policy(
            identity, child, identifier, name=name, description=description
        )
        if len(statements) == len(expected) and set(statements) == set(expected):
            return
        if (
            not acknowledged_create
            and len(statements) == len(previous)
            and set(statements) == set(previous)
        ):
            raise ValueError("OCI_SHARED_POLICY_PENDING")
        raise ValueError("OCI_SHARED_POLICY_CONTENT_CHANGED")

    retry_refresh_read(verify, guard, acknowledged_create=acknowledged_create)


# Only one API write may follow the durable fence; the caller holds and reconciles uncertainty.
def write_policy(
    identity,
    child,
    operation_id,
    identifier,
    statements,
    etag,
    fence,
    capture,
    *,
    name=NAME,
    description=DESCRIPTION,
):
    if identifier is None and not statements:
        raise ValueError("OCI_SHARED_POLICY_EMPTY_CREATE")
    if identifier is not None and not etag:
        raise ValueError("OCI_SHARED_POLICY_ETAG_REQUIRED")
    require_write_transport(identity)
    fence()
    if identifier is None:
        response = identity.create_policy(
            oci.identity.models.CreatePolicyDetails(
                compartment_id=child,
                name=name,
                description=description,
                statements=list(statements),
            ),
            opc_retry_token=str(uuid5(operation_id, name)),
            retry_strategy=oci.retry.NoneRetryStrategy(),
        )
    else:
        response = identity.update_policy(
            identifier,
            oci.identity.models.UpdatePolicyDetails(statements=list(statements)),
            if_match=etag,
            retry_strategy=oci.retry.NoneRetryStrategy(),
        )
    actual = response.data.id
    if (
        not isinstance(actual, str)
        or not actual.startswith("ocid1.policy.")
        or identifier is not None
        and identifier != actual
    ):
        raise ValueError("OCI_SHARED_POLICY_ACK_UNVERIFIED")
    capture(actual)
    return actual
