"""Loopback fixture readiness and cleanup under delayed Docker service startup."""

import subprocess
from unittest.mock import MagicMock, Mock, call
from xml.etree.ElementTree import fromstring

import pytest
import test_notification_mailpit_postgres as capture
from run_backend_postgres_tests import failing_test_identifiers


# HTTP may start first. Probe the SMTP protocol without inserting a synthetic email.
def test_wait_for_mailpit(monkeypatch):
    client = MagicMock()
    client.return_value.__enter__.return_value.get.return_value.status_code = 200
    smtp = MagicMock()
    smtp.__enter__.return_value.noop.return_value = (250, b"OK")
    connect = Mock(side_effect=[ConnectionRefusedError(), smtp])
    monkeypatch.setattr(capture.httpx, "Client", client)
    monkeypatch.setattr(capture.smtplib, "SMTP", connect)
    monkeypatch.setattr(capture.time, "sleep", Mock())
    capture.wait_for_mailpit("http://127.0.0.1", 1025)
    assert connect.call_count == 2
    client.return_value.__enter__.return_value.get.assert_called_once()
    assert smtp.__enter__.return_value.method_calls == [call.noop()]


# An unavailable listener must fail setup instead of handing an unusable port to the test.
def test_mailpit_timeout(monkeypatch):
    client = MagicMock()
    client.return_value.__enter__.return_value.get.return_value.status_code = 200
    monkeypatch.setattr(capture.httpx, "Client", client)
    monkeypatch.setattr(capture.smtplib, "SMTP", Mock(side_effect=ConnectionRefusedError()))
    monkeypatch.setattr(capture, "time", Mock(monotonic=Mock(side_effect=[0, 1, 16])))
    with pytest.raises(RuntimeError, match="MAIL_CAPTURE_SMTP_NOT_READY"):
        capture.wait_for_mailpit("http://127.0.0.1", 1025)


# Only an endpoint still detaching can defer deletion, and the retry budget is finite.
@pytest.mark.parametrize("delay", [1, 6, 0])
def test_mail_network_cleanup(monkeypatch, delay):
    reason = b"network has active endpoints" if delay else b"permission denied"
    failure = subprocess.CalledProcessError(1, "docker", stderr=reason)
    remove = Mock(side_effect=[failure] * max(delay, 1) + [True])
    monkeypatch.setattr(capture, "remove_owned", remove)
    monkeypatch.setattr(capture.time, "sleep", Mock())
    if delay == 1:
        capture.release_mail_network("network", "owner")
    else:
        with pytest.raises(subprocess.CalledProcessError):
            capture.release_mail_network("network", "owner")
    assert remove.call_count == {0: 1, 1: 2, 6: 6}[delay]
    remove.assert_called_with("docker", "network", "otm.test.mail", "owner", kind="network")


# Retain the failing fixture phase without exposing paths, message contents or Docker output.
def test_mail_capture_diagnostics():
    case = fromstring(
        '<testcase classname="tests.test_example" name="test_example[private]">'
        '<error message="failed on teardown with private">MAIL_CAPTURE_CLEANUP_FAILED private'
        "</error></testcase>"
    )
    assert failing_test_identifiers([case]) == [
        {
            "module": "tests.test_example",
            "test": "test_example",
            "phase": "teardown",
            "mail_capture": "CLEANUP_FAILED",
        }
    ]


# A temporary registry failure can repeat a pinned pull, but a bad digest must fail immediately.
def test_pinned_mail_pull(monkeypatch):
    import docker_test_resources as resources

    run = Mock(
        side_effect=[
            Mock(returncode=1, stderr=b"503 Service Unavailable"),
            Mock(returncode=0),
            Mock(returncode=1, stderr=b"private digest mismatch"),
        ]
    )
    monkeypatch.setattr(resources.subprocess, "run", run)
    monkeypatch.setattr(resources.time, "sleep", Mock())
    resources.pull_test_image(resources.MAILPIT_IMAGE)
    with pytest.raises(RuntimeError, match="^TEST_IMAGE_PULL_REJECTED$"):
        resources.pull_test_image(resources.MAILPIT_IMAGE)
    with pytest.raises(ValueError, match="TEST_IMAGE_PIN_REQUIRED"):
        resources.pull_test_image("unpinned")
    assert run.call_count == 3
    assert all(
        item.args[0] == ["docker", "pull", resources.MAILPIT_IMAGE] for item in run.call_args_list
    )


# The hosted registry changes neither the requested digest nor the local operator image.
def test_fixture_registry(monkeypatch):
    import docker_test_resources as resources

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    assert resources.fixture_image(resources.MAILPIT_IMAGE) == resources.MAILPIT_IMAGE
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert resources.fixture_image(resources.MAILPIT_IMAGE) == (
        "mirror.gcr.io/axllent/mailpit@" + resources.MAILPIT_IMAGE.split("@")[1]
    )
    pin = "sha256:" + "a" * 64
    assert resources.fixture_image("postgres:18@" + pin) == "mirror.gcr.io/library/postgres@" + pin
