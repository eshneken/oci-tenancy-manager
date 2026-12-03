"""Concrete child user, assignment and password phases over existing durable setup steps."""

from otm.operations.contracts import canonical_hash
from otm.providers.onboarding_access_oci import ChildAccessWriter
from otm.providers.onboarding_password_oci import (
    authenticate_recovery_password,
    install_recovery_password,
    read_installed_recovery_password,
    read_recovery_password_state,
)
from otm.tenancies.setup_oci_contracts import ChildSetupPlan
from otm.tenancies.setup_oci_inputs import ChildAccessInput, ChildPasswordCheckInput
from otm.tenancies.setup_oci_policy import user_input


# Create the active user pending setup; a separate claimed PUT installs its recovery password.
def establish_child_user(steps, identifier, intent, users, purpose, *, preparation=None):
    frozen = user_input(intent, identifier, purpose, preparation=preparation)
    prerequisites = {
        "automation": (),
        "recovery": ("oci:access:automation:key",),
        "owner": ("oci:set_recovery_password", "oci:console:policy"),
    }[purpose]
    plan = ChildSetupPlan(
        step_key="oci:user:" + purpose,
        scope=users.scope,
        inputs=frozen,
        input_hash=canonical_hash(frozen.model_dump(mode="json")),
        prerequisites=prerequisites,
    )

    # The callback receives authenticated frozen inputs, never a mutable employee/profile lookup.
    def mutate(inputs, *, before_send, capture_receipt):
        return users.create(
            inputs.request,
            password=None,
            before_send=before_send,
            capture_receipt=capture_receipt,
        )

    return steps.run(
        identifier,
        plan,
        mutate=mutate,
        verify=lambda receipt: users.inspect(receipt, frozen.request),
    )


# Each exact membership, direct role and public key has its own durable claim and provider identity.
def grant_child_access(
    steps, identifier, users, frozen_user, subject, targets, kind, *, public_key=None
):
    inputs = ChildAccessInput(
        request=frozen_user.request,
        subject=subject,
        targets=targets,
        access_kind=kind,
        public_key=public_key,
    )
    previous = {
        "group": "oci:user:" + subject.purpose,
        "role": f"oci:access:{subject.purpose}:group",
        "key": f"oci:access:{subject.purpose}:role",
    }[kind]
    plan = ChildSetupPlan(
        step_key=f"oci:access:{subject.purpose}:{kind}",
        scope=users.scope,
        inputs=inputs,
        input_hash=canonical_hash(inputs.model_dump(mode="json")),
        prerequisites=(previous,),
    )
    writer = ChildAccessWriter(users)

    # SDK selection is derived from the same planned kind and original bound subject/targets.
    def mutate(frozen, *, before_send, capture_receipt):
        return writer.create(
            frozen.access_kind,
            frozen.subject,
            frozen.request,
            frozen.targets,
            before_send=before_send,
            capture_receipt=capture_receipt,
            public_pem=frozen.public_key,
        )

    return steps.run(
        identifier,
        plan,
        mutate=mutate,
        verify=lambda receipt: writer.read(receipt, inputs.request, public_pem=inputs.public_key),
    )


# A claimed authentication happens once; accepted proof resumes only account-state GETs on replay.
def verify_recovery_credential(steps, identifier, users, frozen_user, subject, vault):
    inputs = ChildPasswordCheckInput(user=frozen_user, subject=subject)
    plan = ChildSetupPlan(
        step_key="oci:verify_recovery",
        scope=users.scope,
        inputs=inputs,
        input_hash=canonical_hash(inputs.model_dump(mode="json")),
        prerequisites=("oci:console:policy",),
    )

    # The final authority callback precedes the one password-bearing authentication request.
    def mutate(frozen, *, before_send, capture_receipt):
        return authenticate_recovery_password(
            users,
            frozen.subject,
            frozen.user,
            vault,
            steps.authority.clock,
            before_send=before_send,
            capture_receipt=capture_receipt,
        )

    return steps.run(
        identifier,
        plan,
        mutate=mutate,
        verify=lambda proof: read_recovery_password_state(users, proof, inputs.user.request),
    )


# Install permanent custody after creating the active recovery user pending setup.
def install_recovery_credential(steps, identifier, users, frozen_user, subject, vault):
    inputs = ChildPasswordCheckInput(kind="password_install", user=frozen_user, subject=subject)
    plan = ChildSetupPlan(
        step_key="oci:set_recovery_password",
        scope=users.scope,
        inputs=inputs,
        input_hash=canonical_hash(inputs.model_dump(mode="json")),
        prerequisites=("oci:access:recovery:role",),
    )

    # Capture the accepted exact-user write before readback; an unknown response cannot resend.
    def mutate(frozen, *, before_send, capture_receipt):
        return install_recovery_password(
            users,
            frozen.subject,
            frozen.user,
            vault,
            steps.authority.clock,
            before_send=before_send,
            capture_receipt=capture_receipt,
        )

    return steps.run(
        identifier,
        plan,
        mutate=mutate,
        verify=lambda receipt: read_installed_recovery_password(
            users, receipt, inputs.user.request
        ),
    )
