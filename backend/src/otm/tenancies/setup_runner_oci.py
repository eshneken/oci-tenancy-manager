"""Compose the existing receipted OCI user, custody, recovery and baseline phases in order."""

from otm.providers.onboarding_baseline_oci import ChildBaselineScope
from otm.providers.onboarding_bootstrap_oci import ChildBootstrapHandoff, inspect_child_bootstrap
from otm.providers.onboarding_password_oci import read_accepted_recovery_installation
from otm.providers.read_backoff_oci import retry_read
from otm.tenancies.baseline_setup_oci import apply_child_baseline
from otm.tenancies.bootstrap_oci import OciBootstrapPreparation
from otm.tenancies.console_setup_oci import apply_child_console
from otm.tenancies.identity_setup_oci import (
    establish_child_user,
    grant_child_access,
    install_recovery_credential,
)
from otm.tenancies.setup_oci_policy import approved_context, user_input


# Use the exact approved bootstrap identity for the entire setup, including replayed phases.
# Every helper owns its existing claim/receipt boundary; no provider call holds a SQL transaction.
def establish_child_setup(
    steps, identifier, expected_handoff, vault, oracle_mail, discovery, baseline_factory
):
    authority = steps.authority
    with steps.engine.begin() as connection:
        row = dict(authority._locked(connection, identifier))
        if row["wait_reason"] != "oci_setup" or row["state"] not in {
            "queued",
            "running",
            "needs_attention",
        }:
            raise ValueError("OCI_BOOTSTRAP_SETUP_PHASE_REQUIRED")
        intent = authority._intent(connection, row, writing=False)
        _, handoff = approved_context(connection, steps.workspace, row, intent)
        if handoff != expected_handoff:
            raise ValueError("OCI_SETUP_HANDOFF_CHANGED")
    bootstrap_revision = row["revision"]
    bootstrap = OciBootstrapPreparation(authority, vault)
    with steps.engine.begin() as connection:
        prepared = bootstrap._evidence(connection, bootstrap._step(connection, identifier))
    selected = ChildBootstrapHandoff(
        tenancy_ocid=handoff.scope.tenancy_ocid,
        bootstrap_user_ocid=handoff.bootstrap_user_ocid,
        activation_user_ocid=handoff.activation_user_ocid,
    )

    # Recheck current approval before each delayed read of private bootstrap material.
    def inspect_current_bootstrap():
        with steps.engine.begin() as connection:
            current = authority._locked(connection, identifier)
            current_intent = authority._intent(connection, current, writing=False)
            _, current_handoff = approved_context(
                connection, steps.workspace, current, current_intent
            )
            if (
                current["revision"] != bootstrap_revision
                or current["current_intent_event_id"] != row["current_intent_event_id"]
                or current["wait_reason"] != "oci_setup"
                or current["state"] not in {"queued", "running", "needs_attention"}
                or current_handoff != handoff
            ):
                raise ValueError("OCI_SETUP_HANDOFF_CHANGED")

    observed, users = retry_read(
        lambda: inspect_child_bootstrap(
            handoff.child, selected, prepared, vault, oracle_mail, discovery
        ),
        guard=inspect_current_bootstrap,
    )
    if observed != handoff:
        raise ValueError("OCI_SETUP_HANDOFF_CHANGED")
    subject = establish_child_user(steps, identifier, intent, users, "automation")
    if subject is None:
        return None
    frozen = user_input(intent, identifier, "automation")
    for kind in ("group", "role"):
        if (
            grant_child_access(
                steps, identifier, users, frozen, subject, handoff.administrator_targets, kind
            )
            is None
        ):
            return None
    prepared = OciBootstrapPreparation(authority, vault, purpose="automation-key").run(identifier)
    if prepared is None or prepared.safe_code != "OCI_BOOTSTRAP_VERIFIED":
        return None
    if (
        grant_child_access(
            steps,
            identifier,
            users,
            frozen,
            subject,
            handoff.administrator_targets,
            "key",
            public_key=prepared.preparation.public_key.public_pem,
        )
        is None
    ):
        return None

    # Permanent authentication is deferred to consent-gated finalization; bootstrap remains the
    # only setup writer. Existing accepted steps retain their receipts and are never resent.
    prepared = OciBootstrapPreparation(authority, vault, purpose="recovery-password").run(
        identifier
    )
    if prepared is None or prepared.safe_code != "OCI_BOOTSTRAP_VERIFIED":
        return None
    recovery = establish_child_user(
        steps, identifier, intent, users, "recovery", preparation=prepared
    )
    if recovery is None:
        return None
    frozen = user_input(intent, identifier, "recovery", preparation=prepared)
    for kind in ("group", "role"):
        if (
            grant_child_access(
                steps, identifier, users, frozen, recovery, handoff.administrator_targets, kind
            )
            is None
        ):
            return None
    password = install_recovery_credential(steps, identifier, users, frozen, recovery, vault)
    if password is None:
        return None
    desired = steps.recovery_policy()
    if desired is None or desired.fingerprint != intent.recovery_console_fingerprint:
        raise ValueError("OCI_CONSOLE_POLICY_CHANGED")
    if (
        apply_child_console(
            steps,
            identifier,
            users,
            recovery,
            desired,
            administrator_targets=handoff.administrator_targets,
            environment=intent.oci_resource_environment,
            temporary_owner=handoff.bootstrap_scim_id,
        )
        is None
    ):
        return None
    steps.observe_read(
        identifier, lambda: read_accepted_recovery_installation(users, password, frozen, vault)
    )
    owner = establish_child_user(steps, identifier, intent, users, "owner")
    if owner is None:
        return None
    owner_input = user_input(intent, identifier, "owner")
    for kind in ("group", "role"):
        if (
            grant_child_access(
                steps, identifier, users, owner_input, owner, handoff.administrator_targets, kind
            )
            is None
        ):
            return None
    scope = ChildBaselineScope(
        parent_tenancy_ocid=handoff.scope.parent_tenancy_ocid,
        tenancy_ocid=handoff.scope.tenancy_ocid,
        environment=intent.oci_resource_environment,
        billing_currency=intent.oci_billing_currency,
    )
    baseline = apply_child_baseline(
        steps,
        identifier,
        handoff.scope,
        scope,
        intent.baseline,
        lambda selected_scope, selected_baseline: baseline_factory(
            users, selected_scope, selected_baseline
        ),
    )
    if baseline is None:
        return None
    # Installation readback does not claim authentication; reject a reset or changed CURRENT.
    steps.observe_read(
        identifier, lambda: read_accepted_recovery_installation(users, password, frozen, vault)
    )
    return users, recovery, owner, password, baseline
