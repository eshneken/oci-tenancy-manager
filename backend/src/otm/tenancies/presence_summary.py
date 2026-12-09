"""Bounded inventory reads reuse the detail view's exact context and evidence validation."""

from collections import defaultdict

from sqlalchemy import and_, func, or_, select

from otm.operations.contracts import canonical_hash
from otm.storage.tables import audit_event, signing_credential, tenancy, tenancy_membership
from otm.storage.tables import managed_object_binding as bindings
from otm.storage.tables import user_presence_check as checks
from otm.storage.tables import user_presence_connection as connections
from otm.tenancies.presence import (
    FRESH_FOR,
    administrator_view,
    automation_keys_view,
    console_view,
    presence_views,
)
from otm.tenancies.presence_context import bound_snapshot
from otm.tenancies.presence_contracts import RequiredUsersSummary, UserPresenceView
from otm.tenancies.presence_records import decode_intent, operation_rows
from otm.tenancies.views import TenancyAttention


# Confirmed fresh absence takes precedence; uncertainty or stale facts can never become green.
def summarize(views, checking=False):
    a, b = (views.get(p, UserPresenceView()) for p in ("automation", "recovery"))
    pair = (a, b)
    invalid = any(
        v.state in {"present", "missing"} and (v.checked_at is None or v.operation_id is None)
        for v in pair
    )
    state = (
        "missing"
        if any(
            v.state == "missing"
            and not v.stale
            and v.checked_at is not None
            and v.operation_id is not None
            for v in pair
        )
        else "unavailable"
        if invalid
        else "stale"
        if any(v.stale for v in pair)
        else "unavailable"
        if any(v.state == "unknown" for v in pair)
        else "present"
        if all(v.state == "present" for v in pair)
        else "not_checked"
    )
    return RequiredUsersSummary(state=state, automation=a, recovery=b, checking=checking)


# Project warnings without shipping key identifiers or treating uncertain inventory as empty.
def automation_key_issue(view):
    if view.state == "stale":
        return "stale"
    if view.state == "unavailable" and view.checked_at is not None:
        return "unavailable"
    if view.state != "known":
        return None
    if any(key.age_state == "overdue" for key in view.keys):
        return "overdue"
    if not any(key.key_state == "active" for key in view.keys):
        return (
            "unavailable" if any(key.key_state == "unknown" for key in view.keys) else "no_active"
        )
    if any(key.age_state == "unknown" for key in view.keys):
        return "unavailable"
    return None


# Only current OCI observations can count missing identities, grants or unusable keys.
def automation_attention(view):
    user, access = view.automation, view.administrator_access
    return (
        not user.stale
        and user.checked_at is not None
        and user.state in {"missing", "unknown"}
        or not access.stale
        and access.checked_at is not None
        and bool({"missing", "unknown"}.intersection((access.group, access.domain_role)))
        or view.automation_key_issue in {"unavailable", "no_active", "overdue"}
    )


# Authenticate fresh candidate observations through the same scoped projection as the dashboard.
def tenancy_access_attention(service, connection, workspace):
    now = service.store.clock()
    relevant = (
        select(
            checks.c.tenancy_id,
            checks.c.operation_id,
            checks.c.evidence_event_id,
            func.row_number()
            .over(partition_by=checks.c.tenancy_id, order_by=checks.c.acquisition_sequence.desc())
            .label("position"),
        )
        .where(
            checks.c.workspace_id == workspace,
            checks.c.state.in_(("complete", "unavailable", "superseded")),
            checks.c.checked_at > now - FRESH_FOR,
        )
        .subquery()
    )
    evidence = audit_event.c.data
    recovery_candidates = (
        evidence["recovery_console"]["result"]["state"].astext == "drift",
        evidence["results"][1]["state"].astext == "missing",
        evidence["recovery_administrator_access"]["result"]["group"].astext == "missing",
        evidence["recovery_administrator_access"]["result"]["domain_role"].astext == "missing",
    )
    candidates = recovery_candidates
    live = service.provider_mode == "oci"
    if live:
        assignment = evidence["administrator_access"]["result"]
        candidates += (
            evidence["results"][0]["state"].astext.in_(("missing", "unknown")),
            assignment["group"].astext.in_(("missing", "unknown")),
            assignment["domain_role"].astext.in_(("missing", "unknown")),
            evidence["automation_keys"]["state"].astext.in_(("known", "unavailable")),
        )
    children = connection.execute(
        select(tenancy)
        .join(relevant, relevant.c.tenancy_id == tenancy.c.id)
        .join(
            audit_event,
            and_(
                audit_event.c.id == relevant.c.evidence_event_id,
                audit_event.c.operation_id == relevant.c.operation_id,
                audit_event.c.workspace_id == workspace,
                audit_event.c.kind == "required_user_check_outcome",
            ),
        )
        .where(
            tenancy.c.workspace_id == workspace,
            tenancy.c.status == "active",
            tenancy.c.provider_mode == service.provider_mode,
            relevant.c.position == 1,
            or_(*candidates),
        )
    ).mappings()
    views = summaries(service, connection, workspace, children)
    policy_drift = 0
    recovery_issues = 0
    total = 0
    for view in views.values():
        drift = view.recovery_console.state == "drift"
        access = view.recovery_administrator_access
        policy_drift += drift
        recovery_issue = drift or (
            live
            and not view.recovery.stale
            and (
                view.recovery.state == "missing"
                or (not access.stale and "missing" in (access.group, access.domain_role))
            )
        )
        recovery_issues += recovery_issue
        total += recovery_issue or (live and automation_attention(view))
    return TenancyAttention(
        recovery_policy_drift_count=policy_drift,
        recovery_access_issue_count=recovery_issues,
        access_issue_count=total,
    )


# Queries are bound to the authenticated workspace and server-selected visible page IDs.
def summaries(service, connection, workspace, children):
    children = tuple(c for c in children if c["status"] == "active")
    if not children:
        return {}
    if any(c["workspace_id"] != workspace for c in children):
        raise ValueError("PRESENCE_SCOPE_INVALID")
    identifiers = tuple(c["id"] for c in children)
    policy = service.policy_loader() if service.policy is not None else None
    selected = service.policy if policy is not None and policy.policy == service.policy else None
    now = service.store.clock()
    console_policy = service.console_policy()
    current = defaultdict(list)
    for row in connection.execute(
        select(connections).where(
            connections.c.workspace_id == workspace,
            connections.c.tenancy_id.in_(identifiers),
            connections.c.state == "active",
            connections.c.provider_mode == service.provider_mode,
        )
    ).mappings():
        current[row["tenancy_id"]].append(row)
    identities = defaultdict(list)
    for row in connection.execute(
        select(bindings).where(
            bindings.c.workspace_id == workspace,
            bindings.c.tenancy_id.in_(identifiers),
            bindings.c.state == "active",
            bindings.c.logical_key.in_(
                ("identity/domain", "identity/user/automation", "identity/user/recovery")
            ),
        )
    ).mappings():
        identities[row["tenancy_id"]].append(row)
    ranked = (
        select(
            checks,
            func.row_number()
            .over(
                partition_by=checks.c.tenancy_id,
                order_by=checks.c.acquisition_sequence.desc(),
            )
            .label("position"),
        )
        .where(
            checks.c.workspace_id == workspace,
            checks.c.tenancy_id.in_(identifiers),
            checks.c.state.in_(("complete", "unavailable", "superseded")),
        )
        .subquery()
    )
    latest = {
        row["tenancy_id"]: row
        for row in connection.execute(
            select(
                ranked, audit_event.c.data.label("data"), audit_event.c.data_hash.label("data_hash")
            )
            .outerjoin(
                audit_event,
                and_(
                    audit_event.c.workspace_id == workspace,
                    audit_event.c.workspace_id == ranked.c.workspace_id,
                    audit_event.c.operation_id == ranked.c.operation_id,
                    audit_event.c.id == ranked.c.evidence_event_id,
                    audit_event.c.kind == "required_user_check_outcome",
                ),
            )
            .where(ranked.c.position == 1)
        ).mappings()
    }
    key_changes = {}
    if service.provider_mode == "oci" and latest:
        key_changes = dict(
            connection.execute(
                select(signing_credential.c.tenancy_id, func.max(signing_credential.c.updated_at))
                .where(
                    signing_credential.c.workspace_id == workspace,
                    signing_credential.c.tenancy_id.in_(latest),
                    signing_credential.c.state != "retired",
                )
                .group_by(signing_credential.c.tenancy_id)
            ).all()
        )
    pending = defaultdict(list)
    broken = set()
    for row in operation_rows(connection, workspace, pending=True, tenancy_ids=identifiers):
        # A corrupt queued intent must not mask its child with an unchecked default.
        child_id = row["presence_tenancy_id"]
        try:
            intent = decode_intent(row).intent
            if intent.snapshot.tenancy_id != child_id:
                raise ValueError("PRESENCE_SCOPE_INVALID")
            pending[child_id].append(intent.context_hash)
        except (ValueError, KeyError):
            broken.add(child_id)
    result = {}
    memberships = defaultdict(list)
    for member in connection.execute(
        select(tenancy_membership).where(
            tenancy_membership.c.workspace_id == workspace,
            tenancy_membership.c.tenancy_id.in_(identifiers),
            tenancy_membership.c.status == "active",
        )
    ).mappings():
        memberships[member["tenancy_id"]].append(member)
    from otm.tenancies.owner_access import authenticate

    try:
        authenticate(
            connection, workspace, [link for values in memberships.values() for link in values]
        )
    except ValueError:
        return {child["id"]: RequiredUsersSummary(state="unavailable") for child in children}
    for child in children:
        identifier = child["id"]
        try:
            if identifier in broken or len(current[identifier]) > 1:
                raise ValueError("PRESENCE_RECORDS_UNAVAILABLE")
            snapshot = bound_snapshot(
                workspace,
                child,
                selected,
                current[identifier][0] if current[identifier] else None,
                identities[identifier],
                console_policy,
                memberships[identifier],
                provider_mode=service.provider_mode,
            )
            row = latest.get(identifier)
            views = presence_views(snapshot, row, row, now)
            digest = canonical_hash(snapshot.model_dump(mode="json")) if snapshot else None
            key_issue = (
                automation_key_issue(
                    automation_keys_view(
                        snapshot, row, row, now, key_change_at=key_changes.get(identifier)
                    )
                )
                if service.provider_mode == "oci" and row is not None and views
                else None
            )
            result[identifier] = summarize(
                views, digest is not None and digest in pending[identifier]
            ).model_copy(
                update={
                    "automation_key_issue": key_issue,
                    "recovery_console": console_view(snapshot, row, row, now),
                    "administrator_access": administrator_view(snapshot, row, row, now),
                    "recovery_administrator_access": administrator_view(
                        snapshot, row, row, now, "recovery"
                    ),
                }
            )
        except (ValueError, KeyError, TypeError):
            # Preserve the rest of the page without inventing facts for a corrupt child.
            result[identifier] = RequiredUsersSummary(state="unavailable")
    return result
