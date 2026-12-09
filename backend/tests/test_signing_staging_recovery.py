"""Actual Vault writer failures cross the OCI adapter and worker exception boundary."""

import base64
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, Mock

import oci
import pytest
from test_signing_key_rotation_oci import oci_rotation_case
from test_vault_writer_oci import writer_case

from otm.providers.read_backoff_oci import (
    signing_propagation_failure,
)
from otm.secrets.contracts import VaultUnavailable
from otm.tenancies.signing_key_worker import SigningKeyWorker


# Keep real RSA envelopes and the real writer/adapter; replace only SDK transport and durable host.
def composed_case(monkeypatch):
    c = oci_rotation_case(monkeypatch)
    v = writer_case()
    original, _, _ = c.provider.genesis(c.old.version.target)
    v.binding = original.binding
    v.secret.id = original.secret_ocid
    v.secret.secret_name = v.binding.name
    v.secret.freeform_tags = {"otm-binding": v.binding.marker}
    v.secret.current_version_number = original.version_number
    c.provider.vault = v.writer
    c.provider.authorize_read = Mock()
    c.vault_case = v
    c.versions = []
    c.envelopes = {original.version_number: c.values[original.version_number].get_secret_value()}
    c.fault = None
    c.egress = False
    c.trace = []
    c.checkpoint = None
    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", lambda _: None)

    # All immutable bundle bytes come from the exact version stored by the one synthetic update.
    def bundle(secret_id, *, version_number, **_kwargs):
        assert secret_id == original.secret_ocid
        return NS(
            data=NS(
                secret_id=secret_id,
                version_number=version_number,
                stages=["CURRENT"] if version_number == 1 else ["PENDING"],
                secret_bundle_content=NS(
                    content_type="BASE64",
                    content=base64.b64encode(c.envelopes[version_number].encode()).decode(),
                ),
            )
        )

    # A successful staging egress stores the operation token before any response/read failure.
    def update(secret_id, details, **_kwargs):
        assert secret_id == original.secret_ocid and details.secret_content is not None
        assert c.checkpoint.stage_dispatched
        c.egress = True
        c.envelopes[3] = base64.b64decode(details.secret_content.content).decode()
        c.versions.append(
            NS(
                secret_id=secret_id,
                version_number=3,
                name=details.secret_content.name,
                time_of_deletion=None,
            )
        )
        if c.fault == "timeout":
            raise oci._vendor.requests.exceptions.Timeout("synthetic")
        if c.fault == "wrapped_timeout":
            try:
                raise oci._vendor.requests.exceptions.Timeout("synthetic")
            except oci._vendor.requests.exceptions.Timeout as error:
                raise oci.exceptions.RequestException(error) from error
        return v.response

    # Transient metadata, denied authority and TLS remain distinguishable after wrapper exceptions.
    def metadata(*_args, **_kwargs):
        if c.egress and c.fault == "updating":
            v.secret.lifecycle_state = "UPDATING"
        else:
            v.secret.lifecycle_state = "ACTIVE"
        if c.egress and c.fault == "tls":
            try:
                raise oci._vendor.requests.exceptions.SSLError("synthetic")
            except oci._vendor.requests.exceptions.SSLError as error:
                raise oci.exceptions.RequestException(error) from error
        if c.egress and c.fault == "denied":
            raise oci.exceptions.ServiceError(403, "Denied", {}, "synthetic")
        if c.egress and c.fault == "binding":
            v.secret.freeform_tags = {}
        return v.response

    # Multi-page throttling retries only the failed second page within one delivery.
    def versions(*_args, page=None, **_kwargs):
        c.trace.append(page)
        if c.egress and c.fault == "page429":
            if page is None:
                return NS(data=[], headers={"opc-next-page": "second"})
            raise oci.exceptions.ServiceError(429, "TooManyRequests", {}, "synthetic")
        return NS(data=c.versions, headers={})

    v.bundles.get_secret_bundle.side_effect = bundle
    v.metadata.update_secret.side_effect = update
    v.metadata.get_secret.side_effect = metadata
    v.metadata.list_secret_versions.side_effect = versions
    return c


# A new worker reconstructs its engine from the committed checkpoint instead of volatile errors.
def restart(c):
    worker = SigningKeyWorker(
        MagicMock(), c.context.workspace_id, c.clock, Mock(), c.provider, Mock(), Mock()
    )
    worker.begin = Mock(
        side_effect=lambda _: (
            NS(intent=NS(phase="rotation", old=c.old)),
            None,
            c.context,
            c.checkpoint,
        )
    )

    # Stand in for an atomic committed host callback; the actual engine decides every state value.
    def commit(_identifier, _context, checkpoint, **_kwargs):
        c.checkpoint = checkpoint
        return True

    worker.callback = Mock(side_effect=commit)
    worker.locked = Mock(return_value=None)
    worker.defer_propagation = Mock()
    worker.fail = Mock()
    return worker


# Real accepted-write/read failures defer, survive another reconciliation failure and then recover.
@pytest.mark.parametrize("fault", ["updating", "page429", "timeout", "wrapped_timeout"])
def test_real_writer_adapter_worker_recovery(monkeypatch, fault):
    c = composed_case(monkeypatch)
    c.fault = fault
    worker = restart(c)
    worker.run(c.context.operation_id)
    worker.defer_propagation.assert_called_once_with(c.context.operation_id, c.context)
    worker.fail.assert_not_called()
    assert c.checkpoint.stage_dispatched and c.checkpoint.candidate is None
    c.vault_case.metadata.update_secret.assert_called_once()
    # A later read-only delivery also exhausts a real metadata read, without replaying the update.
    c.fault = "page429" if fault == "page429" else "updating"
    worker = restart(c)
    worker.run(c.context.operation_id)
    worker.defer_propagation.assert_called_once()
    worker.fail.assert_not_called()
    c.vault_case.metadata.update_secret.assert_called_once()
    if fault == "page429":
        assert c.trace[-5:] == [None, "second", "second", "second", "second"]
    c.fault = None
    worker = restart(c)
    worker.run(c.context.operation_id)
    worker.defer_propagation.assert_not_called()
    worker.fail.assert_not_called()
    assert c.checkpoint.phase == "upload" and c.checkpoint.candidate.secret_version == "3"
    assert c.checkpoint.candidate.created_operation_id == c.context.operation_id
    c.vault_case.metadata.update_secret.assert_called_once()
    c.identity.upload_api_key.assert_not_called()
    c.identity.delete_api_key.assert_not_called()


# Security failures remain held both after staging and during durable reconciliation.
@pytest.mark.parametrize("fault", ["tls", "denied", "binding", "authority"])
def test_real_writer_fatal_reads_never_defer(monkeypatch, fault):
    c = composed_case(monkeypatch)
    c.fault = fault
    if fault == "authority":
        # Before egress the first real guard must stop without a write or automatic continuation.
        c.provider.authorize_read.side_effect = ValueError("OCI_SIGNING_AUTHORITY_CHANGED")
    worker = restart(c)
    worker.run(c.context.operation_id)
    if fault == "authority":
        worker.defer_propagation.assert_not_called()
        worker.fail.assert_called_once()
    else:
        worker.defer_propagation.assert_called_once()
        worker.fail.assert_not_called()
    assert c.vault_case.metadata.update_secret.call_count == (0 if fault == "authority" else 1)
    worker = restart(c)
    worker.run(c.context.operation_id)
    worker.defer_propagation.assert_not_called()
    worker.fail.assert_called_once()
    assert c.vault_case.metadata.update_secret.call_count == (0 if fault == "authority" else 1)
    c.identity.upload_api_key.assert_not_called()
    c.identity.delete_api_key.assert_not_called()


# Preflight transient failures cannot be mistaken for an update that might have reached OCI.
def test_real_writer_preflight_failure_has_no_egress(monkeypatch):
    c = composed_case(monkeypatch)
    c.vault_case.metadata.get_secret.side_effect = oci.exceptions.ServiceError(
        429, "TooManyRequests", {}, "synthetic"
    )
    with pytest.raises(VaultUnavailable):
        c.provider.reconcile_stage(c.old, c.context, wait_if_missing=False)
    c.vault_case.metadata.update_secret.assert_not_called()
    assert c.checkpoint is None


# A denied HTTP response outranks its older timeout context and never becomes temporary recovery.
@pytest.mark.parametrize("status", [401, 403, 404, 412, 501])
def test_staging_classifier_rejects_denial_chained_from_timeout(status):
    try:
        try:
            raise TimeoutError("synthetic")
        except TimeoutError as error:
            raise oci.exceptions.ServiceError(status, "Denied", {}, "synthetic") from error
    except oci.exceptions.ServiceError as error:
        assert not signing_propagation_failure(error)


# A denial cannot inherit an older HTTP throttle/server failure through exception context.
@pytest.mark.parametrize("status", [401, 403, 404, 412, 501])
@pytest.mark.parametrize("previous", [429, 500])
def test_staging_classifier_denial_overrides_older_http(status, previous):
    try:
        try:
            raise oci.exceptions.ServiceError(previous, "Temporary", {}, "synthetic")
        except oci.exceptions.ServiceError as error:
            raise oci.exceptions.ServiceError(status, "Denied", {}, "synthetic") from error
    except oci.exceptions.ServiceError as error:
        assert not signing_propagation_failure(error)


# Async CURRENT acknowledgement yields before reads; another unready delivery precedes fresh proof.
def test_real_current_ack_reconciliation_precedes_candidate_probe(monkeypatch):
    from otm.providers.signing_key_rotation import ManagedSigningKey
    from otm.tenancies.signing_key_engine import SigningRotationState

    c = composed_case(monkeypatch)
    worker = restart(c)
    worker.run(c.context.operation_id)
    worker.defer_propagation.assert_called_once()
    assert c.trace == [None]  # Only initial preflight inventory; no postwrite GET.
    worker = restart(c)
    worker.run(c.context.operation_id)
    candidate = c.checkpoint.candidate
    c.checkpoint = SigningRotationState(
        old=c.old,
        phase="activate",
        candidate=candidate,
        uploaded=ManagedSigningKey(
            version=candidate, provider_key_id="uploaded", uploaded_at=c.clock()
        ),
        stage_dispatched=True,
        upload_dispatched=True,
    )
    v = c.vault_case
    v.metadata.get_secret_version.return_value = NS(
        data=NS(
            secret_id=candidate.secret_reference,
            version_number=3,
            stages=["PENDING"],
            name=str(c.context.operation_id),
            time_of_deletion=None,
        )
    )
    reads_at_ack = []

    # Simulate the asynchronous pointer update accepting once while metadata is not ready yet.
    def promote(secret_id, details, **_kwargs):
        assert secret_id == candidate.secret_reference and details.current_version_number == 3
        reads_at_ack.append(v.metadata.get_secret.call_count)
        v.secret.current_version_number = 3
        c.fault = "updating"

    v.metadata.update_secret.side_effect = promote
    c.provider.probe = Mock(wraps=c.provider.probe)
    worker = restart(c)
    worker.machine.promote_rotation = c.provider.promote_rotation
    worker.run(c.context.operation_id)
    worker.defer_propagation.assert_called_once()
    worker.fail.assert_not_called()
    assert c.checkpoint.promote_dispatched and c.checkpoint.phase == "activate"
    assert v.metadata.get_secret.call_count == reads_at_ack[0]
    assert c.provider.probe.call_count == 1
    worker = restart(c)
    worker.machine.promote_rotation = c.provider.promote_rotation
    worker.run(c.context.operation_id)
    worker.defer_propagation.assert_called_once()
    worker.fail.assert_not_called()
    assert c.provider.probe.call_count == 1  # No probe can precede CURRENT readiness on replay.
    c.fault = None
    worker = restart(c)
    worker.machine.promote_rotation = c.provider.promote_rotation
    worker.run(c.context.operation_id)
    worker.fail.assert_not_called()
    worker.defer_propagation.assert_not_called()
    assert c.provider.probe.call_count == 1 and c.checkpoint.phase == "retire"
    assert v.metadata.update_secret.call_count == 2  # One stage plus one CURRENT update.
    c.identity.upload_api_key.assert_not_called()
    c.identity.delete_api_key.assert_not_called()


# Candidate authentication waits require an independent authority check before any provider GET.
def test_candidate_read_pending_requires_guard():
    from otm.providers.read_backoff_oci import retry_refresh_read

    read = Mock()
    with pytest.raises(ValueError, match="CANDIDATE_READ_GUARD_REQUIRED"):
        retry_refresh_read(read, None, candidate_auth_pending=True)
    read.assert_not_called()


# One proof loads custody once and retries only its affected native/domain GET, never earlier reads.
@pytest.mark.parametrize("fault", [None, "native429", "subject429", "cancel_after_bundle"])
def test_reduced_proof_has_one_vault_pair_and_two_child_reads(monkeypatch, fault):
    c = composed_case(monkeypatch)
    restart(c).run(c.context.operation_id)
    worker = restart(c)
    worker.run(c.context.operation_id)
    version = c.checkpoint.candidate
    worker.machine.load_rotation_material = c.provider.rotation_material
    metadata, bundles = c.vault_case.metadata, c.vault_case.bundles
    trace = Mock()
    for label, method in (
        ("vault_metadata", metadata.get_secret),
        ("vault_bundle", bundles.get_secret_bundle),
        ("native_domain", c.identity.get_domain),
        ("domain_user", c.client.get_user),
    ):
        method.reset_mock()
        trace.attach_mock(method, label)
    if fault in {"native429", "subject429"}:
        method = c.identity.get_domain if fault == "native429" else c.client.get_user
        response = method.return_value
        method.side_effect = [
            oci.exceptions.ServiceError(429, "TooManyRequests", {}, "synthetic"),
            response,
        ]
    elif fault == "cancel_after_bundle":
        original = bundles.get_secret_bundle.side_effect

        # The custody read can finish while current attempt authority is revoked independently.
        def cancel(*args, **kwargs):
            response = original(*args, **kwargs)
            c.provider.authorize_read.side_effect = ValueError("OCI_SIGNING_AUTHORITY_CHANGED")
            return response

        bundles.get_secret_bundle.side_effect = cancel
    if fault == "cancel_after_bundle":
        with pytest.raises(ValueError, match="AUTHORITY_CHANGED"):
            worker.machine.probe(version, c.context)
        expected = ["vault_metadata", "vault_bundle"]
    else:
        assert worker.machine.probe(version, c.context).version == version
        expected = ["vault_metadata", "vault_bundle", "native_domain", "domain_user"]
        if fault == "native429":
            expected.insert(3, "native_domain")
        elif fault == "subject429":
            expected.append("domain_user")
    assert [call[0] for call in trace.mock_calls] == expected
    metadata.get_secret.assert_called_once()
    bundles.get_secret_bundle.assert_called_once()
    c.client.get_group.assert_not_called()
    c.identity.get_group.assert_not_called()
    c.client.get_app_role.assert_not_called()
    c.identity.get_user_group_membership.assert_not_called()
    c.client.get_grant.assert_not_called()
    c.identity.list_policies.assert_not_called()
    c.identity.upload_api_key.assert_not_called()
    c.identity.delete_api_key.assert_not_called()
    metadata.update_secret.assert_called_once()
