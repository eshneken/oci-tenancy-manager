"""Child identity provisioning is purpose-bound, notification-safe and independently read back."""

from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

import oci
import pytest
from pydantic import SecretStr

from otm.email_policy import MailPolicy
from otm.providers.onboarding_identity_oci import (
    ChildIdentityBlocked,
    ChildIdentityScope,
    ChildIdentityWriter,
    ChildUserCreateThrottled,
    ChildUserRequest,
)


# Construct SDK response models against a verified synthetic child; all actual I/O is replaced.
def identity_case(purpose="automation", *, owner_profile="email-1", member_full_capabilities=None):
    scope = ChildIdentityScope(
        parent_tenancy_ocid="ocid1.tenancy.oc1..syntheticparent",
        tenancy_ocid="ocid1.tenancy.oc1..syntheticchild",
        domain_ocid="ocid1.domain.oc1..syntheticdomain",
    )
    mail = MailPolicy(environment="local", email_override="capture@example.test")
    request = ChildUserRequest(
        workspace_id="synthetic",
        operation_id=UUID(int=1),
        purpose=purpose,
        user_name="owner@example.test" if purpose in {"owner", "member"} else "otm-" + purpose,
        display_name="Synthetic account",
        contact=mail.route("owner@example.test"),
        owner_profile=owner_profile if purpose == "owner" else None,
        member_full_capabilities=member_full_capabilities,
    )
    identity, client = Mock(), Mock()
    endpoint = "https://idcs-" + "a" * 32 + ".identity.oraclecloud.com"
    identity.get_domain.return_value = SimpleNamespace(
        data=SimpleNamespace(
            id=scope.domain_ocid,
            compartment_id=scope.tenancy_ocid,
            url=endpoint,
            lifecycle_state="ACTIVE",
        )
    )
    client.base_client.endpoint = endpoint
    expected = {
        "canUseApiKeys": purpose == "automation",
        "canUseAuthTokens": False,
        "canUseConsolePassword": purpose != "automation",
        "canUseCustomerSecretKeys": False,
        "canUseOAuth2ClientCredentials": False,
        "canUseSmtpCredentials": False,
        "canUseDbCredentials": False,
        "canUseConsole": purpose != "automation",
    }
    if (purpose == "owner" and owner_profile == "email-1") or member_full_capabilities:
        expected = dict.fromkeys(expected, True)
    aliases = oci.identity_domains.models.ExtensionCapabilitiesUser().attribute_map
    caps = oci.identity_domains.models.ExtensionCapabilitiesUser(
        **{key: expected[value] for key, value in aliases.items()}
    )
    user = oci.identity_domains.models.User(
        id="b" * 32,
        ocid="ocid1.user.oc1..syntheticuser",
        tenancy_ocid=scope.tenancy_ocid,
        domain_ocid=scope.domain_ocid,
        user_name=request.user_name,
        external_id=request.marker,
        emails=[
            oci.identity_domains.models.UserEmails(
                value="capture@example.test", type="work", primary=True
            )
        ],
        active=True,
        delete_in_progress=False,
        urn_ietf_params_scim_schemas_oracle_idcs_extension_user_user=oci.identity_domains.models.ExtensionUserUser(
            is_federated_user=False
        ),
        urn_ietf_params_scim_schemas_oracle_idcs_extension_capabilities_user=caps,
    )
    client.list_users.return_value = SimpleNamespace(
        data=SimpleNamespace(total_results=1, resources=[user])
    )
    client.get_user.return_value = SimpleNamespace(data=user)
    client.create_user.return_value = SimpleNamespace(data=user)
    return SimpleNamespace(
        scope=scope,
        request=request,
        mail=mail,
        identity=identity,
        client=client,
        user=user,
        writer=ChildIdentityWriter(scope, identity, client, lambda: mail, transport_guard=Mock()),
    )


# Distinct purposes receive distinct stable request tokens and only their required capabilities.
@pytest.mark.parametrize("purpose", ["automation", "recovery", "owner", "member"])
def test_create_and_reconcile_exact_user(purpose):
    c = identity_case(purpose)
    password = (
        SecretStr("synthetic-strong-password-material-123456") if purpose == "recovery" else None
    )
    gate = Mock()
    binding = c.writer.create(c.request, password=password, before_send=gate)
    gate.assert_called_once()
    assert c.writer.find(c.request, binding=binding) == binding
    assert c.writer.inspect(binding, c.request) == binding
    payload = c.client.create_user.call_args.kwargs["user"]
    assert payload["emails"][0]["value"] == "capture@example.test"
    extension = "urn:ietf:params:scim:schemas:oracle:idcs:extension:user:User"
    assert payload[extension] == {
        "isFederatedUser": False,
        "bypassNotification": purpose not in {"owner", "member"},
    }
    capabilities = payload["urn:ietf:params:scim:schemas:oracle:idcs:extension:capabilities:User"]
    assert capabilities["canUseApiKeys"] == (purpose in {"automation", "owner"})
    if purpose == "owner":
        assert all(capabilities.values())
    assert capabilities["canUseConsolePassword"] == (purpose != "automation")
    assert ("password" in payload) == (purpose == "recovery")
    assert "synthetic-strong-password" not in binding.model_dump_json()
    c.client.create_user.assert_called_once()
    assert c.client.create_user.call_args.kwargs["opc_retry_token"] != str(c.request.operation_id)


# Full-capability members receive and independently verify the owner-equivalent account flags.
def test_new_member_enables_and_verifies_all_oci_account_capabilities():
    c = identity_case("member", member_full_capabilities=True)
    binding = c.writer.create(c.request, before_send=Mock(), scope_verified=True)
    payload = c.client.create_user.call_args.kwargs["user"]
    capabilities = payload["urn:ietf:params:scim:schemas:oracle:idcs:extension:capabilities:User"]
    assert len(capabilities) == 8 and all(capabilities.values())
    caps = c.user.urn_ietf_params_scim_schemas_oracle_idcs_extension_capabilities_user
    caps.can_use_api_keys = False
    with pytest.raises(ChildIdentityBlocked, match="CHILD_USER_UNVERIFIED"):
        c.writer.inspect(binding, c.request, read_guard=Mock())


# An exact acknowledged SCIM identity may appear after the create response.
def test_new_member_readback_retries_visibility_without_creating_again(monkeypatch):
    from otm.providers import read_backoff_oci

    c = identity_case("member", member_full_capabilities=True)
    binding = c.writer.create(
        c.request, before_send=Mock(), scope_verified=True, capture_receipt=Mock()
    )
    c.client.get_user.side_effect = [
        oci.exceptions.ServiceError(404, "NotFound", {}, "synthetic"),
        SimpleNamespace(data=c.user),
    ]
    monkeypatch.setattr(read_backoff_oci, "read_sleep", Mock())
    guard = Mock()
    assert (
        c.writer.inspect(binding, c.request, read_guard=guard, acknowledged_create=True) == binding
    )
    assert c.client.get_user.call_count == guard.call_count == 2
    c.client.create_user.assert_called_once()


# The member flag cannot change an operational account or bypass its purpose-based controls.
def test_full_member_capabilities_cannot_be_applied_to_automation():
    with pytest.raises(ValueError, match="CHILD_MEMBER_PROFILE_CHANGED"):
        identity_case("automation", member_full_capabilities=True)


# A wrong endpoint or owning tenancy is rejected before a directory read or account write.
@pytest.mark.parametrize(
    "damage", ["parent", "domain", "http", "host", "path", "redirect", "state"]
)
def test_child_domain_preflight(damage):
    c = identity_case()
    domain = c.identity.get_domain.return_value.data
    if damage == "parent":
        domain.compartment_id = c.scope.parent_tenancy_ocid
    elif damage == "domain":
        domain.id = "foreign"
    elif damage == "http":
        domain.url = domain.url.replace("https:", "http:")
    elif damage == "host":
        domain.url = "https://127.0.0.1"
    elif damage == "path":
        domain.url += "/private"
    elif damage == "redirect":
        c.client.base_client.endpoint = "https://idcs-" + "c" * 32 + ".identity.oraclecloud.com"
    else:
        domain.lifecycle_state = "INACTIVE"
    with pytest.raises(ChildIdentityBlocked):
        c.writer.find(c.request)
    with pytest.raises(ChildIdentityBlocked):
        c.writer.create(c.request, before_send=Mock())
    c.client.list_users.assert_not_called()
    c.client.create_user.assert_not_called()


# An exact marker still cannot authorize wrong ownership, a changed account or broader credentials.
@pytest.mark.parametrize(
    "damage",
    ["tenancy", "domain", "active", "deleting", "marker", "name", "federated", "capability", "id"],
)
def test_user_readback_binding(damage):
    c = identity_case()
    if damage in {"tenancy", "domain", "marker", "name", "id"}:
        setattr(
            c.user,
            {
                "tenancy": "tenancy_ocid",
                "domain": "domain_ocid",
                "marker": "external_id",
                "name": "user_name",
                "id": "id",
            }[damage],
            "foreign",
        )
    elif damage == "active":
        c.user.active = False
    elif damage == "deleting":
        c.user.delete_in_progress = True
    elif damage == "federated":
        c.user.urn_ietf_params_scim_schemas_oracle_idcs_extension_user_user.is_federated_user = True
    else:
        caps = c.user.urn_ietf_params_scim_schemas_oracle_idcs_extension_capabilities_user
        caps.can_use_console_password = True
    with pytest.raises(ChildIdentityBlocked):
        c.writer.find(c.request)
    with pytest.raises(ChildIdentityBlocked, match="^CHILD_USER_OUTCOME_UNKNOWN$"):
        c.writer.create(c.request, before_send=Mock())
    c.client.create_user.assert_called_once()


# Partial singleton queries are not complete evidence, and missing users do not trigger creation.
@pytest.mark.parametrize("total", [0, 2, 3])
def test_inventory_completeness(total):
    c = identity_case()
    c.client.list_users.return_value.data.total_results = total
    if total == 0:
        c.client.list_users.return_value.data.resources = []
        assert c.writer.find(c.request) is None
    else:
        with pytest.raises(ChildIdentityBlocked):
            c.writer.find(c.request)
    c.client.create_user.assert_not_called()


# Passwords remain recovery-only and a changed route or revoked callback blocks account egress.
@pytest.mark.parametrize("damage", ["password", "short", "unexpected", "mail", "authority"])
def test_identity_creation_preconditions(damage):
    c = identity_case("recovery" if damage in {"password", "short"} else "automation")
    password = (
        "unwrapped-password-material"
        if damage == "password"
        else SecretStr("short")
        if damage == "short"
        else SecretStr("synthetic-unexpected")
        if damage == "unexpected"
        else None
    )
    if damage == "mail":
        c.writer.mail_policy = lambda: MailPolicy(
            environment="local", email_override="changed@example.test"
        )
    gate = Mock(side_effect=RuntimeError("revoked") if damage == "authority" else None)
    with pytest.raises(ChildIdentityBlocked, match="^CHILD_USER_PREFLIGHT_FAILED$"):
        c.writer.create(c.request, password=password, before_send=gate)
    c.client.create_user.assert_not_called()


# Private SDK diagnostics never become user-facing errors and cannot cause an automatic retry.
def test_unknown_account_write_is_not_retried():
    c = identity_case()
    c.client.create_user.side_effect = TimeoutError("private-provider-details")
    with pytest.raises(ChildIdentityBlocked, match="^CHILD_USER_OUTCOME_UNKNOWN$"):
        c.writer.create(c.request, before_send=Mock())
    c.client.create_user.assert_called_once()
    c.client.get_user.assert_not_called()


# Neither another child binding nor a changed exact user can pass the independent inspection.
def test_inspection_cannot_retarget():
    c = identity_case()
    binding = c.writer.create(c.request, before_send=Mock())
    with pytest.raises(ChildIdentityBlocked):
        c.writer.inspect(
            binding.model_copy(update={"user_ocid": "ocid1.user.oc1..other"}), c.request
        )
    other = c.scope.model_copy(update={"tenancy_ocid": "ocid1.tenancy.oc1..other"})
    with pytest.raises(ChildIdentityBlocked):
        c.writer.inspect(binding.model_copy(update={"scope": other}), c.request)
    with pytest.raises(ValueError):
        ChildIdentityScope(
            parent_tenancy_ocid=c.scope.parent_tenancy_ocid,
            tenancy_ocid=c.scope.parent_tenancy_ocid,
            domain_ocid=c.scope.domain_ocid,
        )
    with pytest.raises(ValueError):
        ChildUserRequest.model_validate(
            {**c.request.model_dump(), "user_name": "owner@example.test"}
        )


# A mutable ownership marker is not a retained OCI identity, even when all account fields match.
def test_marker_lookup_cannot_adopt_an_unrecorded_account():
    c = identity_case()
    with pytest.raises(ChildIdentityBlocked, match="CHILD_USER_UNVERIFIED"):
        c.writer.find(c.request)
    c.client.create_user.assert_not_called()


# A route replacement while awaiting authorization blocks the password-bearing write entirely.
def test_user_mail_policy_rechecked_after_authority():
    c = identity_case()
    policy = [c.mail]
    c.writer.mail_policy = lambda: policy[0]

    # Model a mail configuration change during the final database authority check.
    def changed():
        policy[0] = MailPolicy(environment="local", email_override="changed@example.test")

    with pytest.raises(ChildIdentityBlocked, match="CHILD_USER_PREFLIGHT_FAILED"):
        c.writer.create(c.request, before_send=changed)
    c.client.create_user.assert_not_called()


# The exact immutable SCIM/OCI pair is captured before a transient independent GET can fail.
def test_identity_receipt_survives_readback_outage():
    c = identity_case()
    receipts = []
    c.client.get_user.side_effect = RuntimeError("synthetic transient read failure")
    c.writer.create(c.request, before_send=Mock(), capture_receipt=receipts.append)
    c.client.get_user.assert_not_called()
    with pytest.raises(ChildIdentityBlocked, match="CHILD_USER_UNVERIFIED"):
        c.writer.inspect(receipts[0], c.request)
    assert len(receipts) == 1 and receipts[0].scim_id == c.user.id
    c.client.get_user.side_effect = None
    assert c.writer.inspect(receipts[0], c.request) == receipts[0]
    c.client.create_user.assert_called_once()


# A failed receipt commit stops the adapter rather than verifying an untracked identity.
def test_identity_receipt_commit_failure_stops_readback():
    c = identity_case()
    with pytest.raises(ChildIdentityBlocked, match="CHILD_USER_OUTCOME_UNKNOWN"):
        c.writer.create(
            c.request, before_send=Mock(), capture_receipt=Mock(side_effect=RuntimeError())
        )
    c.client.get_user.assert_not_called()
    c.client.create_user.assert_called_once()


# Required structured names use fixed operational labels and the frozen owner display label.
@pytest.mark.parametrize(
    "purpose,label,expected",
    [
        (
            "automation",
            "Application automation",
            {
                "formatted": "OTM Application Automation",
                "givenName": "OTM Application",
                "familyName": "Automation",
            },
        ),
        (
            "recovery",
            "Recovery administrator",
            {
                "formatted": "OTM Recovery Administrator",
                "givenName": "OTM Recovery",
                "familyName": "Administrator",
            },
        ),
        (
            "owner",
            "Synthetic Middle Example",
            {
                "formatted": "Synthetic Middle Example",
                "givenName": "Synthetic Middle",
                "familyName": "Example",
            },
        ),
        ("owner", "Synthetic", {"formatted": "Synthetic", "familyName": "Synthetic"}),
        ("owner", " Synthetic ", {"formatted": " Synthetic ", "familyName": "Synthetic"}),
    ],
)
def test_user_create_supplies_required_structured_name(purpose, label, expected):
    c = identity_case(purpose)
    request = c.request.model_copy(update={"display_name": label})
    receipt = Mock()
    c.writer.create(request, before_send=Mock(), capture_receipt=receipt)
    payload = c.client.create_user.call_args.kwargs["user"]
    assert payload["name"] == expected
    assert payload["displayName"] == expected["formatted"]
    assert payload["externalId"] == request.marker
    assert payload["userName"] == request.user_name
    assert "password" not in payload
    assert c.client.create_user.call_count == 1
    c.identity.add_user_to_group.assert_not_called()


# Oversized name parts must fail before claim egress, not create another uncertain Oracle request.
@pytest.mark.parametrize(
    "label,allowed",
    [
        ("a" * 151, False),
        ("a" * 151 + " b", False),
        ("a" * 150, True),
        ("a" * 150 + " " + "b" * 10, True),
    ],
)
def test_owner_structured_name_bounds_precede_send(label, allowed):
    c = identity_case("owner")
    gate = Mock()
    request = c.request.model_copy(update={"display_name": label})
    if allowed:
        c.writer.create(request, before_send=gate, capture_receipt=Mock())
        gate.assert_called_once()
    else:
        with pytest.raises(ChildIdentityBlocked, match="CHILD_USER_PREFLIGHT_FAILED"):
            c.writer.create(request, before_send=gate, capture_receipt=Mock())
        gate.assert_not_called()
        c.client.create_user.assert_not_called()


# Only a committed operator successor UUID can replace the ordinary purpose token.
@pytest.mark.parametrize("attempt", [UUID(int=77), "not-a-uuid", 7])
def test_explicit_successor_user_token_is_typed_and_single_send(attempt):
    c = identity_case()
    gate = Mock()
    if isinstance(attempt, UUID):
        c.writer.create(c.request, before_send=gate, capture_receipt=Mock(), attempt_key=attempt)
        assert c.client.create_user.call_args.kwargs["opc_retry_token"] == str(attempt)
        assert c.client.create_user.call_count == 1
        gate.assert_called_once()
    else:
        with pytest.raises(ChildIdentityBlocked, match="CHILD_USER_PREFLIGHT_FAILED"):
            c.writer.create(c.request, before_send=gate, attempt_key=attempt)
        gate.assert_not_called()
        c.client.create_user.assert_not_called()


# Historical owners retain their capability checks without receiving a new welcome on reads.
def test_legacy_owner_readback_keeps_frozen_profile():
    c = identity_case("owner", owner_profile=None)
    binding = c.writer.create(c.request, before_send=Mock())
    assert c.writer.find(c.request, binding=binding) == binding
    assert c.writer.inspect(binding, c.request) == binding
    payload = c.client.create_user.call_args.kwargs["user"]
    extension = "urn:ietf:params:scim:schemas:oracle:idcs:extension:user:User"
    assert payload[extension]["bypassNotification"] is True
    assert "owner_profile" not in c.request.model_dump(mode="json")
    c.client.create_user.assert_called_once()


# New owners require the exact routed primary contact and all capabilities on independent readback.
@pytest.mark.parametrize(
    "damage", [None, "secondary", "missing", "duplicate", "primary", "type", "email", "capability"]
)
def test_owner_email_profile_independent_readback(damage):
    c = identity_case("owner")
    binding = c.writer.create(c.request, before_send=Mock())
    c.client.reset_mock()
    if damage in {None, "secondary"}:
        if damage == "secondary":
            c.user.emails.append(
                oci.identity_domains.models.UserEmails(
                    value="secondary@example.test", type="recovery", primary=False
                )
            )
        assert c.writer.inspect(binding, c.request) == binding
        assert c.writer.find(c.request, binding=binding) == binding
        c.client.create_user.assert_not_called()
        return
    if damage == "missing":
        c.user.emails = []
    elif damage == "duplicate":
        c.user.emails *= 2
    elif damage == "primary":
        c.user.emails[0].primary = False
    elif damage == "type":
        c.user.emails[0].type = "home"
    elif damage == "email":
        c.user.emails[0].value = "unapproved@example.test"
    else:
        caps = c.user.urn_ietf_params_scim_schemas_oracle_idcs_extension_capabilities_user
        caps.can_use_api_keys = False
    with pytest.raises(ChildIdentityBlocked):
        c.writer.inspect(binding, c.request)
    with pytest.raises(ChildIdentityBlocked):
        c.writer.find(c.request, binding=binding)
    c.client.create_user.assert_not_called()


# Owner login stays original while non-production delivery uses the guarded capture address.
@pytest.mark.parametrize("environment", ["local", "staging", "production"])
def test_owner_login_and_welcome_contact_follow_environment(environment):
    c = identity_case("owner")
    policy = MailPolicy(
        environment=environment,
        **({} if environment == "production" else {"email_override": "capture@example.test"}),
    )
    request = c.request.model_copy(update={"contact": policy.route("owner@example.test")})
    c.writer.mail_policy = lambda: policy
    c.user.emails[0].value = request.contact.effective_email
    c.writer.create(request, before_send=Mock())
    payload = c.client.create_user.call_args.kwargs["user"]
    assert payload["userName"] == "owner@example.test"
    assert payload["emails"][0]["value"] == (
        "owner@example.test" if environment == "production" else "capture@example.test"
    )
    c.identity.add_user_to_group.assert_not_called()


# Forged owner profiles cannot expand operational accounts or replace the original login identity.
@pytest.mark.parametrize("damage", ["purpose", "name", "email"])
def test_owner_profile_rejects_forged_identity(damage):
    c = identity_case("owner")
    data = c.request.model_dump()
    if damage == "purpose":
        data["purpose"] = "recovery"
    elif damage == "name":
        data["user_name"] = "other@example.test"
    else:
        data["contact"] = c.mail.route(None)
    with pytest.raises(ValueError):
        ChildUserRequest.model_validate(data)


# The retryable signal applies only to an actual CreateUser 429, never a late read or ACK failure.
@pytest.mark.parametrize("failure", ["create_429", "create_500", "capture_429"])
def test_create_throttling_classification_is_confined_to_the_oci_write(failure):
    c = identity_case("recovery")
    status = 500 if failure == "create_500" else 429
    service_error = oci.exceptions.ServiceError(status, "Synthetic", {}, "synthetic private body")
    capture = Mock()
    if failure == "capture_429":
        capture.side_effect = service_error
    else:
        c.client.create_user.side_effect = service_error
    gate = Mock()
    with pytest.raises(ChildIdentityBlocked) as raised:
        c.writer.create(c.request, before_send=gate, capture_receipt=capture, scope_verified=True)
    assert isinstance(raised.value, ChildUserCreateThrottled) == (failure == "create_429")
    assert "private" not in str(raised.value)
    c.client.create_user.assert_called_once()
    gate.assert_called_once()
