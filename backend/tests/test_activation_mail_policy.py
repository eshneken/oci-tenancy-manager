"""An approved laptop activation mailbox never becomes the ordinary email destination."""

from pathlib import Path

import pytest
from test_platform_auth import development

from otm.email_policy import EmailPolicyBlocked
from otm.settings import ApplicationSettings, load_settings

__all__ = ["development"]


# Build only synthetic operator configuration; no personal contact enters fixtures or logs.
def activation_settings(development):
    original = development[3]
    raw = original.model_dump()
    raw["local_server"] = {
        "public_origin": "https://127.0.0.1:8445",
        "oci_activation_email_override": "activation@operator.example.test",
    }
    return ApplicationSettings.model_validate(raw)


# The exception is purpose-bound, redacted and cannot satisfy the normal delivery guard.
def test_activation_exception_does_not_change_ordinary_email(development):
    settings = activation_settings(development)
    ordinary = settings.mail_policy()
    activation = settings.activation_mail_policy()
    route = activation.route("initiator@example.test")
    assert activation.guard(route) == "activation@operator.example.test"
    assert ordinary.guard(ordinary.route("owner@example.test")) == "developer@example.test"
    with pytest.raises(EmailPolicyBlocked):
        ordinary.guard(route)
    with pytest.raises(EmailPolicyBlocked):
        activation.guard(ordinary.route("initiator@example.test"))
    assert "activation@operator.example.test" not in repr(settings)
    assert not settings.notifications.enabled


# Disabled exceptions preserve every existing simulator and hosted delivery rule.
def test_default_activation_policy_matches_existing_policy(development):
    assert development[3].activation_mail_policy() == development[3].mail_policy()
    settings = load_settings(Path(__file__).resolve().parents[1] / "config/application.toml")
    assert settings.activation_mail_policy() == settings.mail_policy()


# The laptop exception cannot silently be reused by a simulator, staging or production release.
@pytest.mark.parametrize(
    "environment,mode", [("local", "simulated"), ("staging", "oci"), ("production", "oci")]
)
def test_activation_exception_is_laptop_oci_only(development, environment, mode):
    raw = activation_settings(development).model_dump()
    raw["environment"], raw["provider_mode"] = environment, mode
    if mode == "simulated":
        raw["oci"] = None
    else:
        raw["oci"] = {
            "auth_method": "oke_workload_identity",
            "region": "us-ashburn-1",
            "tenancy_ocid": raw["oci"]["tenancy_ocid"],
        }
    if environment == "production":
        raw["testing"] = None
    with pytest.raises(ValueError, match="LAPTOP_OCI_ACTIVATION_OVERRIDE_ONLY"):
        ApplicationSettings.model_validate(raw)


# Private settings accept one mailbox, never a recipient list, display name or injected header.
@pytest.mark.parametrize(
    "value",
    [
        "a@example.test,b@example.test",
        "Operator <a@example.test>",
        "a@example.test\r\nBcc:x@example.test",
        "not-mail",
    ],
)
def test_activation_exception_rejects_unsafe_address(development, value):
    raw = activation_settings(development).model_dump()
    raw["local_server"]["oci_activation_email_override"] = value
    with pytest.raises(ValueError):
        ApplicationSettings.model_validate(raw)
