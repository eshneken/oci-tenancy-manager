"""Verify the same replacement procedure for deleted users and damaged account access."""

from copy import copy
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from test_automation_recovery import recovery_case
from test_onboarding_access_oci import access_case

from otm.tenancies.automation_recovery import AutomationRecoveryVerification


# Native and SCIM test inventories use the same synthetic account and registered child scope.
@pytest.mark.parametrize(
    "damage",
    [
        None,
        "unset_console",
        "console_enabled",
        "console_password_enabled",
        "credentials_unset",
        "api_keys_disabled",
        "old_user",
        "original_ocid",
        "other_user",
        "partial",
        "group",
        "role",
        "inherited_role",
        "unrelated_group_role",
        "root",
        "capability",
        "federated",
    ],
)
def test_automation_replacement_scope_and_readback(monkeypatch, damage):
    c = recovery_case(monkeypatch)
    fixture = access_case()
    c.runtime.clients = Mock(return_value=fixture.writer)
    original = c.key.version.target
    candidate = (
        "ocid1.user.oc1..replacement" if damage != "original_ocid" else original.provider_ocid
    )
    user = copy(fixture.user)
    user.ocid = candidate
    user.id = "f" * 32
    user.tenancy_ocid = original.tenancy_ocid
    user.domain_ocid = original.domain_ocid
    user.external_id = None
    fixture.writer.scope = c.genesis.signer.subject.scope
    fixture.client.list_users.side_effect = [
        NS(
            status=200,
            data=NS(
                resources=[fixture.user] if damage == "old_user" else [],
                total_results=int(damage == "old_user"),
                start_index=1,
            ),
        ),
        NS(
            status=200,
            data=NS(resources=[user], total_results=2 if damage == "partial" else 1, start_index=1),
        ),
    ]
    if damage == "other_user":
        user.ocid = "ocid1.user.oc1..unrelated"
    if damage in {
        "unset_console",
        "console_enabled",
        "console_password_enabled",
        "credentials_unset",
        "api_keys_disabled",
    }:
        capabilities = copy(
            user.urn_ietf_params_scim_schemas_oracle_idcs_extension_capabilities_user
        )
        user.urn_ietf_params_scim_schemas_oracle_idcs_extension_capabilities_user = capabilities
        capabilities.can_use_console = True if damage == "console_enabled" else None
        if damage == "console_password_enabled":
            capabilities.can_use_console_password = True
        elif damage == "credentials_unset":
            capabilities.can_use_auth_tokens = None
        elif damage == "api_keys_disabled":
            capabilities.can_use_api_keys = False
    if damage == "capability":
        user.urn_ietf_params_scim_schemas_oracle_idcs_extension_capabilities_user = None
    if damage == "federated":
        user.urn_ietf_params_scim_schemas_oracle_idcs_extension_user_user = NS(
            is_federated_user=True
        )
    targets = c.genesis.signer.group.targets
    fixture.membership.user_id = candidate
    fixture.membership.group_id = targets.group_ocid
    fixture.membership.compartment_id = original.tenancy_ocid
    fixture.identity.list_user_group_memberships.return_value = NS(
        status=200,
        headers={},
        data=[] if damage == "group" else [fixture.membership],
    )
    fixture.grant.tenancy_ocid = original.tenancy_ocid
    fixture.grant.domain_ocid = original.domain_ocid
    fixture.grant.grantee.value = user.id
    if damage in {"inherited_role", "unrelated_group_role"}:
        fixture.grant.grantee.type = "Group"
        fixture.grant.grantee.value = targets.group_id if damage == "inherited_role" else "a" * 32
        fixture.grant.grant_mechanism = "ADMINISTRATOR_TO_GROUP"
    fixture.grant.entitlement.attribute_value = targets.role_id
    fixture.grant.is_fulfilled = damage != "role"
    fixture.client.list_grants.return_value = NS(
        status=200, data=NS(resources=[fixture.grant], total_results=1, start_index=1)
    )
    fixture.identity.list_policies.return_value = NS(
        headers={},
        data=[]
        if damage == "root"
        else [
            NS(
                name="Tenant Admin Policy",
                compartment_id=original.tenancy_ocid,
                lifecycle_state="ACTIVE",
                id="ocid1.policy.oc1..synthetic",
                statements=["Allow group Administrators to manage all-resources in tenancy"],
            )
        ],
    )
    digest = c.service.context(c.principal, original.tenancy_id)[-1]
    verification = AutomationRecoveryVerification(preview_hash=digest)
    if damage not in (None, "unset_console", "inherited_role"):
        with pytest.raises(
            ValueError,
            match="OCI_AUTOMATION_REPLACEMENT_|CHILD_USER_READBACK_|OCI_OWNER_TRANSFER_ROOT_POLICY_",
        ):
            c.service.verify_replacement(c.principal, original.tenancy_id, verification, candidate)
    else:
        result = c.service.verify_replacement(
            c.principal, original.tenancy_id, verification, candidate
        )
        assert result.user.user_ocid == candidate and result.user.scim_id == user.id
        assert result.prior == c.key and result.group.subject == result.role.subject == result.user
        assert bool(result.role.via_administrators) == (damage == "inherited_role")
        material = c.runtime.clients.call_args.args[0]
        assert material.version.fingerprint == c.key.version.fingerprint
        assert material.version.target.provider_ocid == candidate
        assert c.runtime.clients.call_args.kwargs["stable_scope"] is True
        assert fixture.client.list_users.call_count == 2
        assert "PRIVATE KEY" not in result.model_dump_json()
        if damage == "unset_console":
            # Normal onboarding still requires the explicit flag. A sealed replacement continues
            # to use the same profile on later authenticated signing and rotation reads.
            enrollment = copy(user)
            enrollment.external_id = c.genesis.signer.request.marker
            with pytest.raises(ValueError, match="CHILD_USER_READBACK_CHANGED"):
                fixture.writer._binding(enrollment, c.genesis.signer.request)
            fixture.writer.replacement_identity = (result.user, result.external_id)
            assert fixture.writer._binding(user, c.genesis.signer.request) == result.user

    fixture.client.create_user.assert_not_called()
    fixture.client.delete_user.assert_not_called()
    fixture.identity.upload_api_key.assert_not_called()
