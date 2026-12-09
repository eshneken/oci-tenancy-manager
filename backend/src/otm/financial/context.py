"""Exact registered-budget source identity shared by admission, publication and dashboard reads."""

from sqlalchemy import select
from sqlalchemy.exc import NoResultFound

from otm.configuration.drift_context import registered_child
from otm.configuration.observations import binding_inventory
from otm.operations.contracts import canonical_hash
from otm.storage.tables import signing_credential
from otm.tenancies.management_oci import read_management_genesis, registered_baseline_receipts


# The active signer anchors audited onboarding and any independently verified budget replacement.
def registered_cost_budget(connection, row):
    head = connection.execute(
        select(
            signing_credential.c.source_operation_id, signing_credential.c.source_evidence_event_id
        ).where(
            signing_credential.c.workspace_id == row["workspace_id"],
            signing_credential.c.tenancy_id == row["id"],
            signing_credential.c.state.in_(("usable", "rotating", "attention")),
        )
    ).one_or_none()
    if head is None or not row["baseline_version_id"]:
        return None
    try:
        proof = read_management_genesis(connection, row["workspace_id"], *head)
        if (
            proof.tenancy_id,
            proof.required_users.tenancy_ocid,
            proof.required_users.parent_tenancy_ocid,
            proof.required_users.organization_id,
        ) != (row["id"], row["tenancy_ocid"], row["parent_tenancy_ocid"], row["organization_id"]):
            return None
        scope, _, bindings = registered_baseline_receipts(
            connection, proof, row["baseline_version_id"]
        )
    except (ValueError, NoResultFound):
        return None
    budgets = [binding.object_ocid for binding in bindings if binding.logical_key == "budget"]
    return budgets[0] if scope.billing_currency == "USD" and len(budgets) == 1 else None


# Names and observed amounts are not source authority; this key remains stable across month
# rollover.
def source_context(row, policy, profile, *, connection=None):
    if (
        not registered_child(row, policy, provider_mode=profile.provider_mode)
        or row["status"] != "active"
    ):
        return None
    budget = (
        registered_cost_budget(connection, row)
        if profile.provider_mode == "oci"
        else binding_inventory(row["configuration_observation"]).get("budget")
    )
    if budget is None:
        return None
    return {
        "tenancy_id": str(row["id"]),
        "tenancy_ocid": row["tenancy_ocid"],
        "parent": row["parent_tenancy_ocid"],
        "organization": row["organization_id"],
        "revision": row["revision"],
        "baseline_id": str(row["baseline_version_id"]) if row["baseline_version_id"] else None,
        "configuration_id": str(row.get("desired_configuration_id"))
        if row.get("desired_configuration_id")
        else None,
        "policy_revision": str(policy.policy_revision),
        "access_binding_id": str(policy.access_binding_id),
        "budget_ocid": budget,
        "profile": profile.model_dump(mode="json"),
    }


# Reconstruct the same stable source from an immutable captured target without database queries.
def target_source(target):
    c = target.configuration
    return canonical_hash(
        {
            "tenancy_id": str(c.tenancy_id),
            "tenancy_ocid": c.tenancy_ocid,
            "parent": c.parent_tenancy_ocid,
            "organization": c.organization_id,
            "revision": c.revision,
            "baseline_id": str(c.baseline_id) if c.baseline_id else None,
            "configuration_id": str(c.configuration_id) if c.configuration_id else None,
            "policy_revision": str(c.policy_revision),
            "access_binding_id": str(target.source_access_binding_id),
            "budget_ocid": target.budget_ocid,
            "profile": target.profile.model_dump(mode="json"),
        }
    )


# Failure episodes span baseline/configuration edits, age thresholds and retry changes; only a
# changed child/budget/access/provider profile begins an independent acquisition source.
def failure_source(target):
    c = target.configuration
    return canonical_hash(
        {
            "tenancy_id": str(c.tenancy_id),
            "tenancy_ocid": c.tenancy_ocid,
            "parent": c.parent_tenancy_ocid,
            "organization": c.organization_id,
            "access_binding_id": str(target.source_access_binding_id),
            "budget_ocid": target.budget_ocid,
            "profile": target.profile.profile,
        }
    )


# Delivery checks the stable current source, not obsolete baseline/retry metadata from admission.
def current_failure_source(row, policy, profile, *, connection=None):
    source = source_context(row, policy, profile, connection=connection)
    if source is None:
        return None
    return canonical_hash(
        {
            key: source[key]
            for key in (
                "tenancy_id",
                "tenancy_ocid",
                "parent",
                "organization",
                "access_binding_id",
                "budget_ocid",
            )
        }
        | {"profile": profile.profile}
    )
