"""Serialize tenancy changes with outstanding recovery password obligations."""

from sqlalchemy import exists, select, text, update

from otm.storage.enqueue import RECOVERY_PASSWORD_TASK
from otm.storage.organization import OrganizationConflict
from otm.storage.tables import (
    operation,
    operation_step,
    recovery_credential,
    signing_credential,
    tenancy,
)


# Only a rotation that has never acquired a step can yield to another credential change.
def unsent_recovery_rotation(connection, workspace, identifier, *, lock=False):
    query = select(operation.c.id).where(
        operation.c.workspace_id == workspace,
        operation.c.id == identifier,
        operation.c.kind == "recovery_password",
        operation.c.state.in_(("queued", "waiting")),
        operation.c.effect_knowledge == "none",
        ~exists().where(
            operation_step.c.workspace_id == workspace,
            operation_step.c.operation_id == operation.c.id,
        ),
    )
    return connection.scalar(query.with_for_update() if lock else query) is not None


# Every termination entry point uses the same tenancy-to-credential lock order as disclosure.
def require_termination_ready(connection, workspace, tenancy_ids, *, cancel_queued_oci=False):
    identifiers = sorted(set(tenancy_ids), key=str)
    if not identifiers:
        return
    connection.execute(
        select(tenancy.c.id)
        .where(
            tenancy.c.workspace_id == workspace,
            tenancy.c.id.in_(identifiers),
        )
        .order_by(tenancy.c.id)
        .with_for_update()
    ).all()
    rows = (
        connection.execute(
            select(recovery_credential)
            .where(
                recovery_credential.c.workspace_id == workspace,
                recovery_credential.c.tenancy_id.in_(identifiers),
                recovery_credential.c.state != "retired",
            )
            .order_by(recovery_credential.c.id)
            .with_for_update()
        )
        .mappings()
        .all()
    )
    queued = None
    for row in rows:
        if row["state"] in {"staging", "rotating", "unknown"}:
            raise OrganizationConflict("RECOVERY_PASSWORD_ROTATION_REQUIRED")
        if row["first_disclosure_at"] is None:
            continue
        if not cancel_queued_oci or len(identifiers) != 1 or row["state"] != "usable":
            raise OrganizationConflict("RECOVERY_PASSWORD_ROTATION_REQUIRED")
        queued = (row["rotation_operation_id"], row["rotation_due_at"])
        if not unsent_recovery_rotation(connection, workspace, queued[0], lock=True):
            raise OrganizationConflict("RECOVERY_PASSWORD_ROTATION_REQUIRED")
    return queued


# Cancel only the exact queued delivery under the worker's exclusion. A delivery already
# claimed is allowed to finish or defer before a new termination request can be admitted.
def cancel_queued_oci_recovery(connection, rotation_id, queue):
    connection.exec_driver_sql("SET LOCAL search_path = pg_catalog, public, pg_temp")
    jobs = (
        connection.execute(
            text("""
            SELECT id, status FROM public.procrastinate_jobs
            WHERE task_name = :task AND queue_name = :queue
              AND lock = :lock
              AND args = jsonb_build_object('operation_id', CAST(:operation AS text))
              AND status IN ('todo', 'doing')
            FOR UPDATE
        """),
            dict(
                task=RECOVERY_PASSWORD_TASK,
                queue=queue,
                lock="operation:" + str(rotation_id),
                operation=str(rotation_id),
            ),
        )
        .mappings()
        .all()
    )
    if len(jobs) != 1 or jobs[0]["status"] != "todo":
        raise OrganizationConflict("RECOVERY_PASSWORD_ROTATION_REQUIRED")
    cancelled = connection.scalar(
        text("SELECT public.procrastinate_cancel_job_v1(:job, false, false)"),
        {"job": jobs[0]["id"]},
    )
    if cancelled != jobs[0]["id"]:
        raise OrganizationConflict("RECOVERY_PASSWORD_ROTATION_REQUIRED")


# Only confirmed initiation retires ordinary eligibility; immutable history/custody are retained.
def retire_terminated_credentials(
    connection, workspace, tenancy_ids, at, *, cancelled_oci_rotation=None
):
    identifiers = tuple(set(tenancy_ids))
    if not identifiers:
        return
    confirmed = select(tenancy.c.id).where(
        tenancy.c.workspace_id == workspace,
        tenancy.c.id.in_(identifiers),
        tenancy.c.status == "terminated",
    )
    connection.execute(
        update(recovery_credential)
        .where(
            recovery_credential.c.workspace_id == workspace,
            recovery_credential.c.tenancy_id.in_(confirmed),
            recovery_credential.c.state == "usable",
            (
                recovery_credential.c.first_disclosure_at.is_(None)
                if cancelled_oci_rotation is None
                else recovery_credential.c.rotation_operation_id == cancelled_oci_rotation
            ),
        )
        .values(state="retired", updated_at=at)
    )
    if cancelled_oci_rotation is not None:
        connection.execute(
            update(operation)
            .where(
                operation.c.workspace_id == workspace,
                operation.c.id == cancelled_oci_rotation,
                operation.c.kind == "recovery_password",
                operation.c.state.in_(("waiting", "queued")),
                operation.c.effect_knowledge == "none",
            )
            .values(
                state="cancelled",
                stage="Tenancy termination initiated",
                wait_reason=None,
                completed_at=at,
                updated_at=at,
                revision=operation.c.revision + 1,
            )
        )

    # Confirmed initiation also tombstones the managed signer and cancels its future ETA.
    # Pending termination/cancellation never enters this confirmed-child subquery.
    retired = (
        connection.execute(
            update(signing_credential)
            .where(
                signing_credential.c.workspace_id == workspace,
                signing_credential.c.tenancy_id.in_(confirmed),
                signing_credential.c.state != "retired",
            )
            .values(state="retired", updated_at=at)
            .returning(signing_credential.c.rotation_operation_id)
        )
        .scalars()
        .all()
    )
    if retired:
        connection.execute(
            update(operation)
            .where(
                operation.c.workspace_id == workspace,
                operation.c.id.in_(retired),
                operation.c.kind == "signing_key",
                operation.c.state.in_(("waiting", "queued", "needs_attention")),
            )
            .values(
                state="cancelled",
                stage="Tenancy termination initiated",
                wait_reason=None,
                completed_at=at,
                updated_at=at,
            )
        )
