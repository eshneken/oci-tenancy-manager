"""Closed child-only recovery rule compilation using the Console-qualified SignOn predicate."""

import ipaddress
import json
import re
from copy import deepcopy
from typing import Annotated, Literal
from uuid import UUID

from oci.exceptions import ServiceError
from pydantic import Field, model_validator

from otm.contracts import Contract, Text
from otm.operations.contracts import canonical_hash
from otm.providers.onboarding_access_oci import ChildAdministratorTargets
from otm.providers.onboarding_identity_oci import ChildIdentityScope, ChildUserBinding
from otm.providers.read_backoff_oci import preflight_read, retry_refresh_read
from otm.recovery_console import RecoveryConsoleSettings

Guid = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
ConsoleKey = Literal[
    "group",
    "group_ownership",
    "perimeter",
    "subject",
    "network",
    "allow_conditions",
    "deny_conditions",
    "allow",
    "deny",
]
KEYS = (
    "group",
    "perimeter",
    "subject",
    "network",
    "allow_conditions",
    "deny_conditions",
    "allow",
    "deny",
)
STOCK_RULES = ("OciConsoleAdminMFARule", "OciConsoleMFANonAdminRule")
ENDPOINTS = dict(
    zip(
        KEYS,
        (
            "Groups",
            "NetworkPerimeters",
            "Conditions",
            "Conditions",
            "ConditionGroups",
            "ConditionGroups",
            "Rules",
            "Rules",
        ),
        strict=True,
    )
)
CONSENT = "urn:ietf:params:scim:schemas:oracle:idcs:extension:ociconsolesignonpolicyconsent:Policy:"
OWNER_GROUP = "urn:ietf:params:scim:schemas:oracle:idcs:extension:group:Group"
DYNAMIC_GROUP = "urn:ietf:params:scim:schemas:oracle:idcs:extension:dynamic:Group"
SCHEMAS = {
    "Groups": "urn:ietf:params:scim:schemas:core:2.0:Group",
    **{
        name: "urn:ietf:params:scim:schemas:oracle:idcs:" + singular
        for name, singular in (
            ("NetworkPerimeters", "NetworkPerimeter"),
            ("Conditions", "Condition"),
            ("ConditionGroups", "ConditionGroup"),
            ("Rules", "Rule"),
        )
    },
}
ENDPOINTS["group_ownership"] = "Groups"
COMMON_ATTRIBUTES = "id,ocid,schemas,domainOcid,tenancyOcid,deleteInProgress"
READ_ATTRIBUTES = {
    "Groups": "displayName,members,meta," + DYNAMIC_GROUP + "," + OWNER_GROUP + ":owners",
    "NetworkPerimeters": "name,ipAddresses,meta",
    "Conditions": "name,attributeName,operator,attributeValue,evaluateConditionIf,meta",
    "ConditionGroups": "name,operator,conditions,evaluateConditionGroupIf,meta",
    "Rules": (
        "name,active,condition,ruleGroovy,conditionGroup,policyType,return,evaluateConditionIf,meta"
    ),
    "Policies": "name,active,policyType,rules,meta,policyGroovy",
    "Apps": "active,signonPolicy",
}


# Private network settings and raw provider responses never leave this adapter as error text.
class ChildConsoleBlocked(RuntimeError):
    pass


# A 404 still needs positive inventory proof before a bound object can be treated as absent.
class ChildConsoleObjectNotFound(ChildConsoleBlocked):
    # Retain only the requested collection and resource ID for an exact inventory check.
    def __init__(self, endpoint, resource_id):
        super().__init__("CHILD_CONSOLE_READ_UNVERIFIED")
        self.endpoint = endpoint
        self.resource_id = resource_id


# A scoped object with the original OCID can be present even when its settings changed.
class ChildConsoleObjectDrift(ValueError):
    pass


# Exact child binding and desired bytes identify one accepted object without raw responses.
class ChildConsoleObject(Contract):
    scope: ChildIdentityScope
    logical_key: ConsoleKey
    resource_id: Guid
    object_ocid: Text
    payload_hash: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


# Preserve every existing rule and its order; only two exact recovery rules may be prepended.
class ConsoleRuleReference(Contract):
    value: Text
    sequence: int = Field(ge=1, le=10000)


# Preserve optional HTTP ETag and SCIM resource version; stale SCIM If-Match was live-qualified.
class ChildConsolePolicy(Contract):
    scope: ChildIdentityScope
    policy_id: Literal["OciConsolePolicy"] = "OciConsolePolicy"
    application_id: Literal["OciConsole_APPID"] = "OciConsole_APPID"
    version: Text
    etag: Text | None = None
    rules: tuple[ConsoleRuleReference, ...] = Field(min_length=1, max_length=254)

    # Duplicate IDs or priorities cannot represent an unambiguous retained first-match policy.
    @model_validator(mode="after")
    def ordered_rules(self):
        # Wildcards and whitespace/control tokens cannot provide a compare-and-swap fence.
        for token in (self.version, self.etag):
            if token is not None and (
                not token.strip() or token.strip() == "*" or any(c.isspace() for c in token)
            ):
                raise ValueError("CHILD_CONSOLE_COMPARE_TOKEN_REQUIRED")
        if (
            len({r.value for r in self.rules}) != len(self.rules)
            or len({r.sequence for r in self.rules}) != len(self.rules)
            or tuple(sorted(self.rules, key=lambda r: r.sequence)) != self.rules
        ):
            raise ValueError("CHILD_CONSOLE_RULE_ORDER_CHANGED")
        return self


# A PATCH receipt identifies the desired graph and precondition revision; only independent
# readback replaces that revision and qualifies the configured structure, not effective login.
class ChildConsoleApplied(Contract):
    scope: ChildIdentityScope
    policy_id: Literal["OciConsolePolicy"] = "OciConsolePolicy"
    rules: tuple[ConsoleRuleReference, ...]
    revision: Text


# Compile only exact-group allow on the approved perimeter followed by exact-group deny everywhere.
class ChildConsoleWriter:
    # The verified child signer owns calls; desired networks stay in private settings and requests.
    def __init__(
        self,
        users,
        recovery,
        desired,
        *,
        administrator_targets=None,
        environment="development",
        ownerless=None,
        temporary_owner=None,
        read_guard=None,
        replacement_operation=None,
        scope_guard=None,
        stable_perimeter=False,
        staging_names=False,
        legacy_canonical_names=False,
    ):
        if environment not in {"development", "staging", "production"}:
            raise ValueError("OCI_RESOURCE_ENVIRONMENT_REQUIRED")
        self.canonical_prefix = "otm-" + environment + "-recovery-"
        self.resource_prefix = self.canonical_prefix
        self.legacy_canonical_names = legacy_canonical_names
        self.perimeter_name = self.resource_prefix + "perimeter" if stable_perimeter else None
        if replacement_operation is not None:
            if not isinstance(replacement_operation, UUID):
                raise ValueError("CHILD_CONSOLE_REPLACEMENT_REQUIRED")
            self.resource_prefix += (
                "replacement-" if staging_names else replacement_operation.hex[:16] + "-"
            )

        self.keys = ("group", "group_ownership", *KEYS[1:]) if ownerless is True else KEYS
        self.ownerless = ownerless
        self.temporary_owner = temporary_owner
        if (
            ownerless is True
            and read_guard is None
            and not re.fullmatch(r"[a-f0-9]{32}", temporary_owner or "")
        ):
            raise ValueError("CHILD_CONSOLE_CREATOR_REQUIRED")
        self.users, self.client = users, users.client
        self.scope = users.scope
        self.recovery = ChildUserBinding.model_validate(recovery)
        self.desired = RecoveryConsoleSettings.model_validate(desired)
        self.http_versions = {}
        self.read_guard = read_guard
        # Replacement writes share already verified child scope, with a fresh graph per preflight.
        self.scope_guard = scope_guard
        self.read_values = {}
        self.administrator_targets = (
            ChildAdministratorTargets.model_validate(administrator_targets)
            if administrator_targets is not None
            else None
        )
        if (
            self.administrator_targets is not None
            and self.administrator_targets.scope != self.scope
        ):
            raise ValueError("CHILD_CONSOLE_ADMINISTRATORS_CHANGED")
        if self.recovery.scope != self.scope or self.recovery.purpose != "recovery":
            raise ValueError("CHILD_CONSOLE_SUBJECT_CHANGED")

    # Do not substitute dynamic paths or provider-supplied URLs into signed directory requests.
    def _read(
        self, endpoint, identifier, *, verify=None, acknowledged_create=False, allow_missing=False
    ):
        if endpoint not in set(ENDPOINTS.values()) | {"Policies", "Apps"}:
            raise ValueError("CHILD_CONSOLE_ENDPOINT_CHANGED")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", identifier):
            raise ValueError("CHILD_CONSOLE_IDENTIFIER_CHANGED")
        key = (endpoint, identifier)
        guard = self.read_guard or self.scope_guard

        # An inventory pass already proved the child domain and caches only identical GETs.
        def read():
            try:
                response = self.client.base_client.call_api(
                    "/admin/v1/" + endpoint + "/" + identifier,
                    "GET",
                    query_params={
                        "attributes": COMMON_ATTRIBUTES + "," + READ_ATTRIBUTES[endpoint]
                    },
                    response_type="object",
                )
            except ServiceError as error:
                if (
                    error.status == 404
                    and self.read_guard is not None
                    and (verify is None or allow_missing)
                    and not acknowledged_create
                ):
                    return None
                raise
            if verify is not None:
                verify(response.data)
            return response

        if guard is None:
            self.users.verify_scope()
        elif key in self.read_values:
            return deepcopy(self.read_values[key])
        try:
            response = (
                read()
                if guard is None
                else retry_refresh_read(read, guard, acknowledged_create=acknowledged_create)
            )
            if response is None:
                raise ChildConsoleObjectNotFound(endpoint, identifier)
            value = response.data
            self.http_versions[(endpoint, identifier)] = next(
                (
                    v
                    for k, v in (getattr(response, "headers", None) or {}).items()
                    if k.lower() == "etag"
                ),
                None,
            )
        except ChildConsoleObjectNotFound:
            raise
        except Exception:
            raise ChildConsoleBlocked("CHILD_CONSOLE_READ_UNVERIFIED") from None
        if (
            value.get("id") != identifier
            or value.get("domainOcid") != self.scope.domain_ocid
            or value.get("tenancyOcid") != self.scope.tenancy_ocid
            or value.get("deleteInProgress") not in (None, False)
        ):
            raise ValueError("CHILD_CONSOLE_SCOPE_CHANGED")
        if guard is not None:
            self.read_values[key] = deepcopy(value)
        return value

    # Observe the sealed perimeter identity while its mutable CIDRs are checked independently.
    def _prior(self, key, receipts, *, observe_networks=False):
        previous = dict(receipts)
        if set(previous) != set(self.keys[: self.keys.index(key)]):
            raise ValueError("CHILD_CONSOLE_DEPENDENCY_CHANGED")
        for index, name in enumerate(self.keys[: self.keys.index(key)]):
            item = ChildConsoleObject.model_validate(previous[name])
            if (
                item.logical_key != name
                or item.scope != self.scope
                or not (observe_networks and name == "perimeter")
                and item.payload_hash
                != canonical_hash(
                    self.payload(
                        name,
                        {k: previous[k] for k in self.keys[:index]},
                        observe_networks=observe_networks,
                    )
                )
            ):
                raise ValueError("CHILD_CONSOLE_RECEIPT_CHANGED")
        return previous

    # The network expression was read back from an inactive, unassigned Oracle Console-built rule.
    def payload(self, key, receipts, *, observe_networks=False):
        previous = self._prior(key, receipts, observe_networks=observe_networks)
        endpoint = ENDPOINTS[key]
        field, name = self.resource_name(key)
        payload = {
            "schemas": [SCHEMAS[endpoint]],
            field: name,
        }
        if key == "group":
            payload = {
                "schemas": [SCHEMAS[endpoint]],
                field: name,
                "members": [{"value": self.recovery.scim_id, "type": "User"}],
            }
        elif key == "group_ownership":
            payload = {
                "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
                "Operations": [{"op": "replace", "path": OWNER_GROUP + ":owners", "value": []}],
            }
        elif key == "perimeter":
            payload["ipAddresses"] = [
                {
                    "type": "CIDR",
                    "version": "IPV" + str(ipaddress.ip_network(c).version),
                    "value": c,
                }
                for c in self.desired.allowed_cidrs
            ]
        elif key == "subject":
            payload.update(
                attributeName="user.groups[*].value",
                operator="coany",
                attributeValue=json.dumps([previous["group"].resource_id], separators=(",", ":")),
            )
        elif key == "network":
            payload.update(
                attributeName="client.ip",
                operator="eq",
                attributeValue='#inIPRange("' + previous["perimeter"].resource_id + '")',
            )
        elif key in {"allow_conditions", "deny_conditions"}:
            payload.update(
                operator="and",
                conditions=[
                    {"type": "Condition", "value": previous[name].resource_id}
                    for name in (
                        ("subject", "network") if key == "allow_conditions" else ("subject",)
                    )
                ],
            )
        else:
            payload.update(
                active=True,
                policyType={"value": "SignOn"},
                conditionGroup={
                    "type": "ConditionGroup",
                    "value": previous[key + "_conditions"].resource_id,
                },
                **{
                    "return": [{"name": "effect", "value": "ALLOW" if key == "allow" else "DENY"}]
                    + (
                        [
                            {"name": "reAuthenticate", "value": "false"},
                            {"name": "authenticationFactor", "value": "IDP"},
                        ]
                        if key == "allow"
                        else []
                    )
                },
            )
        return payload

    # The name field is descriptive. Rules and selectors continue to refer to immutable IDs.
    def resource_name(self, key, *, canonical=False):
        prefix = self.canonical_prefix if canonical else self.resource_prefix
        if key == "group":
            return "displayName", prefix + "console"
        if key == "perimeter" and self.perimeter_name is not None:
            return "name", self.perimeter_name
        return "name", prefix + key.replace("_", "-")

    # A caller commits dispatch before this one create, then records accepted IDs before any GET.
    def create(self, key, receipts, *, before_write, capture_receipt):
        if self.read_guard is not None:
            raise ValueError("CHILD_CONSOLE_READ_ONLY")
        if key == "group_ownership":
            return self.clear_group_ownership(
                receipts, before_write=before_write, capture_receipt=capture_receipt
            )
        payload = self.payload(key, receipts)
        if self.scope_guard is None:
            preflight_read(self.users.verify_scope, before_write)
        else:
            self.scope_guard()
        self.users.transport_guard(self.client)
        before_write()
        try:
            value = self.client.base_client.call_api(
                "/admin/v1/" + ENDPOINTS[key],
                "POST",
                body=json.dumps(payload, separators=(",", ":")),
                header_params={"Content-Type": "application/scim+json"},
                response_type="object",
            ).data
            result = ChildConsoleObject(
                scope=self.scope,
                logical_key=key,
                resource_id=value["id"],
                object_ocid=value["ocid"],
                payload_hash=canonical_hash(payload),
            )
            capture_receipt(result)
            return result
        except Exception:
            raise ChildConsoleBlocked("CHILD_CONSOLE_OUTCOME_UNKNOWN") from None

    # Ownership is distinct from membership: only this exact newly receipted recovery group
    # may lose its sole temporary creator. Independent permissions keep it manageable afterward.
    def ownership_state(self, value, group, *, cleared, observe_members=False):
        members = value.get("members")
        ownership = value.get(OWNER_GROUP)
        if ownership is None:
            owners = []
        elif not isinstance(ownership, dict) or set(ownership) != {"owners"}:
            raise ValueError("CHILD_CONSOLE_GROUP_OWNER_CHANGED")
        else:
            owners = ownership["owners"]
            if owners is None:
                owners = []
        names = {self.resource_name("group")[1]}
        if self.legacy_canonical_names:
            names.add(self.resource_name("group", canonical=True)[1])
        if (
            value.get("ocid") != group.object_ocid
            or value.get("displayName") not in names
            or value.get(DYNAMIC_GROUP) != {"membershipType": "static"}
            or not observe_members
            and (
                not isinstance(members, list)
                or len(members) != 1
                or not isinstance(members[0], dict)
                or members[0].get("value") != self.recovery.scim_id
                or members[0].get("type") != "User"
                or members[0].get("ocid", self.recovery.user_ocid) != self.recovery.user_ocid
            )
            or not isinstance(owners, list)
            or len(owners) > 1
            or any(
                not isinstance(v, dict)
                or v.get("value") != self.temporary_owner
                or v.get("type") != "User"
                for v in owners
            )
        ):
            raise ValueError("CHILD_CONSOLE_GROUP_OWNER_CHANGED")
        if not cleared and not owners:
            raise ValueError("CHILD_CONSOLE_OWNER_NOT_VISIBLE")
        if cleared and owners:
            raise ValueError("CHILD_CONSOLE_OWNER_REMOVAL_PENDING")

    # One conditional PATCH gets its own durable step; a lost acknowledgement never repeats it.
    # Version, original resource, any owner and recovery-only membership are rechecked at send.
    def clear_group_ownership(self, receipts, *, before_write, capture_receipt):
        if self.read_guard is not None:
            raise ValueError("CHILD_CONSOLE_READ_ONLY")
        previous = self._prior("group_ownership", receipts)
        group = previous["group"]
        selected = {}

        # Refresh only exact metadata before the kernel's final egress guard.
        def inspect_group():
            value = self._read("Groups", group.resource_id)
            self.ownership_state(value, group, cleared=False)
            version = self.http_versions.get(("Groups", group.resource_id)) or value.get(
                "meta", {}
            ).get("version")
            if (
                not isinstance(version, str)
                or not version
                or version == "*"
                or any(v.isspace() for v in version)
            ):
                raise ValueError("CHILD_CONSOLE_COMPARE_TOKEN_REQUIRED")
            selected["version"] = version

        if self.scope_guard is None:
            preflight_read(inspect_group, before_write)
        else:
            inspect_group()
        self.users.transport_guard(self.client)
        before_write()
        try:
            payload = self.payload("group_ownership", receipts)
            value = self.client.base_client.call_api(
                "/admin/v1/Groups/" + group.resource_id,
                "PATCH",
                body=json.dumps(payload, separators=(",", ":")),
                header_params={
                    "Content-Type": "application/scim+json",
                    "If-Match": selected["version"],
                },
                response_type="object",
            ).data
            if value.get("id") != group.resource_id or value.get("ocid") != group.object_ocid:
                raise ValueError("CHILD_CONSOLE_SCOPE_CHANGED")
            receipt = group.model_copy(
                update={"logical_key": "group_ownership", "payload_hash": canonical_hash(payload)}
            )
            capture_receipt(receipt)
            return receipt
        except Exception:
            raise ChildConsoleBlocked("CHILD_CONSOLE_OUTCOME_UNKNOWN") from None

    # Compare requested semantic fields only; Oracle's generated metadata and $ref additions vary.
    def inspect(
        self,
        receipt,
        receipts,
        *,
        observe_networks=False,
        observe_members=False,
        acknowledged_create=False,
    ):
        receipt = ChildConsoleObject.model_validate(receipt)
        payload = self.payload(receipt.logical_key, receipts, observe_networks=observe_networks)
        if receipt.scope != self.scope or (
            not (observe_networks and receipt.logical_key == "perimeter")
            and receipt.payload_hash != canonical_hash(payload)
        ):
            raise ValueError("CHILD_CONSOLE_RECEIPT_CHANGED")

        # An acknowledged owner-clear PATCH may still show the exact old creator during readback.
        def owner_cleared(value):
            if (value.get("id"), value.get("domainOcid"), value.get("tenancyOcid")) != (
                receipt.resource_id,
                self.scope.domain_ocid,
                self.scope.tenancy_ocid,
            ):
                raise ValueError("CHILD_CONSOLE_SCOPE_CHANGED")
            self.ownership_state(
                value, dict(receipts)["group"], cleared=True, observe_members=observe_members
            )

        value = self._read(
            ENDPOINTS[receipt.logical_key],
            receipt.resource_id,
            acknowledged_create=acknowledged_create,
            verify=owner_cleared
            if acknowledged_create and receipt.logical_key == "group_ownership"
            else None,
        )
        if value.get("ocid") != receipt.object_ocid:
            raise ValueError("CHILD_CONSOLE_SCOPE_CHANGED")
        if self.legacy_canonical_names and receipt.logical_key != "group_ownership":
            # Older sealed receipts still prove the original generated recipe and exact IDs.
            # The approved canonical name is the only accepted descriptive change.
            field, name = self.resource_name(receipt.logical_key, canonical=True)
            if value.get(field) == name:
                payload[field] = name
        if observe_networks and receipt.logical_key == "perimeter":
            # Retain the exact owned object proof while comparing its actual networks separately.
            payload.pop("ipAddresses")
            value.pop("ipAddresses", None)
        if observe_members and receipt.logical_key == "group":
            # Immutable ownership and the static selector must still match the setup receipt.
            payload.pop("members")
            value.pop("members", None)
        # Oracle always returns membership type. Only its static default is equivalent to
        # our explicit singleton; a dynamic rule or unrecognized extension must stop setup.
        if receipt.logical_key == "group":
            extension = value.pop(DYNAMIC_GROUP, None)
            if extension != {"membershipType": "static"}:
                raise ChildConsoleObjectDrift("CHILD_CONSOLE_READBACK_CHANGED")
        if receipt.logical_key == "group_ownership":
            self.ownership_state(
                value, dict(receipts)["group"], cleared=True, observe_members=observe_members
            )
            return receipt
        # Creator ownership is removed by a separately receipted step, not hidden in group create.
        if receipt.logical_key == "group":
            value.pop(OWNER_GROUP, None)
            if isinstance(value.get("schemas"), list):
                value["schemas"] = [v for v in value["schemas"] if v != OWNER_GROUP]
        # Oracle enriches GroupMembers with read-only fields; tolerate those only here.
        # A returned member OCID must match recovery; exact SCIM value/type and count still apply.
        if receipt.logical_key == "group" and isinstance(value.get("members"), list):
            for member in value["members"]:
                if not isinstance(member, dict) or member.get("ocid", self.recovery.user_ocid) != (
                    self.recovery.user_ocid
                ):
                    raise ValueError("CHILD_CONSOLE_READBACK_CHANGED")
                for field in ("dateAdded", "membershipOcid", "name"):
                    member.pop(field, None)
        # Rule references acquire a read-only display name; retain exact condition ID and type.
        if receipt.logical_key in {"allow", "deny"} and isinstance(
            value.get("conditionGroup"), dict
        ):
            value["conditionGroup"].pop("name", None)
        for field in ("evaluateConditionIf", "evaluateConditionGroupIf", "condition", "ruleGroovy"):
            if value.get(field) is not None:
                raise ChildConsoleObjectDrift("CHILD_CONSOLE_READBACK_CHANGED")
            value.pop(field, None)
        # OCI can reorder the two references in this plain AND group. Match both exact
        # references and all semantic fields while preserving order for policy rules.
        if receipt.logical_key == "allow_conditions" and value.get("operator") == "and":
            actual = value.get("conditions")
            if isinstance(actual, list) and contains_exact(actual[::-1], payload["conditions"]):
                value["conditions"] = actual[::-1]
        # A network perimeter is an unordered set of CIDRs. Compare complete typed entries.
        if receipt.logical_key == "perimeter" and isinstance(value.get("ipAddresses"), list):
            actual = value["ipAddresses"]
            if all(
                isinstance(item, dict) and isinstance(item.get("value"), str) for item in actual
            ):
                value["ipAddresses"] = sorted(actual, key=lambda item: item["value"])
                payload["ipAddresses"] = sorted(
                    payload["ipAddresses"], key=lambda item: item["value"]
                )
        if not contains_exact(value, payload):
            raise ChildConsoleObjectDrift("CHILD_CONSOLE_READBACK_CHANGED")
        return receipt

    # Read actual Console assignment, active policy and every existing rule before proposing edits.
    def policy(self, *, expected_rules=None, pending_snapshot=None, retiring_rules=()):
        app = self._read("Apps", "OciConsole_APPID")
        policy = self._read("Policies", "OciConsolePolicy")
        if (
            app.get("active") is not True
            or app.get("signonPolicy", {}).get("value") != "OciConsolePolicy"
            or policy.get("active") is not True
            or policy.get("policyGroovy") is not None
            or policy.get("policyType", {}).get("value") != "SignOn"
            or not policy.get("meta", {}).get("version")
        ):
            raise ValueError("CHILD_CONSOLE_ASSIGNMENT_CHANGED")
        rules = tuple(
            ConsoleRuleReference(value=r["value"], sequence=r["sequence"])
            for r in policy.get("rules", [])
        )
        snapshot = ChildConsolePolicy(
            scope=self.scope,
            version=policy["meta"]["version"],
            rules=rules,
            etag=self.http_versions[("Policies", "OciConsolePolicy")],
        )
        # Default Oracle MFA rules must remain explicit. Unknown/custom policy configurations
        # require separate qualification rather than inferring equivalent MFA coverage.
        values = tuple(rule.value for rule in rules)
        if (
            (
                retiring_rules
                and (
                    len(retiring_rules) != 2
                    or len(set(retiring_rules)) != 2
                    or any(not re.fullmatch(r"[a-f0-9]{32}", value) for value in retiring_rules)
                    or (
                        rules != expected_rules
                        and tuple(value for value in values if value not in retiring_rules)
                        != STOCK_RULES
                    )
                )
            )
            or (expected_rules is None and not retiring_rules and values != STOCK_RULES)
            or (
                expected_rules is not None
                and rules != expected_rules
                and snapshot != pending_snapshot
            )
        ):
            raise ValueError("CHILD_CONSOLE_MFA_QUALIFICATION_REQUIRED")
        for rule in rules:
            if rule.value in retiring_rules:
                continue
            raw = self._read("Rules", rule.value)
            if raw.get("policyType", {}).get("value") != "SignOn":
                raise ValueError("CHILD_CONSOLE_RULE_CHANGED")
        # Consent and justification are write-only, returned-never request fields. The frozen
        # PATCH carries both; independent readback proves the graph and preserved MFA instead.
        for identifier in STOCK_RULES:
            raw = self._read("Rules", identifier)
            returns = raw.get("return", [])
            values = {item["name"]: item["value"] for item in returns}
            if (
                len(values) != len(returns)
                or any(set(item) != {"name", "value"} for item in returns)
                # Oracle's stock SignOn rules omit/null this optional field despite their documented
                # default activation. This exception never applies to newly created recovery rules.
                or (raw.get("active") is not None and raw.get("active") is not True)
                or raw.get("condition") is not None
                or raw.get("ruleGroovy") is not None
                or raw.get("evaluateConditionIf") is not None
                or set(values)
                != {
                    "effect",
                    "reAuthenticate",
                    "authenticationFactor",
                    "2FAFactors",
                    "allowUserToSkip2FAEnrolment",
                    "2FAFrequency",
                }
                or values.get("effect") != "ALLOW"
                or values.get("reAuthenticate") != "false"
                or values.get("authenticationFactor") != "IDP+2FA"
                or values.get("allowUserToSkip2FAEnrolment") != "false"
                or values.get("2FAFrequency") != "ALWAYS"
                or values.get("2FAFactors") != '["TOTP","PUSH","FIDO_AUTHENTICATOR","BYPASSCODE"]'
            ):
                raise ValueError("CHILD_CONSOLE_MFA_QUALIFICATION_REQUIRED")
        self.stock_administrator_conditions()
        fallback = self._read("Rules", "OciConsoleMFANonAdminRule").get("conditionGroup", {})
        if fallback.get("type") != "Condition":
            raise ValueError("CHILD_CONSOLE_MFA_QUALIFICATION_REQUIRED")
        condition = self._read("Conditions", fallback.get("value", ""))
        if (
            condition.get("attributeName") != "target.action"
            or condition.get("operator") != "eq"
            or condition.get("attributeValue") != '"Login"'
            or condition.get("evaluateConditionIf") is not None
        ):
            raise ValueError("CHILD_CONSOLE_MFA_QUALIFICATION_REQUIRED")
        return snapshot

    # Check the complete builtin administrator selector against the independently bound group.
    def stock_administrator_conditions(self):
        if self.administrator_targets is None:
            raise ValueError("CHILD_CONSOLE_ADMINISTRATORS_REQUIRED")
        reference = self._read("Rules", "OciConsoleAdminMFARule").get("conditionGroup", {})
        if reference.get("type") != "ConditionGroup":
            raise ValueError("CHILD_CONSOLE_MFA_QUALIFICATION_REQUIRED")
        group = self._read("ConditionGroups", reference.get("value", ""))
        conditions = group.get("conditions", [])
        if (
            group.get("operator") != "and"
            or group.get("evaluateConditionGroupIf") is not None
            or len(conditions) != 2
            or any(c.get("type") != "Condition" for c in conditions)
            or len({c.get("value") for c in conditions}) != 2
        ):
            raise ValueError("CHILD_CONSOLE_MFA_QUALIFICATION_REQUIRED")
        actual = set()
        for item in conditions:
            condition = self._read("Conditions", item.get("value", ""))
            if condition.get("evaluateConditionIf") is not None:
                raise ValueError("CHILD_CONSOLE_MFA_QUALIFICATION_REQUIRED")
            actual.add(
                (
                    condition.get("attributeName"),
                    condition.get("operator"),
                    condition.get("attributeValue"),
                )
            )
        expected = {
            (
                "user.groups[*].value",
                "coany",
                json.dumps([self.administrator_targets.group_id], separators=(",", ":")),
            ),
            (
                "user.urn:ietf:params:scim:schemas:oracle:idcs:extension:user:User:appRoles[*].adminRole",
                "co",
                '["true"]',
            ),
        }
        if actual != expected:
            raise ValueError("CHILD_CONSOLE_MFA_QUALIFICATION_REQUIRED")

    # Compile the frozen patch without I/O; authorization separately authenticates every receipt.
    def compiled_assignment(self, snapshot, receipts, *, retiring_rules=(), observe_networks=False):
        snapshot = ChildConsolePolicy.model_validate(snapshot)
        previous = self._prior(
            "deny", {k: receipts[k] for k in self.keys[:-1]}, observe_networks=observe_networks
        )
        deny = ChildConsoleObject.model_validate(receipts["deny"])
        if set(receipts) != set(self.keys) or snapshot.scope != self.scope:
            raise ValueError("CHILD_CONSOLE_RECEIPT_CHANGED")
        if deny.payload_hash != canonical_hash(
            self.payload("deny", previous, observe_networks=observe_networks)
        ):
            raise ValueError("CHILD_CONSOLE_RECEIPT_CHANGED")
        added = {previous["allow"].resource_id, deny.resource_id}
        if len(added) != 2 or added.intersection(r.value for r in snapshot.rules):
            raise ValueError("CHILD_CONSOLE_RULE_CHANGED")
        rules = [
            {"value": previous["allow"].resource_id, "sequence": 1},
            {"value": deny.resource_id, "sequence": 2},
        ]
        retained = tuple(rule for rule in snapshot.rules if rule.value not in retiring_rules)
        if retiring_rules and tuple(rule.value for rule in retained) != STOCK_RULES:
            raise ValueError("CHILD_CONSOLE_MFA_QUALIFICATION_REQUIRED")
        rules.extend(
            {"value": rule.value, "sequence": index + 3} for index, rule in enumerate(retained)
        )
        return {
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
            "Operations": [
                {"op": "replace", "path": "rules", "value": rules},
                {
                    "op": "add",
                    "path": CONSENT + "consent",
                    "value": True,
                },
                {
                    "op": "add",
                    "path": CONSENT + "justification",
                    "value": "MFA Configured in Custom Policy",
                },
            ],
        }

    # Refresh the entire graph before the single conditional write, without mutating shared rules.
    def assignment_payload(self, snapshot, receipts, *, retiring_rules=()):
        if self.policy(retiring_rules=retiring_rules) != snapshot:
            raise ValueError("CHILD_CONSOLE_POLICY_CHANGED")
        for index, name in enumerate(self.keys):
            self.inspect(receipts[name], {k: receipts[k] for k in self.keys[:index]})
        return self.compiled_assignment(snapshot, receipts, retiring_rules=retiring_rules)

    # The caller persists unknown effect first; If-Match prevents replacing concurrent policy edits.
    def apply(self, snapshot, receipts, *, before_write, capture_receipt, retiring_rules=()):
        if self.read_guard is not None:
            raise ValueError("CHILD_CONSOLE_READ_ONLY")
        if self.scope_guard is None:
            payload = preflight_read(
                lambda: self.assignment_payload(snapshot, receipts, retiring_rules=retiring_rules),
                before_write,
            )
        else:
            self.read_values.clear()
            payload = self.assignment_payload(snapshot, receipts, retiring_rules=retiring_rules)
        compare_token = snapshot.etag or snapshot.version
        self.users.transport_guard(self.client)
        before_write()
        try:
            response = self.client.base_client.call_api(
                "/admin/v1/Policies/OciConsolePolicy",
                "PATCH",
                body=json.dumps(payload, separators=(",", ":")),
                header_params={"Content-Type": "application/scim+json", "If-Match": compare_token},
                response_type="object",
            )
            if response.status not in (200, 204):
                raise ValueError("CHILD_CONSOLE_PATCH_UNKNOWN")
            result = ChildConsoleApplied(
                scope=self.scope,
                rules=tuple(ConsoleRuleReference(**r) for r in payload["Operations"][0]["value"]),
                revision=snapshot.version,
            )
            capture_receipt(result)
            return result
        except Exception:
            raise ChildConsoleBlocked("CHILD_CONSOLE_OUTCOME_UNKNOWN") from None

    # Reconcile the exact post-write graph; no retry PATCH and no stock-only preflight after apply.
    def applied(
        self,
        receipt,
        snapshot,
        receipts,
        *,
        observe_networks=False,
        observe_members=False,
        retiring_rules=(),
        wait_for_assignment=False,
    ):
        receipt = ChildConsoleApplied.model_validate(receipt)
        payload = self.compiled_assignment(
            snapshot, receipts, retiring_rules=retiring_rules, observe_networks=observe_networks
        )
        expected = tuple(ConsoleRuleReference(**r) for r in payload["Operations"][0]["value"])
        if receipt.scope != self.scope or receipt.rules != expected:
            raise ChildConsoleBlocked("CHILD_CONSOLE_RECEIPT_CHANGED")
        for index, name in enumerate(self.keys):
            self.inspect(
                receipts[name],
                {k: receipts[k] for k in self.keys[:index]},
                observe_networks=observe_networks,
                observe_members=observe_members,
            )
        if wait_for_assignment:
            # Retry only the Console policy GET while the exact pre-PATCH revision is visible.
            def visible(value):
                if (
                    value.get("id") == snapshot.policy_id
                    and value.get("domainOcid") == self.scope.domain_ocid
                    and value.get("tenancyOcid") == self.scope.tenancy_ocid
                    and value.get("meta", {}).get("version") == snapshot.version
                    and tuple((r.get("value"), r.get("sequence")) for r in value.get("rules", ()))
                    == tuple((r.value, r.sequence) for r in snapshot.rules)
                ):
                    raise ValueError("CHILD_CONSOLE_ASSIGNMENT_NOT_VISIBLE")

            self._read("Policies", snapshot.policy_id, verify=visible)
        actual = self.policy(
            expected_rules=expected, pending_snapshot=snapshot, retiring_rules=retiring_rules
        )
        if actual == snapshot:
            raise ValueError("CHILD_CONSOLE_ASSIGNMENT_NOT_VISIBLE")
        if actual.version == snapshot.version or (
            snapshot.etag is not None and actual.etag == snapshot.etag
        ):
            raise ChildConsoleBlocked("CHILD_CONSOLE_VERSION_UNVERIFIED")
        return receipt.model_copy(update={"revision": actual.version})


# Exact arrays reject selector expansion and changed rule order while permitting server metadata.
def contains_exact(actual, expected):
    if isinstance(expected, dict):
        metadata = {
            "id",
            "ocid",
            "meta",
            "domainOcid",
            "tenancyOcid",
            "compartmentOcid",
            "idcsCreatedBy",
            "idcsLastModifiedBy",
            "deleteInProgress",
            "$ref",
            "display",
        }
        return (
            isinstance(actual, dict)
            and set(actual) <= set(expected) | metadata
            and all(k in actual and contains_exact(actual[k], v) for k, v in expected.items())
        )
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(actual) == len(expected)
            and all(contains_exact(a, b) for a, b in zip(actual, expected, strict=True))
        )
    return type(actual) is type(expected) and actual == expected
