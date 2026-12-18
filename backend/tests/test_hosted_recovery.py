"""Offline tests for first enrollment over a private operator terminal."""

import importlib.util
from pathlib import Path
from unittest.mock import Mock, mock_open, patch

import pytest

SPEC = importlib.util.spec_from_file_location(
    "recovery", Path(__file__).resolve().parents[2] / "scripts/hosted_recovery.py"
)
recovery = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(recovery)


# A prior administrator blocks any prompt, seed read, or attempt to reset their password.
def test_existing_owner():
    repository, reader = Mock(), Mock()
    repository.operator_status.return_value = (object(), object())
    with pytest.raises(ValueError, match="BINDING"):
        recovery.enroll(repository, reader)
    reader.get.assert_not_called()
    repository.enroll.assert_not_called()


# Only a proven authenticator and matching password may reach the transactional first grant.
@pytest.mark.parametrize("step", [None, 1234])
def test_enroll_once(step, capsys):
    repository, reader, actor = Mock(), Mock(secret_ocid="synthetic"), object()
    repository.operator_status.return_value = (None, actor)
    reader.get.return_value = "synthetic-factor"
    with (
        patch.object(recovery.getpass, "getpass", side_effect=["test", "test", "code"]),
        patch.object(recovery, "password_verifier", return_value="hash"),
        patch.object(recovery, "totp_step", return_value=step),
        patch("builtins.open", mock_open()) as tty,
    ):
        if step is None:
            with pytest.raises(ValueError, match="BINDING"):
                recovery.enroll(repository, reader)
            repository.enroll.assert_not_called()
        else:
            recovery.enroll(repository, reader)
            repository.enroll.assert_called_once_with(
                "hash", "oci-vault:synthetic:1", step, actor, expected=None
            )
    tty.assert_called_once_with("/dev/tty", "w", encoding="utf8")
    assert capsys.readouterr() == ("", "")


# A redirected shell or CI runner must not access local profiles, Vault or the database.
def test_reject_redirected_operator(monkeypatch):
    monkeypatch.setattr(recovery.sys.stdin, "isatty", lambda: False)
    with pytest.raises(ValueError, match="BINDING"):
        recovery.bootstrap(None, "staging", "unused")
