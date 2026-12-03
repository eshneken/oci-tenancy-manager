"""Closed child-only recovery rule compilation using the Console-qualified SignOn predicate."""

import ipaddress
import json
import re
from typing import Annotated, Literal

from pydantic import Field, model_validator

from otm.contracts import Contract, Text
from otm.operations.contracts import canonical_hash
from otm.providers.onboarding_access_oci import ChildAdministratorTargets
from otm.providers.onboarding_identity_oci import ChildIdentityScope, ChildUserBinding
from otm.providers.read_backoff_oci import preflight_read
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
    "NetworkPerimeters": "name,ipAddresses",
    "Conditions": "name,attributeName,operator,attributeValue,evaluateConditionIf",
    "ConditionGroups": "name,operator,conditions,evaluateConditionGroupIf",
    "Rules": (
        "name,active,condition,ruleGroovy,conditionGroup,policyType,return,evaluateConditionIf"
    ),
    "Policies": "name,active,policyType,rules,meta,policyGroovy",
    "Apps": "active,signonPolicy",
}


# Private network settings and raw provider responses never leave this adapter as error text.
class ChildConsoleBlocked(RuntimeError):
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
    ):
        if environment not in {"development", "staging", "production"}:
            raise ValueError("OCI_RESOURCE_ENVIRONMENT_REQUIRED")
        self.resource_prefix = "otm-" + environment + "-recovery-"

        self.keys = ("group", "group_ownership", *KEYS[1:]) if ownerless is True else KEYS
        self.ownerless = ownerless
        self.temporary_owner = temporary_owner
        if ownerless is True and not re.fullmatch(r"[a-f0-9]{32}", temporary_owner or ""):
            raise ValueError("CHILD_CONSOLE_CREATOR_REQUIRED")
        self.users, self.client = users, users.client
        self.scope = users.scope
        self.recovery = ChildUserBinding.model_validate(recovery)
        self.desired = RecoveryConsoleSettings.model_validate(desired)
        self.http_versions = {}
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
    def _read(self, endpoint, identifier):
        if endpoint not in set(ENDPOINTS.values()) | {"Policies", "Apps"}:
            raise ValueError("CHILD_CONSOLE_ENDPOINT_CHANGED")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", identifier):
            raise ValueError("CHILD_CONSOLE_IDENTIFIER_CHANGED")
        self.users.verify_scope()
        try:
            response = self.client.base_client.call_api(
                "/admin/v1/" + endpoint + "/" + identifier,
                "GET",
                query_params={"attributes": COMMON_ATTRIBUTES + "," + READ_ATTRIBUTES[endpoint]},
                response_type="object",
            )
            value = response.data
            self.http_versions[(endpoint, identifier)] = next(
                (
                    v
                    for k, v in (getattr(response, "headers", None) or {}).items()
                    if k.lower() == "etag"
                ),
                None,
            )
        except Exception:
            raise ChildConsoleBlocked("CHILD_CONSOLE_READ_UNVERIFIED") from None
        if (
            value.get("id") != identifier
            or value.get("domainOcid") != self.scope.domain_ocid
            or value.get("tenancyOcid") != self.scope.tenancy_ocid
            or value.get("deleteInProgress") not in (None, False)
        ):
            raise ValueError("CHILD_CONSOLE_SCOPE_CHANGED")
        return value

    # Complete exact prior receipts authorize references; names are never used to adopt objects.
    def _prior(self, key, receipts):
        previous = dict(receipts)
        if set(previous) != set(self.keys[: self.keys.index(key)]):
            raise ValueError("CHILD_CONSOLE_DEPENDENCY_CHANGED")
        for index, name in enumerate(self.keys[: self.keys.index(key)]):
            item = ChildConsoleObject.model_validate(previous[name])
            if (
                item.logical_key != name
                or item.scope != self.scope
                or item.payload_hash
                != canonical_hash(self.payload(name, {k: previous[k] for k in self.keys[:index]}))
            ):
                raise ValueError("CHILD_CONSOLE_RECEIPT_CHANGED")
        return previous

    # The network expression was read back from an inactive, unassigned Oracle Console-built rule.
    def payload(self, key, receipts):
        previous = self._prior(key, receipts)
        endpoint = ENDPOINTS[key]
        payload = {
            "schemas": [SCHEMAS[endpoint]],
            "name": self.resource_prefix + key.replace("_", "-"),
        }
        if key == "group":
            payload = {
                "schemas": [SCHEMAS[endpoint]],
                "displayName": self.resource_prefix + "console",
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

    # A caller commits dispatch before this one create, then records accepted IDs before any GET.
    def create(self, key, receipts, *, before_write, capture_receipt):
        if key == "group_ownership":
            return self.clear_group_ownership(
                receipts, before_write=before_write, capture_receipt=capture_receipt
            )
        payload = self.payload(key, receipts)
        preflight_read(self.users.verify_scope, before_write)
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
    def ownership_state(self, value, group, *, cleared):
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
        if (
            value.get("ocid") != group.object_ocid
            or value.get("displayName") != self.payload("group", {})["displayName"]
            or value.get(DYNAMIC_GROUP) != {"membershipType": "static"}
            or not isinstance(members, list)
            or len(members) != 1
            or not isinstance(members[0], dict)
            or members[0].get("value") != self.recovery.scim_id
            or members[0].get("type") != "User"
            or members[0].get("ocid", self.recovery.user_ocid) != self.recovery.user_ocid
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

        preflight_read(inspect_group, before_write)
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
    def inspect(self, receipt, receipts):
        receipt = ChildConsoleObject.model_validate(receipt)
        payload = self.payload(receipt.logical_key, receipts)
        if receipt.scope != self.scope or receipt.payload_hash != canonical_hash(payload):
            raise ValueError("CHILD_CONSOLE_RECEIPT_CHANGED")
        value = self._read(ENDPOINTS[receipt.logical_key], receipt.resource_id)
        # Oracle always returns membership type. Only its static default is equivalent to
        # our explicit singleton; a dynamic rule or unrecognized extension must stop setup.
        if receipt.logical_key == "group":
            extension = value.pop(DYNAMIC_GROUP, None)
            if extension != {"membershipType": "static"}:
                raise ValueError("CHILD_CONSOLE_READBACK_CHANGED")
        if receipt.logical_key == "group_ownership":
            self.ownership_state(value, dict(receipts)["group"], cleared=True)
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
                raise ValueError("CHILD_CONSOLE_READBACK_CHANGED")
            value.pop(field, None)
        if value.get("ocid") != receipt.object_ocid or not contains_exact(value, payload):
            raise ValueError("CHILD_CONSOLE_READBACK_CHANGED")
        return receipt

    # Read actual Console assignment, active policy and every existing rule before proposing edits.
    def policy(self, *, expected_rules=None, pending_snapshot=None):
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
        for rule in rules:
            raw = self._read("Rules", rule.value)
            if raw.get("policyType", {}).get("value") != "SignOn":
                raise ValueError("CHILD_CONSOLE_RULE_CHANGED")
        # Default Oracle MFA rules must remain explicit. Unknown/custom policy configurations
        # require separate qualification rather than inferring equivalent MFA coverage.
        required = {"OciConsoleAdminMFARule", "OciConsoleMFANonAdminRule"}
        if (
            expected_rules is None
            and tuple(rule.value for rule in rules)
            != ("OciConsoleAdminMFARule", "OciConsoleMFANonAdminRule")
        ) or (
            expected_rules is not None and rules != expected_rules and snapshot != pending_snapshot
        ):
            raise ValueError("CHILD_CONSOLE_MFA_QUALIFICATION_REQUIRED")
        # Consent and justification are write-only, returned-never request fields. The frozen
        # PATCH carries both; independent readback proves the graph and preserved MFA instead.
        for identifier in required:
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
    def compiled_assignment(self, snapshot, receipts):
        snapshot = ChildConsolePolicy.model_validate(snapshot)
        previous = self._prior("deny", {k: receipts[k] for k in self.keys[:-1]})
        deny = ChildConsoleObject.model_validate(receipts["deny"])
        if set(receipts) != set(self.keys) or snapshot.scope != self.scope:
            raise ValueError("CHILD_CONSOLE_RECEIPT_CHANGED")
        if deny.payload_hash != canonical_hash(self.payload("deny", previous)):
            raise ValueError("CHILD_CONSOLE_RECEIPT_CHANGED")
        added = {previous["allow"].resource_id, deny.resource_id}
        if len(added) != 2 or added.intersection(r.value for r in snapshot.rules):
            raise ValueError("CHILD_CONSOLE_RULE_CHANGED")
        rules = [
            {"value": previous["allow"].resource_id, "sequence": 1},
            {"value": deny.resource_id, "sequence": 2},
        ]
        rules.extend(
            {"value": rule.value, "sequence": index + 3}
            for index, rule in enumerate(snapshot.rules)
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
    def assignment_payload(self, snapshot, receipts):
        if self.policy() != snapshot:
            raise ValueError("CHILD_CONSOLE_POLICY_CHANGED")
        for index, name in enumerate(self.keys):
            self.inspect(receipts[name], {k: receipts[k] for k in self.keys[:index]})
        return self.compiled_assignment(snapshot, receipts)

    # The caller persists unknown effect first; If-Match prevents replacing concurrent policy edits.
    def apply(self, snapshot, receipts, *, before_write, capture_receipt):
        payload = preflight_read(lambda: self.assignment_payload(snapshot, receipts), before_write)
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
    def applied(self, receipt, snapshot, receipts):
        receipt = ChildConsoleApplied.model_validate(receipt)
        payload = self.compiled_assignment(snapshot, receipts)
        expected = tuple(ConsoleRuleReference(**r) for r in payload["Operations"][0]["value"])
        if receipt.scope != self.scope or receipt.rules != expected:
            raise ChildConsoleBlocked("CHILD_CONSOLE_RECEIPT_CHANGED")
        for index, name in enumerate(self.keys):
            self.inspect(receipts[name], {k: receipts[k] for k in self.keys[:index]})
        actual = self.policy(expected_rules=expected, pending_snapshot=snapshot)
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
