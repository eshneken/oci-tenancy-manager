"""Exercise the SSH readiness boundary without a real key, session or listener."""

import importlib.util
import socket
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

SPEC = importlib.util.spec_from_file_location(
    "pgadmin", Path(__file__).resolve().parents[2] / "scripts/staging_pgadmin.py"
)
pg = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pg)
DEST = "synthetic@" + pg.HOST
DENIAL = (DEST + ": Permission denied (publickey).\r\n").encode()


# Model the observed rejection after ACTIVE and verify one create, stable identity and cleanup.
def test_session_key_propagation(tmp_path, monkeypatch):
    key = tmp_path / "key"
    key.with_suffix(".pub").write_text("synthetic")
    client = Mock()
    receipt = client.create_session.return_value
    receipt.headers = {"opc-work-request-id": "receipt"}
    receipt.data.id = "synthetic"
    receipt.data.bastion_id = "bastion"
    client.get_work_request.return_value.data.status = "SUCCEEDED"
    session = client.get_session.return_value.data
    session.id = "synthetic"
    session.lifecycle_state = "ACTIVE"
    session.bastion_id = "bastion"
    session.key_details.public_key_content = "synthetic"
    session.target_resource_details.target_resource_private_ip_address = "10.0.0.1"
    session.target_resource_details.target_resource_port = 5432
    session.ssh_metadata = pg.HOST
    run = Mock(
        side_effect=[
            SimpleNamespace(returncode=255, stderr=b"warning\n" + DENIAL),
            SimpleNamespace(returncode=0),
        ]
    )
    pause = Mock()
    monkeypatch.setattr(pg.subprocess, "run", run)
    monkeypatch.setattr(pg.time, "sleep", pause)
    pg.forward(client, SimpleNamespace(id="bastion"), SimpleNamespace(ip_address="10.0.0.1"), key)
    client.create_session.assert_called_once()
    client.delete_session.assert_called_once_with("synthetic")
    pause.assert_called_once_with(2)
    first, second = run.call_args_list
    assert first == second and first.args[0][-1] == DEST and str(key) in first.args[0]


# An exhausted readiness budget must return control instead of creating a new session.
def test_readiness_limit(monkeypatch):
    run = Mock(return_value=SimpleNamespace(returncode=255, stderr=DENIAL))
    pause = Mock()
    monkeypatch.setattr(pg.subprocess, "run", run)
    monkeypatch.setattr(pg.time, "sleep", pause)
    with pytest.raises(SystemExit, match="five attempts"):
        pg.open_tunnel(["ssh", DEST])
    assert run.call_count == 5 and pause.call_args_list == [call(n) for n in (2, 4, 8, 16)]


# Never retry another endpoint, a host-key refusal, a lost connection or a local port conflict.
@pytest.mark.parametrize(
    "error",
    [
        b"Host key verification failed",
        b"Connection closed",
        b"Address already in use",
        b"other: Permission denied (publickey).",
        b"",
    ],
)
def test_ssh_stops(monkeypatch, error):
    run = Mock(return_value=SimpleNamespace(returncode=255, stderr=error))
    monkeypatch.setattr(pg.subprocess, "run", run)
    with pytest.raises(SystemExit, match="SSH stopped"):
        pg.open_tunnel(["ssh", DEST])
    run.assert_called_once()


# Simulate an operator reconnecting immediately while the previous TCP connection drains.
def test_reopen_after_close():
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        address = listener.getsockname()
        with pytest.raises(SystemExit, match="unavailable"):
            pg.check_listener(address[1])
        with socket.create_connection(address, timeout=2) as client:
            peer, _ = listener.accept()
            peer.close()
            assert client.recv(1) == b""
    pg.check_listener(address[1])
