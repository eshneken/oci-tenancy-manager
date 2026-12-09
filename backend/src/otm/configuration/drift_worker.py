"""Native reference-only, read-only check execution with current authority and immutable results."""

from sqlalchemy import func, select, update

from otm.configuration.drift import check_intent, check_operation
from otm.configuration.drift_context import expected_objects, same_assignment
from otm.configuration.drift_records import save_check
from otm.configuration.observations import (
    inspect_configuration,
    oci_configuration_results,
    unavailable_results,
)
from otm.storage.tables import administrator, configuration_check, operation, org_workspace, tenancy
from otm.storage.transaction import require_transaction


# Simulated reads stay serialized; real OCI observations release locks before network I/O.
class ConfigurationCheckWorker:
    # Dependencies carry exact deployment scope, fresh authority, server UTC and a read capability.
    def __init__(
        self,
        engine,
        workspace,
        clock,
        policy_loader,
        facade,
        *,
        signing_dispatch=None,
        oci_observer=None,
    ):
        self.signing_dispatch = signing_dispatch
        self.oci_observer = oci_observer
        self.provider_mode = "oci" if oci_observer is not None else "simulated"
        self.engine, self.workspace, self.clock, self.policy_loader, self.facade = (
            engine,
            workspace,
            clock,
            policy_loader,
            facade,
        )

    # Replayed deliveries skip sealed child attempts, retaining one immutable row and one
    # audit event.
    def run(self, identifier):
        with self.engine.begin() as connection:
            row = self._locked(connection, identifier)
            if row is None:
                return
            frozen = check_intent(row)
            targets = frozen.intent.targets
            connection.execute(
                update(operation)
                .where(operation.c.workspace_id == self.workspace, operation.c.id == identifier)
                .values(
                    state="running", stage="Reading assigned configuration", updated_at=self.clock()
                )
            )
        for target in targets:
            self._target(identifier, target.tenancy_id)
        with self.engine.begin() as connection:
            row = self._locked(connection, identifier)
            if row is None:
                return
            count = connection.scalar(
                select(func.count())
                .select_from(configuration_check)
                .where(
                    configuration_check.c.workspace_id == self.workspace,
                    configuration_check.c.operation_id == identifier,
                )
            )
            if count == len(targets):
                at = self.clock()
                connection.execute(
                    update(operation)
                    .where(operation.c.workspace_id == self.workspace, operation.c.id == identifier)
                    .values(
                        state="succeeded",
                        stage="Configuration checks complete",
                        completed_at=at,
                        updated_at=at,
                        revision=operation.c.revision + 1,
                    )
                )

    # The same anchor/workspace ordering as mutations serializes acquisition before all fake reads.
    def _locked(self, connection, identifier):
        require_transaction(connection)
        anchor = connection.execute(
            select(administrator.c.id)
            .where(
                administrator.c.workspace_id == self.workspace,
                administrator.c.identity_kind == "local_recovery",
                administrator.c.status == "active",
            )
            .with_for_update()
        ).scalar_one_or_none()
        if anchor is None:
            return None
        connection.execute(
            select(org_workspace.c.id).where(org_workspace.c.id == self.workspace).with_for_update()
        ).scalar_one()
        connection.execute(
            select(operation.c.id)
            .where(operation.c.workspace_id == self.workspace, operation.c.id == identifier)
            .with_for_update()
        ).scalar_one_or_none()
        rows = check_operation(connection, self.workspace, identifier)
        return rows[0] if rows and rows[0]["state"] in {"queued", "running"} else None

    # Capture or recheck the same authorized target under the short existing operation locks.
    def _target_snapshot(self, connection, identifier, target_id):
        row = self._locked(connection, identifier)
        if row is None:
            return
        if connection.scalar(
            select(configuration_check.c.id).where(
                configuration_check.c.workspace_id == self.workspace,
                configuration_check.c.operation_id == identifier,
                configuration_check.c.tenancy_id == target_id,
            )
        ):
            return
        frozen = check_intent(row)
        intent = frozen.intent
        target = next(item for item in intent.targets if item.tenancy_id == target_id)
        registered = (
            connection.execute(
                select(tenancy)
                .where(tenancy.c.workspace_id == self.workspace, tenancy.c.id == target_id)
                .with_for_update()
            )
            .mappings()
            .one()
        )
        grant = (
            connection.execute(
                select(administrator).where(
                    administrator.c.workspace_id == self.workspace,
                    administrator.c.id == intent.administrator_id,
                )
            )
            .mappings()
            .one_or_none()
        )
        current = self.policy_loader()
        code = None
        if (
            grant is None
            or grant["status"] != "active"
            or grant["authorization_revision"] != intent.authorization_revision
            or (grant["issuer"], grant["subject"]) != (frozen.actor.issuer, frozen.actor.subject)
        ):
            code = "AUTHORIZATION_CHANGED"
        elif (
            current.execution_paused
            or current.policy != self.facade.policy
            or current.policy.policy_revision != intent.policy_revision
        ):
            code = "PROVIDER_UNAVAILABLE"
        elif not same_assignment(
            target, registered, current.policy, provider_mode=self.provider_mode
        ):
            code = "ASSIGNMENT_CHANGED"
        elif registered["operation_id"]:
            code = "TENANCY_BUSY"
        if self.signing_dispatch is not None and not self.signing_dispatch(
            connection, self.workspace, target_id, self.clock()
        ):
            code = "PROVIDER_UNAVAILABLE"
        return row, target, registered, code

    # Simulated observations retain their existing serialization; OCI uses independent read guards.
    def _target(self, identifier, target_id):
        with self.engine.begin() as connection:
            snapshot = self._target_snapshot(connection, identifier, target_id)
            if snapshot is None:
                return
            row, target, registered, code = snapshot
            started = self.clock()
            try:
                desired = expected_objects(connection, self.workspace, target)
            except ValueError:
                desired = None
                code = "ASSIGNMENT_CHANGED"
            if self.oci_observer is None or code:
                if code:
                    results = unavailable_results(target, desired, code)
                    state = "superseded" if code == "ASSIGNMENT_CHANGED" else "unavailable"
                else:
                    results, state = inspect_configuration(
                        target, desired, self.facade, registered["configuration_observation"]
                    )
                save_check(
                    connection, row, target, results, state, started, max(started, self.clock())
                )
                return

        # Recheck consent, assignment and operation status before each individual provider GET.
        def guard():
            with self.engine.begin() as connection:
                latest = self._target_snapshot(connection, identifier, target_id)
                if latest is None or latest[1] != target or latest[3] is not None:
                    raise ValueError("CONFIGURATION_CONTEXT_CHANGED")

        try:
            bindings, observed = self.oci_observer(target, guard)
            results, state = oci_configuration_results(bindings, observed)
        except Exception:
            results, state = unavailable_results(target, None), "unavailable"

        with self.engine.begin() as connection:
            latest = self._target_snapshot(connection, identifier, target_id)
            if latest is None:
                return
            current_row, current_target, _, code = latest
            if current_target != target or code:
                state = "superseded" if code == "ASSIGNMENT_CHANGED" else "unavailable"
                results = unavailable_results(target, None, code or "ASSIGNMENT_CHANGED")
            save_check(
                connection, current_row, target, results, state, started, max(started, self.clock())
            )
