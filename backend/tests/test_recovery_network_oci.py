"""Exercise one fenced perimeter PATCH and readback through a scoped synthetic OCI graph."""

import json
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock

import oci
import pytest
from test_onboarding_console_oci import console_case
from test_presence_details_oci import NOW, scoped_command

from otm.providers import read_backoff_oci
from otm.providers.onboarding_console_oci import ChildConsoleWriter
from otm.providers.recovery_console import InspectRecoveryConsole
from otm.providers.recovery_network import RecoveryNetworkRepair
from otm.providers.recovery_network_oci import OciRecoveryNetworkProvider, oci_console_binding


# A stale read retries only that perimeter; a concurrent edit never permits a repeated write.
@pytest.mark.parametrize(
    "result",
    ["accepted", "conflict", "unknown", "not_visible", "expired", "no_token", "bad_ranges", "202"],
)
def test_oci_repair_replaces_only_the_owned_perimeter(result, monkeypatch):
    c = console_case()
    c.complete()
    snapshot = c.console.policy()
    applied = c.console.apply(snapshot, c.receipts, before_write=Mock(), capture_receipt=Mock())
    inputs = NS(snapshot=snapshot, prior=tuple(c.receipts.values()), recovery=c.binding)
    evidence = NS(plan=NS(inputs=inputs), receipt=applied)
    bound = oci_console_binding(evidence)
    original = scoped_command(c.binding)
    command = InspectRecoveryConsole(
        context=original.context, target=original.target, binding=bound, desired=c.console.desired
    )
    key = ("NetworkPerimeters", bound.perimeter_id)
    original_ranges = deepcopy(c.objects[key]["ipAddresses"])
    observed = [{"type": "CIDR", "version": "IPV4", "value": "198.51.100.0/24"}]
    c.objects[key]["ipAddresses"] = observed
    original_call = c.client.base_client.call_api.side_effect
    guard = Mock()
    stale = False
    patch = Mock()
    monkeypatch.setattr(read_backoff_oci, "read_sleep", Mock())

    # Cache scope is per graph. Invalidate the first post-write perimeter observation only.
    def writer():
        return ChildConsoleWriter(
            c.writer,
            c.binding,
            command.desired,
            environment="development",
            administrator_targets=c.targets,
            read_guard=guard,
        )

    # All graph reads retain the setup fixture; only the one exact conditional PATCH can change it.
    def call(path, method, **kwargs):
        nonlocal stale
        if method == "PATCH":
            patch(path, kwargs)
            if result == "conflict":
                raise oci.exceptions.ServiceError(412, "PreconditionFailed", {}, "")
            if result == "unknown":
                raise TimeoutError
            if result == "202":
                return NS(status=202)
            if result != "not_visible":
                c.objects[key]["ipAddresses"] = original_ranges
                stale = True
            return NS(status=204)
        value = original_call(path, method, **kwargs)
        if path.endswith("/" + bound.perimeter_id) and result == "no_token":
            value.headers = {}
        if path.endswith("/" + bound.perimeter_id) and result == "bad_ranges":
            value.data["ipAddresses"][0]["type"] = "RANGE"
        if stale and path.endswith("/" + bound.perimeter_id):
            value.data["ipAddresses"] = observed
            stale = False
        return value

    c.calls.clear()
    c.client.base_client.call_api.side_effect = call
    clock = Mock(return_value=NOW)
    provider = OciRecoveryNetworkProvider(writer, evidence, clock)
    facade = RecoveryNetworkRepair(provider, clock, readback=provider.inspect_updated_network)
    if result in {"no_token", "bad_ranges"}:
        from otm.providers.inspection import ProviderContractError

        with pytest.raises(ProviderContractError, match="REPAIR_BLOCKED"):
            facade.preview(command)
        patch.assert_not_called()
        return
    authority = facade.preview(command)
    assert authority.facts.perimeter.allowed_cidrs == ("198.51.100.0/24",)
    if result == "expired":
        clock.return_value = NOW + timedelta(seconds=30)
    outcome = facade.apply(authority, before_write=lambda: True, just_verified=True)
    if result == "expired":
        patch.assert_not_called()
        assert outcome.effect == "none"
        assert len(c.calls) == 16
        return
    patch.assert_called_once()
    path, fields = patch.call_args.args
    assert path == "/admin/v1/NetworkPerimeters/" + bound.perimeter_id
    assert fields["header_params"]["If-Match"] == "version-1"
    assert json.loads(fields["body"])["Operations"] == [
        {"op": "REPLACE", "path": "ipAddresses", "value": original_ranges}
    ]
    expected = {"accepted": "known", "conflict": "none"}.get(result, "unknown")
    assert outcome.effect == expected
    if result == "accepted":
        assert outcome.capture.facts.perimeter == command.desired
        assert outcome.capture.facts.rules == authority.facts.rules
        assert len(c.calls) == 33
    elif result == "not_visible":
        assert len(c.calls) == 20
    else:
        assert len(c.calls) == 16
