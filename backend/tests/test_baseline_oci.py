"""OCI recipe provenance is distinct from simulation and never asserts cloud application."""

import json

import pytest
from test_baseline_authoring import content, result, row, setup
from test_baseline_publication import published_row

from otm.configuration.contracts import BaselinePublicationEvidence, PublishBaseline
from otm.configuration.service import BaselineAuthoring
from otm.providers.baseline import PublicationUnavailable
from otm.providers.baseline_oci import OciBaselineQualifier
from otm.providers.baseline_simulator import SimulatedBaselineQualifier


# Freeze exact recipe bytes without acquiring cloud clients or guessing billing currency.
def test_oci_structural_publication_and_provenance():
    original = row(content(budget_currency="EUR"))
    c = setup(existing=original)
    saved = published_row(original, c.principal, publication_mode="oci")
    c.connection.execute.side_effect = [result(original), result(saved), result(None), result(None)]
    service = BaselineAuthoring(c.store, OciBaselineQualifier(), publication_mode="oci")
    version = service.publish(
        c.principal, PublishBaseline(baseline_id=original["id"], expected_revision=1)
    )
    assert version.publication_mode == "oci"
    values = c.connection.execute.call_args_list[1].args[0].compile().params
    assert values["publication_mode"] == "oci"
    event = c.connection.execute.call_args_list[3].args[0].compile().params
    evidence = BaselinePublicationEvidence.model_validate_json(json.dumps(event["data"]))
    assert evidence.qualification_version == "baseline-structure-oci-1"
    assert evidence.baseline.content.budget_currency == "EUR"


# A miswired qualifier or arbitrary composition mode cannot mislabel a published recipe.
def test_oci_profile_must_match_qualifier():
    original = row()
    c = setup(existing=original)
    service = BaselineAuthoring(c.store, SimulatedBaselineQualifier(), publication_mode="oci")
    with pytest.raises(PublicationUnavailable):
        service.publish(
            c.principal, PublishBaseline(baseline_id=original["id"], expected_revision=1)
        )
    assert c.connection.execute.call_count == 1
    with pytest.raises(ValueError, match="INVALID_BASELINE_PUBLICATION_MODE"):
        BaselineAuthoring(c.store, publication_mode="unknown")


# A draft, even if structurally valid, cannot authorize tenancy dispatch without publication.
def test_all_lifecycle_admission_requires_published_baseline():
    from types import SimpleNamespace
    from unittest.mock import Mock, patch

    from otm.storage.organization import OrganizationConflict
    from otm.tenancies.workflows import OrganizationWorkflows

    service = OrganizationWorkflows(Mock())
    service.mode = "simulated"
    service.policy = SimpleNamespace(workspace_id="synthetic")
    state = SimpleNamespace(workspace="synthetic")
    with patch(
        "otm.configuration.service.require_published_baseline",
        side_effect=OrganizationConflict("PUBLISHED_BASELINE_REQUIRED"),
    ) as gate:
        with pytest.raises(OrganizationConflict, match="PUBLISHED_BASELINE_REQUIRED"):
            service._admit(Mock(), state, Mock(), Mock(), Mock(), Mock(), None)
    gate.assert_called_once_with(gate.call_args.args[0], "synthetic", mode="simulated")


# SQL admission scopes publication to the caller workspace and rejects drafts or another profile.
def test_published_baseline_prerequisite_query():
    from unittest.mock import Mock

    from otm.configuration.service import require_published_baseline
    from otm.storage.organization import OrganizationConflict

    connection = Mock()
    connection.scalar.return_value = False
    with pytest.raises(OrganizationConflict, match="PUBLISHED_BASELINE_REQUIRED"):
        require_published_baseline(connection, "synthetic", mode="oci")
    values = connection.scalar.call_args.args[0].compile().params
    assert set(values.values()) == {"synthetic", "oci", 1}
    assert "published_at IS NOT NULL" in str(connection.scalar.call_args.args[0])
    connection.scalar.return_value = True
    require_published_baseline(connection, "synthetic", mode="oci")
    with pytest.raises(ValueError, match="INVALID_BASELINE_PUBLICATION_MODE"):
        require_published_baseline(connection, "synthetic", mode="unknown")


# Fleet cost refresh cannot bypass the same baseline prerequisite via its separate command service.
def test_cost_refresh_rejects_before_queue_without_baseline():
    from contextlib import nullcontext
    from unittest.mock import Mock
    from uuid import uuid4

    from otm.financial.contracts import CostRefreshRequest
    from otm.financial.service import CostCollections
    from otm.storage.organization import OrganizationConflict

    connection, store, queue = Mock(), Mock(), Mock()
    connection.scalar.return_value = False
    store._write.return_value = nullcontext((connection, "synthetic", None))
    service = CostCollections(store, policy=Mock(), policy_loader=Mock(), enqueuer=queue)
    with pytest.raises(OrganizationConflict, match="PUBLISHED_BASELINE_REQUIRED"):
        service.start(Mock(), CostRefreshRequest(client_request_key=uuid4()))
    queue.enqueue.assert_not_called()


# Unknown or malformed templates never become arbitrary provider expression evaluation.
@pytest.mark.parametrize(
    "value",
    [
        "${unknown}",
        "prefix-${iam.principal.other}",
        "${oci.datetime",
        "${ iam.principal.name}",
        "${iam.principal.name}${unknown}",
    ],
)
def test_oci_publication_rejects_dynamic_tag_values(value):
    with pytest.raises(ValueError, match="OCI_TAG_VARIABLE_NOT_SUPPORTED"):
        OciBaselineQualifier().qualify(content(tag_defaults=[{"key": "Owner", "value": value}]))
    assert (
        OciBaselineQualifier().qualify(
            content(tag_defaults=[{"key": "Owner", "value": "Synthetic literal"}])
        )
        == "baseline-structure-oci-1"
    )


# Only documented Oracle templates pass unchanged; Atlas neither expands nor samples principals.
@pytest.mark.parametrize(
    "value",
    [
        "${iam.principal.name}",
        "${iam.principal.type}",
        "${oci.datetime}",
        "Owner ${iam.principal.name} at ${oci.datetime}",
        "$${iam.principal.name}{suffix}",
    ],
)
def test_oci_publication_preserves_documented_tag_variables(value):
    recipe = content(tag_defaults=[{"key": "Owner", "value": value}])
    assert OciBaselineQualifier().qualify(recipe) == "baseline-structure-oci-1"
    assert recipe.tag_defaults[0].value == value


# Reject an OCI-double-inexact budget before a child is created or any baseline write can start.
def test_oci_publication_rejects_unrepresentable_budget():
    with pytest.raises(ValueError, match="BUDGET_AMOUNT_NOT_REPRESENTABLE"):
        OciBaselineQualifier().qualify(content(monthly_budget_amount="9999999999999999"))
