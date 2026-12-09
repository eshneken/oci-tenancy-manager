"""Check fixed Console staging names and verify canonical labels after cutover."""

import json

from otm.operations.contracts import canonical_hash
from otm.providers.onboarding_console_oci import ENDPOINTS, KEYS, ChildConsoleObject
from otm.providers.read_backoff_oci import retry_refresh_read
from otm.providers.recovery_perimeter_oci import compare_token, exact_object

NAMED_KEYS = tuple(key for key in KEYS if key != "perimeter")


# Check each bounded namespace once. Only an exact receipted occupant can hold a desired name.
def check_console_names(reader, *reservations):
    queries = {}
    for key, field, name, occupant in reservations:
        queries.setdefault((ENDPOINTS[key], field), {})[name] = occupant

    # Positive scoped inventory catches both unique-name conflicts and duplicate rule names.
    def verify(endpoint, field, allowed):
        response = reader.client.base_client.call_api(
            "/admin/v1/" + endpoint,
            "GET",
            query_params={
                "filter": " or ".join(f"{field} eq {json.dumps(name)}" for name in allowed),
                "attributes": f"id,ocid,domainOcid,tenancyOcid,{field}",
                "startIndex": 1,
                "count": len(allowed) + 1,
            },
            response_type="object",
        )
        data = response.data
        if not isinstance(data, dict):
            raise ValueError("OCI_RECOVERY_NAME_INVENTORY_UNVERIFIED")
        resources = data.get("Resources", [])
        if (
            response.status != 200
            or type(data.get("totalResults")) is not int
            or not isinstance(resources, list)
            or data["totalResults"] != len(resources)
            or data.get("startIndex", 1) != 1
        ):
            raise ValueError("OCI_RECOVERY_NAME_INVENTORY_UNVERIFIED")
        seen = set()
        for item in resources:
            if not isinstance(item, dict) or not isinstance(item.get(field), str):
                raise ValueError("OCI_RECOVERY_NAME_INVENTORY_UNVERIFIED")
            receipt = allowed.get(item.get(field))
            if (
                receipt is None
                or item.get("id") != receipt.resource_id
                or item.get("ocid") != receipt.object_ocid
                or item.get("domainOcid") != reader.scope.domain_ocid
                or item.get("tenancyOcid") != reader.scope.tenancy_ocid
                or item["id"] in seen
            ):
                raise ValueError("OCI_RECOVERY_CONSOLE_NAME_OCCUPIED")
            seen.add(item["id"])

    for (endpoint, field), allowed in queries.items():
        retry_refresh_read(
            lambda endpoint=endpoint, field=field, allowed=allowed: verify(
                endpoint, field, allowed
            ),
            reader.read_guard,
        )


# Bind the canonical recipe to the same object already verified in the replacement graph.
def rename_console_object(reader, old, previous_name, payload, field, step):
    key = old.logical_key
    endpoint = ENDPOINTS[key]
    name = payload[field]
    renamed = ChildConsoleObject(
        scope=old.scope,
        logical_key=key,
        resource_id=old.resource_id,
        object_ocid=old.object_ocid,
        payload_hash=canonical_hash(payload),
    )
    selected = {}

    # An already renamed exact object can be reconciled without an additional PATCH.
    def observe():
        live = exact_object(reader, old)
        if live is None or live.get(field) not in (previous_name, name):
            raise ValueError("OCI_RECOVERY_CONSOLE_NAME_CUSTODY_CHANGED")
        if live[field] == name:
            return renamed
        selected["token"] = compare_token(reader, old, live)
        return None

    # PATCH just the display field and fence before sending against the exact immutable resource.
    def patch(fence, capture):
        reader.users.transport_guard(reader.client)
        fence()
        response = reader.client.base_client.call_api(
            "/admin/v1/" + endpoint + "/" + old.resource_id,
            "PATCH",
            header_params={"Content-Type": "application/scim+json", "If-Match": selected["token"]},
            body=json.dumps(
                {
                    "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
                    "Operations": [{"op": "replace", "path": field, "value": name}],
                }
            ),
            response_type="object",
        )
        if response.status not in {200, 204}:
            raise ValueError("OCI_RECOVERY_CONSOLE_RENAME_UNVERIFIED")
        capture(renamed)

    # Retry only the old name on the same object while the PATCH becomes visible.
    def verify(accepted):
        if accepted not in (None, renamed):
            raise ValueError("OCI_RECOVERY_CONSOLE_NAME_CUSTODY_CHANGED")

        # Reject foreign identity or labels immediately, even before the scoped reader returns.
        def visible(live):
            if (
                live.get("id") != old.resource_id
                or live.get("ocid") != old.object_ocid
                or live.get("domainOcid") != old.scope.domain_ocid
                or live.get("tenancyOcid") != old.scope.tenancy_ocid
                or live.get("deleteInProgress") not in (None, False)
                or live.get(field) not in (previous_name, name)
            ):
                raise ValueError("OCI_RECOVERY_CONSOLE_NAME_CUSTODY_CHANGED")
            if live[field] != name:
                raise ValueError("OCI_RECOVERY_CONSOLE_RENAME_PENDING")

        reader.read_values.pop((endpoint, old.resource_id), None)
        reader._read(endpoint, old.resource_id, verify=visible)
        return renamed

    return step("named_" + key, patch, verify, reconcile=True, observe=observe)
