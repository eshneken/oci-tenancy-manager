"""Read scoped administrator, recovery policy and public key facts for one refresh."""

import oci

from otm.providers.administrator_access import AdministratorCheck, AdministratorResult
from otm.providers.automation_keys import AutomationKeyCheck, ObservedAutomationKey
from otm.providers.onboarding_access_oci import ChildAccessWriter
from otm.providers.onboarding_console_oci import ChildConsoleBlocked, ChildConsoleWriter
from otm.providers.read_backoff_oci import retry_refresh_read
from otm.providers.recovery_console import (
    RecoveryConsoleCheck,
    RecoveryConsoleResult,
    assess_policy,
)
from otm.providers.recovery_network_oci import (
    console_receipt,
    observe_oci_console,
    observe_recovery_rule_selection,
)


# One brief pass shares the already verified endpoint, signer and per-egress authority guard.
class OciPresenceDetails:
    # Source lookup reads only registered setup receipts from the same child.
    def __init__(self, users, clock, guard, source, environment, desired):
        self.users, self.clock, self.guard = users, clock, guard
        self.source, self.environment, self.desired = source, environment, desired

    # Retry only the failed provider request with no nested SDK retry.
    def read(self, method, *args, discover_on_404=False, **kwargs):
        # A removed receipt is a reason to inspect the exact relationship, never a Missing result.
        def attempt():
            try:
                return method(*args, **kwargs, retry_strategy=oci.retry.NoneRetryStrategy())
            except oci.exceptions.ServiceError as error:
                if discover_on_404 and error.status == 404:
                    return None
                raise

        return retry_refresh_read(attempt, self.guard)

    # Verify the original receipt first; on absence discover only the same exact relationship.
    def assignment(self, target, receipt, kind, *, group_state=None):
        try:
            subject = receipt.subject
            if (
                receipt.kind != kind
                or subject.scope != self.users.scope
                or subject.purpose != target.purpose
                or subject.scim_id != target.scim_resource_id
                or subject.user_ocid != target.provider_ocid
            ):
                return "unknown"
            if kind == "role":
                if receipt.via_administrators and group_state != "verified":
                    return "missing" if group_state == "missing" else "unknown"
                result = self.read(
                    self.users.client.get_grant,
                    receipt.provider_id,
                    attributes="id,grantee,app,entitlement,grantMechanism,isFulfilled,"
                    "domainOcid,tenancyOcid,deleteInProgress",
                    discover_on_404=True,
                )
                if result is None:
                    return (
                        "unknown" if receipt.via_administrators else self.role_assignment(receipt)
                    )
                try:
                    ChildAccessWriter(self.users)._grant(result.data, receipt)
                except ValueError:
                    if target.purpose == "recovery":
                        return self.role_assignment(receipt)
                    raise
                return "verified"
            result = self.read(
                self.users.identity.get_user_group_membership,
                receipt.provider_id,
                discover_on_404=True,
            )
            if result is None:
                return self.group_assignment(receipt)
            membership = result.data
            if (
                membership.id == receipt.provider_id
                and membership.user_id == target.provider_ocid
                and membership.group_id == receipt.targets.group_ocid
                and membership.compartment_id == target.tenancy_ocid
            ):
                if membership.lifecycle_state == "ACTIVE":
                    return "verified"
                if membership.lifecycle_state == "INACTIVE":
                    return self.group_assignment(receipt)
            if target.purpose == "recovery":
                return self.group_assignment(receipt)
        except Exception:  # nosec B110: failed assignment remains unknown
            pass
        return "unknown"

    # A completed exact IAM group query distinguishes removed and independently restored grants.
    def group_assignment(self, receipt):
        subject, group = receipt.subject, receipt.targets.group_ocid
        response = self.read(
            self.users.identity.list_user_group_memberships,
            subject.scope.tenancy_ocid,
            user_id=subject.user_ocid,
            group_id=group,
            limit=2,
        )
        if (
            response.status != 200
            or not isinstance(response.data, list)
            or len(response.data) > 1
            or response.headers.get("opc-next-page")
        ):
            return "unknown"
        if not response.data:
            return "missing"
        current = response.data[0]
        if (
            current.compartment_id != subject.scope.tenancy_ocid
            or current.user_id != subject.user_ocid
            or current.group_id != group
        ):
            return "unknown"
        return {"ACTIVE": "verified", "INACTIVE": "missing"}.get(current.lifecycle_state, "unknown")

    # Match the exact direct role target, excluding unrelated grants on the same account.
    def role_assignment(self, receipt):
        subject, role = receipt.subject, receipt.targets.role_id
        response = self.read(
            self.users.client.list_grants,
            filter=f'grantee.value eq "{subject.scim_id}" and grantee.type eq "User"',
            count=100,
            attributes="id,grantee,app,entitlement,grantMechanism,isFulfilled,"
            "domainOcid,tenancyOcid,deleteInProgress",
        )
        data = response.data
        resources = data.resources or ()
        if (
            response.status != 200
            or type(data.total_results) is not int
            or data.total_results != len(resources)
            or data.start_index not in (1, None)
        ):
            return "unknown"
        matches = [
            value
            for value in resources
            if value.app is not None
            and value.app.value == "IDCSAppId"
            and value.entitlement is not None
            and value.entitlement.attribute_name == "appRoles"
            and value.entitlement.attribute_value == role
        ]
        if (
            any(
                value.tenancy_ocid != subject.scope.tenancy_ocid
                or value.domain_ocid != subject.scope.domain_ocid
                or value.grantee is None
                or (value.grantee.type, value.grantee.value) != ("User", subject.scim_id)
                for value in resources
            )
            or len(matches) > 1
        ):
            return "unknown"
        if not matches:
            return "missing"
        value = matches[0]
        current = receipt.model_copy(update={"provider_id": value.id})
        try:
            ChildAccessWriter(self.users)._grant(value, current, acknowledged_create=True)
        except ValueError as error:
            if str(error) == "OCI_OWNER_TRANSFER_GRANT_PENDING":
                return "missing"
            raise
        return "verified"

    # Fetch bounded complete key pages without exposing PEMs or treating a partial page as empty.
    def keys(self, command):
        target = command.target
        keys, pages, page = [], set(), None
        try:
            for _ in range(4):
                response = self.read(
                    self.users.identity.list_api_keys,
                    target.provider_ocid,
                    **({"page": page} if page else {}),
                )
                for value in response.data:
                    if value.user_id != target.provider_ocid:
                        raise ValueError("OCI_KEY_SUBJECT_CHANGED")
                    keys.append(
                        ObservedAutomationKey(
                            provider_key_id=value.fingerprint,
                            fingerprint=value.fingerprint,
                            created_at=value.time_created,
                            state={"ACTIVE": "active", "INACTIVE": "inactive"}.get(
                                value.lifecycle_state, "unknown"
                            ),
                        )
                    )
                page = response.headers.get("opc-next-page")
                if not page:
                    return AutomationKeyCheck(
                        context=command.context,
                        target=target,
                        checked_at=self.clock(),
                        state="known",
                        keys=tuple(keys),
                    )
                if page in pages or len(keys) >= 16:
                    break
                pages.add(page)
        except Exception:  # nosec B110: discard partial inventory and report unavailable
            pass
        return AutomationKeyCheck(
            context=command.context, target=target, checked_at=self.clock(), state="unavailable"
        )

    # Independently re-read the bound graph, including assigned Console MFA fallback and rules.
    def recovery(self, command, evidence, administrators):
        if self.desired is None:
            return None
        fingerprint = self.desired.fingerprint
        try:
            inputs, _, _, writer_options = console_receipt(evidence)
            if (
                inputs.recovery.user_ocid != command.target.provider_ocid
                or inputs.recovery.scim_id != command.target.scim_resource_id
            ):
                raise ValueError("OCI_RECOVERY_POLICY_BINDING_CHANGED")
            console = ChildConsoleWriter(
                self.users,
                inputs.recovery,
                self.desired,
                administrator_targets=administrators,
                environment=self.environment,
                ownerless=inputs.ownerless,
                read_guard=self.guard,
                **writer_options,
            )
            try:
                binding, facts, _ = observe_oci_console(console, evidence)
                result = assess_policy(
                    binding,
                    command.target.domain_ocid,
                    command.target.scim_resource_id,
                    self.desired,
                    facts,
                )
            except (ValueError, ChildConsoleBlocked) as failure:
                result = observe_recovery_rule_selection(console, evidence, failure)
        except Exception:
            result = RecoveryConsoleResult(
                state="unknown",
                mfa_exemption="unknown",
                network_boundary="unknown",
                desired_fingerprint=fingerprint,
                safe_code="RECOVERY_CONSOLE_UNVERIFIED",
            )
        return RecoveryConsoleCheck(
            context=command.context,
            target=command.target,
            checked_at=self.clock(),
            result=result,
        )

    # A failed section remains independent of the other observations already acquired.
    def inspect(self, commands):
        try:
            assignments, console = self.source()
        except Exception:
            assignments, console = {}, None
        results = []
        for command in commands:
            purpose = command.target.purpose
            group_receipt = assignments.get((purpose, "group"))
            role_receipt = assignments.get((purpose, "role"))
            group = self.assignment(command.target, group_receipt, "group")
            role = self.assignment(
                command.target,
                role_receipt,
                "role",
                group_state=group
                if group_receipt and role_receipt and group_receipt.targets == role_receipt.targets
                else None,
            )
            results.append(
                AdministratorCheck(
                    context=command.context,
                    target=command.target,
                    result=AdministratorResult(group=group, domain_role=role),
                    checked_at=self.clock(),
                )
            )
        keys = self.keys(commands[0])
        group = assignments.get(("automation", "group"))
        recovery = self.recovery(commands[1], console, group.targets if group else None)
        return recovery, *results, keys
