"""Pilot evidence binds the original exposure window and replacement versions independently."""

from datetime import timedelta
from uuid import uuid4

import pytest
from test_onboarding_password_oci import password_case

from otm.providers.onboarding_console_oci import (
    KEYS,
    ChildConsoleApplied,
    ChildConsoleObject,
    ConsoleRuleReference,
)
from otm.tenancies.pilot_oci_contracts import (
    ChildRecoveryReplacementInput,
    ChildRecoveryReplacementReceipt,
    OciPilotApproval,
    OciPilotObservation,
    OciPilotStarted,
)


# Keep the same native recovery subject and immutable operation-owned Vault references in each case.
def pilot_case():
    c = password_case()
    c.objects = tuple(
        ChildConsoleObject(
            scope=c.subject.scope,
            logical_key=key,
            resource_id=f"{index:032x}",
            object_ocid="ocid1.synthetic.oc1.." + key,
            payload_hash="b" * 64,
        )
        for index, key in enumerate(KEYS, 1)
    )
    c.console = ChildConsoleApplied(
        scope=c.subject.scope,
        revision='W/"synthetic-revision"',
        rules=tuple(
            ConsoleRuleReference(value=obj.resource_id, sequence=index)
            for index, obj in enumerate(c.objects[-2:], 1)
        ),
    )
    c.started = OciPilotStarted(
        operation_id=c.request.operation_id,
        intent_event_id=uuid4(),
        preview_hash="a" * 64,
        recovery=c.subject,
        reference=c.inputs.credential,
        policy_fingerprint="b" * 64,
        console=c.console,
        console_objects=c.objects,
        started_at=c.clock(),
        remediation_due_at=c.clock() + timedelta(hours=4),
        client_request_key=uuid4(),
        request_hash="c" * 64,
    )
    c.candidate = c.inputs.credential.model_copy(update={"version_number": 3})
    c.values = dict(
        request=c.request, subject=c.subject, previous=c.inputs.credential, material_digest="d" * 64
    )
    return c


# Keep accepted observations tied to one synthetic immutable start and distinct child account.
def reported_pilot(c):
    c.event_id = uuid4()
    c.control = c.subject.model_copy(
        update={
            "purpose": "owner",
            "user_ocid": "ocid1.user.oc1..syntheticactivation",
            "scim_id": "f" * 32,
        }
    )
    return OciPilotApproval(
        operation_id=c.request.operation_id,
        intent_event_id=c.started.intent_event_id,
        started_event_id=c.event_id,
        preview_hash=c.started.preview_hash,
        allowed=OciPilotObservation(observed_at=c.clock(), outcome="allowed_recovery_login"),
        denied=OciPilotObservation(observed_at=c.clock(), outcome="network_policy_denial"),
        mfa=OciPilotObservation(observed_at=c.clock(), outcome="non_recovery_mfa"),
        non_recovery_user_ocid=c.control.user_ocid,
        session_closed=True,
        cleanup_confirmed=True,
        client_request_key=uuid4(),
        request_hash="e" * 64,
    )


# Exact policy objects and order are necessary before any operator can be sent to Vault Console.
@pytest.mark.parametrize("damage", ["scope", "missing", "duplicate", "foreign", "rule", "order"])
def test_pilot_start_requires_complete_scoped_console_graph(damage):
    c = pilot_case()
    data = c.started.model_dump()
    foreign = c.subject.scope.model_copy(update={"domain_ocid": "ocid1.domain.oc1..foreign"})
    if damage == "scope":
        data["console"] = c.console.model_copy(update={"scope": foreign})
    elif damage == "missing":
        data["console_objects"] = c.objects[:-1]
    elif damage == "duplicate":
        data["console_objects"] = c.objects + (c.objects[0],)
    elif damage == "foreign":
        data["console_objects"] = (c.objects[0].model_copy(update={"scope": foreign}),) + c.objects[
            1:
        ]
    elif damage == "rule":
        data["console"] = c.console.model_copy(update={"rules": c.console.rules[::-1]})
    else:
        data["console"] = c.console.model_copy(
            update={
                "rules": tuple(rule.model_copy(update={"sequence": 3}) for rule in c.console.rules)
            }
        )
    with pytest.raises(ValueError, match="OCI_RECOVERY_PILOT_"):
        OciPilotStarted.model_validate(data)


# Replayed, foreign, stale-policy and future reports never convert consent into cleanup authority.
@pytest.mark.parametrize(
    "damage",
    [
        None,
        "event",
        "operation",
        "intent",
        "preview",
        "policy",
        "object_payload",
        "object_missing",
        "fingerprint",
        "domain",
        "user",
        "same_user",
        "same_scim",
        "purpose",
        "automation",
        "early",
        "deadline",
        "before_start",
        "future",
    ],
)
def test_pilot_approval_binds_start_policy_child_and_original_deadline(damage):
    c = pilot_case()
    approval = reported_pilot(c)
    context = dict(
        started_event_id=c.event_id,
        console=c.console,
        console_objects=c.objects,
        policy_fingerprint=c.started.policy_fingerprint,
        non_recovery=c.control,
        at=c.clock(),
    )
    if damage == "event":
        context["started_event_id"] = uuid4()
    elif damage in {"operation", "intent", "preview"}:
        field = {
            "operation": "operation_id",
            "intent": "intent_event_id",
            "preview": "preview_hash",
        }[damage]
        approval = approval.model_copy(update={field: "f" * 64 if damage == "preview" else uuid4()})
    elif damage == "policy":
        context["console"] = c.console.model_copy(update={"revision": "changed"})
    elif damage == "object_payload":
        context["console_objects"] = (
            c.objects[0].model_copy(update={"payload_hash": "e" * 64}),
        ) + c.objects[1:]
    elif damage == "object_missing":
        context["console_objects"] = c.objects[:-1]
    elif damage == "fingerprint":
        context["policy_fingerprint"] = "e" * 64
    elif damage == "domain":
        context["non_recovery"] = c.control.model_copy(
            update={
                "scope": c.control.scope.model_copy(
                    update={"domain_ocid": "ocid1.domain.oc1..foreign"}
                )
            }
        )
    elif damage in {"user", "same_user", "same_scim", "purpose", "automation"}:
        field, value = {
            "user": ("user_ocid", "ocid1.user.oc1..different"),
            "same_user": ("user_ocid", c.subject.user_ocid),
            "same_scim": ("scim_id", c.subject.scim_id),
            "purpose": ("purpose", "recovery"),
            "automation": ("purpose", "automation"),
        }[damage]
        context["non_recovery"] = c.control.model_copy(update={field: value})
        if damage == "same_user":
            approval = approval.model_copy(update={"non_recovery_user_ocid": value})
    elif damage == "early":
        context["at"] -= timedelta(seconds=1)
    elif damage == "deadline":
        context["at"] = c.started.remediation_due_at
    elif damage in {"before_start", "future"}:
        approval = approval.model_copy(
            update={
                "denied": approval.denied.model_copy(
                    update={
                        "observed_at": c.clock()
                        + timedelta(seconds=-1 if damage == "before_start" else 1)
                    }
                )
            }
        )
    if damage:
        with pytest.raises(ValueError, match="OCI_RECOVERY_PILOT_CONTEXT_CHANGED"):
            approval.require_context(c.started, **context)
    else:
        assert approval.require_context(c.started, **context) == approval


# No freeform diagnostic or credential-shaped string is accepted into immutable pilot reports.
def test_pilot_observation_rejects_freeform_correlations():
    c = pilot_case()
    with pytest.raises(ValueError):
        OciPilotObservation(
            observed_at=c.clock(), outcome="network_policy_denial", correlation="raw-value"
        )


# Retry preserves the original exposure deadline; malformed custody cannot create a pilot record.
@pytest.mark.parametrize("damage", [None, "purpose", "binding", "deadline", "public_user"])
def test_pilot_start_binds_original_recovery_version_and_four_hours(damage):
    c = pilot_case()
    data = c.started.model_dump()
    if damage == "purpose":
        data["reference"] = c.inputs.credential.model_copy(
            update={
                "binding": c.inputs.credential.binding.model_copy(
                    update={"purpose": "automation-key"}
                )
            }
        )
    elif damage == "binding":
        data["reference"] = c.inputs.credential.model_copy(
            update={
                "binding": c.inputs.credential.binding.model_copy(update={"credential_id": uuid4()})
            }
        )
    elif damage == "deadline":
        data["remediation_due_at"] += timedelta(seconds=1)
    elif damage == "public_user":
        data["recovery"] = c.subject.model_copy(update={"purpose": "owner"})
    if damage:
        with pytest.raises(ValueError):
            OciPilotStarted.model_validate(data)
    else:
        assert OciPilotStarted.model_validate(data) == c.started
        assert c.password.get_secret_value() not in c.started.model_dump_json()


# Reports name distinct observed outcomes and identify a separate MFA user.
@pytest.mark.parametrize("damage", [None, "allowed", "denied", "mfa", "user", "session", "cleanup"])
def test_pilot_report_uses_explicit_distinct_observed_outcomes(damage):
    c = pilot_case()
    data = dict(
        operation_id=c.request.operation_id,
        intent_event_id=c.started.intent_event_id,
        started_event_id=uuid4(),
        preview_hash=c.started.preview_hash,
        allowed=OciPilotObservation(observed_at=c.clock(), outcome="allowed_recovery_login"),
        denied=OciPilotObservation(observed_at=c.clock(), outcome="network_policy_denial"),
        mfa=OciPilotObservation(observed_at=c.clock(), outcome="non_recovery_mfa"),
        non_recovery_user_ocid="ocid1.user.oc1..syntheticactivation",
        session_closed=True,
        cleanup_confirmed=True,
        client_request_key=uuid4(),
        request_hash="e" * 64,
    )
    if damage in {"allowed", "denied", "mfa"}:
        data[damage] = data[damage].model_copy(
            update={
                "outcome": "allowed_recovery_login"
                if damage != "allowed"
                else "network_policy_denial"
            }
        )
    elif damage == "user":
        data["non_recovery_user_ocid"] = "https://example.test/other"
    elif damage == "session":
        data["session_closed"] = False
    elif damage == "cleanup":
        data["cleanup_confirmed"] = False
    if damage:
        with pytest.raises(ValueError):
            OciPilotApproval.model_validate(data)
    else:
        value = OciPilotApproval.model_validate(data)
        assert value.allowed.outcome != value.denied.outcome
        assert c.password.get_secret_value() not in value.model_dump_json()


# Both forward phases retain the precommitted digest; no caller can switch secret or user purpose.
@pytest.mark.parametrize("action", ["stage", "promote"])
@pytest.mark.parametrize(
    "damage", [None, "request", "subject", "marker", "binding", "candidate", "version"]
)
def test_replacement_input_requires_one_original_recovery_identity(action, damage):
    c = pilot_case()
    data = {**c.values, "action": action, "candidate": c.candidate if action == "promote" else None}
    if damage == "request":
        data["request"] = c.request.model_copy(update={"purpose": "owner"})
    elif damage == "subject":
        data["subject"] = c.subject.model_copy(update={"purpose": "owner"})
    elif damage == "marker":
        data["subject"] = c.subject.model_copy(update={"external_id": "other"})
    elif damage == "binding":
        data["previous"] = c.inputs.credential.model_copy(
            update={
                "binding": c.inputs.credential.binding.model_copy(update={"credential_id": uuid4()})
            }
        )
    elif damage == "candidate":
        data["candidate"] = None if action == "promote" else c.candidate
    elif damage == "version":
        if action == "stage":
            data["candidate"] = c.candidate
        else:
            data["candidate"] = c.candidate.model_copy(update={"version_number": 1})
    if damage:
        with pytest.raises(ValueError):
            ChildRecoveryReplacementInput.model_validate(data)
    else:
        value = ChildRecoveryReplacementInput.model_validate(data)
        assert value.previous == c.inputs.credential and value.material_digest == "d" * 64


# Acknowledged staging and verified CURRENT receipts both require a strictly newer stable secret.
@pytest.mark.parametrize("damage", [None, "purpose", "binding", "secret", "version"])
def test_replacement_receipts_cannot_retarget_custody(damage):
    c = pilot_case()
    data = dict(
        action="staged",
        subject=c.subject,
        previous=c.inputs.credential,
        candidate=c.candidate,
        material_digest="d" * 64,
    )
    if damage == "purpose":
        data["subject"] = c.subject.model_copy(update={"purpose": "automation"})
    elif damage == "binding":
        data["candidate"] = c.candidate.model_copy(
            update={"binding": c.candidate.binding.model_copy(update={"credential_id": uuid4()})}
        )
    elif damage == "secret":
        data["candidate"] = c.candidate.model_copy(
            update={"secret_ocid": c.candidate.secret_ocid + "other"}
        )
    elif damage == "version":
        data["candidate"] = c.candidate.model_copy(update={"version_number": 1})
    if damage:
        with pytest.raises(ValueError):
            ChildRecoveryReplacementReceipt.model_validate(data)
    else:
        assert ChildRecoveryReplacementReceipt.model_validate(data).candidate.version_number == 3
