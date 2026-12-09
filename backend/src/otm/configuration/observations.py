"""Read-only comparison of exact provider bindings and assigned authored configuration."""

import json

from otm.configuration.drift_contracts import ConfigurationObjectCheck, MissingObjectEvidence
from otm.configuration.observation_contracts import ManagedObservation
from otm.configuration.rollout_contracts import ManagedConfigurationObject
from otm.operations.contracts import canonical_hash
from otm.providers.configuration import CATEGORIES


# Legacy app-written records remain readable without rewriting them or inventing missing objects.
def decode_observation(value):
    if isinstance(value, dict) and value.get("contract_version") == "managed-observation-1":
        return ManagedObservation.model_validate_json(json.dumps(value))
    item = ManagedConfigurationObject.model_validate_json(json.dumps(value))
    return ManagedObservation(binding=item, observed=item, state="present", complete=True)


# Capture only retained registered identities; missing/malformed inventory is never synthesized.
def binding_inventory(objects):
    inventory = {}
    for category in CATEGORIES:
        try:
            value = decode_observation((objects or {})[category])
            if value.binding.category != category:
                raise ValueError("BINDING_CATEGORY_CHANGED")
            inventory[category] = value.binding.object_ocid
        except (ValueError, KeyError, TypeError):
            continue
    return inventory


# Unavailable/context failures carry expected data only, never a fabricated observed payload.
def unavailable_results(target, desired, code="READ_UNAVAILABLE"):
    return tuple(
        ConfigurationObjectCheck(
            category=category,
            state="unavailable",
            safe_code=code,
            complete=False,
            binding_ocid=target.bindings.get(category),
            expected=desired[category].payload if desired else None,
            observed=None,
        )
        for category in CATEGORIES
    )


# Read all four exact bindings; incomplete bundles cannot confirm or clear configuration drift.
def inspect_configuration(target, desired, facade, stored):
    if not target.qualified:
        return unavailable_results(target, desired, "UNBOUND_CONFIGURATION"), "unavailable"
    results = []
    for category in CATEGORIES:
        expected = desired[category]
        values = dict(
            category=category,
            binding_ocid=target.bindings[category],
            expected=expected.payload,
            observed=None,
        )
        try:
            observed = facade.observe(target, category, (stored or {}).get(category))
            observed = ManagedObservation.model_validate_json(observed.model_dump_json())
            if (
                observed.binding.object_ocid != target.bindings[category]
                or observed.binding.category != category
            ):
                results.append(
                    ConfigurationObjectCheck(
                        **values, state="conflict", safe_code="BINDING_CONFLICT", complete=False
                    )
                )
                continue
            if observed.state == "unavailable":
                results.append(
                    ConfigurationObjectCheck(
                        **values, state="unavailable", safe_code="READ_UNAVAILABLE", complete=False
                    )
                )
            elif observed.state == "missing":
                results.append(
                    ConfigurationObjectCheck(
                        **values, state="missing", safe_code="MISSING", complete=True
                    )
                )
            elif (
                observed.observed.object_ocid != target.bindings[category]
                or observed.observed.category != category
            ):
                results.append(
                    ConfigurationObjectCheck(
                        **values, state="conflict", safe_code="BINDING_CONFLICT", complete=False
                    )
                )
            else:
                matching = canonical_hash(json.loads(observed.observed.payload)) == canonical_hash(
                    json.loads(expected.payload)
                )
                results.append(
                    ConfigurationObjectCheck(
                        **{**values, "observed": observed.observed.payload},
                        state="matching" if matching else "different",
                        safe_code="MATCHING" if matching else "DIFFERENT",
                        complete=True,
                    )
                )
        except Exception:
            results.append(
                ConfigurationObjectCheck(
                    **values, state="unavailable", safe_code="READ_UNAVAILABLE", complete=False
                )
            )
    state = (
        "unavailable"
        if any(not item.complete for item in results)
        else (
            "drifted"
            if any(item.state in {"missing", "different"} for item in results)
            else "matching"
        )
    )
    return tuple(results), state


# Interpret richer current OCI evidence and older/mock boolean comparisons uniformly.
def observation_matches(value):
    return value.get("matching") if isinstance(value, dict) else value


# Expose comparisons for assigned OCI objects without retaining provider statements or tag values.
def oci_configuration_results(bindings, observed):
    inventory = {binding.logical_key: binding.object_ocid for binding in bindings}
    results = []
    for category in CATEGORIES:
        root = "namespace" if category == "tags" else category
        keys = (
            tuple(key for key in inventory if key == root or key.startswith(("tag:", "default:")))
            if category == "tags"
            else (root,)
        )
        checks = {key: observation_matches(observed.get(key)) for key in keys}
        detail = observed.get(root) if category != "tags" else None
        detail = detail if isinstance(detail, dict) else {}
        missing_items = {
            key: observed[key]
            for key in keys
            if isinstance(observed.get(key), dict) and observed[key].get("missing") is True
        }
        retired_items = {
            key: observed[key]
            for key in keys
            if isinstance(observed.get(key), dict) and observed[key].get("reactivate") is True
        }
        orphaned_items = {
            key: observed[key]
            for key in keys
            if isinstance(observed.get(key), dict) and observed[key].get("orphaned") is True
        }
        repair_items = {**missing_items, **retired_items, **orphaned_items}
        conflict = any(
            isinstance(observed.get(key), dict) and observed[key].get("conflict") is True
            for key in keys
        )
        if repair_items or conflict:
            complete = (
                not conflict
                and root in inventory
                and all(key in repair_items or value is not None for key, value in checks.items())
            )
            # A deleted tag and its defaults are recreated together; a retired tag retains its ID.
            repairable = (
                complete
                and all(key in repair_items or value is True for key, value in checks.items())
                and all(
                    not key.startswith("tag:")
                    or key.replace("tag:", "default:", 1)
                    in (missing_items.keys() | orphaned_items.keys())
                    for key in missing_items
                )
                and all(
                    key.startswith("default:")
                    and key.replace("default:", "tag:", 1) in missing_items
                    for key in orphaned_items
                )
            )
            state = (
                ("different" if retired_items or orphaned_items else "missing")
                if complete
                else "conflict"
                if conflict
                else "unavailable"
            )
            results.append(
                ConfigurationObjectCheck(
                    category=category,
                    state=state,
                    safe_code={
                        "different": "DIFFERENT",
                        "missing": "MISSING",
                        "conflict": "BINDING_CONFLICT",
                        "unavailable": "READ_UNAVAILABLE",
                    }[state],
                    complete=complete,
                    binding_ocid=inventory[root],
                    expected=json.dumps(
                        {key: item["expected"] for key, item in repair_items.items()}
                    )
                    if complete
                    else None,
                    observed=json.dumps(
                        {
                            **dict.fromkeys(missing_items, "Missing"),
                            **dict.fromkeys(retired_items, "Retired"),
                            **dict.fromkeys(orphaned_items, "References deleted tag definition"),
                        }
                    )
                    if state == "different"
                    else None,
                    repair_missing={
                        key: MissingObjectEvidence(
                            binding_ocid=inventory[key],
                            fingerprint=item["repair_fingerprint"],
                            reactivate=key in retired_items,
                            orphaned=key in orphaned_items,
                        )
                        for key, item in repair_items.items()
                    }
                    if repairable
                    else {},
                )
            )
            continue
        complete = root in inventory and all(value is not None for value in checks.values())
        matching = complete and all(checks.values())
        state = ("matching" if matching else "different") if complete else "unavailable"
        code = ("MATCHING" if matching else "DIFFERENT") if complete else "READ_UNAVAILABLE"
        results.append(
            ConfigurationObjectCheck(
                category=category,
                state=state,
                safe_code=code,
                complete=complete,
                binding_ocid=inventory.get(root),
                expected=json.dumps(
                    detail.get("expected", {"Matching managed objects": len(keys)})
                ),
                observed=json.dumps(
                    detail.get("observed", {"Matching managed objects": sum(checks.values())})
                )
                if complete
                else None,
                repair_fingerprint=detail.get("repair_fingerprint") if complete else None,
            )
        )
    state = (
        "unavailable"
        if any(not result.complete for result in results)
        else (
            "drifted"
            if any(result.state in {"different", "missing"} for result in results)
            else "matching"
        )
    )
    return tuple(results), state
