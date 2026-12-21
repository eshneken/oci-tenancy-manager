"""Run an exact OCI owner promotion, then apply the former owner's chosen disposition."""

from types import SimpleNamespace

from otm.providers import shared_member_policy_oci as policy
from otm.providers.onboarding_access_oci import ChildAccessWriter
from otm.providers.onboarding_identity_oci import ChildUserBinding, ChildUserRequest
from otm.providers.owner_transfer_oci import (
    existing_adopted_administrator_grant,
    prove_owner_access,
    revoke_owner_assignment,
    verify_owner_assignments_absent,
    verify_owner_subject,
    verify_root_administration_policy,
)
from otm.providers.shared_member_retirement_oci import (
    adopted_member_identity,
    delete_member_identity,
    require_member_identity,
    retire_adopted_member,
    verify_member_absent,
)
from otm.tenancies.import_contracts import AdoptedIdentity, stored_import
from otm.tenancies.owner_transfer_source_oci import current_owner_access


# Restore saved acknowledgements on replay and never repeat an unresolved provider write.
def run_owner_transfer(
    worker,
    identifier,
    intent,
    child,
    former,
    recipient,
    receipts,
    grants,
    policy_id,
    *,
    retained=None,
):
    (plan,) = intent.associations
    assignment = SimpleNamespace(**child, tenancy_id=child["id"])
    genesis, _ = worker.runtime.source(worker.runtime._configuration_signer(assignment))
    targets = genesis.signer.group.targets
    if targets.scope.domain_ocid != plan.recipient_domain_ocid:
        raise ValueError("OCI_OWNER_TRANSFER_DOMAIN_CHANGED")
    former_import = getattr(plan, "imported_access", None)
    recipient_import = getattr(plan, "recipient_imported_access", None)
    protected = (genesis.signer.subject, genesis.recovery.subject)
    if former_import is None:
        with worker.engine.begin() as connection:
            outgoing, old_group, old_role = current_owner_access(connection, genesis, former)

    # The workspace, child, both people and signing generation remain fenced before every call.
    def guard():
        with worker.engine.begin() as connection:
            worker._context(connection, identifier)

    identity, users, current = worker.runtime.shared_member_clients(assignment, guard, domain=True)
    writer = ChildAccessWriter(users, read_guard=current)

    # The provider transport records its send before a write can leave the process.
    def fence(key):
        current()
        worker._checkpoint(identifier, key, None, {"sent": True}, sending=True)

    # Store only closed, exact provider acknowledgements.
    def capture(key, value, *, prior=None):
        worker._checkpoint(
            identifier, key, {"sent": True} if prior is None else prior, {"ack": value}
        )

    root_policy = verify_root_administration_policy(identity, targets.scope, current)
    writer.verify_targets(targets, scope_verified=True)
    if (
        former_import is None
        and plan.former_owner_disposition == "remove"
        and not receipts.get("outgoing")
    ):
        verify_owner_subject(users, outgoing, current)
    if recipient_import is not None:
        recipient = adopted_member_identity(
            users, recipient_import, protected, current, purpose="member"
        )
    previous = desired = None
    if recipient is not None and retained is None and recipient_import is None:
        expected = (recipient.user_ocid, plan.recipient_compartment_ocid)
        if not policy_id or grants.count(expected) != 1:
            raise ValueError("OCI_OWNER_TRANSFER_SHARED_POLICY_UNVERIFIED")
        previous = policy.consolidated_statements(grants)
        desired = (
            policy.consolidated_statements(item for item in grants if item != expected)
            or policy.VACANT_STATEMENTS
        )
        etag = (
            policy.preflight_policy(identity, child["tenancy_ocid"], policy_id, previous, current)
            if not receipts.get("policy")
            else None
        )
    recorded = worker._ack(receipts, "recipient")
    if recipient is not None:
        if recorded and ChildUserBinding.model_validate(recorded) != recipient:
            raise ValueError("OCI_OWNER_TRANSFER_SUBJECT_CHANGED")
        subject = recipient
        if not recorded:
            current()
            worker._checkpoint(
                identifier, "recipient", None, {"ack": recipient.model_dump(mode="json")}
            )
    else:
        contact = intent.email_contacts.owner
        request = ChildUserRequest(
            workspace_id=worker.workspace,
            operation_id=identifier,
            purpose="owner",
            user_name=contact.original_email,
            display_name=plan.recipient_display_name,
            contact=contact,
            owner_profile="email-1",
        )
        subject = (
            ChildUserBinding.model_validate(recorded)
            if recorded
            else users.create(
                request,
                before_send=lambda: fence("recipient"),
                capture_receipt=lambda binding: capture(
                    "recipient", binding.model_dump(mode="json")
                ),
            )
        )
        users.inspect(subject, request, read_guard=current, acknowledged_create=True)
    if subject.user_ocid in (
        former_import.identity.user_ocid if former_import else outgoing.user_ocid,
        genesis.signer.subject.user_ocid,
        genesis.recovery.subject.user_ocid,
    ):
        raise ValueError("OCI_OWNER_TRANSFER_SUBJECT_CHANGED")
    if recipient is not None and recipient_import is None:
        verify_owner_subject(users, subject, current)

    # Both writes use the independently verified default targets and the same scoped recipient.
    def grant(kind):
        existing = worker._ack(receipts, kind)
        if existing is not None:
            return existing
        if recipient_import is not None:
            adopted_grant = existing_adopted_administrator_grant(
                writer, subject, targets, kind, current
            )
            if adopted_grant is not None:
                current()
                worker._checkpoint(
                    identifier, kind, None, {"ack": adopted_grant.model_dump(mode="json")}
                )
                return adopted_grant
        return writer.grant_verified_administrator(
            kind,
            subject,
            identifier,
            targets,
            before_send=lambda: fence(kind),
            capture_receipt=lambda value: capture(kind, value.model_dump(mode="json")),
        )

    if retained:
        _, group, role = retained
        prove_owner_access(writer, subject, group, role, targets_verified=True)
        for assignment in (group, role):
            phase, value = assignment.kind, assignment.model_dump(mode="json")
            if phase not in receipts:
                current()
                worker._checkpoint(identifier, phase, None, {"ack": value})
            elif receipts[phase] != {"ack": value}:
                raise ValueError("OCI_OWNER_TRANSFER_PROOF_CHANGED")
    else:
        group, role = grant("group"), grant("role")
        prove_owner_access(
            writer, subject, group, role, acknowledged_create=True, targets_verified=True
        )
    if previous is not None:
        # An exact verified recipient no longer needs the scoped statement after promotion.
        policy_receipt = receipts.get("policy")
        written = (policy_receipt or {}).get("ack")
        if policy_receipt is None:
            policy.write_policy(
                identity,
                child["tenancy_ocid"],
                identifier,
                policy_id,
                desired,
                etag,
                lambda: fence("policy"),
                lambda value: capture("policy", value),
            )
        elif policy_receipt != {"sent": True} and written != policy_id:
            raise ValueError("OCI_OWNER_TRANSFER_SHARED_POLICY_UNVERIFIED")
        policy.verify_policy(identity, child["tenancy_ocid"], policy_id, desired, previous, current)
        if policy_receipt == {"sent": True}:
            capture("policy", policy_id)

    # Reuse the fixed administrator targets, and re-prove the live account and grants at cutover.
    def prove_current_owner():
        verify_owner_subject(users, subject, current)
        if verify_root_administration_policy(identity, targets.scope, current) != root_policy:
            raise ValueError("OCI_OWNER_TRANSFER_ROOT_POLICY_UNVERIFIED")
        prove_owner_access(writer, subject, group, role, targets_verified=True)

    if plan.former_owner_disposition == "remove":
        prove_current_owner()
        if former_import is not None:
            retire_adopted_member(
                users,
                former_import,
                protected,
                receipts.get("outgoing"),
                current,
                lambda: fence("outgoing"),
                lambda value: capture("outgoing", value),
                purpose="owner",
            )
        else:
            retire_owner_account(
                worker,
                writer,
                outgoing,
                old_group,
                old_role,
                receipts,
                current,
                fence,
                capture,
                prove_current_owner,
                (*protected, subject),
            )

    prove_current_owner()
    current()
    worker._publish_transfer(identifier, subject, root_policy)


# Retire only the previously authenticated human owner, leaving all unrelated relationships intact.
def retire_owner_account(
    worker,
    writer,
    outgoing,
    old_group,
    old_role,
    receipts,
    current,
    fence,
    capture,
    prove_current_owner,
    protected,
):
    # OCI seeds activation owners with service-manager and inherited grants. Only a later
    # explicit removal can cascade this user's references. Never delete the group's grant.
    if outgoing.adopted is True:
        if outgoing.scope != writer.users.scope or outgoing.purpose != "owner":
            raise ValueError("OCI_OWNER_TRANSFER_SUBJECT_CHANGED")
        prove_current_owner()
        retire_adopted_member(
            writer.users,
            SimpleNamespace(identity=outgoing, domain_ocid=outgoing.scope.domain_ocid),
            protected,
            receipts.get("outgoing"),
            current,
            lambda: fence("outgoing"),
            lambda value: capture("outgoing", value),
            purpose="owner",
        )
        return
    # This branch is unreachable without complete replacement administrator proof above.
    for phase, assignment_receipt in (("former_group", old_group), ("former_role", old_role)):
        existing = worker._ack(receipts, phase)
        if existing is None:
            revoke_owner_assignment(
                writer,
                assignment_receipt,
                current,
                lambda phase=phase: fence(phase),
                lambda value, phase=phase: capture(phase, value),
            )
        elif existing != assignment_receipt.provider_id:
            raise ValueError("OCI_OWNER_TRANSFER_ASSIGNMENT_CHANGED")
    verify_owner_assignments_absent(writer, outgoing, old_group, old_role, current)
    previous_delete = receipts.get("outgoing")
    if not previous_delete:
        prove_current_owner()
        token = require_member_identity(writer.users, outgoing, current, purpose=outgoing.purpose)
        delete_member_identity(
            writer.users,
            outgoing,
            token,
            lambda: fence("outgoing"),
            lambda value: capture("outgoing", value),
            purpose=outgoing.purpose,
        )
    elif previous_delete.get("ack", outgoing.scim_id) != outgoing.scim_id:
        raise ValueError("OCI_OWNER_TRANSFER_SUBJECT_CHANGED")
    verify_member_absent(writer.users, outgoing, current, purpose=outgoing.purpose)
    if previous_delete == {"sent": True}:
        capture("outgoing", outgoing.scim_id)


# Removing a retained administrator keeps the accountable owner's verified access intact.
def run_retained_member_removal(worker, identifier, child, owner, retained, receipts):
    assignment = SimpleNamespace(**child, tenancy_id=child["id"])
    genesis, _ = worker.runtime.source(worker.runtime._configuration_signer(assignment))
    with worker.engine.begin() as connection:
        subject, group, role = current_owner_access(connection, genesis, owner)
    outgoing, old_group, old_role = retained
    if subject.user_ocid == outgoing.user_ocid or subject.scim_id == outgoing.scim_id:
        raise ValueError("OCI_OWNER_TRANSFER_SUBJECT_CHANGED")

    # Recheck exact workspace, person, child and administrator consent at every provider boundary.
    def guard():
        with worker.engine.begin() as connection:
            worker._context(connection, identifier)

    identity, users, current = worker.runtime.shared_member_clients(assignment, guard, domain=True)
    writer = ChildAccessWriter(users, read_guard=current)
    writer.verify_targets(group.targets, scope_verified=True)

    # Require the same accountable owner to retain both real administrator privileges.
    def prove_current_owner():
        verify_owner_subject(users, subject, current)
        verify_root_administration_policy(identity, subject.scope, current)
        prove_owner_access(writer, subject, group, role, targets_verified=True)

    # The send mark is written only for the exact administrator relationship or account deletion.
    def fence(phase):
        current()
        worker._checkpoint(identifier, phase, None, {"sent": True}, sending=True)

    # The exact OCI acknowledgment survives interruption and cannot be resent.
    def capture(phase, result):
        worker._checkpoint(identifier, phase, {"sent": True}, {"ack": result})

    if not receipts.get("outgoing"):
        verify_owner_subject(users, outgoing, current)
    prove_current_owner()
    retire_owner_account(
        worker,
        writer,
        outgoing,
        old_group,
        old_role,
        receipts,
        current,
        fence,
        capture,
        prove_current_owner,
        (genesis.signer.subject, genesis.recovery.subject, subject),
    )
    prove_current_owner()
    current()
    worker._publish_removal(identifier, outgoing, None)


# Prove an unrelated current owner still has both administrator assignments before member deletion.
def prove_current_oci_owner(worker, owner, genesis, identity, users, guard):
    writer = ChildAccessWriter(users, read_guard=guard)
    targets = genesis.signer.group.targets
    protected = (genesis.signer.subject, genesis.recovery.subject)
    verify_root_administration_policy(identity, targets.scope, guard)
    writer.verify_targets(targets, scope_verified=True)
    if owner.get("imported_access") is not None:
        access = stored_import(AdoptedIdentity, owner["imported_access"])
        subject = adopted_member_identity(users, access, protected, guard, purpose="owner")
        group = existing_adopted_administrator_grant(writer, subject, targets, "group", guard)
        role = existing_adopted_administrator_grant(writer, subject, targets, "role", guard)
        if group is None or role is None:
            raise ValueError("OCI_OWNER_TRANSFER_PROOF_CHANGED")
    else:
        with worker.engine.begin() as connection:
            subject, group, role = current_owner_access(connection, genesis, owner)
        verify_owner_subject(users, subject, guard)
    if subject.user_ocid != owner["user_ocid"]:
        raise ValueError("OCI_OWNER_TRANSFER_SUBJECT_CHANGED")
    prove_owner_access(writer, subject, group, role, targets_verified=True)
    return subject
