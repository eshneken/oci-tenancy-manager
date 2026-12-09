"""Exercise the OCI override worker's durable checkpoints without network or SQL egress."""

from contextlib import nullcontext
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from test_onboarding_baseline_oci import baseline_case, binding

from otm.configuration.override_contracts import OverrideValues, TenancyConfiguration
from otm.configuration.override_worker_oci import OciOverrideWorker, OverrideClaimed
from otm.operations.contracts import canonical_hash


# Independently simulate the persisted row, provider object and exact bound signer.
@pytest.fixture
def override_worker_case(monkeypatch):
    case = baseline_case()
    connection = Mock()
    engine = Mock()
    engine.begin.side_effect = lambda: nullcontext(connection)
    identifier, tenancy_id = uuid4(), uuid4()
    operation = {
        "id": identifier,
        "effect_knowledge": "none",
        "current_intent_event_id": uuid4(),
    }
    values = OverrideValues(monthly_budget_override_amount=Decimal("762"))
    target = SimpleNamespace(
        tenancy_id=tenancy_id,
        configuration=TenancyConfiguration(
            **values.model_dump(),
            id=uuid4(),
            tenancy_id=tenancy_id,
            baseline_version_id=case.writer.baseline.id,
            revision_number=1,
            previous_id=None,
            operation_id=identifier,
            created_by="test",
            created_at=datetime.now(UTC),
            effective_hash="a" * 64,
        ),
        source_configuration_id=None,
    )
    intent = SimpleNamespace(
        baseline=case.writer.baseline,
        change_kind="override_change",
        targets=(target,),
        administrator_id=uuid4(),
    )
    receipts = {}
    writer_factory = Mock()
    worker = OciOverrideWorker(
        engine, "workspace", Mock(), Mock(), writer_factory, signing_dispatch=Mock()
    )
    worker._locked = Mock(return_value=operation)
    worker._context = Mock(return_value=(operation, intent, target))
    worker._receipts = Mock(return_value=receipts)
    monkeypatch.setattr(
        "otm.configuration.override_worker_oci.update_intent",
        Mock(return_value=SimpleNamespace(intent=intent, actor=Mock())),
    )
    monkeypatch.setattr(
        "otm.configuration.override_worker_oci.load_configuration", Mock(return_value=None)
    )
    outcome = Mock()
    monkeypatch.setattr("otm.configuration.override_worker_oci.save_target_result", outcome)
    pinned = binding(case, "budget")

    # Each retry checks the latest authorized worker context before its exact read.
    def materialize(received, baseline_id, guard):
        assert received is target and baseline_id == intent.baseline.id
        return case.writer, {"budget": pinned}, guard

    # A successful SDK write becomes visible only through the independent GET.
    def send(resource_id, details, **kwargs):
        assert resource_id == pinned.object_ocid and kwargs["if_match"] == "actual-revision"
        case.objects["budget"].data.amount = details.amount

    writer_factory.side_effect = materialize
    case.budgets.update_budget.side_effect = send
    return SimpleNamespace(
        worker=worker,
        identifier=identifier,
        intent=intent,
        target=target,
        engine=engine,
        case=case,
        connection=connection,
        writer_factory=writer_factory,
        outcome=outcome,
        receipts=receipts,
        pinned=pinned,
        operation=operation,
    )


# A resumed receipt verifies only, while fresh work persists its fence before the single PUT.
@pytest.mark.parametrize(
    "route", ["fresh", "sent", "verified", "duplicate", "changed", "no_change"]
)
def test_override_worker_preserves_current_receipts(override_worker_case, route):
    c = override_worker_case
    expected = c.case.writer.desired(
        "budget",
        content=c.intent.baseline.content.model_copy(
            update={"monthly_budget_amount": Decimal("762")}
        ),
    )
    if route in {"sent", "verified", "changed"}:
        c.receipts["budget"] = {
            "object": c.pinned.object_ocid,
            "digest": canonical_hash(expected) if route != "changed" else "foreign",
            "state": "verified" if route == "verified" else "sent",
            "etag": "previous",
        }
        c.case.objects["budget"].data.amount = 762
    if route == "duplicate":
        c.worker._context.side_effect = OverrideClaimed
    elif route == "no_change":
        c.target.configuration = c.target.configuration.model_copy(
            update={"monthly_budget_override_amount": None}
        )

    c.worker.run(c.identifier)
    assert c.case.budgets.update_budget.call_count == int(route == "fresh")
    assert c.case.budgets.get_budget.call_count == {"fresh": 2, "sent": 1}.get(route, 0)
    if route in {"verified", "no_change", "duplicate"}:
        c.writer_factory.assert_not_called()
    if route == "duplicate":
        c.outcome.assert_not_called()
    else:
        assert c.outcome.call_args.kwargs["code"] == (
            "TARGET_CHANGED" if route == "changed" else "CONFIGURATION_VERIFIED"
        )


# A stale/revoked source fails independently of the SDK and cannot reach the write client.
@pytest.mark.parametrize(
    "damage",
    [
        "authority",
        "target",
        "signer",
        "intent",
        "baseline",
        "wrong_kind",
        "missing",
        "foreign_mode",
        None,
    ],
)
def test_override_worker_rechecks_exact_context(override_worker_case, monkeypatch, damage):
    c = override_worker_case
    m = "otm.configuration.override_worker_oci."
    monkeypatch.setattr(
        m + "dispatch_code",
        Mock(return_value="AUTHORIZATION_CHANGED" if damage == "authority" else None),
    )
    monkeypatch.setattr(m + "target_is_current", Mock(return_value=damage != "target"))
    monkeypatch.setattr(m + "published_baseline", Mock(return_value=c.intent.baseline))
    monkeypatch.setattr(m + "load_configuration", Mock(return_value=c.target.configuration))
    c.worker.signing_dispatch.return_value = damage != "signer"
    if damage == "missing":
        c.worker._locked.return_value = None
    if damage == "foreign_mode":
        c.intent.baseline = c.intent.baseline.model_copy(update={"publication_mode": "simulated"})
    if damage in {"baseline", "wrong_kind"}:
        if damage == "baseline":
            c.intent.change_kind = "baseline_update"
            first = SimpleNamespace(tenancy_id=uuid4())
            c.intent.targets = (first, c.target)
            assert OciOverrideWorker._context(
                c.worker, c.connection, c.identifier, target_id=c.target.tenancy_id
            ) == (c.operation, c.intent, c.target)
            c.worker.signing_dispatch.assert_called_once()
        else:
            with pytest.raises(OverrideClaimed):
                OciOverrideWorker._context(
                    c.worker, c.connection, c.identifier, target_id=c.target.tenancy_id
                )
            c.worker.signing_dispatch.assert_not_called()
    elif damage in {"intent", "missing", "foreign_mode"}:
        if damage == "intent":
            c.intent.change_kind = "baseline_update"
        with pytest.raises(OverrideClaimed):
            OciOverrideWorker._context(c.worker, c.connection, c.identifier)
    elif damage is not None:
        code = {
            "authority": "AUTHORIZATION_CHANGED",
            "target": "TARGET_CHANGED",
            "signer": "PROVIDER_UNAVAILABLE",
        }[damage]
        with pytest.raises(ValueError, match=code):
            OciOverrideWorker._context(c.worker, c.connection, c.identifier)
    else:
        assert OciOverrideWorker._context(c.worker, c.connection, c.identifier) == (
            c.operation,
            c.intent,
            c.target,
        )


# Restore the prior assignment for a sole rejection; partial updates retain their reservation.
@pytest.mark.parametrize("partial", [False, True])
def test_worker_rejection_releases_only_a_sole_failed_dispatch(override_worker_case, partial):
    from otm.providers.onboarding_baseline_oci import OverrideUpdateRejected

    c = override_worker_case
    c.target.source_verified_configuration_id = None
    c.case.budgets.update_budget.side_effect = OverrideUpdateRejected
    if partial:
        c.receipts["policy"] = {"state": "verified"}
        c.target.configuration = c.target.configuration.model_copy(
            update={
                "policy_override_statements": ("Allow group Example to read instances in tenancy",)
            }
        )
    c.worker.run(c.identifier)
    outcome = c.outcome.call_args.kwargs
    assert outcome["code"] == "CONFIGURATION_REJECTED"
    assert outcome["effect"] == ("known" if partial else "none")
    assert c.receipts["budget"]["state"] == "rejected"
    c.case.budgets.update_budget.assert_called_once()
    c.case.budgets.get_budget.assert_called_once()
    c.worker.run(c.identifier)
    c.case.budgets.update_budget.assert_called_once()


# Selected repair persists exact readback and incorporates it into the complete drift check.
@pytest.mark.parametrize(
    "case",
    [
        "fresh",
        "inherited",
        "verified",
        "changed_since_verified",
        "sent",
        "stale",
        "unavailable",
        "binding",
    ],
)
def test_worker_repairs_selected_object_without_repeating_mutations(
    override_worker_case, monkeypatch, case
):
    from otm.configuration.observations import oci_configuration_results
    from otm.configuration.override_contracts import effective_content
    from otm.configuration.repairs import OciRepairSource

    c = override_worker_case
    p = c.case
    c.intent.change_kind = "repair"
    c.target.overrides = c.target.configuration
    if case == "inherited":
        c.target.configuration = None
        c.target.overrides = OverrideValues()
    c.target.repair_categories = ("budget",)
    c.target.repair_check_id = uuid4()
    c.target.repair_context_hash = "a" * 64
    c.target.repair_observation_hash = "b" * 64
    desired = effective_content(c.intent.baseline, c.target.overrides)
    inventory = {key: binding(p, key) for key in p.writer.keys()}
    p.objects["budget"].data.amount = 901
    p.objects["policy"].data.statements = ["External difference"]
    initial = p.writer.observe_assigned(
        tuple(inventory.values()),
        read_guard=Mock(),
        effective=desired,
        evidence=True,
    )
    results, _ = oci_configuration_results(tuple(inventory.values()), initial)
    source = OciRepairSource(
        {"audit_hash": "b" * 64},
        SimpleNamespace(overrides=c.target.overrides),
        SimpleNamespace(check_id=c.target.repair_check_id, context_hash="a" * 64, results=results),
    )
    c.target.repair_bindings = {row.category: row.binding_ocid for row in results}
    module = "otm.configuration.override_worker_oci."
    monkeypatch.setattr(module + "oci_repair_source", Mock(return_value=source))
    seal_check = Mock()
    monkeypatch.setattr(module + "record_repair_check", seal_check)

    # Materialize the inventory once and reuse selected readback at completion.
    def materialize(target, baseline, guard):
        assert target is c.target and baseline == c.intent.baseline.id
        return (
            p.writer,
            {**inventory, "policy": inventory["quota"]} if case == "binding" else inventory,
            guard,
        )

    c.writer_factory.side_effect = materialize
    for getter in p.getters.values():
        getter.reset_mock()
    if case in {"verified", "changed_since_verified", "sent"}:
        p.objects["budget"].data.amount = 901 if case == "changed_since_verified" else 762
        result = p.writer.desired("budget", content=desired)
        c.receipts["budget"] = {
            "state": "sent" if case == "sent" else "verified",
            "object": inventory["budget"].object_ocid,
            "digest": canonical_hash(result),
            "etag": "actual-revision",
            "observation": {"matching": True},
        }
    if case == "stale":
        p.objects["budget"].headers["etag"] = "new revision"
    if case == "unavailable":
        # A denied read stays unknown while successful siblings are retained.
        import oci

        p.getters["quota"].side_effect = oci.exceptions.ServiceError(403, "Denied", {}, "synthetic")
    c.worker.run(c.identifier)
    assert p.budgets.update_budget.call_count == int(case in {"fresh", "inherited", "unavailable"})
    p.identity.update_policy.assert_not_called()
    p.quotas.update_quota.assert_not_called()
    if case in {"fresh", "inherited", "verified", "changed_since_verified", "sent"}:
        assert p.getters["budget"].call_count == (2 if case in {"fresh", "inherited"} else 1)
        seal_check.assert_called_once()
        outcome = {result.category: result.state for result in seal_check.call_args.args[-2]}
        assert outcome["budget"] == (
            "different" if case == "changed_since_verified" else "matching"
        )
        assert outcome["policy"] == "different"
    else:
        seal_check.assert_not_called()
        assert (
            c.outcome.call_args.kwargs["code"]
            == {
                "binding": "TARGET_CHANGED",
                "stale": "CONFIGURATION_REPAIR_STALE",
                "unavailable": "CONFIGURATION_UNVERIFIED",
            }[case]
        )


# Recreate a missing managed tag before its default and reuse only current observations.
@pytest.mark.parametrize("case", ["happy", "resume", "unknown_default", "stale", "rejected"])
def test_worker_recreates_missing_tag_and_default(override_worker_case, monkeypatch, case):
    import oci

    from otm.configuration.observations import oci_configuration_results
    from otm.configuration.repairs import OciRepairSource

    c, provider = override_worker_case, override_worker_case.case
    tag, default = "tag:Environment", "default:Environment"
    c.intent.change_kind = "repair"
    c.target.configuration = None
    c.target.overrides = OverrideValues()
    c.target.repair_categories = ("tags",)
    c.target.repair_check_id = uuid4()
    c.target.repair_context_hash = "a" * 64
    c.target.repair_observation_hash = "b" * 64
    inventory = {key: binding(provider, key) for key in provider.writer.keys()}
    baseline = c.intent.baseline
    original, _ = oci_configuration_results(
        tuple(inventory.values()),
        {
            key: provider.writer.missing_object(value, baseline.content)
            if key in {tag, default}
            else {"matching": True}
            for key, value in inventory.items()
        },
    )
    c.target.repair_bindings = {result.category: result.binding_ocid for result in original}
    module = "otm.configuration.override_worker_oci."
    source = OciRepairSource(
        {"audit_hash": "b" * 64},
        SimpleNamespace(overrides=c.target.overrides),
        SimpleNamespace(check_id=c.target.repair_check_id, context_hash="a" * 64, results=original),
    )
    monkeypatch.setattr(module + "oci_repair_source", Mock(return_value=source))
    seal = Mock()
    monkeypatch.setattr(module + "record_repair_check", seal)
    c.connection.scalar.return_value = None

    # Each delivery starts against the active old database bindings until final release.
    def materialize(target, baseline_id, guard):
        return provider.writer, dict(inventory), guard

    c.writer_factory.side_effect = materialize

    # Persist the checkpoints across deliveries independently of provider state.
    def checkpoint(connection, row, target, key, receipt, *, previous):
        assert c.receipts.get(key) == previous
        c.receipts[key] = receipt
        row["effect_knowledge"] = "unknown" if receipt["state"] == "sent" else "known"

    c.worker._checkpoint = Mock(side_effect=checkpoint)
    absent = oci.exceptions.ServiceError(404, "NotAuthorizedOrNotFound", {}, "synthetic")
    provider.getters[tag].side_effect = None if case == "stale" else absent
    provider.getters[default].side_effect = absent
    provider.identity.list_tags.return_value = SimpleNamespace(data=[], headers={})
    provider.identity.list_tag_defaults.return_value = SimpleNamespace(data=[], headers={})
    new_tag = inventory[tag].object_ocid + "new"
    new_default = inventory[default].object_ocid + "new"

    # Existing fake GET results become visible independently of returned create acknowledgements.
    def create_tag(namespace, details, **kwargs):
        assert namespace == inventory["namespace"].object_ocid
        if case == "rejected":
            raise oci.exceptions.ServiceError(400, "InvalidParameter", {}, "synthetic")
        provider.objects[tag].data.id = new_tag
        provider.objects[tag].data.freeform_tags = details.freeform_tags
        provider.getters[tag].side_effect = None
        return SimpleNamespace(data=SimpleNamespace(id=new_tag))

    # Verify the new default parent on the mutation and preserve a lost acknowledgement boundary.
    def create_default(details, **kwargs):
        assert details.tag_definition_id == new_tag
        if case == "unknown_default":
            raise TimeoutError("synthetic")
        provider.objects[default].data.id = new_default
        provider.objects[default].data.tag_definition_id = new_tag
        provider.getters[default].side_effect = None
        return SimpleNamespace(data=SimpleNamespace(id=new_default))

    provider.creators[tag].side_effect = create_tag
    provider.creators[default].side_effect = create_default
    if case == "resume":
        provider.getters["quota"].side_effect = oci.exceptions.ServiceError(
            403, "Denied", {}, "synthetic"
        )
    c.worker.run(c.identifier)
    if case in {"resume", "unknown_default"}:
        seal.assert_not_called()
        provider.getters["quota"].side_effect = None
        c.worker.run(c.identifier)
    if case in {"happy", "resume"}:
        seal.assert_called_once()
        keys = {result.category: result.state for result in seal.call_args.args[-2]}
        assert keys["tags"] == "matching"
        assert c.receipts["tags"]["replacements"][default]["parent_ocid"] == new_tag
        assert provider.getters["namespace"].call_count == (2 if case == "resume" else 1)
    else:
        seal.assert_not_called()
        assert (
            c.outcome.call_args.kwargs["code"]
            == {
                "stale": "CONFIGURATION_REPAIR_STALE",
                "rejected": "CONFIGURATION_REJECTED",
                "unknown_default": "CONFIGURATION_UNVERIFIED",
            }[case]
        )
    assert provider.creators[tag].call_count == int(case != "stale")
    assert provider.creators[default].call_count == int(case not in {"stale", "rejected"})
    for key in ("policy", "quota", "budget", "namespace"):
        provider.creators[key].assert_not_called()


# Fleet targets use independent receipts and publish exact verified OCI bindings.
@pytest.mark.parametrize(
    "case",
    [
        "unchanged",
        "budget",
        "graph",
        "unverified",
        "resumed",
        "skipped",
        "wrong_currency",
        "wrong_source",
        "wrong_override",
        "claimed",
        "unknown_write",
        "retained",
        "wrong_retained",
        "legacy",
        "legacy_drift",
    ],
)
def test_oci_baseline_target_verifies_before_promoting(override_worker_case, monkeypatch, case):
    import oci

    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", Mock())

    c, provider = override_worker_case, override_worker_case.case
    prior = provider.writer.baseline
    content = prior.content
    if case in {"budget", "unverified", "resumed", "unknown_write", "legacy", "legacy_drift"}:
        content = content.model_copy(update={"monthly_budget_amount": Decimal("762.0000")})
    if case in {"graph", "wrong_currency"}:
        content = content.model_copy(
            update={
                "tag_defaults": (content.tag_defaults[0].model_copy(update={"key": "Product"}),),
            }
        )
    if case == "wrong_currency":
        content = content.model_copy(update={"budget_currency": "EUR"})
    c.intent.baseline = prior.model_copy(
        update={
            "id": uuid4(),
            "content": content,
            "content_hash": canonical_hash(content.model_dump(mode="json")),
        }
    )
    c.intent.change_kind = "baseline_update"
    c.target.source_baseline_id = prior.id
    c.target.source_verified_id = None if case in {"legacy", "legacy_drift"} else prior.id
    if case == "wrong_override":
        source = c.target.configuration.model_copy(update={"baseline_version_id": uuid4()})
        monkeypatch.setattr(
            "otm.configuration.override_worker_oci.load_configuration", Mock(return_value=source)
        )
    c.target.configuration = None
    c.target.overrides = OverrideValues()
    inventory = {key: binding(provider, key) for key in provider.writer.keys()}
    c.connection.scalar.side_effect = ["verified" if case == "skipped" else None, None, None]
    monkeypatch.setattr(
        "otm.configuration.override_worker_oci.published_baseline",
        Mock(side_effect=lambda *args: prior),
    )

    # Preserve durable target receipts in a fake transaction, separate from provider state.
    def checkpoint(connection, row, target, key, receipt, *, previous):
        assert c.receipts.get(key) == previous
        c.receipts[key] = receipt

    c.worker._checkpoint = Mock(side_effect=checkpoint)

    # Supply the exact previous bindings and current signer guard for this child.
    def parent_writer(target, baseline_id, guard):
        assert baseline_id == prior.id
        return provider.writer, inventory, guard

    c.writer_factory.side_effect = parent_writer
    if case == "claimed":
        c.worker._context.side_effect = OverrideClaimed()
    if case == "wrong_source":
        provider.writer.baseline = c.intent.baseline
    if case == "unknown_write":
        provider.budgets.update_budget.side_effect = oci.exceptions.ServiceError(
            403, "Denied", {}, "synthetic"
        )
    if case in {"retained", "wrong_retained"}:
        tag = inventory["tag:Environment"]
        c.connection.scalar.side_effect = [
            None,
            {
                "oci_assignment": {
                    "retained_tags": {
                        "tag:Environment" if case == "retained" else "tag:Unknown": tag.model_dump(
                            mode="json"
                        )
                    }
                },
            },
            None,
        ]
        # A retired assignment can keep a definition whose default is ready to be re-created.
        if case == "retained":
            previous_content = content.model_copy(update={"tag_defaults": ()})
            previous = prior.model_copy(
                update={
                    "content": previous_content,
                    "content_hash": canonical_hash(previous_content.model_dump(mode="json")),
                }
            )
            prior = previous
            provider.writer.baseline = previous
            del inventory["tag:Environment"]
            del inventory["default:Environment"]
            provider.identity.list_tag_defaults.return_value = SimpleNamespace(data=[], headers={})
            provider.identity.create_tag_default.return_value = provider.objects[
                "default:Environment"
            ]
    if case in {"unverified", "legacy_drift"}:
        # A drifted unchanged quota prevents the desired successor from becoming verified.
        provider.objects["quota"].data.statements = ["Outside change"]
    if case == "resumed":
        provider.objects["budget"].data.amount = 762
        c.receipts["budget"] = {"state": "verified"}
    if case == "graph":
        namespace = inventory["namespace"]
        old_default = provider.objects["default:Environment"]
        old_absent = oci.exceptions.ServiceError(404, "NotAuthorizedOrNotFound", {}, "synthetic")
        provider.identity.list_tags.return_value = SimpleNamespace(data=[], headers={})
        provider.identity.list_tag_defaults.return_value = SimpleNamespace(data=[], headers={})
        new_tag_id = "ocid1.tagdefinition.oc1..product"
        new_default_id = "ocid1.tagdefault.oc1..product"

        # Keep the prior definition and require exact-ID deletion of its old default.
        def remove(identifier, **options):
            assert identifier == inventory["default:Environment"].object_ocid
            provider.identity.get_tag_default.side_effect = old_absent

        # Read back the newly authored key independently under the same namespace.
        def create_tag(identifier, details, **options):
            assert (identifier, details.name) == (namespace.object_ocid, "Product")
            item = SimpleNamespace(
                id=new_tag_id,
                compartment_id=provider.scope.tenancy_ocid,
                tag_namespace_id=namespace.object_ocid,
                lifecycle_state="ACTIVE",
                is_retired=False,
                name=details.name,
                is_cost_tracking=False,
                freeform_tags=details.freeform_tags,
            )
            response = SimpleNamespace(data=item, headers={"etag": "new-tag"})
            provider.identity.base_client.call_api.return_value = response
            return response

        # Link only the new definition to the new default and expose the acknowledged ID.
        def create_default(details, **options):
            assert details.tag_definition_id == new_tag_id
            item = SimpleNamespace(
                id=new_default_id,
                compartment_id=provider.scope.tenancy_ocid,
                tag_definition_id=new_tag_id,
                lifecycle_state="ACTIVE",
                value=details.value,
                is_required=False,
            )
            response = SimpleNamespace(data=item, headers={"etag": "new-default"})
            provider.identity.get_tag_default.side_effect = None
            provider.identity.get_tag_default.return_value = response
            return response

        provider.identity.delete_tag_default.side_effect = remove
        provider.identity.create_tag.side_effect = create_tag
        provider.identity.create_tag_default.side_effect = create_default
        assert old_default.data.tag_definition_id == inventory["tag:Environment"].object_ocid

    c.worker._target(c.identifier, c.target.tenancy_id)
    if case in {"skipped", "claimed"}:
        c.outcome.assert_not_called()
        c.writer_factory.assert_not_called()
    else:
        assert c.outcome.call_args.kwargs["code"] == (
            "CONFIGURATION_UNVERIFIED"
            if case
            in {
                "unverified",
                "wrong_currency",
                "wrong_source",
                "wrong_override",
                "unknown_write",
                "wrong_retained",
                "legacy_drift",
            }
            else "CONFIGURATION_VERIFIED"
        )
        assert provider.budgets.update_budget.call_count == int(
            case in {"budget", "unverified", "unknown_write", "legacy"}
        )
    if case in {"legacy", "legacy_drift"}:
        assert provider.getters["policy"].call_count == 1
        assert provider.getters["budget"].call_count == (3 if case == "legacy" else 1)
    if case == "legacy_drift":
        assert c.receipts == {}
        assert c.outcome.call_args.kwargs["effect"] == "none"
    if case == "unknown_write":
        assert c.receipts["budget"]["state"] == "sent"
        assert c.outcome.call_args.kwargs["effect"] == "unknown"
    if case == "retained":
        provider.identity.create_tag.assert_not_called()
        provider.identity.create_tag_default.assert_called_once()
    if case == "graph":
        provider.identity.delete_tag_default.assert_called_once()
        provider.identity.create_tag.assert_called_once()
        provider.identity.create_tag_default.assert_called_once()
        assert c.receipts["default:Environment"]["state"] == "verified"
        assert c.receipts["default:Product"]["binding"]["parent_ocid"] == new_tag_id
    if case == "wrong_currency":
        provider.identity.delete_tag_default.assert_not_called()
        provider.identity.create_tag.assert_not_called()
        provider.identity.create_tag_default.assert_not_called()
    provider.identity.delete_tag.assert_not_called()


# Fleet dispatch skips terminal jobs and processes each frozen native target independently.
@pytest.mark.parametrize("state", ["queued", "succeeded", "missing", "override"])
def test_oci_routes_frozen_fleet_to_shared_worker(override_worker_case, monkeypatch, state):
    c = override_worker_case
    sibling = SimpleNamespace(tenancy_id=uuid4())
    c.intent.change_kind = "override_change" if state == "override" else "baseline_update"
    c.intent.targets = (c.target, sibling)
    c.worker.baseline_rollout_enabled = True
    c.engine.connect.side_effect = lambda: nullcontext(c.connection)
    row = (
        None
        if state == "missing"
        else {**c.operation, "state": "queued" if state == "override" else state}
    )
    for module in ("override_worker_oci", "rollout_worker"):
        monkeypatch.setattr(
            "otm.configuration." + module + ".operation_row", Mock(return_value=row)
        )
    intent = SimpleNamespace(intent=c.intent)
    monkeypatch.setattr("otm.configuration.rollout_worker.update_intent", Mock(return_value=intent))
    c.worker._target = Mock()
    c.worker._finish = Mock()
    c.worker._run_single = Mock()
    c.worker.run(c.identifier)
    if state == "queued":
        assert [entry.args for entry in c.worker._target.call_args_list] == [
            (c.identifier, c.target.tenancy_id),
            (c.identifier, sibling.tenancy_id),
        ]
        c.worker._finish.assert_called_once_with(c.identifier)
    else:
        c.worker._target.assert_not_called()
        c.worker._finish.assert_not_called()
    assert c.worker._run_single.call_count == int(state == "override")


# Completed leaf receipts are read-only and must still match the exact reviewed recipe and parent.
@pytest.mark.parametrize("case", ["removed", "added", "wrong_parent", "wrong_digest"])
def test_oci_rollout_reuses_only_exact_verified_leaf(override_worker_case, case):
    c = override_worker_case
    writer = c.case.writer
    leaf = binding(c.case, "default:Environment")
    parent = binding(c.case, "tag:Environment")
    receipt = {
        "state": "verified",
        "binding": leaf.model_dump(mode="json"),
        "parent": parent.object_ocid,
        "digest": canonical_hash(writer.desired(leaf.logical_key)),
    }
    if case == "removed":
        receipt = {"state": "verified", "remove": leaf.object_ocid}
    if case == "wrong_parent":
        receipt["parent"] += "foreign"
    if case == "wrong_digest":
        receipt["digest"] = "foreign"
    args = c.identifier, c.target.tenancy_id, writer, leaf.logical_key, Mock(), receipt
    if case.startswith("wrong"):
        with pytest.raises(ValueError, match="TARGET_CHANGED"):
            c.worker._rollout_leaf(*args, parent=parent)
    elif case == "removed":
        assert c.worker._rollout_leaf(*args, removing=leaf) is None
    else:
        assert c.worker._rollout_leaf(*args, parent=parent) == leaf
    c.engine.begin.assert_not_called()
    c.case.identity.create_tag_default.assert_not_called()
    c.case.identity.delete_tag_default.assert_not_called()


# A baseline send reservation can be written once under the locked per-child receipt.
@pytest.mark.parametrize("already_sent", [False, True])
def test_rollout_checkpoint_claims_only_current_receipt(override_worker_case, already_sent):
    c = override_worker_case
    key = "budget"
    receipt = {"state": "sent", "etag": "budget-etag"}
    c.operation["intent_data"] = {"intent": {"change_kind": "baseline_update"}}
    if already_sent:
        c.receipts[key] = receipt.copy()
        with pytest.raises(OverrideClaimed):
            c.worker._checkpoint(c.connection, c.operation, c.target, key, receipt, previous=None)
        c.connection.execute.assert_not_called()
    else:
        c.worker._checkpoint(c.connection, c.operation, c.target, key, receipt, previous=None)
        saved, operation_update = [call.args[0] for call in c.connection.execute.call_args_list]
        assert saved.compile().params["inputs"] == {key: receipt}
        assert saved.compile().params["effect_knowledge"] == "unknown"
        assert operation_update.compile().params["stage"] == "Applying baseline update"
