"""Restricted SQL roles cannot forge credential success but can retain protective API holds."""

from types import SimpleNamespace as NS
from uuid import uuid4

import pytest
from psycopg import sql
from sqlalchemy import create_engine, select
from sqlalchemy.exc import DBAPIError
from test_recovery_password_postgres import (
    factors,
    heads,
    login_case,
    organization_case,
    password_pg,
    records,
    workflow_case,
)

from otm.operations.contracts import canonical_hash
from otm.storage.tables import audit_event, managed_object_binding, operation_step

pytestmark = pytest.mark.postgres
__all__ = ["factors", "login_case", "organization_case", "password_pg", "workflow_case"]


# A dedicated disposable-cluster role has the real API's relevant grants, excluding worker binding
# INSERT. A separate connection assumes that role before executing the production hold method.
@pytest.fixture
def credential_api_role(password_pg):
    c, role = password_pg, "otm_credential_api_" + uuid4().hex[:12]
    with c.engine.begin() as connection:
        driver = connection.connection.driver_connection
        driver.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
        for grant in (
            "GRANT USAGE ON SCHEMA public TO {}",
            "GRANT SELECT ON ALL TABLES IN SCHEMA public TO {}",
            "GRANT INSERT ON public.audit_event,public.otm_operation_step TO {}",
            "GRANT UPDATE(state,stage,wait_reason,effect_knowledge,"
            "revision,completed_at,updated_at) "
            "ON public.otm_operation TO {}",
            "GRANT UPDATE(state,updated_at) ON public.otm_credential TO {}",
            "GRANT UPDATE(registry_revision) ON public.org_workspace TO {}",
            "GRANT UPDATE(status) ON public.otm_administrator TO {}",
        ):
            driver.execute(sql.SQL(grant).format(sql.Identifier(role)))
    api = create_engine(c.engine.url, connect_args={"options": "-c role=" + role})
    try:
        with api.connect() as connection:
            assert connection.exec_driver_sql("SELECT current_user").scalar_one() == role
            assert (
                connection.exec_driver_sql(
                    "SELECT has_table_privilege(current_user,"
                    "'public.otm_managed_object_binding','INSERT')"
                ).scalar_one()
                is False
            )
        yield NS(c=c, api=api, role=role)
    finally:
        api.dispose()
        with c.engine.begin() as connection:
            driver = connection.connection.driver_connection
            driver.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            driver.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


# API safety holds commit under restricted permissions without becoming a positive worker proof.
def test_restricted_api_preserves_unexpected_current_hold(credential_api_role):
    x, c = credential_api_role, credential_api_role.c
    original = c.store.engine
    head = records(c, heads)[0]
    c.store.engine = x.api
    notifier = c.access.notifier
    c.access.notifier = None
    try:
        c.access.hold(c.policy.workspace_id, head["id"], head["generation"])
    finally:
        c.store.engine, c.access.notifier = original, notifier
    assert records(c, heads)[0]["state"] == "unknown"
    with c.engine.connect() as connection:
        data = connection.execute(
            select(audit_event.c.data).where(
                audit_event.c.operation_id == head["rotation_operation_id"],
                audit_event.c.data["origin"].astext == "api_safety_hold",
            )
        ).scalar_one()
    assert data["safe_code"] == "RECOVERY_PASSWORD_UNKNOWN" and data["version"] is None


# Null/missing origin cannot exploit SQL three-valued logic to impersonate credential workers.
@pytest.mark.parametrize(
    "variant", ["verified", "unknown_without_origin", "unknown_wrong_scope", "unknown_wrong_actor"]
)
def test_api_cannot_forge_credential_worker_outcomes(credential_api_role, variant):
    x, c = credential_api_role, credential_api_role.c
    if variant == "verified":
        operation_id, expected_state = c.setup_id, "verified"
    else:
        (head,) = records(c, heads)
        c.access.hold(c.policy.workspace_id, head["id"], head["generation"])
        operation_id, expected_state = head["rotation_operation_id"], "unknown"
    with c.engine.connect() as connection:
        original = (
            connection.execute(
                select(audit_event).where(
                    audit_event.c.workspace_id == c.policy.workspace_id,
                    audit_event.c.operation_id == operation_id,
                    audit_event.c.kind == "recovery_password_outcome",
                    audit_event.c.data["state"].astext == expected_state,
                )
            )
            .mappings()
            .one()
        )
    forged = dict(original, id=uuid4())
    if variant != "verified":
        # Start from a valid hold so each malformed variant tests only the intended guard.
        data = dict(forged["data"])
        assert data["origin"] == "api_safety_hold"
        if variant == "unknown_wrong_scope":
            data["credential_id"] = str(uuid4())
        elif variant == "unknown_wrong_actor":
            forged["actor_subject"] = "actor:synthetic"
        else:
            del data["origin"]
        forged.update(data=data, data_hash=canonical_hash(data))
    with x.api.begin() as connection:
        with pytest.raises(DBAPIError, match="OCI_WORKER_REQUIRED"), connection.begin_nested():
            connection.execute(audit_event.insert().values(**forged))


# The exact same SQL step grant must not permit either signing or password mutation checkpoints.
@pytest.mark.parametrize("kind", ["signing_key", "recovery_password"])
def test_api_cannot_insert_credential_worker_steps(credential_api_role, kind):
    x, c = credential_api_role, credential_api_role.c
    with c.engine.connect() as connection:
        original = (
            connection.execute(
                select(operation_step)
                .where(
                    operation_step.c.command_kind == "recovery_password",
                )
                .limit(1)
            )
            .mappings()
            .one()
        )
    forged = dict(original, step_key=kind + ":" + str(uuid4()), command_kind=kind)
    with x.api.begin() as connection:
        with pytest.raises(DBAPIError, match="OCI_WORKER_REQUIRED"), connection.begin_nested():
            connection.execute(operation_step.insert().values(**forged))
    with c.engine.connect() as connection:
        assert connection.scalar(select(managed_object_binding.c.id).limit(1)) is not None
