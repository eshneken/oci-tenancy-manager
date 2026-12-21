"""Real loopback SMTP capture, restricted native worker and HTTPS delivery/contact projections."""

import json
import smtplib
import subprocess
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import httpx
import pytest
import tomli_w
from docker_test_resources import MAILPIT_IMAGE, remove_owned
from sqlalchemy import select
from test_baseline_authoring import content
from test_organization_fixtures import envelope, example_config, example_records
from test_organization_workflows_postgres import action, complete_setup
from test_sandbox_runtime_postgres import drain, run_browser_runtime, runtime

from otm.configuration.contracts import PublishBaseline, SaveBaselineDraft
from otm.configuration.service import BaselineAuthoring
from otm.disposable_images import verification_image
from otm.notifications.runtime import compose_notifications
from otm.operations.sandbox import load_sandbox
from otm.organization.contracts import Intake
from otm.providers.baseline_simulator import SimulatedBaselineQualifier
from otm.providers.lifecycle import LifecycleBlocked
from otm.providers.lifecycle_simulator import SimulatedLifecycleFacade
from otm.settings import load_settings
from otm.storage.enqueue import ORGANIZATION_TASK, InspectionEnqueuer, workspace_queue
from otm.storage.organization import SqlOrganizationStore
from otm.storage.tables import notification_outbox
from otm.tenancies.deletion import TenancyDeletionCommand
from otm.tenancies.worker import OrganizationLifecycleWorker
from otm.tenancies.workflows import OrganizationWorkflows

pytestmark = pytest.mark.postgres
__all__ = ["runtime"]


# A successful inbox read alone does not establish that the SMTP listener accepts commands.
# NOOP checks the greeting and command loop without submitting a message or retrying delivery.
def wait_for_mailpit(url, smtp_port):
    deadline = time.monotonic() + 15
    stage = "HTTP"
    with httpx.Client(trust_env=False, timeout=1) as client:
        while time.monotonic() < deadline:
            try:
                if stage == "HTTP" and client.get(url + "/api/v1/messages").status_code == 200:
                    stage = "SMTP"
                if stage == "SMTP":
                    with smtplib.SMTP("127.0.0.1", smtp_port, timeout=1) as smtp:
                        if smtp.noop()[0] == 250:
                            return
            except (httpx.TransportError, OSError):
                pass
            time.sleep(0.1)
    raise RuntimeError(f"MAIL_CAPTURE_{stage}_NOT_READY")


# Docker can still report a detaching endpoint after container removal. Recheck ownership
# each time and never force a disconnect or retry any other kind of Docker failure.
def release_mail_network(network, marker):
    for attempt in range(6):
        try:
            remove_owned("docker", network, "otm.test.mail", marker, kind="network")
            return
        except subprocess.CalledProcessError as exc:
            if b"active endpoints" not in (exc.stderr or b"").lower() or attempt == 5:
                raise
            time.sleep(0.1 * 2**attempt)


# A dedicated capture network has no configured relay; host ports bind loopback only.
@pytest.fixture
def mail_capture():
    marker = uuid4().hex
    name, network = "otm-mail-test-" + marker[:12], "otm-mail-net-" + marker[:12]
    stage = "NETWORK"
    try:
        subprocess.run(
            [
                "docker",
                "network",
                "create",
                "--label",
                "otm.test.mail=" + marker,
                network,
            ],
            check=True,
            capture_output=True,
        )
        stage = "START"
        subprocess.run(
            [
                "docker",
                "run",
                "--detach",
                "--pull=missing",
                "--name",
                name,
                "--label",
                "otm.test.mail=" + marker,
                "--network",
                network,
                "--user",
                "1000:1000",
                "--read-only",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges:true",
                "--tmpfs",
                "/tmp:size=32m,mode=1777",
                "--memory",
                "128m",
                "--env",
                "MP_DATABASE=/tmp/mailpit.db",
                "--env",
                "MP_MAX_MESSAGES=10",
                "--env",
                "MP_DISABLE_VERSION_CHECK=true",
                "--env",
                "MP_SMTP_DISABLE_RDNS=true",
                "--publish",
                "127.0.0.1::1025",
                "--publish",
                "127.0.0.1::8025",
                verification_image(MAILPIT_IMAGE),
            ],
            check=True,
            capture_output=True,
        )
        stage = "INSPECT"
        info = json.loads(subprocess.check_output(["docker", "inspect", name]))[0]
        assert info["Config"]["Labels"]["otm.test.mail"] == marker
        ports = info["NetworkSettings"]["Ports"]
        assert all(bindings[0]["HostIp"] == "127.0.0.1" for bindings in ports.values() if bindings)
        smtp_port, ui_port = (
            int(ports["1025/tcp"][0]["HostPort"]),
            int(ports["8025/tcp"][0]["HostPort"]),
        )
        url = f"http://127.0.0.1:{ui_port}"
        wait_for_mailpit(url, smtp_port)
        stage = "RUNNING"
        yield SimpleNamespace(smtp_port=smtp_port, url=url)
    except subprocess.SubprocessError as exc:
        if stage == "RUNNING":
            raise
        raise RuntimeError(f"MAIL_CAPTURE_{stage}_FAILED") from exc
    finally:
        try:
            remove_owned("docker", name, "otm.test.mail", marker)
            release_mail_network(network, marker)
        except (subprocess.SubprocessError, ValueError, RuntimeError) as exc:
            raise RuntimeError("MAIL_CAPTURE_CLEANUP_FAILED") from exc


# Runtime configuration changes only this fixture's private installation and test mailbox profile.
def captured_runtime(c, capture):
    settings = c.settings.model_dump(mode="json", exclude_none=True)
    settings["testing"] = {"email_override": "capture@otm.test"}
    settings["notifications"].update(enabled=True, smtp_port=capture.smtp_port, tls_mode="local")
    path = c.root / "application.toml"
    path.write_text(tomli_w.dumps(settings))
    path.chmod(0o600)
    c.settings = load_settings(path)
    notifier, _, _ = compose_notifications(
        c.settings, workspace_queue(c.settings.local_auth.workspace_id)
    )
    return notifier


# Both accepted SMTP and browser views use production code with actual installed API/worker roles.
def test_native_mailpit_delivery_and_https(runtime, mail_capture, monkeypatch):
    c = runtime
    notifier = captured_runtime(c, mail_capture)

    # Real server UTC avoids synthetic factor/time drift during browser enrollment/login.
    def clock():
        return datetime.now(UTC)

    store = SqlOrganizationStore(c.owner, c.sessions, clock)
    store.configure_initial(c.principal, example_config())
    store.ingest(
        c.principal, Intake(envelope=envelope("mail-browser", clock()), records=example_records())
    )
    author = BaselineAuthoring(store, SimulatedBaselineQualifier())
    draft = author.save(c.principal, SaveBaselineDraft(content=content()))
    author.publish(c.principal, PublishBaseline(baseline_id=draft.id, expected_revision=1))
    sandbox = load_sandbox(c.root / "simulation.json", c.settings.local_auth.workspace_id)
    loader = Mock(return_value=sandbox)
    facade = SimulatedLifecycleFacade(sandbox.policy)
    workflow = OrganizationWorkflows(
        store,
        policy=sandbox.policy,
        policy_loader=loader,
        facade=facade,
        enqueuer=InspectionEnqueuer(
            queue=workspace_queue(sandbox.policy.workspace_id), task=ORGANIZATION_TASK
        ),
        mail_policy=c.settings.mail_policy(),
        notifications=notifier,
    )
    worker = OrganizationLifecycleWorker(
        c.owner,
        sandbox.policy.workspace_id,
        clock,
        loader,
        facade,
        mail_policy_loader=c.settings.mail_policy,
        notifications=notifier,
    )
    prepared = SimpleNamespace(
        store=store,
        principal=c.principal,
        workflow=workflow,
        worker=worker,
        engine=c.owner,
        policy=c.settings.local_auth,
        clock=clock,
        provider=facade,
        loader=loader,
    )
    person = next(
        person
        for person in store.head(c.principal).people
        if person.email == "engineer@example.test"
    )
    _, receipt = action(prepared, person.id, "create_tenancy", name="mailchild")
    worker.run(receipt.operation_id)
    drain(c, monkeypatch)
    with c.owner.connect() as connection:
        rows = (
            connection.execute(
                select(notification_outbox).where(
                    notification_outbox.c.workspace_id == c.settings.local_auth.workspace_id,
                    notification_outbox.c.operation_id == receipt.operation_id,
                )
            )
            .mappings()
            .all()
        )
        assert len(rows) == 1 and rows[0]["state"] == "sent" and rows[0]["attempts"] == 1
    with httpx.Client(trust_env=False, timeout=3) as client:
        capture = client.get(mail_capture.url + "/api/v1/messages").json()
        assert capture["total"] == 1
        message = capture["messages"][0]
        assert message["To"] == [{"Name": "", "Address": "capture@otm.test"}]
        body = client.get(mail_capture.url + "/api/v1/message/" + message["ID"]).json()
        assert body["Text"].splitlines()[:5] == [
            "Environment: local",
            "",
            "Tenancy: mailchild",
            "Primary owner: Engineer",
            "",
        ]
        assert str(receipt.operation_id) in body["Text"]
    # A separate completed child exercises non-onboarding delivery through the real native worker.
    # Failure is injected only at this disposable fixture's facade, never through a product control.
    candidate = next(p for p in store.head(c.principal).people if p.email == "two@example.test")
    _, second = action(prepared, candidate.id, "create_tenancy")
    complete_setup(prepared, second.operation_id)
    setup = workflow.onboarding(c.principal, second.operation_id)
    preview = workflow.deletion_preview(c.principal, setup.tenancy_id)
    deletion = workflow.delete_tenancy(
        c.principal,
        TenancyDeletionCommand(
            client_request_key=uuid4(),
            tenancy_id=setup.tenancy_id,
            context=preview.context,
            confirm_deletion=True,
            confirm_shared=True,
            confirm_manager=True,
        ),
    )
    with patch.object(facade, "apply", side_effect=LifecycleBlocked("TARGET_CHANGED")):
        worker.run(deletion.operation_id)
    drain(c, monkeypatch)
    with c.owner.connect() as connection:
        notices = (
            connection.execute(
                select(notification_outbox).where(
                    notification_outbox.c.operation_id == deletion.operation_id
                )
            )
            .mappings()
            .all()
        )
        assert len(notices) == 1 and notices[0]["state"] == "sent"
        assert notices[0]["intent"]["original_recipient"] is None
        assert notices[0]["intent"]["delivery_recipient"] == "capture@otm.test"
    with httpx.Client(trust_env=False, timeout=3) as client:
        capture = client.get(mail_capture.url + "/api/v1/messages").json()
        failures = [
            m
            for m in capture["messages"]
            if m["Subject"] == "Tenancy operation requires your attention"
        ]
        matching = [
            client.get(mail_capture.url + "/api/v1/message/" + m["ID"]).json() for m in failures
        ]
        assert any(str(deletion.operation_id) in m["Text"] for m in matching)
        assert all(m["To"] == [{"Name": "", "Address": "capture@otm.test"}] for m in failures)
    # A separate qualified child exercises confirmed-Missing mail through the same capture/worker.
    from test_presence_alerts_postgres import missing_factory

    from otm.storage.enqueue import PRESENCE_TASK
    from otm.tenancies.presence import PresenceChecks
    from otm.tenancies.presence_contracts import PresenceCheckRequest
    from otm.tenancies.presence_worker import UserPresenceWorker

    leader = next(p for p in store.head(c.principal).people if p.email == "one@example.test")
    _, third = action(prepared, leader.id, "create_tenancy", name="noticechild")
    complete_setup(prepared, third.operation_id)
    child = workflow.onboarding(c.principal, third.operation_id).tenancy_id
    presence = PresenceChecks(
        store,
        policy=sandbox.policy,
        policy_loader=loader,
        enqueuer=InspectionEnqueuer(
            workspace_queue(sandbox.policy.workspace_id), task=PRESENCE_TASK
        ),
    )
    reader = UserPresenceWorker(
        c.owner,
        sandbox.policy.workspace_id,
        clock,
        loader,
        sandbox.policy,
        missing_factory("recovery"),
        notifications=notifier,
    )
    checked = presence.start(c.principal, child, PresenceCheckRequest(client_request_key=uuid4()))
    reader.run(checked.operation_id)
    drain(c, monkeypatch)
    with c.owner.connect() as connection:
        notices = list(
            connection.execute(
                select(notification_outbox).where(
                    notification_outbox.c.operation_id == checked.operation_id
                )
            ).mappings()
        )
        assert len(notices) >= 3 and all(n["state"] == "sent" for n in notices)
        assert len({n["intent"]["original_recipient"] for n in notices}) == len(notices)
    with httpx.Client(trust_env=False, timeout=3) as client:
        messages = client.get(mail_capture.url + "/api/v1/messages").json()["messages"]
        warnings = [m for m in messages if m["Subject"] == "Required tenancy user is missing"]
        assert len(warnings) == len(notices)
        assert all(m["To"] == [{"Name": "", "Address": "capture@otm.test"}] for m in warnings)
        body = client.get(mail_capture.url + "/api/v1/message/" + warnings[0]["ID"]).json()["Text"]
        assert body.splitlines()[:5] == [
            "Environment: local",
            "",
            "Tenancy: noticechild",
            "Primary owner: Leader One",
            "",
        ]
        assert str(child) + "#required-users" in body and "recovery user missing" in body
    run_browser_runtime(
        c,
        "e2e/email-delivery.spec.ts",
        {
            "OTM_E2E_EMAIL_OPERATION_ID": str(receipt.operation_id),
            "OTM_E2E_EMAIL_LIFECYCLE_OPERATION_ID": str(deletion.operation_id),
            "OTM_E2E_EMAIL_TEST_ADDRESS": "capture@otm.test",
            "OTM_E2E_EMAIL_EMPLOYEE_NAME": "Delegate",
            "OTM_E2E_EMAIL_PRESENCE_OPERATION_ID": str(checked.operation_id),
            "OTM_E2E_EMAIL_PRESENCE_TENANCY_ID": str(child),
        },
    )
