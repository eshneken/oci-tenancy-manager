"""Concrete identity phases retain accepted evidence and fence generated-password authentication."""

import json

import pytest
from test_onboarding_access_oci import access_case
from test_onboarding_identity_oci import identity_case
from test_onboarding_password_oci import password_case
from test_setup_oci import setup_case

from otm.tenancies.identity_setup_oci import (
    establish_child_user,
    grant_child_access,
    verify_recovery_credential,
)
from otm.tenancies.setup_oci import ChildSetupBlocked
from otm.tenancies.setup_oci_policy import user_input


# Actual user adapters receive the frozen request; no password is selected for automation or owners.
@pytest.mark.parametrize(
    "purpose,profile", [("automation", None), ("owner", None), ("owner", "email-1")]
)
def test_identity_recipe_creates_exact_user_once_and_replays(purpose, profile):
    c, p = setup_case(), identity_case(purpose, owner_profile=profile)
    if profile:
        c.intent = c.intent.model_copy(update={"oci_owner_profile": profile})
    frozen = user_input(c.intent, c.identifier, purpose)
    p.user.user_name, p.user.external_id = frozen.request.user_name, frozen.request.marker
    p.user.emails[0].value = frozen.request.contact.effective_email
    result = establish_child_user(c.kernel, c.identifier, c.intent, p.writer, purpose)
    assert result.purpose == purpose and result.user_name == frozen.request.user_name
    assert establish_child_user(c.kernel, c.identifier, c.intent, p.writer, purpose) == result
    p.client.create_user.assert_called_once()
    assert "password" not in p.client.create_user.call_args.kwargs["user"]


# Native membership, direct role and public upload use three exact kinds with independent receipts.
@pytest.mark.parametrize("kind", ["group", "role", "key"])
def test_identity_recipe_grants_exact_access_and_replays(kind):
    c, p = setup_case(), access_case()
    frozen = user_input(c.intent, c.identifier, "automation")
    result = grant_child_access(
        c.kernel,
        c.identifier,
        p.writer,
        frozen,
        p.binding,
        p.targets,
        kind,
        public_key=p.pem if kind == "key" else None,
    )
    assert result.kind == kind
    assert (
        grant_child_access(
            c.kernel,
            c.identifier,
            p.writer,
            frozen,
            p.binding,
            p.targets,
            kind,
            public_key=p.pem if kind == "key" else None,
        )
        == result
    )
    sdk = {
        "group": p.identity.add_user_to_group,
        "role": p.client.create_grant,
        "key": p.identity.upload_api_key,
    }[kind]
    sdk.assert_called_once()


# Password acceptance is persisted before state GETs, so an outage never replays authentication.
def test_password_recipe_resumes_only_state_get_after_accepted_authentication():
    c, p = setup_case(), password_case()
    original = p.client.base_client.call_api.side_effect
    fail = True

    # The first state read fails after the durable authenticator receipt has already committed.
    def call(path, method, **kwargs):
        nonlocal fail
        if method == "GET" and fail and any(m == "POST" for _, m, _ in p.calls):
            fail = False
            raise TimeoutError()
        return original(path, method, **kwargs)

    p.client.base_client.call_api.side_effect = call
    proof = verify_recovery_credential(
        c.kernel, c.identifier, p.writer, p.inputs, p.subject, p.vault
    )
    assert (
        verify_recovery_credential(c.kernel, c.identifier, p.writer, p.inputs, p.subject, p.vault)
        == proof
    )
    assert proof.subject == p.subject
    assert sum(method == "POST" for _, method, _ in p.calls) == 1
    assert c.steps["oci:verify_recovery"]["state"] == "verified"


# Unknown authentication and bad generated material never trigger a second password-bearing POST.
@pytest.mark.parametrize("sent", [False, True])
def test_password_recipe_holds_failed_authentication_without_replay(sent):
    c, p = setup_case(), password_case()
    if sent:
        original = p.client.base_client.call_api.side_effect

        # The state GET succeeds before the only credential-bearing POST loses its response.
        def lost_response(path, method, **kwargs):
            if method == "POST":
                raise TimeoutError()
            return original(path, method, **kwargs)

        p.client.base_client.call_api.side_effect = lost_response
    else:
        p.inputs = p.inputs.model_copy(update={"material_digest": "0" * 64})
    assert (
        verify_recovery_credential(c.kernel, c.identifier, p.writer, p.inputs, p.subject, p.vault)
        is None
    )
    assert (
        verify_recovery_credential(c.kernel, c.identifier, p.writer, p.inputs, p.subject, p.vault)
        is None
    )
    assert c.steps["oci:verify_recovery"]["last_outcome"]["safe_code"] == (
        "OCI_SETUP_UNCERTAIN" if sent else "OCI_SETUP_NOT_SENT"
    )
    assert p.client.base_client.call_api.call_count == (2 if sent else 0)


# Withdrawal applies only to the obsolete authentication requirement, never user or baseline writes.
def test_only_password_authentication_requirement_can_be_marked_not_required():
    from otm.tenancies.setup_oci_contracts import ChildSetupEvidence

    c, p = setup_case(), password_case()
    p.inputs = p.inputs.model_copy(update={"material_digest": "0" * 64})
    verify_recovery_credential(c.kernel, c.identifier, p.writer, p.inputs, p.subject, p.vault)
    original = c.steps["oci:verify_recovery"]["last_outcome"]
    retired = {**original, "safe_code": "OCI_SETUP_NOT_REQUIRED"}
    disposition = ChildSetupEvidence.model_validate_json(json.dumps(retired))
    assert disposition.receipt is None
    unsafe = {**retired, "plan": c.plan.model_dump(mode="json")}
    with pytest.raises(ValueError, match="OCI_SETUP_REQUIREMENT_CHANGED"):
        ChildSetupEvidence.model_validate_json(json.dumps(unsafe))
    step = c.steps["oci:verify_recovery"]
    event = c.authority._audit(c.connection, c.row, disposition)
    step.update(last_outcome=disposition.model_dump(mode="json"), evidence_event_id=event)
    with pytest.raises(ChildSetupBlocked, match="OCI_SETUP_ATTEMPT_CHANGED"):
        c.kernel.publish(disposition, p.subject)
