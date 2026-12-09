"""Retain the stable perimeter and retire the detached Atlas-owned Console graph."""

import json

from otm.operations.contracts import canonical_hash
from otm.providers.onboarding_console_oci import (
    ENDPOINTS,
    SCHEMAS,
    ChildConsoleObject,
    ChildConsoleObjectNotFound,
)
from otm.providers.read_backoff_oci import retry_refresh_read

LEGACY_RETIREMENT_KEYS = ("allow", "allow_conditions", "network", "perimeter")
RETIREMENT_KEYS = (
    "allow",
    "deny",
    "allow_conditions",
    "deny_conditions",
    "network",
    "subject",
    "group",
    "perimeter",
)


# SCIM cannot distinguish an unauthorized exact GET from absence. Require an authorized,
# complete filtered inventory before treating a name or immutable ID as free.
def absent(reader, endpoint, attribute, expected, *, pending=False):
    # Only previously selected constants and exact scoped identifiers reach this filter.
    def read():
        response = reader.client.base_client.call_api(
            "/admin/v1/" + endpoint,
            "GET",
            query_params={
                "filter": attribute + " eq " + json.dumps(expected),
                "attributes": "id,domainOcid,tenancyOcid",
                "startIndex": 1,
                "count": 2,
            },
            response_type="object",
        )
        data = response.data
        if not isinstance(data, dict):
            raise ValueError("OCI_RECOVERY_CONSOLE_INVENTORY_UNVERIFIED")
        resources = data.get("Resources", [])
        count = data.get("totalResults")
        if (
            response.status != 200
            or not isinstance(resources, list)
            or type(count) is not int
            or count != len(resources)
            or data.get("startIndex") not in (None, 1)
            or any(
                not isinstance(item, dict)
                or item.get("domainOcid") != reader.scope.domain_ocid
                or item.get("tenancyOcid") != reader.scope.tenancy_ocid
                or (attribute == "id" and item.get("id") != expected)
                for item in resources
            )
        ):
            raise ValueError("OCI_RECOVERY_CONSOLE_INVENTORY_UNVERIFIED")
        if resources and pending:
            raise ValueError("OCI_RECOVERY_CONSOLE_RETIREMENT_PENDING")
        return not resources

    return retry_refresh_read(read, reader.read_guard)


# Verify the immutable scoped resource ID and OCID before a PATCH or DELETE.
def exact_object(reader, receipt, *, verify=None):
    if receipt.scope != reader.scope:
        raise ValueError("OCI_RECOVERY_CONSOLE_CUSTODY_CHANGED")
    endpoint = ENDPOINTS[receipt.logical_key]
    try:
        live = reader._read(endpoint, receipt.resource_id, verify=verify, allow_missing=True)
    except ChildConsoleObjectNotFound:
        if not absent(reader, endpoint, "id", receipt.resource_id):
            raise ValueError("OCI_RECOVERY_CONSOLE_INVENTORY_UNVERIFIED") from None
        return None
    if live.get("ocid") != receipt.object_ocid:
        raise ValueError("OCI_RECOVERY_CONSOLE_CUSTODY_CHANGED")
    return live


# The stable name can reuse a recorded perimeter, never a same-name unowned object.
def select_perimeter(reader, prior, canonical):
    from otm.providers.recovery_network_oci import perimeter_networks

    live = exact_object(reader, canonical) if canonical is not None else None
    if live is None:
        if not absent(reader, "NetworkPerimeters", "name", reader.perimeter_name):
            raise ValueError("OCI_RECOVERY_PERIMETER_NAME_OCCUPIED")
        return None
    if live.get("name") != reader.perimeter_name:
        raise ValueError("OCI_RECOVERY_PERIMETER_NAME_CHANGED")
    # A detached historical perimeter can be reused during migration when no change is needed.
    # Changes to an active owned perimeter use the normal conditional repair authority.
    if prior.resource_id != canonical.resource_id and (
        live.get("ipAddresses") == [] or perimeter_networks(live) != reader.desired
    ):
        raise ValueError("OCI_RECOVERY_DETACHED_PERIMETER_DRIFT")
    return canonical


# Freeze the compare token after a scoped GET. A wildcard or missing token cannot reach egress.
def compare_token(reader, receipt, live):
    endpoint = ENDPOINTS[receipt.logical_key]
    revision = reader.http_versions[(endpoint, receipt.resource_id)] or live.get("meta", {}).get(
        "version"
    )
    if (
        not isinstance(revision, str)
        or not revision
        or revision == "*"
        or any(c.isspace() for c in revision)
    ):
        raise ValueError("OCI_RECOVERY_CONSOLE_COMPARE_TOKEN_REQUIRED")
    return revision


# Reuse the same immutable resource, submitting a conditional CIDR PATCH only when needed.
def retain_perimeter(reader, old, prior, step, *, was_active):
    from otm.providers.recovery_network_oci import perimeter_networks

    payload = reader.payload("perimeter", prior)
    receipt = ChildConsoleObject(
        scope=old.scope,
        logical_key="perimeter",
        resource_id=old.resource_id,
        object_ocid=old.object_ocid,
        payload_hash=canonical_hash(payload),
    )
    selected = {}

    # Establish the exact pre-write object and reuse that read for the compare token.
    def observe():
        live = exact_object(reader, old)
        if live is None or live.get("name") != reader.perimeter_name:
            raise ValueError("OCI_RECOVERY_PERIMETER_CUSTODY_CHANGED")
        if live.get("ipAddresses") != [] and perimeter_networks(live) == reader.desired:
            return reader.inspect(receipt, prior)
        if not was_active:
            raise ValueError("OCI_RECOVERY_DETACHED_PERIMETER_DRIFT")
        selected["token"] = compare_token(reader, old, live)
        return None

    # A sent PATCH is never reissued. Independent readback owns any eventual consistency retry.
    def patch(fence, capture):
        reader.users.transport_guard(reader.client)
        fence()
        response = reader.client.base_client.call_api(
            "/admin/v1/NetworkPerimeters/" + old.resource_id,
            "PATCH",
            header_params={"Content-Type": "application/scim+json", "If-Match": selected["token"]},
            body=json.dumps(
                {
                    "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
                    "Operations": [
                        {"op": "replace", "path": "ipAddresses", "value": payload["ipAddresses"]}
                    ],
                },
                separators=(",", ":"),
            ),
            response_type="object",
        )
        if response.status not in {200, 204}:
            raise ValueError("OCI_RECOVERY_PERIMETER_WRITE_UNVERIFIED")
        capture(receipt)

    # On acknowledged or uncertain delivery, check only the original perimeter.
    def verify(prior_receipt):
        if prior_receipt not in (None, receipt):
            raise ValueError("OCI_RECOVERY_PERIMETER_RECEIPT_CHANGED")

        # An older CIDR list on the same exact object can lag an acknowledged PATCH.
        def updated(value):
            if (
                value.get("id") != old.resource_id
                or value.get("ocid") != old.object_ocid
                or value.get("domainOcid") != old.scope.domain_ocid
                or value.get("tenancyOcid") != old.scope.tenancy_ocid
                or value.get("deleteInProgress") not in (None, False)
                or value.get("name") != reader.perimeter_name
            ):
                raise ValueError("OCI_RECOVERY_PERIMETER_CUSTODY_CHANGED")
            if value.get("ipAddresses") == [] or perimeter_networks(value) != reader.desired:
                raise ValueError("OCI_RECOVERY_PERIMETER_PENDING")

        reader.read_values.pop(("NetworkPerimeters", old.resource_id), None)
        reader._read("NetworkPerimeters", old.resource_id, verify=updated)
        return reader.inspect(receipt, prior)

    return step("console_perimeter", patch, verify, reconcile=True, observe=observe)


# Clean up the exact detached graph in dependent-first order using only non-force deletions.
def retire_console_graph(reader, old, fresh, applied, step):
    active_rule_ids = {rule.value for rule in applied.rules}
    active_objects = {(ENDPOINTS[key], item.resource_id) for key, item in fresh.items()}
    if any(
        key != "perimeter"
        and (
            (ENDPOINTS[key], item.resource_id) in active_objects
            or ENDPOINTS[key] == "Rules"
            and item.resource_id in active_rule_ids
        )
        for key, item in old.items()
    ):
        raise ValueError("OCI_RECOVERY_CONSOLE_STILL_ACTIVE")
    policy = reader._read("Policies", applied.policy_id)
    if policy.get("active") is not True or tuple(
        (item.get("value"), item.get("sequence")) for item in policy.get("rules", ())
    ) != tuple((rule.value, rule.sequence) for rule in applied.rules):
        raise ValueError("OCI_RECOVERY_CONSOLE_ACTIVE_POLICY_CHANGED")
    for key, receipt in old.items():
        if key == "perimeter" and receipt.resource_id == fresh[key].resource_id:
            continue
        group_absent = key == "group" and clear_retired_group(reader, receipt, step)
        temporary = None
        if key in {"allow_conditions", "deny_conditions"} and "subject" in old:
            group_absent, temporary = prepare_detached_conditions(reader, receipt, old, step)
        retire_console_object(reader, receipt, step, known_absent=group_absent)
        if key in {"allow_conditions", "deny_conditions"}:
            # OCI may cascade conditions when deleting a group. Do not trust a prior GET now.
            for condition in ("network", "subject"):
                if condition in old:
                    reader.read_values.pop(("Conditions", old[condition].resource_id), None)
        if temporary is not None:
            reader.read_values.pop(("Conditions", temporary.resource_id), None)
            retire_console_object(reader, temporary, step, phase="retired_temp_" + key)


# OCI can cascade a shared condition on rule deletion while leaving another group referencing it.
def prepare_detached_conditions(reader, receipt, old, step):
    endpoint = "ConditionGroups"
    owned = {old[key].resource_id: old[key] for key in ("network", "subject")}
    name = reader.resource_prefix + "cleanup-" + receipt.logical_key.replace("_", "-")
    payload = {
        "name": name,
        "schemas": [SCHEMAS["Conditions"]],
        "attributeName": "target.action",
        "operator": "eq",
        "attributeValue": json.dumps("otm-detached-cleanup"),
    }
    observed = {}

    # Verify the old group has no incoming references before changing its condition selection.
    def check_detached():
        if not absent(reader, "Rules", "conditionGroup.value", receipt.resource_id) or not absent(
            reader, endpoint, "conditions.value", receipt.resource_id
        ):
            raise ValueError("OCI_RECOVERY_CONDITION_GROUP_IN_USE")

    # Skip a temporary create when OCI already removed the group or its links are intact.
    def observe():
        live = exact_object(reader, receipt)
        observed["absent"] = live is None
        if live is None:
            return "not_needed"
        links = condition_links(live)
        if any(link["type"] != "Condition" or link["value"] not in owned for link in links):
            raise ValueError("OCI_RECOVERY_CONDITION_GROUP_CUSTODY_CHANGED")
        for link in links:
            reader.read_values.pop(("Conditions", link["value"]), None)
            if exact_object(reader, owned[link["value"]]) is None:
                check_detached()
                if not absent(reader, "Conditions", "name", name):
                    raise ValueError("OCI_RECOVERY_CONDITION_NAME_OCCUPIED")
                observed["detached"] = True
                return None
        return "not_needed"

    # The temporary condition is inert, generation-scoped, and never assigned to an active rule.
    def create(fence, capture):
        reader.users.transport_guard(reader.client)
        fence()
        response = reader.client.base_client.call_api(
            "/admin/v1/Conditions",
            "POST",
            header_params={"Content-Type": "application/scim+json"},
            body=json.dumps(payload),
            response_type="object",
        )
        if (
            response.status not in {200, 201}
            or response.data.get("domainOcid") != receipt.scope.domain_ocid
            or response.data.get("tenancyOcid") != receipt.scope.tenancy_ocid
        ):
            raise ValueError("OCI_RECOVERY_CONDITION_CREATE_UNVERIFIED")
        capture(
            ChildConsoleObject(
                scope=receipt.scope,
                logical_key="network",
                resource_id=response.data["id"],
                object_ocid=response.data["ocid"],
                payload_hash=canonical_hash(payload),
            )
        )

    # Retry delayed visibility of the accepted ID. A visible different recipe fails closed.
    def verify(accepted):
        live = reader._read("Conditions", accepted.resource_id, acknowledged_create=True)
        if (
            accepted.scope != receipt.scope
            or accepted.logical_key != "network"
            or live.get("ocid") != accepted.object_ocid
            or accepted.payload_hash != canonical_hash(payload)
            or any(live.get(key) != value for key, value in payload.items() if key != "schemas")
        ):
            raise ValueError("OCI_RECOVERY_CONDITION_CREATE_UNVERIFIED")
        return accepted

    temporary = step("cleanup_ref_" + receipt.logical_key, create, verify, observe=observe)
    if temporary == "not_needed":
        return observed.get("absent", False), None
    replace_detached_conditions(
        reader,
        receipt,
        temporary,
        step,
        check_detached=check_detached,
        already_detached=observed.get("detached", False),
        owned_ids=owned.keys(),
    )
    return False, temporary


# Repoint the exact detached group to its temporary condition, then normal deletion can cascade.
def replace_detached_conditions(
    reader, receipt, temporary, step, *, check_detached, already_detached, owned_ids
):
    endpoint = "ConditionGroups"
    replacement = [{"type": "Condition", "value": temporary.resource_id}]
    selected = {}

    # Recheck after interruption before issuing any new group PATCH.
    def observe():
        live = exact_object(reader, receipt)
        if live is None:
            return receipt.resource_id
        if not already_detached:
            check_detached()
        links = condition_links(live)
        if links == replacement:
            return receipt.resource_id
        if any(link["type"] != "Condition" or link["value"] not in owned_ids for link in links):
            raise ValueError("OCI_RECOVERY_CONDITION_GROUP_CUSTODY_CHANGED")
        if exact_object(reader, temporary) is None:
            raise ValueError("OCI_RECOVERY_CONDITION_CREATE_UNVERIFIED")
        selected["token"] = compare_token(reader, receipt, live)
        return None

    # CAS keeps a concurrent identity-domain edit from being overwritten by the replacement link.
    def patch(fence, capture):
        reader.users.transport_guard(reader.client)
        fence()
        response = reader.client.base_client.call_api(
            "/admin/v1/" + endpoint + "/" + receipt.resource_id,
            "PATCH",
            header_params={"Content-Type": "application/scim+json", "If-Match": selected["token"]},
            body=json.dumps(
                {
                    "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
                    "Operations": [{"op": "replace", "path": "conditions", "value": replacement}],
                }
            ),
            response_type="object",
        )
        if response.status not in {200, 204}:
            raise ValueError("OCI_RECOVERY_CONDITION_LINK_UNVERIFIED")
        capture(receipt.resource_id)

    # Verify the accepted exact link without replaying an uncertain mutation.
    def verify(accepted):
        if accepted not in (None, receipt.resource_id):
            raise ValueError("OCI_RECOVERY_CONDITION_LINK_UNVERIFIED")

        # OCI may still return old links briefly. An unrelated target or new link fails immediately.
        def check(live):
            if (
                live.get("id") != receipt.resource_id
                or live.get("ocid") != receipt.object_ocid
                or live.get("domainOcid") != receipt.scope.domain_ocid
                or live.get("tenancyOcid") != receipt.scope.tenancy_ocid
                or live.get("deleteInProgress") not in (None, False)
            ):
                raise ValueError("OCI_RECOVERY_CONDITION_GROUP_CUSTODY_CHANGED")
            links = condition_links(live)
            if links != replacement:
                if any(
                    link["type"] != "Condition" or link["value"] not in owned_ids for link in links
                ):
                    raise ValueError("OCI_RECOVERY_CONDITION_GROUP_CUSTODY_CHANGED")
                raise ValueError("OCI_RECOVERY_CONDITION_LINK_PENDING")

        reader.read_values.pop((endpoint, receipt.resource_id), None)
        exact_object(reader, receipt, verify=check)
        return receipt.resource_id

    step("cleanup_link_" + receipt.logical_key, patch, verify, reconcile=True, observe=observe)


# Ignore SCIM display metadata while requiring an explicit list of typed condition references.
def condition_links(live):
    links = live.get("conditions", [])
    if not isinstance(links, list) or any(
        not isinstance(link, dict) or not isinstance(link.get("value"), str) for link in links
    ):
        raise ValueError("OCI_RECOVERY_CONDITION_GROUP_CUSTODY_CHANGED")
    return [{"type": link.get("type"), "value": link.get("value")} for link in links]


# SCIM may omit an empty membership list. A malformed list cannot prove the group empty.
def has_group_members(live):
    members = live.get("members", [])
    if not isinstance(members, list):
        raise ValueError("OCI_RECOVERY_SELECTOR_MEMBERS_UNVERIFIED")
    return bool(members)


# The sealed group belongs exclusively to Atlas. Clear all membership on that exact detached ID.
def clear_retired_group(reader, receipt, step):
    selected = {}

    # Capture the old group's current version and bypass the PATCH if already empty or missing.
    def observe():
        live = exact_object(reader, receipt)
        selected["absent"] = live is None
        if live is None or not has_group_members(live):
            return receipt.resource_id
        selected["token"] = compare_token(reader, receipt, live)
        return None

    # The exact owned group is detached. If-Match binds the membership removal to this revision.
    def send(fence, capture):
        reader.users.transport_guard(reader.client)
        fence()
        result = reader.client.base_client.call_api(
            "/admin/v1/Groups/" + receipt.resource_id,
            "PATCH",
            header_params={"Content-Type": "application/scim+json", "If-Match": selected["token"]},
            body=json.dumps(
                {
                    "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
                    "Operations": [{"op": "remove", "path": "members"}],
                }
            ),
            response_type="object",
        )
        if result.status not in {200, 204}:
            raise ValueError("OCI_RECOVERY_SELECTOR_CLEAR_UNVERIFIED")
        capture(receipt.resource_id)

    # Reconcile using only that group. The pre-PATCH membership may still be visible.
    def verify(accepted):
        if accepted not in (None, receipt.resource_id):
            raise ValueError("OCI_RECOVERY_CONSOLE_RETIREMENT_CHANGED")

        # Identity changes fail immediately, before classifying a visible membership as pending.
        def empty(live):
            if (
                live.get("id") != receipt.resource_id
                or live.get("ocid") != receipt.object_ocid
                or live.get("domainOcid") != receipt.scope.domain_ocid
                or live.get("tenancyOcid") != receipt.scope.tenancy_ocid
                or live.get("deleteInProgress") not in (None, False)
            ):
                raise ValueError("OCI_RECOVERY_CONSOLE_CUSTODY_CHANGED")
            if has_group_members(live):
                raise ValueError("OCI_RECOVERY_SELECTOR_CLEAR_PENDING")

        reader.read_values.pop(("Groups", receipt.resource_id), None)
        selected["absent"] = exact_object(reader, receipt, verify=empty) is None
        return receipt.resource_id

    step("retired_group_member", send, verify, reconcile=True, observe=observe)
    # Reuse absence proved in this delivery. A retained step receipt is not a fresh inventory.
    return selected.get("absent", False)


# Each deleted object has a distinct send fence and complete positive absence proof.
def retire_console_object(reader, receipt, step, *, known_absent=False, phase=None):
    endpoint = ENDPOINTS[receipt.logical_key]
    selected = {}

    # Previously missing objects finish without sending a DELETE.
    def observe():
        if known_absent:
            return receipt.resource_id
        live = exact_object(reader, receipt)
        if live is None:
            return receipt.resource_id
        if receipt.logical_key == "group" and has_group_members(live):
            raise ValueError("OCI_RECOVERY_SELECTOR_STILL_HAS_MEMBERS")
        # OCI can return only SCIM meta.version and reject it on DELETE. Use a real HTTP ETag
        # when provided. Otherwise send the documented non-force request after the exact read.
        etag = reader.http_versions.get((endpoint, receipt.resource_id))
        if etag is not None:
            if (
                not isinstance(etag, str)
                or not etag
                or etag == "*"
                or any(c.isspace() for c in etag)
            ):
                raise ValueError("OCI_RECOVERY_CONSOLE_COMPARE_TOKEN_REQUIRED")
            selected["If-Match"] = etag
        return None

    # Send the documented non-force operation to the exact resource ID.
    def send(fence, capture):
        reader.users.transport_guard(reader.client)
        fence()
        response = reader.client.base_client.call_api(
            "/admin/v1/" + endpoint + "/" + receipt.resource_id,
            "DELETE",
            query_params={"forceDelete": False},
            header_params=selected,
        )
        if response.status not in {202, 204}:
            raise ValueError("OCI_RECOVERY_CONSOLE_RETIREMENT_UNVERIFIED")
        capture(receipt.resource_id)

    # Positive scoped inventory reconciles a lost response without repeating the mutation.
    def verify(accepted):
        if accepted not in (None, receipt.resource_id):
            raise ValueError("OCI_RECOVERY_CONSOLE_RETIREMENT_CHANGED")
        absent(reader, endpoint, "id", receipt.resource_id, pending=True)
        return receipt.resource_id

    step(phase or "retired_" + receipt.logical_key, send, verify, reconcile=True, observe=observe)
