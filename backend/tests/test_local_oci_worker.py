"""OCI queue startup preserves loopback, principal and task isolation without network effects."""

from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from sqlalchemy.engine import make_url

from otm import local_oci_worker as module
from otm.local_worker import run_worker
from otm.settings import load_settings
from otm.storage.enqueue import workspace_queue

CONFIG = Path(__file__).resolve().parents[1] / "config/development-oci.application.toml"


# The scoped OCI worker registers only creation and explicit credential maintenance.
@pytest.mark.parametrize("once", [False, True])
@pytest.mark.parametrize("missing_management", [False, True])
def test_oci_native_worker_composes_creation_and_credentials(monkeypatch, once, missing_management):
    settings = load_settings(CONFIG)
    delivery = not once and not missing_management
    if delivery:
        settings = settings.model_copy(
            update={"notifications": settings.notifications.model_copy(update={"enabled": True})}
        )
    monkeypatch.setattr(module, "require_oci_worker_installation", Mock())
    monkeypatch.setenv("OTM_APPLICATION_CONFIG", str(CONFIG))
    monkeypatch.setenv("OTM_DATABASE_URL", "synthetic")
    for key in ("OTM_SANDBOX_CONFIG", "OTM_ORGANIZATION_CONFIG"):
        monkeypatch.delenv(key, raising=False)
    engine = Mock(url=make_url("postgresql+psycopg://worker:fixture@127.0.0.1:54321/test"))
    monkeypatch.setattr(module, "maintenance_engine", Mock(return_value=engine))
    require = Mock()
    monkeypatch.setattr(module, "require_runtime_role", require)
    worker, native = Mock(), Mock()
    management = NS(signing_worker=Mock(), password_worker=Mock(), policy=Mock())
    presence_worker, configuration_check_worker, override_worker = Mock(), Mock(), Mock()
    network_worker, network = Mock(), Mock()
    compose = Mock(
        return_value=NS(
            worker=worker,
            management=None if missing_management else management,
            presence_worker=presence_worker,
            cost_worker=Mock(),
            configuration_check_worker=configuration_check_worker,
            override_worker=override_worker,
            recovery_network_worker=network_worker,
        )
    )
    monkeypatch.setattr(module, "compose_laptop_creation", compose)
    monkeypatch.setattr(module.procrastinate, "App", Mock(return_value=native))
    connector = Mock()
    monkeypatch.setattr(module.procrastinate, "PsycopgConnector", connector)
    monkeypatch.setattr(module, "register_cost_task", Mock())
    register = Mock()
    monkeypatch.setattr(module, "register_organization_task", register)
    signing, password = Mock(), Mock()
    monkeypatch.setattr(module, "register_signing_key_task", signing)
    monkeypatch.setattr(module, "register_recovery_password_task", password)
    presence = Mock()
    monkeypatch.setattr(module, "register_presence_task", presence)
    monkeypatch.setattr(module, "register_recovery_network_task", network)
    config_checks = Mock()
    monkeypatch.setattr(module, "register_configuration_check_task", config_checks)
    config_update = Mock()
    monkeypatch.setattr(module, "register_configuration_task", config_update)
    notification, delivery_worker = Mock(), Mock()
    monkeypatch.setattr(module, "register_notification_task", notification)
    monkeypatch.setattr(module, "NotificationDeliveryWorker", delivery_worker)
    monkeypatch.setattr(module, "load_settings", Mock(return_value=settings))
    if missing_management:
        with pytest.raises(ValueError, match="MANAGEMENT_COMPOSITION_REQUIRED"):
            module.run_laptop_oci_worker(settings, once=once)
        native.run_worker.assert_not_called()
        engine.dispose.assert_called_once()
        return
    module.run_laptop_oci_worker(settings, once=once)
    queue = workspace_queue(settings.local_auth.workspace_id)
    register.assert_called_once_with(native, worker, queue)
    signing.assert_called_once_with(native, management.signing_worker, queue)
    password.assert_called_once_with(native, management.password_worker, queue)
    presence.assert_called_once_with(native, presence_worker, queue)
    network.assert_called_once_with(native, network_worker, queue)
    config_checks.assert_called_once_with(native, configuration_check_worker, queue)
    config_update.assert_called_once_with(native, override_worker, queue)
    require.assert_called_once_with(engine)
    assert compose.call_args.args[0].engine is engine
    assert compose.call_args.args[1]() == settings
    assert compose.call_args.args[2]().tzinfo is not None
    assert "hostaddr=127.0.0.1" in connector.call_args.kwargs["conninfo"]
    assert native.run_worker.call_args.kwargs["queues"] == [queue]
    assert native.run_worker.call_args.kwargs["wait"] is not once
    assert native.run_worker.call_args.kwargs["concurrency"] == 1
    if delivery:
        notification.assert_called_once_with(native, delivery_worker.return_value, queue)
        assert delivery_worker.call_args.kwargs["presence_context_loader"] is management.policy
        load_cost = delivery_worker.call_args.kwargs["cost_context_loader"]
        assert load_cost() == (
            management.policy.return_value,
            compose.return_value.cost_worker.profile_loader.return_value,
        )
        current = delivery_worker.call_args.args[3]
        assert current() == settings.mail_policy()
        from otm.email_policy import EmailPolicyBlocked

        monkeypatch.setattr(module, "load_settings", Mock(return_value=load_settings(CONFIG)))
        with pytest.raises(EmailPolicyBlocked, match="EMAIL_TRANSPORT_CHANGED"):
            current()
    else:
        notification.assert_not_called()
    engine.dispose.assert_called_once()


# A remote database or injected simulator configuration cannot start a real-resource worker.
@pytest.mark.parametrize("damage", ["host", "sandbox", "organization", "composition"])
def test_oci_worker_rejects_cross_environment_inputs(monkeypatch, damage):
    settings = load_settings(CONFIG)
    monkeypatch.setattr(module, "require_oci_worker_installation", Mock())
    for key in ("OTM_SANDBOX_CONFIG", "OTM_ORGANIZATION_CONFIG"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("OTM_DATABASE_URL", "synthetic")
    engine = Mock(url=make_url("postgresql+psycopg://worker:fixture@remote.example.test/test"))
    monkeypatch.setattr(module, "maintenance_engine", Mock(return_value=engine))
    monkeypatch.setattr(module, "require_runtime_role", Mock())
    if damage in {"sandbox", "organization"}:
        monkeypatch.setenv("OTM_" + damage.upper() + "_CONFIG", "synthetic")
    elif damage == "composition":
        engine.url = make_url("postgresql+psycopg://worker:fixture@127.0.0.1/test")
        monkeypatch.setattr(
            module, "compose_laptop_creation", Mock(side_effect=ValueError("blocked"))
        )
    with pytest.raises(ValueError):
        module.run_laptop_oci_worker(settings)
    if damage in {"host", "composition"}:
        engine.dispose.assert_called_once()
    else:
        module.maintenance_engine.assert_not_called()


# Selecting OCI at the CLI never falls into simulator setup or registers unrelated native tasks.
def test_local_worker_dispatch_selects_explicit_oci_worker(monkeypatch):
    settings = load_settings(CONFIG)
    monkeypatch.setenv("OTM_APPLICATION_CONFIG", str(CONFIG))
    worker = Mock()
    monkeypatch.setattr(module, "run_laptop_oci_worker", worker)
    run_worker(once=True)
    worker.assert_called_once_with(settings, once=True)


# Direct worker startup must match its private installation, not merely a loopback database.
@pytest.mark.parametrize("damage", [None, "mode", "dsn", "mfa", "origin", "settings"])
def test_direct_oci_worker_requires_exact_private_state(monkeypatch, tmp_path, damage):
    from uuid import uuid4

    from otm.local_development import LocalState, database_url, write_state

    tmp_path.chmod(0o700)
    config = tmp_path / "application.toml"
    config.write_text(CONFIG.read_text())
    config.chmod(0o600)
    settings = load_settings(config)
    state = LocalState(
        instance_id=uuid4(),
        owner_password="synthetic-owner",
        api_password="synthetic-api",
        worker_password="synthetic-worker",
        database_port=54321,
        provider_mode="oci",
    )
    if damage == "mode":
        state = state.model_copy(update={"provider_mode": "simulated"})
    write_state(tmp_path, state)
    monkeypatch.setenv("OTM_APPLICATION_CONFIG", str(config))
    monkeypatch.setenv(
        "OTM_DATABASE_URL", "wrong" if damage == "dsn" else database_url(state, worker=True)
    )
    monkeypatch.delenv("OTM_MFA_SECRET_DIRECTORY", raising=False)
    if damage == "mfa":
        monkeypatch.setenv("OTM_MFA_SECRET_DIRECTORY", str(tmp_path / "mfa"))
    elif damage == "origin":
        settings = settings.model_copy(
            update={
                "local_server": settings.local_server.model_copy(
                    update={"public_origin": "https://127.0.0.1:8446"}
                )
            }
        )
    elif damage == "settings":
        settings = settings.model_copy(
            update={"branding": settings.branding.model_copy(update={"display_name": "Changed"})}
        )
    if damage:
        with pytest.raises(ValueError, match="LOCAL_OCI_INSTALLATION_MISMATCH"):
            module.require_oci_worker_installation(settings)
    else:
        module.require_oci_worker_installation(settings)
