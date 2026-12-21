"""Plain-text tenancy identification shared by local and hosted email transports."""

from sqlalchemy import and_, select

from otm.storage.tables import org_member, org_workspace, tenancy, tenancy_membership


# Display values are never address sources. Keep directory text on one line and
# avoid substituting an employee mailbox for a missing name in redirected mail.
def _label(value):
    label = " ".join((value or "").split())
    return label[:200] if label and "@" not in label else "Unavailable"


# Resolve all affected tenants in one workspace-scoped query. The operation actor,
# departing employee and proposed transfer recipient need not be the primary owner.
def registered_names(connection, workspace, ids):
    if not ids:
        return []
    t, m, w, p = tenancy.c, tenancy_membership.c, org_workspace.c, org_member.c
    statement = (
        select(t.name, p.full_name)
        .select_from(tenancy)
        .join(org_workspace, w.id == t.workspace_id)
        .outerjoin(
            tenancy_membership,
            and_(
                m.workspace_id == t.workspace_id,
                m.tenancy_id == t.id,
                m.role == "owner",
                m.status.in_(("active", "pending", "removing")),
            ),
        )
        .outerjoin(
            org_member,
            and_(
                p.workspace_id == t.workspace_id,
                p.version_id == w.applied_version_id,
                p.person_id == m.person_id,
            ),
        )
        .where(t.workspace_id == workspace, t.id.in_(ids))
        .order_by(t.name, t.id)
    )
    return connection.execute(statement).all()


# Before onboarding publishes the registry, the authorized intent already binds
# the requested child and owner. Other lifecycle events can span several children.
def lifecycle_names(connection, workspace, source):
    if source.action in {"create_tenancy", "import_tenancy"} and source.name:
        return [(source.name, source.target.display_name)]
    ids = {link.tenancy_id for link in source.associations}
    if source.pending_tenancy_id:
        ids.add(source.pending_tenancy_id)
    return registered_names(connection, workspace, ids)


# Preserve the complete action, deadline and review link within the envelope limit.
# Large offboarding batches omit whole pairs only, with an explicit remaining count.
def identify_tenancies(environment, names, body):
    prefix = f"Environment: {environment}\n\n"
    # A historical notice can outlive its registry entry. Never guess another owner.
    names = names or [(None, None)]
    for index, (name, owner) in enumerate(names):
        block = f"Tenancy: {_label(name)}\nPrimary owner: {_label(owner)}\n\n"
        if len(prefix) + len(block) + len(body) > 4050:
            prefix += f"Additional tenancies: {len(names) - index}\n\n"
            break
        prefix += block
    return prefix + body
