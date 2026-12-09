"""Read and conditionally restore the single owned OCI recovery network perimeter."""

import ipaddress
import json
import re
from datetime import timedelta
from types import SimpleNamespace

import oci

from otm.operations.contracts import canonical_hash
from otm.providers.oci_write_transport import write_retry_authority
from otm.providers.onboarding_console_oci import (
    ENDPOINTS,
    ChildConsoleObjectDrift,
    ChildConsoleObjectNotFound,
    ConsoleRuleReference,
)
from otm.providers.read_backoff_oci import retry_refresh_read
from otm.providers.recovery_console import (
    ConsolePolicyFacts,
    ConsoleRule,
    RecoveryConsoleBinding,
    RecoveryConsoleResult,
)
from otm.providers.recovery_network import (
    RecoveryNetworkAuthority,
    RecoveryNetworkOutcome,
    require_network_repair,
)
from otm.recovery_console import RecoveryConsoleSettings


# Adapt authenticated first-generation and replacement captures to the same Console verifier.
def console_receipt(evidence):
    if hasattr(evidence, "result"):
        return (
            SimpleNamespace(
                prior=evidence.result.console_objects,
                snapshot=evidence.plan.policy,
                recovery=evidence.result.subject,
                ownerless=True,
                policy_fingerprint=evidence.plan.desired_hash,
            ),
            evidence.result.console,
            {"retiring_rules": evidence.plan.retiring_rules},
            {
                **(
                    {}
                    if getattr(evidence.plan, "canonical_console", False)
                    else {
                        "replacement_operation": evidence.next.operation_id,
                        "legacy_canonical_names": True,
                    }
                ),
                **(
                    {"stable_perimeter": True}
                    if getattr(evidence.plan, "stable_perimeter", False)
                    else {}
                ),
            },
        )
    return evidence.plan.inputs, evidence.receipt, {}, {}


# Build the immutable provider boundary from authenticated setup receipts.
def oci_console_binding(evidence):
    inputs, _, _, _ = console_receipt(evidence)
    targets = {item.logical_key: item.resource_id for item in inputs.prior}
    return RecoveryConsoleBinding(
        application_id="OciConsole_APPID",
        policy_id="OciConsolePolicy",
        perimeter_id=targets["perimeter"],
        group_id=targets["group"],
        allow_rule_id=targets["allow"],
        deny_rule_id=targets["deny"],
    )


# Support only complete CIDR lists whose OCI version and value agree.
def perimeter_networks(raw):
    ranges = raw["ipAddresses"]
    if not isinstance(ranges, list) or not 1 <= len(ranges) <= 64:
        raise ValueError("OCI_RECOVERY_NETWORKS_UNVERIFIED")
    actual = RecoveryConsoleSettings(allowed_cidrs=[item["value"] for item in ranges])
    if any(
        set(item) != {"type", "version", "value"}
        or item["type"] != "CIDR"
        or item["version"] != "IPV" + str(ipaddress.ip_network(item["value"]).version)
        for item in ranges
    ):
        raise ValueError("OCI_RECOVERY_NETWORKS_UNVERIFIED")
    return actual


# Authenticate the owned graph, then compare the observed networks and static group membership.
def observe_oci_console(writer, evidence):
    inputs, receipt, options, _ = console_receipt(evidence)
    receipts = {item.logical_key: item for item in inputs.prior}
    applied = writer.applied(
        receipt, inputs.snapshot, receipts, observe_networks=True, observe_members=True, **options
    )
    binding = oci_console_binding(evidence)
    raw = writer._read("NetworkPerimeters", binding.perimeter_id)
    if raw.get("ipAddresses") == []:
        raise ChildConsoleObjectDrift("OCI_RECOVERY_NETWORKS_EMPTY")
    actual = perimeter_networks(raw)
    group = writer._read("Groups", binding.group_id)
    members = group.get("members")
    if members is None:
        members = []
    if (
        not isinstance(members, list)
        or len(members) > 64
        or any(
            not isinstance(item, dict)
            or item.get("type") != "User"
            or not isinstance(item.get("value"), str)
            or re.fullmatch(r"[a-f0-9]{32}", item["value"]) is None
            for item in members
        )
    ):
        raise ValueError("OCI_RECOVERY_SELECTOR_UNVERIFIED")
    users = tuple(sorted(item["value"] for item in members))
    if len(set(users)) != len(users):
        raise ValueError("OCI_RECOVERY_SELECTOR_UNVERIFIED")
    if (
        users == (inputs.recovery.scim_id,)
        and members[0].get("ocid", inputs.recovery.user_ocid) != inputs.recovery.user_ocid
    ):
        raise ValueError("OCI_RECOVERY_SELECTOR_UNVERIFIED")
    allow = ConsoleRule(
        id=binding.allow_rule_id,
        enabled=True,
        subjects=users,
        effect="allow",
        mfa="exempt",
        perimeter_id=binding.perimeter_id,
        group_id=binding.group_id,
        supported=True,
    )
    deny = allow.model_copy(
        update={
            "id": binding.deny_rule_id,
            "effect": "deny",
            "mfa": "not_applicable",
            "perimeter_id": None,
        }
    )
    fallback = tuple(
        ConsoleRule(
            id=rule.value,
            enabled=True,
            subjects=None,
            effect="allow",
            mfa="required",
            perimeter_id=None,
            group_id=None,
            supported=True,
        )
        for rule in applied.rules[2:]
    )
    facts = ConsolePolicyFacts(
        domain_ocid=writer.scope.domain_ocid,
        application_id=binding.application_id,
        policy_id=binding.policy_id,
        assigned=True,
        enabled=True,
        authorized=True,
        complete=True,
        rules=(allow, deny, *fallback),
        perimeter_id=binding.perimeter_id,
        perimeter=actual,
    )
    token = writer.http_versions[("NetworkPerimeters", binding.perimeter_id)] or raw.get(
        "meta", {}
    ).get("version")
    return binding, facts, token


# A missing bound object must be absent from a complete successful directory inventory as well.
def require_console_object_absent(writer, error, receipts):
    if not any(
        receipt.resource_id == error.resource_id and ENDPOINTS[key] == error.endpoint
        for key, receipt in receipts.items()
    ):
        raise ValueError("OCI_RECOVERY_OBJECT_SOURCE_UNVERIFIED")
    response = retry_refresh_read(
        lambda: writer.client.base_client.call_api(
            "/admin/v1/" + error.endpoint,
            "GET",
            query_params={"filter": f'id eq "{error.resource_id}"', "count": 2, "attributes": "id"},
            response_type="object",
        ),
        writer.read_guard,
    )
    data = response.data
    if (
        response.status != 200
        or not isinstance(data, dict)
        or type(data.get("totalResults")) is not int
        or data["totalResults"] != 0
        or data.get("Resources", []) != []
        or data.get("startIndex", 1) != 1
    ):
        raise ValueError("OCI_RECOVERY_OBJECT_ABSENCE_UNVERIFIED")


# Confirm managed graph drift only when the independently verified stock rules remain active.
def observe_recovery_rule_selection(writer, evidence, failure):
    inputs, receipt, options, _ = console_receipt(evidence)
    receipts = {item.logical_key: item for item in inputs.prior}
    intended = writer.compiled_assignment(inputs.snapshot, receipts, **options)
    expected = tuple(
        ConsoleRuleReference.model_validate(rule) for rule in intended["Operations"][0]["value"]
    )
    if receipt.scope != writer.scope or receipt.rules != expected:
        raise ValueError("OCI_RECOVERY_RULE_SOURCE_UNVERIFIED")
    if isinstance(failure, ChildConsoleObjectNotFound):
        require_console_object_absent(writer, failure, receipts)
    policy = writer.policy(retiring_rules=tuple(rule.value for rule in expected[:2]))
    if policy.rules == expected and not isinstance(
        failure, (ChildConsoleObjectDrift, ChildConsoleObjectNotFound)
    ):
        raise ValueError("OCI_RECOVERY_RULE_SELECTION_UNVERIFIED")
    return RecoveryConsoleResult(
        state="drift",
        mfa_exemption="drift",
        network_boundary="drift",
        desired_fingerprint=writer.desired.fingerprint,
        observed_fingerprint=canonical_hash(policy.model_dump(mode="json")),
        safe_code="RECOVERY_CONSOLE_DRIFT",
    )


# Use fresh per-graph read caches and the worker's exact child guard on every retry.
class OciRecoveryNetworkProvider:
    # Composition binds the child client, setup receipts and current recovery settings.
    def __init__(self, writer_factory, evidence, clock):
        self.writer_factory, self.evidence, self.clock = writer_factory, evidence, clock

    # An exact ETag and a fully verified graph are required for a conditional update.
    def inspect_network_authority(self, command):
        return self._observe(command)

    # Read the patched object to convergence before checking the rest of the graph once.
    def inspect_updated_network(self, command):
        return self._observe(command, readback=True)

    # A stale perimeter is the only semantic readback retry. Wrong identity fails immediately.
    def _observe(self, command, *, readback=False):
        writer = self.writer_factory()
        if readback:
            perimeter = command.binding.perimeter_id

            # OCI may acknowledge before a GET sees the intended CIDRs.
            def visible(raw):
                if (
                    raw.get("id") != perimeter
                    or raw.get("domainOcid") != writer.scope.domain_ocid
                    or raw.get("tenancyOcid") != writer.scope.tenancy_ocid
                    or raw.get("deleteInProgress") not in (None, False)
                ):
                    raise ValueError("OCI_RECOVERY_NETWORK_SCOPE_CHANGED")
                if perimeter_networks(raw).fingerprint != command.desired.fingerprint:
                    raise ValueError("OCI_RECOVERY_PERIMETER_PENDING")

            writer._read("NetworkPerimeters", perimeter, verify=visible)
        binding, facts, etag = observe_oci_console(writer, self.evidence)
        recovery = writer.recovery
        if (
            binding != command.binding
            or recovery.scim_id != command.target.scim_resource_id
            or recovery.user_ocid != command.target.provider_ocid
            or not etag
        ):
            raise ValueError("OCI_RECOVERY_NETWORK_AUTHORITY_UNVERIFIED")
        return RecoveryNetworkAuthority(
            command=command,
            captured_at=self.clock(),
            facts=facts,
            can_replace_perimeter=True,
            conditional_update=True,
            owns_perimeter=True,
            compare_token=etag,
        )

    # Send only a perimeter CIDR replacement. The independent readback remains outside this send.
    def replace_network(self, command):
        authority = require_network_repair(command.authority, command.authority.command)
        writer = self.writer_factory()
        client = writer.client
        writer.users.transport_guard(client)
        perimeter = authority.command.binding.perimeter_id
        addresses = writer.payload(
            "perimeter",
            {
                item.logical_key: item
                for item in self.evidence.plan.inputs.prior
                if item.logical_key in writer.keys[: writer.keys.index("perimeter")]
            },
        )["ipAddresses"]
        writer.read_guard()
        if (
            not authority.captured_at
            <= self.clock()
            < authority.captured_at + timedelta(seconds=30)
        ):
            return RecoveryNetworkOutcome(effect="none")

        # Keep the original graph proof deadline on a second physical send.
        def retry_guard():
            writer.read_guard()
            return (
                authority.captured_at
                <= self.clock()
                < authority.captured_at + timedelta(seconds=30)
            )

        try:
            with write_retry_authority(retry_guard):
                response = client.base_client.call_api(
                    "/admin/v1/NetworkPerimeters/" + perimeter,
                    "PATCH",
                    body=json.dumps(
                        {
                            "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
                            "Operations": [
                                {"op": "REPLACE", "path": "ipAddresses", "value": addresses}
                            ],
                        },
                        separators=(",", ":"),
                    ),
                    header_params={
                        "Content-Type": "application/scim+json",
                        "If-Match": authority.compare_token,
                    },
                    response_type="object",
                )
        except oci.exceptions.ServiceError as error:
            if error.status == 412:
                return RecoveryNetworkOutcome(effect="none")
            raise
        if response.status not in (200, 204):
            return RecoveryNetworkOutcome(effect="unknown")
        return RecoveryNetworkOutcome(effect="known")
