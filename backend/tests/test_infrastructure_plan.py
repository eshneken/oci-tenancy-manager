"""Prove held plan-only delivery, private custody and explicit federation without OCI access."""

import base64
import io
import json
import os
import runpy
import stat
import tarfile
import time
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call
from urllib.error import HTTPError

import oci
import pytest
import yaml
from cryptography.hazmat.primitives import serialization

from otm import infrastructure_plan as module

SHA = "a" * 40
TENANCY = "ocid1.tenancy.oc1..synthetic"
COMPARTMENT = "ocid1.compartment.oc1..synthetic"


# Synthetic protected settings exercise both fixed roots; no actual employee or cloud identity
# exists.
def environment_values(environment="staging"):
    target = {
        "environment": environment,
        "tenancy_ocid": TENANCY,
        "region": "us-ashburn-1",
        "object_storage_namespace": "synthetic",
    }
    inputs = {"target": target, "atlas_sso": {"corporate_idp_id": "d" * 32}}
    if environment == "staging":
        inputs["sso_identity_domain_url"] = "https://idcs-signin.identity.oraclecloud.com"
    if environment != "development":
        inputs["atlas_sso"]["callback_url"] = (
            f"https://{environment}.example.test/api/auth/sso/callback"
        )
        inputs.update(
            {
                "vcn_cidr": "10.80.0.0/16",
                "oke": {"availability_domains": ["synthetic:AD1"]},
                "database_administrator": {"username": "provisioner"},
                "database": {"backup_start_utc": "02:00", "maintenance_start_utc": "SUN 03:00"},
            }
        )
    return {
        "OTM_INFRASTRUCTURE_ENABLED": "true",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/master",
        "GITHUB_SHA": SHA,
        "GITHUB_REPOSITORY": "example/tenancy-manager",
        "GITHUB_RUN_ID": "123",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_WORKFLOW_REF": (
            f"example/tenancy-manager/.github/workflows/infra-{environment}.yml@refs/heads/master"
        ),
        "OTM_INFRASTRUCTURE_INPUTS_JSON": json.dumps(inputs),
        "OTM_INFRA_IDENTITY_DOMAIN_URL": "https://idcs-synthetic.identity.oraclecloud.com",
        "OTM_INFRA_CLIENT_ID": "synthetic-client",
        "OTM_INFRA_CLIENT_SECRET": "synthetic" + "-client-credential",
        "ACTIONS_ID_TOKEN_REQUEST_URL": "https://vstoken.actions.githubusercontent.com/job?api-version=2.0",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "synthetic" + "-job-credential",
        "ACTIONS_RUNTIME_TOKEN": "synthetic" + "-artifact-credential",
        "OTM_HOSTING_COMPARTMENT_OCID": COMPARTMENT,
        "OTM_ALLOWED_CIDRS": "192.0.2.1/32",
        "OTM_OKE_KUBERNETES_VERSION": "v1.37.1",
        "OTM_POSTGRESQL_VERSION": "16",
        "OTM_WORKER_CLOUD_INIT": "#!/bin/bash\ntrue\n",
        "PATH": "/usr/bin:/bin",
        "HOME": "/synthetic",
        "TF_CLI_ARGS": "unapproved",
        "OCI_PRIVATE_KEY": "unapproved",
    }


# Substitute the protected GitHub Environment only for orchestration tests, never another API.
@pytest.fixture(autouse=True)
def mock_hosted_variables(monkeypatch):
    reader = module.hosted_variables
    monkeypatch.setattr(
        module,
        "hosted_variables",
        lambda values, environment, legacy_callback=False: {
            "OTM_ALLOWED_CIDRS": values["OTM_ALLOWED_CIDRS"],
            "OTM_PUBLIC_HOSTNAME": f"{environment}.example.test",
            "OTM_WORKER_CLOUD_INIT": values["OTM_WORKER_CLOUD_INIT"],
            **{
                name: values[name]
                for name in ("OTM_STAGING_QUALIFIED_NODE_IMAGE",)
                if name in values and environment == "staging"
            },
        },
    )
    return reader


# Verify bounded private reads and optional staging settings without a real GitHub token.
@pytest.mark.parametrize(
    "missing",
    [None, "OTM_ALLOWED_CIDRS", "OTM_WORKER_CLOUD_INIT", "OTM_STAGING_QUALIFIED_NODE_IMAGE"],
)
def test_read_hosted_variables(monkeypatch, capsys, mock_hosted_variables, missing):
    secret_values = {
        "OTM_ALLOWED_CIDRS": "192.0.2.4/32",
        "OTM_WORKER_CLOUD_INIT": "#!/bin/bash\ntrue\n",
        "OTM_STAGING_QUALIFIED_NODE_IMAGE": '{"synthetic":true}',
    }
    values = environment_values() | {"OTM_HOSTED_INPUT_READER_TOKEN": "synthetic-reader"}

    # Match only the exact only-read API endpoint and model GitHub's absent-variable response.
    def read(url, headers):
        assert url.startswith(
            "https://api.github.com/repos/example/tenancy-manager/environments/staging/variables/"
        )
        assert headers["Authorization"] == "Bearer synthetic-reader"
        name = url.rsplit("/", 1)[1]
        if name == missing:
            raise urllib.error.HTTPError(url, 404, "private", {}, None)
        return {"name": name, "value": secret_values[name]}

    monkeypatch.setattr(module, "request_json", read)
    if missing == "OTM_ALLOWED_CIDRS":
        with pytest.raises(urllib.error.HTTPError):
            mock_hosted_variables(values, "staging")
    else:
        assert mock_hosted_variables(values, "staging") == {
            key: value for key, value in secret_values.items() if key != missing
        }
    assert capsys.readouterr() == ("", "")


# Hosted reads require a dedicated credential and reject malformed private responses without output.
def test_hosted_reader_rejects_invalid_credentials_and_payload(
    monkeypatch, mock_hosted_variables, capsys
):
    values = environment_values()
    with pytest.raises(ValueError, match="HOSTED_INPUT_READER_REQUIRED"):
        mock_hosted_variables(values, "staging")
    values["OTM_HOSTED_INPUT_READER_TOKEN"] = "synthetic-reader"
    request = Mock(return_value={"name": "OTM_ALLOWED_CIDRS", "value": None})
    monkeypatch.setattr(module, "request_json", request)
    with pytest.raises(ValueError, match="HOSTED_INPUT_INVALID"):
        mock_hosted_variables(values, "staging")
    assert request.call_count == 1 and capsys.readouterr() == ("", "")


# A mismatched approved hostname stops before candidate files or provider tokens are created.
def test_render_rejects_mismatched_hosted_callback(tmp_path):
    values = environment_values("production")
    inputs = module.context("production", "infrastructure", values)
    inputs["atlas_sso"]["callback_url"] = "https://other.example.test/api/auth/sso/callback"
    with pytest.raises(ValueError, match="HOSTED_CALLBACK_HOST_MISMATCH"):
        module.render_inputs(tmp_path, inputs, values)
    assert not list(tmp_path.iterdir())


# Stage infrastructure accepts both existing sealed inputs and fresh inputs without SSO settings.
def test_staging_infrastructure_ignores_legacy_sso_inputs(tmp_path):
    values = environment_values()
    original = module.context("staging", "infrastructure", values)
    protected = json.loads(values["OTM_INFRASTRUCTURE_INPUTS_JSON"])
    assert {"atlas_sso", "sso_identity_domain_url"} <= protected.keys()
    protected.pop("atlas_sso")
    protected.pop("sso_identity_domain_url")
    values["OTM_INFRASTRUCTURE_INPUTS_JSON"] = json.dumps(protected)
    revised = module.context("staging", "infrastructure", values)
    assert original == revised == protected
    module.render_inputs(tmp_path, revised, values)
    rendered = json.loads((tmp_path / "inputs.tfvars.json").read_bytes())
    assert {"atlas_sso", "sso_identity_domain_url", "identity_domain_url"}.isdisjoint(rendered)


# Both operator-owned login roots keep exchange binding independent of infrastructure tfvars.
@pytest.mark.parametrize("environment", ["staging", "production"])
def test_hosted_plan_digest_binds_exchange_origin(tmp_path, environment):
    values = environment_values(environment)
    inputs = module.context(environment, "infrastructure", values)
    original, changed = tmp_path / "original", tmp_path / "changed"
    original.mkdir()
    changed.mkdir()
    first_files, first_digest = module.render_inputs(original, inputs, values)
    values["OTM_INFRA_IDENTITY_DOMAIN_URL"] = "https://idcs-other.identity.oraclecloud.com"
    second_files, second_digest = module.render_inputs(changed, inputs, values)
    assert [path.read_bytes() for path in first_files] == [
        path.read_bytes() for path in second_files
    ]
    assert first_digest != second_digest


# An omitted customization preserves OCI's default native bootstrap without a worker tfvars file.
def test_render_hosted_without_cloud_init(tmp_path, monkeypatch):
    values = environment_values()
    inputs = module.context("staging", "infrastructure", values)
    monkeypatch.setattr(
        module,
        "hosted_variables",
        lambda *_: {
            "OTM_ALLOWED_CIDRS": "192.0.2.4/32",
        },
    )
    files, _ = module.render_inputs(tmp_path, inputs, values)
    assert "worker.tfvars.json" not in {path.name for path in files}
    rendered = json.loads((tmp_path / "inputs.tfvars.json").read_text())
    assert "ingress_hostname" not in rendered
    assert "identity_domain_url" not in rendered


# Opaque signatures are never treated as locally verified; the exchange response is a TLS fixture.
def rpst(**overrides):
    claims = {"res_tenant": TENANCY, "exp": int(time.time()) + 3600, **overrides}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return "eyJhbGciOiJSUzI1NiJ9." + payload + ".c3ludGhldGlj"


# Standard bounded JSON and duplicate rejection apply recursively to protected inputs and responses.
@pytest.mark.parametrize(
    "content",
    [None, "", b"", "x" * 131073, '{"target":1,"target":2}', '{"a":{"b":1,"b":2}}', "not-json"],
)
def test_invalid_json(content):
    with pytest.raises((ValueError, TypeError)):
        module.decode_json(content)


# A disabled, wrong-branch, wrong-workflow or malformed context cannot start federation or write
# files.
@pytest.mark.parametrize(
    "key,value",
    [
        ("OTM_INFRASTRUCTURE_ENABLED", "false"),
        ("OTM_INFRASTRUCTURE_ENABLED", "TRUE"),
        ("GITHUB_EVENT_NAME", "pull_request"),
        ("GITHUB_REF", "refs/heads/feature"),
        ("GITHUB_REPOSITORY", "../untrusted"),
        ("GITHUB_SHA", "short"),
        ("GITHUB_RUN_ID", "123;false"),
        ("GITHUB_RUN_ATTEMPT", "0"),
        (
            "GITHUB_WORKFLOW_REF",
            "example/tenancy-manager/.github/workflows/build-application.yml@refs/heads/master",
        ),
    ],
)
def test_context_rejects_unapproved_job(key, value):
    values = environment_values()
    values[key] = value
    expected = (
        "INFRASTRUCTURE_DISABLED"
        if key == "OTM_INFRASTRUCTURE_ENABLED"
        else "PROTECTED_INFRASTRUCTURE_CONTEXT_REQUIRED"
    )
    with pytest.raises(ValueError, match=expected):
        module.context("staging", "infrastructure", values)


# No user-selectable root, environment or auth field can escape the fixed source and signer
# contract.
@pytest.mark.parametrize(
    "environment,component",
    [
        ("development", "security"),
        ("development", "custody"),
        ("staging", "security"),
        ("production", "platform"),
        ("staging", "../platform"),
        ("production", "bootstrap"),
    ],
)
def test_context_fixed_roots(environment, component):
    with pytest.raises(ValueError, match="FIXED_INFRASTRUCTURE_TARGET_REQUIRED"):
        module.context(environment, component, environment_values())


# Root JSON cannot smuggle another backend/auth selector or a different environment target.
@pytest.mark.parametrize(
    "fault",
    [
        "list",
        "empty",
        "extra",
        "target-missing",
        "target-extra",
        "wrong-environment",
        "wrong-region",
        "wrong-tenancy",
        "wrong-namespace",
        "tenancy-type",
        "namespace-type",
    ],
)
def test_context_private_input_guard(fault):
    values = environment_values()
    inputs = json.loads(values["OTM_INFRASTRUCTURE_INPUTS_JSON"])
    if fault == "list":
        inputs = []
    elif fault == "empty":
        inputs = {}
    elif fault == "extra":
        inputs["oci_auth"] = "APIKey"
    elif fault == "target-missing":
        del inputs["target"]
    elif fault == "target-extra":
        inputs["target"]["endpoint"] = "http://example.test"
    else:
        field, value = {
            "wrong-environment": ("environment", "production"),
            "wrong-region": ("region", "other-region"),
            "wrong-tenancy": ("tenancy_ocid", "not-an-ocid"),
            "wrong-namespace": ("object_storage_namespace", "../namespace"),
            "tenancy-type": ("tenancy_ocid", 1),
            "namespace-type": ("object_storage_namespace", None),
        }[fault]
        inputs["target"][field] = value
    values["OTM_INFRASTRUCTURE_INPUTS_JSON"] = json.dumps(inputs)
    with pytest.raises(ValueError):
        module.context("staging", "infrastructure", values)


# All renderers preserve separate protected values and create only owner-readable candidate files.
@pytest.mark.parametrize("environment", ["development", "staging", "production"])
def test_render_inputs(tmp_path, environment):
    component = "infrastructure"
    values = environment_values(environment)
    inputs = module.context(environment, component, values)
    files, digest = module.render_inputs(tmp_path, inputs, values)
    assert len(files) == (2 if environment == "development" else 5)
    assert len(digest) == 64
    if environment != "development":
        assert json.loads((tmp_path / "worker.tfvars.json").read_text()) == {
            "worker_cloud_init": values["OTM_WORKER_CLOUD_INIT"]
        }
    assert (
        json.loads((tmp_path / "inputs.tfvars.json").read_text())["oci_auth"] == "ResourcePrincipal"
    )
    for file in files:
        assert stat.S_IMODE(file.stat().st_mode) == 0o600
    assert json.loads((tmp_path / "hosting.tfvars.json").read_text()) == {
        "hosting_compartment_ocid": COMPARTMENT
    }
    with pytest.raises(FileExistsError):
        module.render_inputs(tmp_path, inputs, values)


# The protected pin is staging-only and changing it changes the plan/apply binding.
@pytest.mark.parametrize("environment", ["development", "staging", "production"])
def test_render_operator_image_pin(tmp_path, environment):
    values = environment_values(environment)
    inputs = module.context(environment, "infrastructure", values)
    key = "OTM_STAGING_QUALIFIED_NODE_IMAGE"
    pin = {
        "image_ocid": "ocid1.image.oc1.iad.syntheticx86image",
        "image_name": "Oracle-Linux-9.8-2026.10.16-0-OKE-1.37.1-1234",
        "kubernetes_version": "v1.37.1",
    }
    values[key] = json.dumps(pin)
    _, digest = module.render_inputs(tmp_path, inputs, values)
    staged = json.loads((tmp_path / "inputs.tfvars.json").read_bytes())
    if environment != "staging":
        assert "operator_qualified_node_image" not in staged
        return
    assert staged["operator_qualified_node_image"] == pin
    pin["image_ocid"] = "ocid1.image.oc1.iad.otherx86image"
    values[key] = json.dumps(pin)
    changed = tmp_path / "changed"
    changed.mkdir()
    assert module.render_inputs(changed, inputs, values)[1] != digest


# Malformed or ambiguous operator input stops before any private candidate files are written.
@pytest.mark.parametrize(
    "pin",
    ["[]", "{}", '{"image_ocid": 99, "image_name": "name", "kubernetes_version": "v1.37.1"}'],
)
def test_render_rejects_invalid_operator_image_pin(tmp_path, pin):
    values = environment_values("staging")
    inputs = module.context("staging", "infrastructure", values)
    values["OTM_STAGING_QUALIFIED_NODE_IMAGE"] = pin
    with pytest.raises(ValueError, match="OPERATOR_IMAGE_PIN_INVALID"):
        module.render_inputs(tmp_path, inputs, values)
    assert list(tmp_path.iterdir()) == []


# Existing files and symlink leaves are never replaced when staging private material.
def test_private_write_preserves_targets(tmp_path):
    file = tmp_path / "preserve"
    file.write_bytes(b"unchanged")
    alias = tmp_path / "alias"
    alias.symlink_to(file)
    for path in (file, alias):
        with pytest.raises(FileExistsError):
            module.private_write(path, b"replacement")
    assert file.read_bytes() == b"unchanged"


# Terraform subprocesses inherit no ambient signer, CLI override, OAuth secret or GitHub token.
def test_terraform_environment(tmp_path):
    values = environment_values()
    credentials = {"OCI_RESOURCE_PRINCIPAL_VERSION": "2.2"}
    result = module.terraform_environment(tmp_path, credentials, values)
    assert result["HOME"] == "/synthetic" and result["PATH"] == "/usr/bin:/bin"
    assert result["TF_WORKSPACE"] == "default" and result["TF_INPUT"] == "0"
    assert result["OCI_RESOURCE_PRINCIPAL_VERSION"] == "2.2"
    assert "OCI_PRIVATE_KEY" not in result and "TF_CLI_ARGS" not in result
    assert not any(key.startswith(("GH_", "GITHUB_", "OTM_", "ACTIONS_")) for key in result)
    assert stat.S_IMODE((tmp_path / "terraform.rc").stat().st_mode) == 0o600


# Authenticated network I/O uses a fixed timeout, bounded JSON, verified TLS and no redirect
# handler.
def test_request_json(monkeypatch):
    response = io.BytesIO(b'{"token":"synthetic"}')
    opener = Mock()
    opener.open.return_value = response
    builder = Mock(return_value=opener)
    monkeypatch.setattr(module.urllib.request, "build_opener", builder)
    assert module.request_json(
        "https://example.test", {"Authorization": "synthetic"}, b"payload"
    ) == {"token": "synthetic"}
    https, redirects = builder.call_args.args
    assert (
        https._context.check_hostname is True
        and https._context.verify_mode == module.ssl.CERT_REQUIRED
    )
    assert redirects.redirect_request(None, None, 302, "redirect", {}, "https://other.test") is None
    request = opener.open.call_args.args[0]
    assert request.data == b"payload" and request.get_header("Authorization") == "synthetic"
    assert opener.open.call_args.kwargs == {"timeout": 25}
    assert response.closed


# A real standard OpenSSL pair is generated locally without a network, persistent OCI key or shell.
def test_real_signing_pair():
    private, public = module.signing_pair()
    key = serialization.load_pem_private_key(private, password=None)
    counterpart = serialization.load_der_public_key(base64.b64decode(public, validate=True))
    assert key.key_size == counterpart.key_size == 2048
    assert key.public_key().public_numbers() == counterpart.public_numbers()


# Missing/invalid executables and malformed key output fail closed rather than minting a credential.
@pytest.mark.parametrize("fault", ["missing", "relative", "private", "public"])
def test_signing_pair_guards(monkeypatch, fault):
    private, public = module.signing_pair()
    public_der = base64.b64decode(public, validate=True)
    monkeypatch.setattr(
        module.shutil,
        "which",
        lambda name: (
            None if fault == "missing" else "openssl" if fault == "relative" else "/usr/bin/openssl"
        ),
    )
    execute = Mock(
        side_effect=[
            SimpleNamespace(stdout=b"bad" if fault == "private" else private),
            SimpleNamespace(stdout=b"bad" if fault == "public" else public_der),
        ]
    )
    monkeypatch.setattr(module.subprocess, "run", execute)
    with pytest.raises(ValueError):
        module.signing_pair()
    if fault in {"missing", "relative"}:
        execute.assert_not_called()


# The exchange payload carries the public DER matching the privately staged PEM key.
def test_federation(tmp_path, monkeypatch):
    values = environment_values()
    target = json.loads(values["OTM_INFRASTRUCTURE_INPUTS_JSON"])["target"]
    request = Mock(side_effect=[{"value": "synthetic-jwt"}, {"token": rpst()}])
    monkeypatch.setattr(module, "request_json", request)
    credentials = module.federate(tmp_path, target, "staging", values)
    assert credentials["OCI_RESOURCE_PRINCIPAL_VERSION"] == "2.2"
    assert credentials["OCI_RESOURCE_PRINCIPAL_REGION"] == "us-ashburn-1"
    private_key = Path(credentials["OCI_RESOURCE_PRINCIPAL_PRIVATE_PEM"]).read_bytes()
    assert stat.S_IMODE(Path(credentials["OCI_RESOURCE_PRINCIPAL_RPST"]).stat().st_mode) == 0o600
    first, second = request.call_args_list
    assert "audience=otm-infrastructure-staging" in first.args[0]
    assert first.args[1]["Authorization"] == "Bearer " + values["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]
    assert second.args[0] == values["OTM_INFRA_IDENTITY_DOMAIN_URL"] + "/oauth2/v1/token"
    payload = module.urllib.parse.parse_qs(second.args[2].decode())
    (public_key,) = payload["public_key"]
    der = base64.b64decode(public_key, validate=True)
    key = serialization.load_pem_private_key(private_key, password=None)
    assert der == key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    assert payload["rpst_exp"] == ["60"]
    assert payload["requested_token_type"] == ["urn:oci:token-type:oci-rpst"]
    assert payload["res_type"] == ["githubactions"]
    assert "BEGIN PRIVATE KEY" not in str(request.call_args_list)


# The installed SDK accepts our actual ephemeral PEM/token files without making any OCI request.
def test_real_sdk_file_backed_signer(tmp_path, monkeypatch):
    values = environment_values()
    target = json.loads(values["OTM_INFRASTRUCTURE_INPUTS_JSON"])["target"]
    monkeypatch.setattr(
        module, "request_json", Mock(side_effect=[{"value": "synthetic-jwt"}, {"token": rpst()}])
    )
    network = Mock(side_effect=AssertionError("no OCI calls in SDK-construction test"))
    monkeypatch.setattr(module.oci.base_client.BaseClient, "call_api", network)
    credentials = module.federate(tmp_path, target, "staging", values)
    signer = module.oci.auth.signers.EphemeralResourcePrincipalSigner(
        session_token=credentials["OCI_RESOURCE_PRINCIPAL_RPST"],
        private_key=credentials["OCI_RESOURCE_PRINCIPAL_PRIVATE_PEM"],
        region=target["region"],
    )
    client = module.oci.object_storage.ObjectStorageClient(
        {"region": target["region"]},
        signer=signer,
        timeout=(10, 60),
        retry_strategy=module.oci.retry.NoneRetryStrategy(),
        log_requests=False,
    )
    assert signer.tenancy_id == TENANCY
    assert client.base_client.signer is signer
    # The SDK retains its dual-stack template until request time; region binding is already fixed.
    assert client.base_client.endpoint.startswith("https://objectstorage.us-ashburn-1.")
    network.assert_not_called()


# URLs and credentials are validated before either authorization header can be sent.
@pytest.mark.parametrize(
    "key,value",
    [
        ("OTM_INFRA_IDENTITY_DOMAIN_URL", "http://idcs-synthetic.identity.oraclecloud.com"),
        ("OTM_INFRA_IDENTITY_DOMAIN_URL", "https://example.test"),
        ("OTM_INFRA_IDENTITY_DOMAIN_URL", "https://idcs-synthetic.identity.oraclecloud.com/path"),
        ("ACTIONS_ID_TOKEN_REQUEST_URL", "http://vstoken.actions.githubusercontent.com/token"),
        ("ACTIONS_ID_TOKEN_REQUEST_URL", "https://example.test/token"),
        (
            "ACTIONS_ID_TOKEN_REQUEST_URL",
            "https://user" + chr(64) + "vstoken.actions.githubusercontent.com/token",
        ),
        ("ACTIONS_ID_TOKEN_REQUEST_URL", "https://vstoken.actions.githubusercontent.com:443/token"),
        (
            "ACTIONS_ID_TOKEN_REQUEST_URL",
            "https://vstoken.actions.githubusercontent.com/token#fragment",
        ),
        (
            "ACTIONS_ID_TOKEN_REQUEST_URL",
            "https://vstoken.actions.githubusercontent.com/token?audience=other",
        ),
        ("OTM_INFRA_CLIENT_ID", None),
        ("OTM_INFRA_CLIENT_SECRET", ""),
        ("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "header\ninjection"),
        ("OTM_INFRA_CLIENT_SECRET", "x" * 8193),
    ],
)
def test_federation_configuration_guards(tmp_path, monkeypatch, key, value):
    values = environment_values()
    values[key] = value
    request = Mock()
    monkeypatch.setattr(module, "request_json", request)
    with pytest.raises(ValueError):
        module.federate(
            tmp_path,
            json.loads(values["OTM_INFRASTRUCTURE_INPUTS_JSON"])["target"],
            "staging",
            values,
        )
    request.assert_not_called()
    assert not list(tmp_path.iterdir())


# Empty/malformed responses, mismatched tenancy and insufficient session lifetime produce no files.
@pytest.mark.parametrize(
    "fault",
    [
        "github-list",
        "github-empty",
        "github-long",
        "oci-list",
        "oci-empty",
        "oci-long",
        "oci-format",
        "wrong-tenancy",
        "expired",
        "too-long",
        "expiry-type",
    ],
)
def test_federation_response_guards(tmp_path, monkeypatch, fault):
    github = {"value": "synthetic-jwt"}
    exchanged = {"token": rpst()}
    if fault.startswith("github-"):
        github = (
            []
            if fault == "github-list"
            else {"value": "" if fault == "github-empty" else "x" * 65537}
        )
    elif fault.startswith("oci-"):
        exchanged = (
            []
            if fault == "oci-list"
            else {
                "token": {"oci-empty": None, "oci-long": "x" * 65537, "oci-format": "not-a-jwt"}[
                    fault
                ]
            }
        )
    else:
        claims = {
            "wrong-tenancy": {"res_tenant": "other"},
            "expired": {"exp": int(time.time()) - 1},
            "too-long": {"exp": int(time.time()) + 10000},
            "expiry-type": {"exp": "3600"},
        }[fault]
        exchanged = {"token": rpst(**claims)}
    monkeypatch.setattr(module, "request_json", Mock(side_effect=[github, exchanged]))
    monkeypatch.setattr(module, "signing_pair", lambda: (b"private", b"public"))
    values = environment_values()
    with pytest.raises(ValueError):
        module.federate(
            tmp_path,
            json.loads(values["OTM_INFRASTRUCTURE_INPUTS_JSON"])["target"],
            "staging",
            values,
        )
    assert not list(tmp_path.iterdir())


# Subprocess failures remain private and use one deadline without executing shell input.
def test_terraform_command_and_budget(tmp_path, monkeypatch, capsys):
    execute = Mock(
        return_value=SimpleNamespace(
            stdout=b"private-output", stderr=b"private-error", returncode=0
        )
    )
    monkeypatch.setattr(module.subprocess, "run", execute)
    deadline = time.monotonic() + 10
    assert (
        module.terraform("/usr/bin/terraform", ["version", "-json"], tmp_path, {}, deadline)
        == b"private-output"
    )
    assert execute.call_args.args[0] == ["/usr/bin/terraform", "version", "-json"]
    assert execute.call_args.kwargs["shell"] is False
    assert 0 < execute.call_args.kwargs["timeout"] <= 10
    execute.return_value.returncode = 1
    with pytest.raises(ValueError, match="TERRAFORM_PLAN_COMMAND_FAILED"):
        module.terraform("/usr/bin/terraform", ["plan"], tmp_path, {}, deadline)
    with pytest.raises(TimeoutError):
        module.terraform("/usr/bin/terraform", ["plan"], tmp_path, {}, time.monotonic() - 1)
    assert not list(tmp_path.iterdir())
    assert capsys.readouterr() == ("", "")


# Only complete known action shapes are summarized; raw resource identities never leave the plan.
def test_change_counts():
    actions = [
        ["create"],
        ["update"],
        ["delete"],
        ["delete", "create"],
        ["create", "delete"],
        ["no-op"],
        ["read"],
    ]
    plan = {
        "resource_changes": [
            {"address": "private-name", "change": {"actions": value}} for value in actions
        ]
    }
    assert module.change_counts(plan) == {"create": 1, "update": 1, "delete": 1, "replace": 2}
    assert module.change_counts({}) == dict.fromkeys(("create", "update", "delete", "replace"), 0)
    for invalid in (
        [],
        {"errored": True},
        {"resource_changes": None},
        {"resource_changes": [{"change": {"actions": ["future"]}}]},
    ):
        with pytest.raises(ValueError):
            module.change_counts(invalid)


# Count the one permitted development state removal. Other forget actions fail closed.
@pytest.mark.parametrize(
    "fault", [None, "scope", "address", "mode", "type", "deposed", "software", "after", "duplicate"]
)
def test_retired_key_state_removal_counts(fault):
    change = {
        "actions": ["forget"],
        "before": {"protection_mode": "SOFTWARE" if fault == "software" else "HSM"},
        "after": {"protection_mode": "SOFTWARE"} if fault == "after" else None,
    }
    removal = {
        "address": "oci_kms_key.other" if fault == "address" else "oci_kms_key.application",
        "mode": "data" if fault == "mode" else "managed",
        "type": "oci_kms_vault" if fault == "type" else "oci_kms_key",
        "change": change,
    }
    if fault == "deposed":
        removal["deposed"] = "old"
    plan = {"resource_changes": [removal] * (2 if fault == "duplicate" else 1)}
    if fault:
        with pytest.raises(ValueError, match="UNKNOWN_TERRAFORM_PLAN_ACTION"):
            module.change_counts(plan, allow_retired_development_key=fault != "scope")
    else:
        assert module.change_counts(plan, allow_retired_development_key=True) == {
            "create": 0,
            "update": 0,
            "delete": 0,
            "replace": 0,
            "forget": 1,
        }


# Private bucket checks and conditional object creation prevent public, cross-compartment or
# overwrite custody.
@pytest.mark.parametrize(
    "fault", [None, "compartment", "public", "versioning", "upload", "platform", "security"]
)
def test_private_plan_upload(tmp_path, monkeypatch, fault):
    values = environment_values()
    target = json.loads(values["OTM_INFRASTRUCTURE_INPUTS_JSON"])["target"]
    credentials = {
        "OCI_RESOURCE_PRINCIPAL_RPST": "/private/token",
        "OCI_RESOURCE_PRINCIPAL_PRIVATE_PEM": "/private/key",
    }
    signer = Mock(return_value=object())
    constructor = Mock()
    client = constructor.return_value
    client.get_bucket.return_value.data = SimpleNamespace(
        compartment_id="other" if fault == "compartment" else COMPARTMENT,
        public_access_type="ObjectRead" if fault == "public" else "NoPublicAccess",
        versioning="Disabled" if fault == "versioning" else "Enabled",
    )
    client.list_objects.return_value.data.objects = [
        SimpleNamespace(name=f"{fault}/staging/terraform.tfstate")
    ]
    if fault == "upload":
        client.put_object.side_effect = RuntimeError("uncertain upload")
    monkeypatch.setattr(module.oci.auth.signers, "EphemeralResourcePrincipalSigner", signer)
    monkeypatch.setattr(module.oci.object_storage, "ObjectStorageClient", constructor)
    (tmp_path / "plan.tar").write_bytes(b"private-plan")
    if fault:
        with pytest.raises((ValueError, RuntimeError)):
            module.upload_plan(tmp_path, credentials, target, "staging", COMPARTMENT, "fixed-key")
    else:
        module.upload_plan(tmp_path, credentials, target, "staging", COMPARTMENT, "fixed-key")
        args = client.put_object.call_args
        assert args.args[:3] == ("synthetic", "otm-staging-tfstate", "fixed-key")
        assert args.kwargs == {
            "if_none_match": "*",
            "content_type": "application/x-tar",
            "content_length": 12,
        }
        assert args.args[3].closed
    if fault in {"compartment", "public", "versioning", "security", "platform"}:
        client.put_object.assert_not_called()
    assert constructor.call_args.kwargs["timeout"] == (10, 60)
    assert constructor.call_args.kwargs["log_requests"] is False


# The producer must reject SSO creation and orphaned SSO state before it can publish a plan.
@pytest.mark.parametrize(
    "resource",
    [
        {
            "type": "oci_identity_domains_app",
            "address": "oci_identity_domains_app.browser",
            "actions": ["create"],
        },
        {
            "type": "oci_identity_domains_grant",
            "address": "module.application.oci_identity_domains_grant.browser",
            "actions": ["no-op"],
        },
        {
            "type": "oci_identity_group",
            "address": "module.atlas_sso[0].oci_identity_group.users",
            "actions": ["delete"],
        },
        {
            "type": "oci_identity_group",
            "address": "oci_identity_group.users",
            "previous_address": "module.atlas_sso.oci_identity_group.users",
            "actions": ["no-op"],
        },
    ],
)
def test_staging_plan_stops_before_publishing_application_identity(tmp_path, monkeypatch, resource):
    values = environment_values("staging")
    monkeypatch.setattr(module, "checked_source", Mock(return_value="/usr/bin/terraform"))
    monkeypatch.setattr(module, "federate", Mock(return_value={}))
    monkeypatch.setattr(module, "plan_storage", Mock())
    monkeypatch.setattr(module, "initialize_terraform", Mock(return_value={}))
    actions = resource["actions"]
    plan = {
        "resource_changes": [
            {
                "mode": "managed",
                "address": resource["address"],
                "type": resource["type"],
                "change": {"actions": actions},
                **(
                    {"previous_address": resource["previous_address"]}
                    if "previous_address" in resource
                    else {}
                ),
            }
        ]
    }
    upload = Mock()
    monkeypatch.setattr(module, "terraform", Mock(side_effect=[b"", module.canonical(plan)]))
    monkeypatch.setattr(module, "upload_plan", upload)
    with pytest.raises(module.PlanStageError, match="plan_receipt") as error:
        module.prepare_plan("staging", "infrastructure", values)
    assert str(error.value.__cause__) == "STAGING_APPLICATION_IDENTITY_OUTSIDE_INFRASTRUCTURE"
    upload.assert_not_called()


# Refuse creating or deleting operator-owned IAM, including stale records from earlier plans.
@pytest.mark.parametrize("kind", ["oci_identity_group", "oci_identity_policy"])
@pytest.mark.parametrize("actions", [["create"], ["delete"]])
def test_staging_scope_excludes_provisioning_iam(kind, actions):
    plan = {
        "resource_changes": [
            {
                "mode": "managed",
                "type": kind,
                "address": f"{kind}.provisioning",
                "change": {"actions": actions},
            }
        ]
    }
    with pytest.raises(ValueError, match="OUTSIDE_INFRASTRUCTURE"):
        module.validate_staging_infrastructure_scope(plan, "staging")


# Drive actual rendering, federation/file custody, tar creation and cleanup with only remote effects
# mocked.
@pytest.mark.parametrize(
    "environment,component",
    [
        ("development", "infrastructure"),
        ("staging", "infrastructure"),
        ("production", "infrastructure"),
    ],
)
@pytest.mark.parametrize("fault", [None, "version", "plan", "upload"])
def test_prepare_full_plan(monkeypatch, environment, component, fault):
    values = environment_values(environment)
    monkeypatch.setattr(module.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(module.subprocess, "check_output", lambda *args, **kwargs: SHA + "\n")
    monkeypatch.setattr(
        module, "request_json", Mock(side_effect=[{"value": "synthetic-jwt"}, {"token": rpst()}])
    )
    monkeypatch.setattr(module, "signing_pair", lambda: (b"private-synthetic", b"public-synthetic"))
    probe = Mock(return_value={"native_get_group": 404})
    monkeypatch.setattr(module, "group_read_checks", probe)
    group = "ocid1.group.oc1..synthetic"
    if environment == "development":
        protected = json.loads(values["OTM_INFRASTRUCTURE_INPUTS_JSON"])
        protected["atlas_sso"]["adopt_group_ocid"] = group
        values["OTM_INFRASTRUCTURE_INPUTS_JSON"] = json.dumps(protected)
    calls, directories = [], []
    bucket_preflight = Mock()
    monkeypatch.setattr(module, "plan_storage", bucket_preflight)

    # Assert the real orchestration's command arguments and create only a synthetic binary plan.
    def fake_terraform(executable, arguments, root, child_env, deadline):
        directory = Path(child_env["TF_DATA_DIR"]).parent
        assert (
            executable == "/usr/bin/terraform"
            and root == module.ROOT / "infra/environments" / environment / component
        )
        assert "OTM_INFRA_CLIENT_SECRET" not in child_env and "TF_CLI_ARGS" not in child_env
        assert (
            Path(child_env["OCI_RESOURCE_PRINCIPAL_PRIVATE_PEM"]).read_bytes()
            == b"private-synthetic"
        )
        assert json.loads((directory / "backend.json").read_text())["auth"] == "ResourcePrincipal"
        calls.append(arguments)
        directories.append(directory)
        if arguments[0] == "version":
            assert bucket_preflight.call_count == 1
            return json.dumps(
                {"terraform_version": "1.0.0" if fault == "version" else "1.15.5"}
            ).encode()
        if arguments[0] == "plan":
            assert ("-json" in arguments) == (environment in {"development", "staging"})
            if fault == "plan":
                raise ValueError("TERRAFORM_PLAN_COMMAND_FAILED")
            (directory / "plan.tfplan").write_bytes(b"synthetic-plan")
        if arguments[0] == "show":
            return b'{"resource_changes":[{"change":{"actions":["create"]}}]}'
        return b""

    # Inspect the exact two-file private archive before it leaves temporary custody.
    def fake_upload(directory, credentials, target, selected_environment, compartment, key):
        assert selected_environment == environment and compartment == COMPARTMENT
        prefix = "custody" if environment == "development" else component
        assert key == f"infrastructure-plans/{environment}/{prefix}/123/1/plan.tar"
        with tarfile.open(directory / "plan.tar") as archive:
            assert archive.getnames() == ["plan.tfplan", "receipt.json"]
            assert archive.extractfile("plan.tfplan").read() == b"synthetic-plan"
            receipt = json.load(archive.extractfile("receipt.json"))
            assert receipt["changes"]["create"] == 1
            assert "private-synthetic" not in json.dumps(receipt) and "tenancy_ocid" not in receipt
        if fault == "upload":
            raise RuntimeError("private storage failure")

    monkeypatch.setattr(module, "terraform", fake_terraform)
    monkeypatch.setattr(module, "upload_plan", fake_upload)
    old_mask = os.umask(0o027)
    try:
        if fault:
            with pytest.raises((ValueError, RuntimeError)):
                module.prepare_plan(environment, component, values)
        else:
            result = module.prepare_plan(environment, component, values)
            assert result["status"] == "planned" and result["applied"] is False
            assert result["source_sha"] == SHA and len(result["plan_sha256"]) == 64
            assert [args[0] for args in calls] == ["version", "init", "validate", "plan", "show"]
            assert "-lockfile=readonly" in calls[1] and "-lock-timeout=60s" in calls[3]
            assert len([arg for arg in calls[3] if arg.startswith("-var-file=")]) == (
                2 if environment == "development" else 5
            )
        assert os.umask(0o027) == 0o027
    finally:
        os.umask(old_mask)
    assert probe.call_count == int(fault == "plan" and environment == "development")
    assert directories and not any(path.exists() for path in directories)


# Missing Terraform or a checkout different from the workflow SHA fails before any exchange.
@pytest.mark.parametrize("fault", ["missing", "relative", "git-missing", "git-relative", "source"])
def test_prepare_preflight_guards(monkeypatch, fault):
    # Missing or relative Git fails independently of a valid Terraform executable.
    def resolve(name):
        if name == "git":
            return (
                None
                if fault == "git-missing"
                else "git"
                if fault == "git-relative"
                else "/usr/bin/git"
            )
        return (
            None
            if fault == "missing"
            else "terraform"
            if fault == "relative"
            else "/usr/bin/terraform"
        )

    monkeypatch.setattr(module.shutil, "which", resolve)
    monkeypatch.setattr(module.subprocess, "check_output", lambda *args, **kwargs: "b" * 40)
    exchange = Mock()
    monkeypatch.setattr(module, "federate", exchange)
    with pytest.raises(ValueError):
        module.prepare_plan("staging", "infrastructure", environment_values())
    exchange.assert_not_called()


# Distinguish GitHub OIDC, OCI exchange, and OCI session validation without publishing raw errors.
@pytest.mark.parametrize(
    ("responses", "stage", "http_status"),
    [
        (
            [HTTPError("https://private.example", 403, "private reason", {}, None)],
            "github_oidc",
            403,
        ),
        (
            [
                {"value": "synthetic-jwt"},
                HTTPError("https://private.example", 400, "private reason", {}, None),
            ],
            "oci_token_exchange",
            400,
        ),
        (
            [{"value": "synthetic-jwt"}, {"token": rpst(res_tenant="other")}],
            "oci_session_validation",
            None,
        ),
    ],
)
def test_cli_federation_failure_stage(monkeypatch, capsys, responses, stage, http_status):
    monkeypatch.setattr(module, "context", lambda *args: {"target": {"tenancy_ocid": TENANCY}})
    monkeypatch.setattr(module, "checked_source", lambda values: "/usr/bin/terraform")
    monkeypatch.setattr(module, "render_inputs", lambda *args: ([], "unused"))
    monkeypatch.setattr(module, "signing_pair", lambda: (b"private-synthetic", b"public-synthetic"))
    monkeypatch.setattr(module, "request_json", Mock(side_effect=responses))
    for key, value in environment_values().items():
        monkeypatch.setenv(key, value)
    assert module.main(["--environment", "staging", "--component", "infrastructure"]) == 1
    raw = capsys.readouterr().out
    output = json.loads(raw)
    assert output["stage"] == stage and output.get("http_status") == http_status
    assert (
        "private.example" not in raw and "private reason" not in raw and "synthetic-jwt" not in raw
    )


# The protected staging probe exchanges credentials while the plan gate is off and uses no writes.
def test_verify_staging_exchange_checks_only_private_state(monkeypatch):
    values = environment_values()
    values["OTM_INFRASTRUCTURE_ENABLED"] = "false"
    source = Mock()
    federation = Mock(return_value={"synthetic": "credentials"})
    client = Mock()
    client.get_bucket.side_effect = oci.exceptions.ServiceError(
        404, "NotAuthorizedOrNotFound", {}, ""
    )
    storage = Mock(return_value=(client, "synthetic", "otm-staging-tfstate"))
    monkeypatch.setattr(module, "checked_source", source)
    monkeypatch.setattr(module, "federate", federation)
    monkeypatch.setattr(module, "plan_storage", storage)

    assert (
        module.verify_staging_exchange("staging", "infrastructure", values)["status"] == "verified"
    )
    source.assert_called_once_with(values)
    federation.assert_called_once()
    storage.assert_called_once()
    assert client.mock_calls == [call.get_bucket("synthetic", "otm-development-tfstate")]
    assert not federation.call_args.args[0].exists()

    catalog = Mock(return_value={"get_tenancy": {"status": 404}})
    monkeypatch.setattr(module, "staging_catalog_checks", catalog)
    report = module.verify_staging_exchange("staging", "infrastructure", values, catalog=True)
    assert report["status"] == "diagnosed"
    assert report["catalog"] == {"get_tenancy": {"status": 404}}
    catalog.assert_called_once_with(
        {"synthetic": "credentials"},
        json.loads(values["OTM_INFRASTRUCTURE_INPUTS_JSON"])["target"],
        COMPARTMENT,
        values["OTM_OKE_KUBERNETES_VERSION"],
    )

    client.get_bucket.side_effect = None
    with pytest.raises(module.PlanStageError, match="state_isolation"):
        module.verify_staging_exchange("staging", "infrastructure", values)

    client.get_bucket.side_effect = oci.exceptions.ServiceError(429, "TooManyRequests", {}, "")
    with pytest.raises(module.PlanStageError, match="state_isolation") as error:
        module.verify_staging_exchange("staging", "infrastructure", values)
    assert error.value.http_status == 429


# The catalog probe emits fixed outcomes and uses the approved compartment only for scoped reads.
def test_staging_catalog_checks_hide_private_oci_details(monkeypatch, tmp_path):
    identity, oke, database = Mock(), Mock(), Mock()
    identity.get_tenancy.return_value.status = 200
    identity.get_compartment.side_effect = oci.exceptions.RequestException(
        "private transport error"
    )
    oke.get_node_pool_options.side_effect = oci.exceptions.ServiceError(
        400,
        "RelatedResourceNotAuthorizedOrNotFound",
        {},
        "Unable to retrieve required tenancy details in private.example",
    )
    database.list_shapes.side_effect = [
        oci.exceptions.ServiceError(404, "unpublished-code", {}, "private reason"),
        SimpleNamespace(status=200),
    ]
    token_path = tmp_path / "rpst"
    token_path.write_text("synthetic")
    read_key = Mock()
    signer = Mock()
    monkeypatch.setattr(module.oci.signer, "load_private_key_from_file", read_key)
    monkeypatch.setattr(module.oci.auth.signers, "SecurityTokenSigner", signer)
    monkeypatch.setattr(module.oci.identity, "IdentityClient", Mock(return_value=identity))
    monkeypatch.setattr(
        module.oci.container_engine, "ContainerEngineClient", Mock(return_value=oke)
    )
    monkeypatch.setattr(module.oci.psql, "PostgresqlClient", Mock(return_value=database))
    assert module.staging_catalog_checks(
        {
            "OCI_RESOURCE_PRINCIPAL_RPST": str(token_path),
            "OCI_RESOURCE_PRINCIPAL_PRIVATE_PEM": "key",
        },
        {"region": "us-ashburn-1", "tenancy_ocid": TENANCY},
        COMPARTMENT,
        "v1.37.1",
    ) == {
        "get_tenancy": {"status": 200},
        "get_compartment": {"status": "transport_error"},
        "get_node_pool_options": {
            "status": 400,
            "code": "RelatedResourceNotAuthorizedOrNotFound",
            "reason": "oke_tenancy_details",
        },
        "list_postgres_shapes_scoped": {"status": 404, "code": "other"},
        "list_postgres_shapes_regional": {"status": 200},
    }
    read_key.assert_called_once_with("key")
    signer.assert_called_once_with("synthetic", read_key.return_value)
    identity.get_tenancy.assert_called_once_with(tenancy_id=TENANCY)
    identity.get_compartment.assert_called_once_with(compartment_id=COMPARTMENT)
    oke.get_node_pool_options.assert_called_once_with(
        node_pool_option_id="all",
        compartment_id=COMPARTMENT,
        node_pool_k8s_version="v1.37.1",
        node_pool_os_arch="X86_64",
        should_list_all_patch_versions=True,
    )
    assert database.mock_calls == [
        call.list_shapes(compartment_id=COMPARTMENT, id="PostgreSQL.VM.Standard.E5.Flex"),
        call.list_shapes(id="PostgreSQL.VM.Standard.E5.Flex"),
    ]


# Exercise the real SDK dispatch layer so a 401 cannot refresh and resend a catalog read.
def test_staging_catalog_401_has_one_send_per_read(monkeypatch, tmp_path):
    token = tmp_path / "rpst"
    token.write_text("synthetic-token")
    key = tmp_path / "private.pem"
    key.write_bytes(module.signing_pair()[0])
    send = Mock(side_effect=oci.exceptions.ServiceError(401, "NotAuthenticated", {}, "private"))
    monkeypatch.setattr(oci.base_client.BaseClient, "request", send)
    result = module.staging_catalog_checks(
        {"OCI_RESOURCE_PRINCIPAL_RPST": str(token), "OCI_RESOURCE_PRINCIPAL_PRIVATE_PEM": str(key)},
        {"region": "us-ashburn-1", "tenancy_ocid": TENANCY},
        COMPARTMENT,
        "v1.37.1",
    )
    assert send.call_count == len(result) == 5
    assert all(row == {"status": 401, "code": "NotAuthenticated"} for row in result.values())


# Non-staging and unprotected workflow runs cannot use the verification-only bypass.
@pytest.mark.parametrize(
    ("environment", "ref"), [("development", "refs/heads/master"), ("staging", "refs/heads/topic")]
)
def test_verify_exchange_requires_exact_staging_workflow(environment, ref):
    values = environment_values(environment)
    values["GITHUB_REF"] = ref
    with pytest.raises(module.PlanStageError, match="workflow_preflight"):
        module.verify_staging_exchange(environment, "infrastructure", values)


# Operators can identify the failed gate without publishing malformed private input.
@pytest.mark.parametrize(
    "key,value,code",
    [
        ("OTM_INFRASTRUCTURE_ENABLED", "false", "INFRASTRUCTURE_DISABLED"),
        ("OTM_INFRASTRUCTURE_INPUTS_JSON", "private-invalid", "INVALID_INPUT_JSON"),
        ("GITHUB_REF", "refs/heads/private-invalid", "PROTECTED_INFRASTRUCTURE_CONTEXT_REQUIRED"),
    ],
)
def test_preflight_diagnostic(monkeypatch, capsys, key, value, code):
    for name, setting in environment_values().items():
        monkeypatch.setenv(name, setting)
    monkeypatch.setenv(key, value)
    assert module.main(["--environment", "staging", "--component", "infrastructure"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["stage"] == "workflow_preflight"
    assert report["code"] == code and "private-invalid" not in str(report)
    if code == "INFRASTRUCTURE_DISABLED":
        assert "OTM_INFRASTRUCTURE_ENABLED" in report["guidance"]


# CLI errors expose one fixed diagnostic rather than provider messages or credential values.
def test_cli_and_entrypoint(monkeypatch, capsys):
    prepare = Mock(side_effect=RuntimeError("private credential and provider details"))
    monkeypatch.setattr(module, "prepare_plan", prepare)
    assert module.main(["--environment", "staging", "--component", "infrastructure"]) == 1
    output = json.loads(capsys.readouterr().out)
    assert output["code"] == "INFRASTRUCTURE_PLAN_FAILED"
    assert "private credential and provider details" not in str(output)
    prepare.side_effect = None
    prepare.return_value = {"status": "planned", "applied": False}
    assert module.main(["--environment", "production", "--component", "infrastructure"]) == 0
    assert json.loads(capsys.readouterr().out) == prepare.return_value
    monkeypatch.setattr(
        "sys.argv",
        ["otm.infrastructure_plan", "--environment", "staging", "--component", "infrastructure"],
    )
    monkeypatch.setenv("OTM_INFRASTRUCTURE_ENABLED", "false")
    with pytest.raises(SystemExit) as result:
        runpy.run_path(str(Path(module.__file__)), run_name="__main__")
    assert result.value.code == 1


# Both workflows require fixed protected environments, exact source, bounded jobs and no
# unreviewed apply/artifacts.
@pytest.mark.parametrize("environment", ["staging", "production"])
def test_workflow_contract(environment):
    path = module.ROOT / ".github/workflows" / f"infra-{environment}.yml"
    workflow = yaml.safe_load(path.read_text())
    assert list(workflow[True]) == ["workflow_dispatch"]
    assert "component" not in workflow[True]["workflow_dispatch"]["inputs"]
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["concurrency"] == {
        "group": "otm-environment-" + environment,
        "cancel-in-progress": False,
    }
    job = workflow["jobs"]["infrastructure"]
    expected = "github.ref == 'refs/heads/master'"
    if environment == "staging":
        expected += (
            " && !endsWith(inputs.operation, '-probe') && inputs.operation != 'bootstrap-database'"
            " && inputs.operation != 'deploy-application' && inputs.operation != 'deploy-feed'"
            " && inputs.operation != 'close-admission'"
        )
        ingress = workflow["jobs"]["ingress"]
        assert ingress["uses"] == "./.github/workflows/qualify-staging.yml"
        assert ingress["if"] == (
            "github.ref == 'refs/heads/master' && (endsWith(inputs.operation, '-probe')"
            " || inputs.operation == 'bootstrap-database'"
            " || inputs.operation == 'deploy-application' || inputs.operation == 'deploy-feed'"
            " || inputs.operation == 'close-admission')"
        )
    assert job["environment"] == environment and job["if"] == expected
    assert (
        job["permissions"] == {"contents": "read", "actions": "read", "id-token": "write"}
        and job["timeout-minutes"] == "${{ inputs.operation == 'apply' && 90 || 30 }}"
    )
    checkout = job["steps"][0]
    assert checkout["with"] == {"ref": "${{ github.sha }}", "persist-credentials": False}
    actions = [step["uses"] for step in job["steps"] if "uses" in step]
    assert all(len(action.rsplit("@", 1)[1]) == 40 for action in actions)
    assert not any("upload-artifact" in action for action in actions)
    final = job["steps"][-1]
    assert 'case "$OTM_OPERATION" in' in final["run"]
    assert f"otm.infrastructure_plan --environment {environment}" in final["run"]
    assert f"otm.infrastructure_apply --environment {environment}" in final["run"]
    assert final["run"].count("--component infrastructure") == (
        4 if environment == "staging" else 2
    )
    assert (
        final["env"]["OTM_INFRASTRUCTURE_INPUTS_JSON"]
        == "${{ secrets.OTM_INFRASTRUCTURE_INPUTS_JSON }}"
    )
    # Actions prints step variables before execution. Fetch sensitive inputs only inside Python.
    for key in ("OTM_ALLOWED_CIDRS", "OTM_WORKER_CLOUD_INIT"):
        assert key not in path.read_text()
    assert final["env"]["OTM_HOSTED_INPUT_READER_TOKEN"] == (
        "${{ secrets.OTM_HOSTED_INPUT_READER_TOKEN }}"
    )
    inputs = workflow[True]["workflow_dispatch"]["inputs"]
    assert inputs["operation"]["options"] == (
        [
            "plan",
            "verify-exchange",
            "verify-catalog",
            "apply",
            "deploy-probe",
            "upgrade-probe",
            "remove-probe",
            "close-admission",
            "bootstrap-database",
            "deploy-application",
            "deploy-feed",
        ]
        if environment == "staging"
        else ["plan", "apply"]
    )
    assert inputs["operation"]["default"] == "plan"
    assert inputs["plan_run_id"]["type"] == "string"
    assert inputs["reviewed_plan_sha256"]["type"] == "string"
    assert final["env"]["OTM_INFRASTRUCTURE_APPLY_ENABLED"] == (
        "${{ vars.OTM_INFRASTRUCTURE_APPLY_ENABLED || 'false' }}"
    )
    if environment == "production":
        assert inputs["staging_tests_confirmed"]["default"] is False
        assert inputs["staging_apply_run_id"]["type"] == "string"
        assert '--staging-tests-confirmed "$OTM_STAGING_TESTS_CONFIRMED"' in final["run"]
    assert (
        final["env"]["OTM_INFRASTRUCTURE_ENABLED"]
        == "${{ vars.OTM_INFRASTRUCTURE_ENABLED || 'false' }}"
    )
    assert final["env"]["OTM_INFRA_CLIENT_SECRET"] == "${{ secrets.OTM_INFRA_CLIENT_SECRET }}"
    for field in (
        "OTM_INFRA_IDENTITY_DOMAIN_URL",
        "OTM_INFRA_CLIENT_ID",
        "OTM_HOSTING_COMPARTMENT_OCID",
    ):
        assert final["env"][field] == "${{ secrets." + field + " }}"
    assert all("${{" not in step.get("run", "") for step in job["steps"])


# Apply sessions receive two hours; shorter plan tokens cannot be reused for a longer execution.
@pytest.mark.parametrize(
    "minutes,expires,accepted",
    [
        (120, 7200, True),
        (120, 3600, False),
        (60, 7200, False),
        (True, 3600, False),
        (180, 10800, False),
    ],
)
def test_federation_bounded_apply_lifetime(tmp_path, monkeypatch, minutes, expires, accepted):
    values = environment_values()
    target = json.loads(values["OTM_INFRASTRUCTURE_INPUTS_JSON"])["target"]
    request = Mock(
        side_effect=[{"value": "synthetic-jwt"}, {"token": rpst(exp=int(time.time()) + expires)}]
    )
    monkeypatch.setattr(module, "request_json", request)
    monkeypatch.setattr(module, "signing_pair", lambda: (b"synthetic-private", b"synthetic-public"))
    if not accepted:
        with pytest.raises(ValueError):
            module.federate(tmp_path, target, "staging", values, lifetime_minutes=minutes)
        assert not list(tmp_path.iterdir())
    else:
        module.federate(tmp_path, target, "staging", values, lifetime_minutes=minutes)
        payload = module.urllib.parse.parse_qs(request.call_args.args[2].decode())
        assert payload["rpst_exp"] == ["120"]


# Both custody dispatch modes use the same protected environment with independent apply enablement.
def test_development_workflow_contract():
    workflow = yaml.safe_load((module.ROOT / ".github/workflows/infra-development.yml").read_text())
    inputs = workflow[True]["workflow_dispatch"]["inputs"]
    assert set(workflow[True]) == {"workflow_dispatch"}
    assert set(inputs) == {"operation", "plan_run_id", "reviewed_plan_sha256"}
    assert inputs["operation"]["default"] == "plan"
    job = workflow["jobs"]["infrastructure"]
    assert job["if"] == "github.ref == 'refs/heads/master'"
    assert job["environment"] == "development"
    assert job["steps"][-1]["env"]["OTM_INFRASTRUCTURE_APPLY_ENABLED"] == (
        "${{ vars.OTM_INFRASTRUCTURE_APPLY_ENABLED || 'false' }}"
    )
    assert workflow["concurrency"] == {
        "group": "otm-environment-development",
        "cancel-in-progress": False,
    }
    assert (
        job["steps"][-1]["run"].count("--environment development --component infrastructure") == 2
    )
    assert "upload-artifact" not in str(workflow)
    assert "OCI_PROFILE" not in str(workflow)


# Refuse arbitrary nested inputs before storing the protected SSO metadata in a plan.
@pytest.mark.parametrize("fault", ["missing", "extra", "ocid"])
def test_development_sso_reference_guard(fault):
    values = environment_values("development")
    inputs = json.loads(values["OTM_INFRASTRUCTURE_INPUTS_JSON"])
    if fault == "missing":
        del inputs["atlas_sso"]
    elif fault == "extra":
        inputs["atlas_sso"]["unexpected"] = "synthetic"
    else:
        inputs["atlas_sso"]["corporate_idp_id"] = "ocid1.group.oc1..synthetic"
    values["OTM_INFRASTRUCTURE_INPUTS_JSON"] = json.dumps(inputs)
    with pytest.raises(ValueError, match="ATLAS_SSO_REFERENCES_REQUIRED"):
        module.context("development", "infrastructure", values)


# Only the existing native group may enter development state through an approved no-op import.
@pytest.mark.parametrize(
    "fault", [None, "unknown", "address", "id", "change", "duplicate", "scope"]
)
def test_group_import_summary(fault):
    group_id = "ocid1.group.oc1..synthetic"
    item = {
        "type": "oci_identity_group",
        "mode": "managed",
        "address": "module.atlas_sso.oci_identity_group.users",
        "change": {"actions": ["no-op"], "importing": {"id": group_id}},
    }
    plan = {"resource_changes": [item]}
    if fault == "unknown":
        item["change"]["importing"] = {"unknown": True}
    elif fault == "address":
        item["address"] = "module.atlas_sso.oci_identity_group.other"
    elif fault == "id":
        item["change"]["importing"]["id"] += "other"
    elif fault == "change":
        item["change"]["actions"] = ["update"]
    elif fault == "duplicate":
        plan["resource_changes"].append(item)
    if fault:
        with pytest.raises(ValueError, match="UNEXPECTED_TERRAFORM_IMPORT"):
            module.change_counts(plan, adopt_group_ocid=None if fault == "scope" else group_id)
    else:
        assert module.change_counts(plan, adopt_group_ocid=group_id) == {
            "import": 1,
            "create": 0,
            "delete": 0,
            "update": 0,
            "replace": 0,
        }


# Both hosted roots generate the DB credential; production still validates its application inputs.
@pytest.mark.parametrize(
    ("environment", "fault"),
    [
        ("staging", "credential"),
        ("staging", "vault"),
        ("production", "credential"),
        ("production", "url"),
        ("production", "adoption"),
        ("production", "app_group"),
        ("production", "vault"),
    ],
)
def test_fresh_hosted_inputs_guard(environment, fault):
    values = environment_values(environment)
    inputs = json.loads(values["OTM_INFRASTRUCTURE_INPUTS_JSON"])
    if fault == "credential":
        inputs["database_administrator"]["password"] = "synthetic"
    elif fault == "url":
        inputs["atlas_sso"]["callback_url"] += "?next=other"
    elif fault == "adoption":
        inputs["atlas_sso"]["adopt_group_ocid"] = "ocid1.group.oc1..synthetic"
    elif fault == "app_group":
        inputs["atlas_sso"]["assignment_group_id"] = "a" * 32
    elif fault == "vault":
        inputs["application_vault_ocid"] = "ocid1.vault.oc1.iad.synthetic"
    values["OTM_INFRASTRUCTURE_INPUTS_JSON"] = json.dumps(inputs)
    with pytest.raises(ValueError):
        module.context(environment, "infrastructure", values)


# The existing group is a migration input only, and it must be a single native group OCID.
@pytest.mark.parametrize(
    "value,valid",
    [
        ("ocid1.group.oc1..synthetic", True),
        ("ocid1.user.oc1..synthetic", False),
        (None, False),
    ],
)
def test_protected_development_group_adoption(value, valid):
    values = environment_values("development")
    inputs = json.loads(values["OTM_INFRASTRUCTURE_INPUTS_JSON"])
    inputs["atlas_sso"]["adopt_group_ocid"] = value
    values["OTM_INFRASTRUCTURE_INPUTS_JSON"] = json.dumps(inputs)
    if valid:
        assert module.context("development", "infrastructure", values) == inputs
    else:
        with pytest.raises(ValueError, match="ATLAS_SSO_REFERENCES_REQUIRED"):
            module.context("development", "infrastructure", values)


# Verify that OCI comparisons emit only bounded results and cannot read member details or write.
def test_group_read_checks(monkeypatch):
    iam, scim = Mock(), Mock()
    monkeypatch.setattr(module.oci.identity, "IdentityClient", Mock(return_value=iam))
    monkeypatch.setattr(
        module.oci.identity_domains, "IdentityDomainsClient", Mock(return_value=scim)
    )
    monkeypatch.setattr(module.oci.auth.signers, "EphemeralResourcePrincipalSigner", Mock())
    group = "ocid1.group.oc1..synthetic"
    name = "otm-development-users"
    credentials = {
        "OCI_RESOURCE_PRINCIPAL_RPST": "token",
        "OCI_RESOURCE_PRINCIPAL_PRIVATE_PEM": "key",
    }
    target = {"region": "us-ashburn-1", "tenancy_ocid": TENANCY}
    domain = "https://idcs-synthetic.identity.oraclecloud.com"
    iam.get_group.side_effect = module.oci.exceptions.ServiceError(
        404, "NotFound", {}, "private error"
    )
    iam.list_groups.return_value.has_next_page = False
    iam.list_groups.return_value.data = [SimpleNamespace(id=group, name=name)]
    scim.list_groups.return_value.data = SimpleNamespace(
        total_results=1, resources=[SimpleNamespace(ocid=group, display_name=name)]
    )
    assert module.group_read_checks(credentials, target, domain, group) == {
        "native_get_group": 404,
        "native_list_groups": "matched",
        "domain_list_groups": "matched",
    }
    iam.list_groups.assert_called_once_with(TENANCY, name=name, limit=2)
    scim.list_groups.assert_called_once_with(
        filter=f'ocid eq "{group}"', attributes="id,ocid,displayName", count=2
    )
    iam.list_groups.side_effect = TimeoutError("private endpoint")
    scim.list_groups.return_value.data.resources = []
    checks = module.group_read_checks(credentials, target, domain, group)
    assert checks["native_list_groups"] == "error" and checks["domain_list_groups"] == "mismatch"


# Both planning and applying emit only recognized metadata from concurrent provider errors.
@pytest.mark.parametrize("command", ["plan", "apply"])
def test_sanitized_plan_failure(tmp_path, monkeypatch, capsys, command):
    address = "module.atlas_sso.oci_identity_domains_grant.atlas_assignment"
    diagnostics = [
        (address, "403-Forbidden, private value", "Operation Name: GetGrant "),
        (
            "module.network.oci_core_nat_gateway.private",
            "400-InvalidParameter, private provider detail",
            "Operation Name: CreateNatGateway",
        ),
        ("unpublished-address", "Http Status Code: 404. private", "Operation Name: Unpublished"),
        (
            "module.oke.data.oci_containerengine_node_pool_option.supported",
            "403-Forbidden, private value",
            "Operation Name: GetNodePoolOptions",
        ),
        (
            'module.oke.data.oci_core_image.node["private-image-id"]',
            "404-NotFound, private value",
            "Operation Name: GetImage",
        ),
        ("unpublished-address", "Invalid value for input variable", "Private Terraform expression"),
    ]
    events = [
        json.dumps(
            {
                "type": "diagnostic",
                "diagnostic": {
                    "severity": "error",
                    "summary": summary,
                    "detail": detail,
                    "address": addr,
                    "range": {
                        "filename": "../../../modules/postgresql/main.tf"
                        if summary == "Invalid value for input variable"
                        else "/private/path.tf",
                        "start": {"line": 15},
                    },
                },
            }
        ).encode()
        for addr, summary, detail in diagnostics
    ]
    output = b"\n".join([b"private-invalid-json", b"null", b'{"type":"diagnostic"}', *events])
    monkeypatch.setattr(
        module.subprocess,
        "run",
        Mock(return_value=SimpleNamespace(stdout=output, stderr=b"private-stderr", returncode=1)),
    )
    with pytest.raises(ValueError, match="TERRAFORM_PLAN_COMMAND_FAILED"):
        module.terraform("terraform", [command, "-json"], tmp_path, {}, time.monotonic() + 5)
    assert json.loads(capsys.readouterr().out) == {
        f"terraform_{command}_errors": [
            {"resource": address, "operation": "GetGrant", "http_status": 403},
            {
                "resource": "module.network.oci_core_nat_gateway.private",
                "operation": "CreateNatGateway",
                "http_status": 400,
            },
            {
                "resource": "module.oke.data.oci_containerengine_node_pool_option.supported",
                "operation": "GetNodePoolOptions",
                "http_status": 403,
            },
            {
                "resource": "module.oke.data.oci_core_image.node",
                "operation": "GetImage",
                "http_status": 404,
            },
            {
                "resource": "unknown",
                "operation": "unknown",
                "http_status": None,
                "kind": "invalid_input",
                "source": "modules/postgresql/main.tf",
                "line": 15,
            },
            {"resource": "unknown", "operation": "unknown", "http_status": 404},
        ]
    }
    assert not list(tmp_path.iterdir())


# Only a protected development boolean can enable the existing federated-user permission.
@pytest.mark.parametrize("value", [True, False, None, "true", 1])
def test_application_create_permission_input(value):
    values = environment_values("development")
    inputs = json.loads(values["OTM_INFRASTRUCTURE_INPUTS_JSON"])
    inputs["application_create_federated_users"] = value
    values["OTM_INFRASTRUCTURE_INPUTS_JSON"] = json.dumps(inputs)
    if type(value) is bool:
        assert (
            module.context("development", "infrastructure", values)[
                "application_create_federated_users"
            ]
            is value
        )
    else:
        with pytest.raises(ValueError, match="INFRASTRUCTURE_INPUT_FIELDS_REJECTED"):
            module.context("development", "infrastructure", values)


# Each environment requires an explicit JSON boolean before accepting onboarding IAM opt-in.
@pytest.mark.parametrize("environment", ["development", "staging", "production"])
@pytest.mark.parametrize("value", [True, False, None, "true", 1])
def test_application_onboarding_permission_input(environment, value):
    values = environment_values(environment)
    inputs = json.loads(values["OTM_INFRASTRUCTURE_INPUTS_JSON"])
    inputs["application_tenancy_onboarding"] = value
    values["OTM_INFRASTRUCTURE_INPUTS_JSON"] = json.dumps(inputs)
    if type(value) is bool:
        assert (
            module.context(environment, "infrastructure", values)["application_tenancy_onboarding"]
            is value
        )
    else:
        with pytest.raises(ValueError, match="INFRASTRUCTURE_INPUT_FIELDS_REJECTED"):
            module.context(environment, "infrastructure", values)


# The saved staging JSON migrates once without permitting conflicting switches or type coercion.
@pytest.mark.parametrize(
    "old,conflict", [(True, False), (False, False), ("true", False), (True, True)]
)
def test_saved_gateway_switch(old, conflict):
    values = environment_values()
    inputs = json.loads(values["OTM_INFRASTRUCTURE_INPUTS_JSON"])
    inputs["caddy_ingress_enabled"] = old
    if conflict:
        inputs["gateway_enabled"] = False
    values["OTM_INFRASTRUCTURE_INPUTS_JSON"] = json.dumps(inputs)
    if conflict or type(old) is not bool:
        with pytest.raises(ValueError, match="INFRASTRUCTURE_INPUT_FIELDS_REJECTED"):
            module.context("staging", "infrastructure", values)
    else:
        normalized = module.context("staging", "infrastructure", values)
        assert normalized["gateway_enabled"] is old and "caddy_ingress_enabled" not in normalized


# No legacy login dependency remains during a fresh production gateway deployment.
def test_fresh_production_gateway_inputs(tmp_path, monkeypatch):
    values = environment_values("production")
    raw = json.loads(values["OTM_INFRASTRUCTURE_INPUTS_JSON"])
    del raw["atlas_sso"]
    values["OTM_INFRASTRUCTURE_INPUTS_JSON"] = json.dumps(raw)
    inputs = module.context("production", "infrastructure", values)
    reader = Mock(return_value={"OTM_ALLOWED_CIDRS": "192.0.2.4/32"})
    monkeypatch.setattr(module, "hosted_variables", reader)
    module.render_inputs(tmp_path, inputs, values)
    reader.assert_called_once_with(values, "production", False)
    assert {"atlas_sso", "identity_domain_url"}.isdisjoint(
        json.loads((tmp_path / "inputs.tfvars.json").read_bytes())
    )


# A legacy production binding must be handed over deliberately before protected rollout.
@pytest.mark.parametrize(
    "address",
    [
        "module.atlas_sso.oci_identity_group.users",
        "oci_identity_group.database_provisioners",
        "module.secrets.oci_identity_policy.database_reader[0]",
    ],
)
def test_production_operator_handoff(address):
    with pytest.raises(ValueError, match="PRODUCTION_OPERATOR_HANDOFF_REQUIRED"):
        module.validate_staging_infrastructure_scope(
            {
                "resource_changes": [
                    {"mode": "managed", "address": address, "change": {"actions": ["forget"]}}
                ]
            },
            "production",
        )
