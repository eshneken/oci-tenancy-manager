"""Apply selected repairs and overrides to the exact registered OCI objects."""

import json
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert

from otm.configuration.observations import oci_configuration_results
from otm.configuration.override_contracts import OverrideValues, effective_content
from otm.configuration.repairs import oci_repair_source, record_repair_check
from otm.configuration.revisions import load_configuration
from otm.configuration.rollout import operation_row, save_target_result, update_intent
from otm.configuration.rollout_worker import (
    ConfigurationUpdateWorker,
    dispatch_code,
    target_is_current,
)
from otm.configuration.service import published_baseline
from otm.operations.contracts import canonical_hash
from otm.providers.baseline_oci import qualify_oci_override
from otm.providers.onboarding_baseline_oci import (
    BaselineObjectBinding,
    ChildBaselineWriter,
    OverrideUpdateRejected,
)
from otm.storage.tables import administrator, operation, operation_step, org_workspace, tenancy


# A second delivery that loses a claim cannot change the first delivery's outcome.
class OverrideClaimed(RuntimeError):
    pass


# Reuse the rollout reservation, immutable intent, one child step and native queue.
class OciOverrideWorker(ConfigurationUpdateWorker):
    # The writer factory supplies only clients for the registered child's permanent signer.
    def __init__(
        self,
        engine,
        workspace,
        clock,
        policy_loader,
        writer,
        *,
        signing_dispatch,
        baseline_rollout_enabled=False,
    ):
        super().__init__(
            engine, workspace, clock, policy_loader, None, signing_dispatch=signing_dispatch
        )
        self.writer = writer
        self.baseline_rollout_enabled = baseline_rollout_enabled

    # Recheck current actor, policy, assignment and signer in the normal workspace lock order.
    def _context(self, connection, identifier, *, allow_held=False, target_id=None):
        row = self._locked(connection, identifier, allow_held=allow_held)
        if row is None:
            raise OverrideClaimed()
        frozen = update_intent(row)
        intent = frozen.intent
        if intent.baseline.publication_mode != "oci":
            raise OverrideClaimed()
        if target_id is None:
            if intent.change_kind not in {"override_change", "repair"}:
                raise OverrideClaimed()
            (target,) = intent.targets
        else:
            if intent.change_kind != "baseline_update":
                raise OverrideClaimed()
            target = next(item for item in intent.targets if item.tenancy_id == target_id)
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
        child = (
            connection.execute(
                select(tenancy)
                .where(
                    tenancy.c.workspace_id == self.workspace,
                    tenancy.c.id == target.tenancy_id,
                )
                .with_for_update()
            )
            .mappings()
            .one_or_none()
        )
        code = dispatch_code(intent, frozen.actor, grant, self.policy_loader())
        if code:
            raise ValueError(code)
        if (
            not target_is_current(child, target, intent, identifier, provider_mode="oci")
            or published_baseline(connection, self.workspace, intent.baseline.id) != intent.baseline
            or load_configuration(
                connection,
                self.workspace,
                target.tenancy_id,
                target.configuration.id if target.configuration else None,
            )
            != target.configuration
        ):
            raise ValueError("TARGET_CHANGED")
        if not self.signing_dispatch(connection, self.workspace, target.tenancy_id, self.clock()):
            raise ValueError("PROVIDER_UNAVAILABLE")
        return row, intent, target

    # The existing per-child step keeps exact-object dispatch and verification receipts.
    def _receipts(self, connection, row, target):
        return (
            connection.execute(
                select(operation_step.c.inputs).where(
                    operation_step.c.workspace_id == self.workspace,
                    operation_step.c.operation_id == row["id"],
                    operation_step.c.intent_revision == 1,
                    operation_step.c.step_key == "configuration:" + str(target.tenancy_id),
                )
            ).scalar_one_or_none()
            or {}
        )

    # Persist a possible-send fence in the caller transaction and retain it across failed readback.
    def _checkpoint(self, connection, row, target, key, receipt, *, previous):
        receipts = self._receipts(connection, row, target)
        if receipts.get(key) != previous:
            raise OverrideClaimed()
        receipts[key] = receipt
        statement = insert(operation_step).values(
            workspace_id=self.workspace,
            operation_id=row["id"],
            intent_revision=1,
            step_key="configuration:" + str(target.tenancy_id),
            intent_event_id=row["current_intent_event_id"],
            command_kind="configuration_update",
            contract_version="configuration-update-1",
            inputs=receipts,
            state="running",
            execution_generation=1,
            attempt_number=1,
            current_attempt_id=uuid4(),
            effect_knowledge="unknown" if receipt["state"] == "sent" else "known",
        )
        connection.execute(
            statement.on_conflict_do_update(
                index_elements=[
                    operation_step.c.workspace_id,
                    operation_step.c.operation_id,
                    operation_step.c.intent_revision,
                    operation_step.c.step_key,
                ],
                set_={
                    "inputs": receipts,
                    "state": "running",
                    "effect_knowledge": statement.excluded.effect_knowledge,
                },
            )
        )
        connection.execute(
            update(operation)
            .where(
                operation.c.workspace_id == self.workspace,
                operation.c.id == row["id"],
            )
            .values(
                state="running",
                stage=(
                    "Applying baseline update"
                    if row.get("intent_data", {}).get("intent", {}).get("change_kind")
                    == "baseline_update"
                    else "Applying tenancy overrides"
                ),
                updated_at=self.clock(),
                effect_knowledge="unknown" if receipt["state"] == "sent" else "known",
                revision=operation.c.revision + 1,
            )
        )

    # An already verified effective value stays verified on redelivery; sent work only reads.
    def _apply_category(
        self,
        identifier,
        writer,
        binding,
        old,
        desired,
        guard,
        receipt,
        *,
        repair_fingerprint=None,
        rollout_target=None,
    ):
        key = binding.logical_key
        digest = canonical_hash(writer.desired(key, content=desired))
        expected = {"object": binding.object_ocid, "digest": digest}
        context = {"target_id": rollout_target} if rollout_target is not None else {}
        if receipt:
            if any(receipt.get(field) != value for field, value in expected.items()):
                raise ValueError("TARGET_CHANGED")
            if receipt.get("state") != "sent" or not receipt.get("etag"):
                raise ValueError("TARGET_CHANGED")

        # The immutable desired digest and provider revision are committed before the PUT.
        def before_send(target_binding, target_digest, etag):
            nonlocal receipt
            if (target_binding, target_digest) != (binding, digest):
                raise ValueError("TARGET_CHANGED")
            sent = {**expected, "etag": etag, "state": "sent"}
            with self.engine.begin() as connection:
                row, _, target = self._context(connection, identifier, **context)
                self._checkpoint(connection, row, target, key, sent, previous=None)
            receipt = sent

        try:
            observation = writer.apply_override(
                binding,
                old,
                desired,
                guard=guard,
                checkpoint=receipt,
                before_send=before_send,
                **({"repair_fingerprint": repair_fingerprint} if repair_fingerprint else {}),
                **({"observe_result": True} if rollout_target is not None else {}),
            )
        except OverrideUpdateRejected as error:
            if rollout_target is not None:
                raise
            with self.engine.begin() as connection:
                row, intent, target = self._context(connection, identifier)
                status = error.args[0] if error.args else 400
                self._reject(connection, row, intent, target, key, receipt, status=status)
            raise OverrideClaimed() from None
        with self.engine.begin() as connection:
            row, _, target = self._context(connection, identifier, **context)
            verified = {**expected, "state": "verified"}
            if repair_fingerprint or rollout_target is not None:
                if not observation or observation.get("matching") is not True:
                    raise ValueError("CONFIGURATION_UNVERIFIED")
                verified["observation"] = observation
            self._checkpoint(connection, row, target, key, verified, previous=receipt)
        return observation

    # A confirmed rejection releases the reservation only with no earlier category to preserve.
    # The operator recovery uses this same transition after independent Audit and object readback.
    def _reject(self, connection, row, intent, target, category, receipt, *, status=400):
        receipts = self._receipts(connection, row, target)
        if not receipt or receipt.get("state") != "sent" or receipts.get(category) != receipt:
            raise OverrideClaimed()
        change = "repair" if intent.change_kind == "repair" else "override"
        release = len(receipts) == 1 and (
            intent.change_kind == "repair"
            or target.source_configuration_id == target.source_verified_configuration_id
        )
        rejected = {**receipt, "state": "rejected", "status": status}
        self._checkpoint(connection, row, target, category, rejected, previous=receipt)
        at = self.clock()
        save_target_result(
            connection,
            row,
            target,
            intent.baseline,
            at,
            code="CONFIGURATION_REJECTED",
            category=category,
            effect="none" if release else "known",
        )
        if release:
            connection.execute(
                update(tenancy)
                .where(
                    tenancy.c.workspace_id == self.workspace,
                    tenancy.c.id == target.tenancy_id,
                    tenancy.c.operation_id == row["id"],
                )
                .values(
                    desired_configuration_id=target.source_configuration_id,
                    operation_id=None,
                    updated_at=at,
                    revision=tenancy.c.revision + 1,
                )
            )
            connection.execute(
                update(org_workspace)
                .where(
                    org_workspace.c.id == self.workspace,
                )
                .values(registry_revision=org_workspace.c.registry_revision + 1)
            )
        connection.execute(
            update(operation)
            .where(
                operation.c.workspace_id == self.workspace,
                operation.c.id == row["id"],
            )
            .values(
                state="failed" if release else "needs_attention",
                stage=f"OCI rejected the {category} {change} (HTTP {status})",
                effect_knowledge="none" if release else "known",
                updated_at=at,
                completed_at=at if release else None,
                revision=operation.c.revision + 1,
            )
        )
        return release

    # Override success advances verified heads; repair success seals current check evidence.
    def _seal(
        self,
        connection,
        row,
        intent,
        target,
        *,
        code,
        category=None,
        repair_results=None,
        replacements=None,
    ):
        at = self.clock()
        complete = code == "CONFIGURATION_VERIFIED"
        effect = row["effect_knowledge"]
        save_target_result(
            connection,
            row,
            target,
            intent.baseline,
            at,
            code=code,
            category=category,
            effect=effect,
        )
        if complete:
            heads = (
                {
                    "verified_baseline_version_id": intent.baseline.id,
                    "last_verified_configuration_id": target.configuration.id
                    if target.configuration
                    else None,
                    "configuration_verified_at": at,
                }
                if repair_results is None
                else {}
            )
            if replacements:
                observation = (
                    connection.scalar(
                        select(tenancy.c.configuration_observation).where(
                            tenancy.c.workspace_id == self.workspace,
                            tenancy.c.id == target.tenancy_id,
                        )
                    )
                    or {}
                )
                heads["configuration_observation"] = {
                    **observation,
                    "oci_replacements": {**observation.get("oci_replacements", {}), **replacements},
                }
            connection.execute(
                update(tenancy)
                .where(
                    tenancy.c.workspace_id == self.workspace,
                    tenancy.c.id == target.tenancy_id,
                    tenancy.c.operation_id == row["id"],
                )
                .values(
                    operation_id=None,
                    updated_at=at,
                    revision=tenancy.c.revision + 1,
                    **heads,
                )
            )
            connection.execute(
                update(org_workspace)
                .where(
                    org_workspace.c.id == self.workspace,
                )
                .values(registry_revision=org_workspace.c.registry_revision + 1)
            )
        if complete and repair_results is not None:
            record_repair_check(
                connection,
                row,
                {"workspace_id": self.workspace, "id": target.tenancy_id},
                self.policy_loader().policy,
                repair_results,
                at,
            )
        connection.execute(
            update(operation)
            .where(
                operation.c.workspace_id == self.workspace,
                operation.c.id == row["id"],
            )
            .values(
                state="succeeded" if complete else "needs_attention",
                stage=(
                    "Selected configuration repair verified"
                    if complete
                    else "Configuration repair needs attention"
                )
                if intent.change_kind == "repair"
                else (
                    "Tenancy overrides verified" if complete else "Tenancy overrides need attention"
                ),
                updated_at=at,
                completed_at=at if complete else None,
                revision=operation.c.revision + 1,
            )
        )

    # Persist the send fence and acknowledged ID, then independently verify one replacement.
    def _replace_leaf(
        self,
        identifier,
        writer,
        binding,
        desired,
        guard,
        category,
        reviewed,
        receipt,
        parent,
        known,
    ):
        key = binding.logical_key
        checkpoint = receipt.get("objects", {}).get(key)
        digest = canonical_hash(writer.desired(key, content=desired))
        expected = {"object": binding.object_ocid, "digest": digest}
        if checkpoint and any(checkpoint.get(field) != value for field, value in expected.items()):
            raise ValueError("TARGET_CHANGED")
        if checkpoint and checkpoint["state"] == "verified":
            return receipt, BaselineObjectBinding.model_validate_json(
                json.dumps(checkpoint["replacement"])
            )
        if parent and parent.logical_key not in known:
            known[parent.logical_key] = writer.verify_replacement_parent(parent, guard)

        # Each checkpoint advances only when the exact prior category receipt still matches.
        def persist(value):
            nonlocal checkpoint, receipt
            changed = {
                **receipt,
                "state": "sent",
                "objects": {**receipt.get("objects", {}), key: value},
            }
            with self.engine.begin() as connection:
                row, _, target = self._context(connection, identifier)
                self._checkpoint(
                    connection,
                    row,
                    target,
                    category,
                    changed,
                    previous=receipt if "objects" in receipt else None,
                )
            receipt, checkpoint = changed, value

        # An OCI ID returned by create fences subsequent deliveries to the same resource.
        def acknowledge(candidate):
            persist({**checkpoint, "candidate": candidate})

        # Both mutation paths commit the same single-send checkpoint before dispatch.
        def before_send():
            persist({**expected, "state": "sent"})

        try:
            if reviewed.reactivate:
                replacement, observation = writer.reactivate_tag(
                    binding, reviewed.fingerprint, guard, before_send, receipt=checkpoint
                )
            else:
                replacement, observation = writer.recreate_object(
                    binding,
                    desired,
                    identifier,
                    reviewed.fingerprint,
                    guard,
                    before_send,
                    acknowledge,
                    receipt=checkpoint,
                    parent=parent,
                    orphaned=reviewed.orphaned,
                )
        except OverrideUpdateRejected as error:
            if len(receipt["objects"]) == 1:
                with self.engine.begin() as connection:
                    row, intent, target = self._context(connection, identifier)
                    self._reject(
                        connection, row, intent, target, category, receipt, status=error.args[0]
                    )
                raise OverrideClaimed() from None
            raise
        persist(
            {
                **expected,
                "state": "verified",
                "replacement": replacement.model_dump(mode="json"),
            }
        )
        known[key] = observation
        return receipt, replacement

    # Apply missing leaves in baseline dependency order and prepare their exact final bindings.
    def _replace_category(
        self, identifier, writer, bindings, desired, guard, category, reviewed, receipt, known
    ):
        original = bindings["namespace" if category == "tags" else category]
        objects = reviewed.repair_missing
        if not objects.keys() <= bindings.keys() or any(
            bindings[key].object_ocid != item.binding_ocid for key, item in objects.items()
        ):
            raise ValueError("TARGET_CHANGED")
        namespace = objects.get("namespace")
        if namespace and not namespace.reactivate:
            graph = {
                key
                for key in bindings
                if key == "namespace" or key.startswith(("tag:", "default:"))
            }
            if objects.keys() != graph or any(item.reactivate for item in objects.values()):
                raise ValueError("TARGET_CHANGED")
        expected = {
            "object": original.object_ocid,
            "digest": canonical_hash(
                {key: item.model_dump(mode="json") for key, item in objects.items()}
            ),
        }
        if receipt and (
            any(receipt.get(field) != value for field, value in expected.items())
            or not receipt.get("objects", {}).keys() <= objects.keys()
        ):
            raise ValueError("TARGET_CHANGED")
        current, replacements = receipt or expected, {}
        for key in writer.keys():
            if key not in objects:
                continue
            parent = (
                bindings["namespace"]
                if key.startswith("tag:")
                else bindings["tag:" + key.split(":", 1)[1]]
                if key.startswith("default:")
                else None
            )
            current, replacement = self._replace_leaf(
                identifier,
                writer,
                bindings[key],
                desired,
                guard,
                category,
                objects[key],
                current,
                parent,
                known,
            )
            bindings[key] = replacement
            if not objects[key].reactivate:
                replacements[key] = replacement.model_dump(mode="json")
        if current["state"] != "verified":
            verified = {
                **current,
                "state": "verified",
                "replacements": replacements,
            }
            with self.engine.begin() as connection:
                row, _, target = self._context(connection, identifier)
                self._checkpoint(connection, row, target, category, verified, previous=current)
        return replacements

    # Reuse this delivery's readbacks; read previously verified bindings again for fresh evidence.
    def _repair(self, identifier, source, target, baseline, guard, receipts):
        bindings_seen, observations = source.evidence_for(target.repair_categories)
        desired = effective_content(baseline, target.overrides)
        writer, bindings, current = self.writer(target, baseline.id, guard)
        inventory = {
            key: binding.object_ocid
            for key, binding in bindings.items()
            if key in {"policy", "quota", "budget", "namespace"}
        }
        if (
            writer.baseline != baseline
            or bindings_seen != target.repair_bindings
            or inventory
            != {
                ("namespace" if key == "tags" else key): value
                for key, value in bindings_seen.items()
            }
        ):
            raise ValueError("TARGET_CHANGED")
        if set(receipts) - set(target.repair_categories):
            raise ValueError("TARGET_CHANGED")
        known, replacements = {}, {}
        for key in target.repair_categories:
            receipt = receipts.get(key)
            if receipt and receipt.get("state") == "rejected":
                raise OverrideClaimed()
            if observations[key].repair_missing:
                replacements.update(
                    self._replace_category(
                        identifier,
                        writer,
                        bindings,
                        desired,
                        current,
                        key,
                        observations[key],
                        receipt,
                        known,
                    )
                )
                continue
            if receipt and receipt.get("state") == "verified":
                if (
                    receipt.get("object") != bindings[key].object_ocid
                    or receipt.get("digest") != canonical_hash(writer.desired(key, content=desired))
                    or receipt.get("observation", {}).get("matching") is not True
                ):
                    raise ValueError("TARGET_CHANGED")
                continue
            known[key] = self._apply_category(
                identifier,
                writer,
                bindings[key],
                baseline.content,
                desired,
                current,
                receipt,
                repair_fingerprint=observations[key].repair_fingerprint,
            )
        observed = writer.observe_assigned(
            tuple(bindings.values()),
            read_guard=current,
            effective=desired,
            evidence=True,
            known=known,
        )
        results, state = oci_configuration_results(tuple(bindings.values()), observed)
        if state == "unavailable":
            raise ValueError("CONFIGURATION_UNVERIFIED")
        with self.engine.begin() as connection:
            row, intent, target = self._context(connection, identifier)
            self._seal(
                connection,
                row,
                intent,
                target,
                code="CONFIGURATION_VERIFIED",
                repair_results=results,
                replacements=replacements,
            )

    # Check the sealed observation against the current assignment and reviewed fingerprint.
    def _repair_source(self, connection, target, receipts):
        child = (
            connection.execute(
                select(tenancy).where(
                    tenancy.c.workspace_id == self.workspace,
                    tenancy.c.id == target.tenancy_id,
                )
            )
            .mappings()
            .one()
        )
        source = oci_repair_source(
            connection,
            self.workspace,
            child,
            self.policy_loader().policy,
            self.clock(),
            allow_aged=bool(receipts),
        )
        if (
            source.evidence.check_id != target.repair_check_id
            or source.evidence.context_hash != target.repair_context_hash
            or source.row["audit_hash"] != target.repair_observation_hash
            or source.context.overrides != target.overrides
        ):
            raise ValueError("TARGET_CHANGED")
        return source

    # A changed observation before any write releases the child for a fresh check and review.
    def _release_stale_repair(self, connection, row, intent, target):
        if row["effect_knowledge"] != "none" or self._receipts(connection, row, target):
            return False
        at = self.clock()
        save_target_result(
            connection,
            row,
            target,
            intent.baseline,
            at,
            code="CONFIGURATION_REPAIR_STALE",
            effect="none",
        )
        connection.execute(
            update(tenancy)
            .where(
                tenancy.c.workspace_id == self.workspace,
                tenancy.c.id == target.tenancy_id,
                tenancy.c.operation_id == row["id"],
            )
            .values(operation_id=None, updated_at=at, revision=tenancy.c.revision + 1)
        )
        connection.execute(
            update(org_workspace)
            .where(
                org_workspace.c.id == self.workspace,
            )
            .values(registry_revision=org_workspace.c.registry_revision + 1)
        )
        connection.execute(
            update(operation)
            .where(
                operation.c.workspace_id == self.workspace,
                operation.c.id == row["id"],
            )
            .values(
                state="failed",
                stage="Configuration changed before repair. Run a new check.",
                updated_at=at,
                completed_at=at,
                revision=operation.c.revision + 1,
            )
        )
        return True

    # Dispatch baseline jobs through the shared per-target fleet loop and existing work queue.
    def run(self, identifier):
        if not self.baseline_rollout_enabled:
            return self._run_single(identifier)
        with self.engine.connect() as connection:
            accepted = operation_row(connection, self.workspace, identifier)
            if not accepted or accepted["state"] not in {"queued", "running"}:
                return
            baseline = update_intent(accepted).intent.change_kind == "baseline_update"
        if baseline:
            return super().run(identifier)
        self._run_single(identifier)

    # Advance the verified assignment only after the complete current target is readable.
    def _publish_assignment(self, connection, row, intent, target, writer, bindings, retained):
        at = self.clock()
        snapshot = {
            "baseline_id": str(intent.baseline.id),
            "bindings": {
                key: item.model_dump(mode="json")
                for key, item in writer.assignment_bindings(bindings).items()
            },
            "retained_tags": {key: item.model_dump(mode="json") for key, item in retained.items()},
        }
        save_target_result(
            connection,
            row,
            target,
            intent.baseline,
            at,
            code="CONFIGURATION_VERIFIED",
            effect="known",
        )
        receipts = self._receipts(connection, row, target)
        connection.execute(
            update(operation_step)
            .where(
                operation_step.c.workspace_id == self.workspace,
                operation_step.c.operation_id == row["id"],
                operation_step.c.step_key == "configuration:" + str(target.tenancy_id),
            )
            .values(inputs={**receipts, "assignment": snapshot})
        )
        connection.execute(
            update(tenancy)
            .where(tenancy.c.workspace_id == self.workspace, tenancy.c.id == target.tenancy_id)
            .values(
                operation_id=None,
                verified_baseline_version_id=intent.baseline.id,
                last_verified_configuration_id=target.configuration.id
                if target.configuration
                else None,
                configuration_verified_at=at,
                configuration_observation={"oci_assignment": snapshot},
                updated_at=at,
                revision=tenancy.c.revision + 1,
            )
        )
        connection.execute(
            update(org_workspace)
            .where(org_workspace.c.id == self.workspace)
            .values(registry_revision=org_workspace.c.registry_revision + 1)
        )

    # Checkpoint an add or removal under the target's reservation before sending OCI a write.
    def _rollout_leaf(
        self, identifier, target_id, writer, key, guard, receipt, *, parent=None, removing=None
    ):
        expected = (
            {"remove": removing.object_ocid}
            if removing
            else {"parent": parent.object_ocid, "digest": canonical_hash(writer.desired(key))}
        )
        if receipt:
            if any(receipt.get(name) != value for name, value in expected.items()):
                raise ValueError("TARGET_CHANGED")
            if receipt["state"] == "verified":
                return (
                    None
                    if removing
                    else BaselineObjectBinding.model_validate_json(json.dumps(receipt["binding"]))
                )

        # CAS on the previous receipt prevents concurrent native delivery from sending twice.
        def persist(new):
            nonlocal receipt
            with self.engine.begin() as connection:
                row, _, target = self._context(connection, identifier, target_id=target_id)
                self._checkpoint(connection, row, target, key, new, previous=receipt)
            receipt = new

        # Persist the potential send before egress and the candidate ID before readback.
        def before_send():
            persist({**expected, "state": "sent"})

        # Only this dispatch's acknowledged candidate may be independently observed on replay.
        def acknowledge(candidate):
            persist({**receipt, "candidate": candidate})

        if removing:
            writer.remove_rollout_default(removing, guard, before_send, receipt=receipt)
            persist({**expected, "state": "verified"})
            return None
        created = writer.add_rollout_leaf(
            key, identifier, parent, guard, before_send, acknowledge, receipt=receipt
        )
        persist({**expected, "state": "verified", "binding": created.model_dump(mode="json")})
        return created

    # A completed target must survive late deliveries and independent updates of its registration.
    def _rollout_verified(self, connection, identifier, target_id):
        return (
            connection.scalar(
                select(operation_step.c.state).where(
                    operation_step.c.workspace_id == self.workspace,
                    operation_step.c.operation_id == identifier,
                    operation_step.c.step_key == "configuration:" + str(target_id),
                )
            )
            == "verified"
        )

    # Reconcile one OCI child independently. A verified sibling releases its own reservation.
    def _target(self, identifier, target_id):
        try:
            with self.engine.begin() as connection:
                row = self._locked(connection, identifier)
                if not row or self._rollout_verified(connection, identifier, target_id):
                    return
                row, intent, target = self._context(connection, identifier, target_id=target_id)
                prior = published_baseline(connection, self.workspace, target.source_baseline_id)
                prior_configuration = load_configuration(
                    connection, self.workspace, target_id, target.source_configuration_id
                )
                if prior_configuration and prior_configuration.baseline_version_id != prior.id:
                    raise ValueError("TARGET_CHANGED")
                old = effective_content(prior, prior_configuration or OverrideValues())
                desired = effective_content(intent.baseline, target.overrides)
                qualify_oci_override(desired)
                receipts = self._receipts(connection, row, target)
                observation = (
                    connection.scalar(
                        select(tenancy.c.configuration_observation).where(
                            tenancy.c.workspace_id == self.workspace, tenancy.c.id == target_id
                        )
                    )
                    or {}
                )

            # Recheck the same locked registration before each provider request and readback.
            def guard():
                with self.engine.begin() as connection:
                    self._context(connection, identifier, target_id=target_id)

            writer, bindings, current = self.writer(target, prior.id, guard)
            if writer.baseline != prior:
                raise ValueError("TARGET_CHANGED")
            successor = ChildBaselineWriter(
                writer.scope,
                intent.baseline,
                writer.identity,
                writer.quotas,
                writer.budgets,
                writer.verify_child,
                transport_guard=writer.transport_guard,
                ownership_baseline_id=writer.ownership_baseline_id or prior.id,
            )
            old_values = {key: writer.desired(key, content=old) for key in writer.keys()}
            target_values = {
                key: successor.desired(key, content=desired) for key in successor.keys()
            }
            known = {}
            if target.source_verified_id is None and not receipts:
                # Older registrations must prove their original assignment before the first send.
                originals = tuple(bindings.values())
                starting = writer.observe_assigned(
                    originals, read_guard=current, effective=old, known={}, evidence=True
                )
                if oci_configuration_results(originals, starting)[1] != "matching":
                    raise ValueError("CONFIGURATION_UNVERIFIED")
                known = {
                    key: value
                    for key, value in starting.items()
                    if key in target_values and target_values[key] == old_values[key]
                }
            retained = {}
            for key, value in (
                observation.get("oci_assignment", {}).get("retained_tags", {}).items()
            ):
                item = BaselineObjectBinding.model_validate_json(json.dumps(value))
                if item.logical_key != key or not key.startswith("tag:"):
                    raise ValueError("TARGET_CHANGED")
                if item.parent_ocid == bindings["namespace"].object_ocid:
                    retained[key] = item
            active = set(target_values)
            removed = set(bindings) - active
            added = active - set(bindings)
            if added and not receipts:
                writer.require_rollout_default_capacity(
                    current,
                    sum(key.startswith("default:") for key in added),
                    {bindings[key].object_ocid for key in removed if key.startswith("default:")},
                )
            for key in sorted(removed):
                if key.startswith("default:"):
                    self._rollout_leaf(
                        identifier,
                        target_id,
                        writer,
                        key,
                        current,
                        receipts.get(key),
                        removing=bindings[key],
                    )
                else:
                    retained[key] = bindings[key]
            projected = {}
            for key in successor.keys():
                receipt = receipts.get(key)
                if key in added:
                    parent_key = (
                        "namespace"
                        if key.startswith("tag:")
                        else "tag:" + key.removeprefix("default:")
                    )
                    parent = projected[parent_key]
                    if parent_key not in known:
                        known[parent_key] = successor.verify_replacement_parent(parent, current)
                    if key in retained:
                        item = successor.assignment_binding(retained.pop(key), key)
                        known[key] = successor.verify_replacement_parent(item, current)
                    else:
                        item = self._rollout_leaf(
                            identifier,
                            target_id,
                            successor,
                            key,
                            current,
                            receipt,
                            parent=parent,
                        )
                        if not receipt or receipt.get("state") != "verified":
                            known[key] = {"matching": True}
                    projected[key] = item
                    continue
                projected[key] = successor.assignment_binding(bindings[key], key)
                if old_values[key] != target_values[key]:
                    if receipt and receipt.get("state") == "verified":
                        continue
                    known[key] = self._apply_category(
                        identifier,
                        writer,
                        bindings[key],
                        old,
                        desired,
                        current,
                        receipt,
                        rollout_target=target_id,
                    )
            inventory = tuple(projected.values())
            observed = successor.observe_assigned(
                inventory, read_guard=current, effective=desired, known=known, evidence=True
            )
            _, state = oci_configuration_results(inventory, observed)
            if state != "matching":
                raise ValueError("CONFIGURATION_UNVERIFIED")
            with self.engine.begin() as connection:
                row, intent, target = self._context(connection, identifier, target_id=target_id)
                self._publish_assignment(
                    connection, row, intent, target, successor, projected, retained
                )
        except OverrideClaimed:
            return
        except Exception:
            with self.engine.begin() as connection:
                row = self._locked(connection, identifier)
                if row and not self._rollout_verified(connection, identifier, target_id):
                    intent = update_intent(row).intent
                    target = next(item for item in intent.targets if item.tenancy_id == target_id)
                    receipts = self._receipts(connection, row, target)
                    save_target_result(
                        connection,
                        row,
                        target,
                        intent.baseline,
                        self.clock(),
                        code="CONFIGURATION_UNVERIFIED",
                        effect="unknown"
                        if any(item["state"] == "sent" for item in receipts.values())
                        else "known"
                        if receipts
                        else "none",
                    )

    # Network requests run outside SQL transactions and never replay a possible dispatch.
    def _run_single(self, identifier):
        category = None
        try:
            with self.engine.begin() as connection:
                row, intent, target = self._context(connection, identifier)
                receipts = self._receipts(connection, row, target)
                if intent.change_kind == "repair":
                    source = self._repair_source(connection, target, receipts)
                else:
                    source = None
                    previous = load_configuration(
                        connection,
                        self.workspace,
                        target.tenancy_id,
                        target.source_configuration_id,
                    )
                    if previous and previous.baseline_version_id != intent.baseline.id:
                        raise ValueError("TARGET_CHANGED")
                    old = effective_content(intent.baseline, previous or OverrideValues())
                    desired = effective_content(intent.baseline, target.configuration)
                    qualify_oci_override(desired)

            # A revoked current assignment or signing binding stops retry and readback.
            def guard():
                with self.engine.begin() as connection:
                    self._context(connection, identifier)

            if source is not None:
                self._repair(identifier, source, target, intent.baseline, guard, receipts)
                return
            categories = tuple(
                key
                for key, field in (
                    ("policy", "policy_statements"),
                    ("quota", "quota_statements"),
                    ("budget", "monthly_budget_amount"),
                )
                if getattr(old, field) != getattr(desired, field)
            )
            if set(receipts) - set(categories):
                raise ValueError("TARGET_CHANGED")
            if any(receipt.get("state") == "rejected" for receipt in receipts.values()):
                return
            pending = tuple(
                key for key in categories if receipts.get(key, {}).get("state") != "verified"
            )
            if pending:
                writer, bindings, current = self.writer(target, intent.baseline.id, guard)
                if writer.baseline != intent.baseline or not all(
                    key in bindings for key in pending
                ):
                    raise ValueError("TARGET_CHANGED")
                for category in pending:
                    self._apply_category(
                        identifier,
                        writer,
                        bindings[category],
                        old,
                        desired,
                        current,
                        receipts.get(category),
                    )
            with self.engine.begin() as connection:
                row, intent, target = self._context(connection, identifier)
                self._seal(connection, row, intent, target, code="CONFIGURATION_VERIFIED")
        except OverrideClaimed:
            return
        except Exception as error:
            code = (
                str(error)
                if isinstance(error, ValueError)
                and str(error)
                in {
                    "AUTHORIZATION_CHANGED",
                    "TARGET_CHANGED",
                    "LIFECYCLE_UNAVAILABLE",
                    "PROVIDER_UNAVAILABLE",
                }
                else "CONFIGURATION_UNVERIFIED"
            )
            with self.engine.begin() as connection:
                row = self._locked(connection, identifier)
                if row:
                    intent = update_intent(row).intent
                    if intent.baseline.publication_mode == "oci" and intent.change_kind in {
                        "override_change",
                        "repair",
                    }:
                        if (
                            intent.change_kind == "repair"
                            and str(error)
                            in {"OCI_REPAIR_OBSERVATION_CHANGED", "CONFIGURATION_REPAIR_BLOCKED"}
                            and self._release_stale_repair(
                                connection, row, intent, intent.targets[0]
                            )
                        ):
                            return
                        self._seal(
                            connection, row, intent, intent.targets[0], code=code, category=category
                        )
