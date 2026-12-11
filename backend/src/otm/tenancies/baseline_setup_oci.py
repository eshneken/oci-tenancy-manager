"""Dependency-ordered baseline application over individually receipted child setup steps."""

from otm.operations.contracts import canonical_hash
from otm.tenancies.setup_oci_contracts import ChildSetupPlan
from otm.tenancies.setup_oci_inputs import ChildBaselineInput


# Apply one frozen recipe; partial or ambiguous results stop without replacing previously accepted
# IDs.
def apply_child_baseline(
    steps, identifier, child_scope, baseline_scope, baseline, writer_factory, *, owner_adopted=False
):
    writer = writer_factory(baseline_scope, baseline)
    if writer.scope != baseline_scope or writer.baseline != baseline:
        raise ValueError("OCI_BASELINE_FACTORY_CHANGED")
    completed = {}
    for index, key in enumerate(writer.keys()):
        parent_key = (
            "namespace"
            if key.startswith("tag:")
            else "tag:" + key.split(":", 1)[1]
            if key.startswith("default:")
            else None
        )
        parent = completed[parent_key] if parent_key else None
        inputs = ChildBaselineInput(
            scope=baseline_scope, baseline=baseline, logical_key=key, parent=parent
        )
        previous = (
            "oci:baseline:" + canonical_hash(writer.keys()[index - 1])
            if index
            else "oci:console:policy"
            if owner_adopted
            else "oci:access:owner:role"
        )
        plan = ChildSetupPlan(
            step_key="oci:baseline:" + canonical_hash(key),
            scope=child_scope,
            input_hash=canonical_hash(inputs.model_dump(mode="json")),
            inputs=inputs,
            prerequisites=(previous,),
            baseline_id=baseline.id,
        )

        # SDK parameters come from the same frozen input passed by the claim kernel.
        def mutate(frozen, *, before_send, capture_receipt, expected_inputs=inputs):
            if frozen != expected_inputs:
                raise ValueError("OCI_BASELINE_INPUT_CHANGED")
            return writer.create(
                frozen.logical_key,
                identifier,
                parent=frozen.parent,
                before_send=before_send,
                capture_receipt=capture_receipt,
            )

        result = steps.run(identifier, plan, mutate=mutate, verify=writer.read)
        if result is None:
            return None
        completed[key] = result
    return completed
