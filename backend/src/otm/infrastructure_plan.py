"""Prepare private, non-applying Terraform plans using explicit GitHub-to-OCI federation."""

import argparse
import base64
import hashlib
import io
import json
import os
import re
import shutil
import ssl
import subprocess  # nosec B404
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import certifi
import oci

from otm.hosting_release import render_hosting_input
from otm.network_release import render_network_inputs
from otm.platform_version_release import render_platform_versions
from otm.worker_bootstrap_release import render_worker_inputs

ROOT = Path(__file__).resolve().parents[3]
# Standard exchange protocol identifiers are metadata, never token or credential values.
RPST_TYPE_URN = "urn:oci:token-type:oci-rpst"
JWT_TYPE = "jwt"
ENVIRONMENTS = ("development", "staging", "production")
COMPONENT = "infrastructure"
BASE_FIELDS = {"target", "atlas_sso"}
HOSTED_FIELDS = BASE_FIELDS | {
    "vcn_cidr",
    "oke",
    "database_administrator",
    "database",
    "qualified_node_image",
    "smtp_egress",
    "gateway_enabled",
    "database_bastion_enabled",
}
GROUP_OCID = re.compile(r"ocid1[.]group[.]oc1[.][a-z0-9-]*[.][a-z0-9]{1,220}")


# Only code-defined stage names and normalized HTTP statuses may cross the log boundary.
class PlanStageError(ValueError):
    # Preserve the failure location without embedding the provider message or request details.
    def __init__(self, stage, error):
        super().__init__(stage)
        self.stage = stage
        status = None
        if isinstance(error, urllib.error.HTTPError):
            status = error.code
        elif isinstance(error, oci.exceptions.ServiceError):
            status = error.status
        self.http_status = status if type(status) is int and 400 <= status <= 599 else None


# Keep the innermost stage when a failure passes through shared plan setup.
@contextmanager
def plan_stage(stage):
    try:
        yield
    except PlanStageError:
        raise
    except Exception as error:
        raise PlanStageError(stage, error) from error


# OAuth and GitHub bearer credentials may never be forwarded to a redirected endpoint.
class NoRedirect(urllib.request.HTTPRedirectHandler):
    # Reject all redirects, including same-host changes; only the configured endpoint is valid.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# Duplicate keys cannot conceal a second target or alter the meaning of an approved input.
def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("DUPLICATE_INPUT")
        result[key] = value
    return result


# Read bounded JSON only; no response or configuration text is included in public errors.
def decode_json(content, limit=131072):
    if not isinstance(content, (str, bytes)) or not 0 < len(content) <= limit:
        raise ValueError("BOUNDED_JSON_REQUIRED")
    return json.loads(content, object_pairs_hook=unique_object)


# Write new owner-only regular files; no output path can silently replace another candidate.
def private_write(path, content):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(content)


# Canonical bytes bind the exact private inputs without publishing their values.
def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


# Require the fixed workflow and environment. Only the read-only staging exchange check can
# run before an operator enables infrastructure planning.
def context(environment, component, values, *, verify_exchange=False):
    if (
        environment not in ENVIRONMENTS
        or component != COMPONENT
        or (verify_exchange and environment != "staging")
    ):
        raise ValueError("FIXED_INFRASTRUCTURE_TARGET_REQUIRED")
    repository = values.get("GITHUB_REPOSITORY", "")
    source = values.get("GITHUB_SHA", "")
    if not verify_exchange and values.get("OTM_INFRASTRUCTURE_ENABLED") != "true":
        raise ValueError("INFRASTRUCTURE_DISABLED")
    if (
        values.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
        or values.get("GITHUB_REF") != "refs/heads/master"
        or re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) is None
        or values.get("GITHUB_WORKFLOW_REF")
        != f"{repository}/.github/workflows/infra-{environment}.yml@refs/heads/master"
        or re.fullmatch(r"[0-9a-f]{40}", source) is None
        or re.fullmatch(r"[1-9][0-9]{0,19}", values.get("GITHUB_RUN_ID", "")) is None
        or re.fullmatch(r"[1-9][0-9]{0,5}", values.get("GITHUB_RUN_ATTEMPT", "")) is None
    ):
        raise ValueError("PROTECTED_INFRASTRUCTURE_CONTEXT_REQUIRED")
    inputs = decode_json(values.get("OTM_INFRASTRUCTURE_INPUTS_JSON"))
    # Translate the existing staging switch before strict field validation.
    if environment == "staging" and isinstance(inputs, dict) and "caddy_ingress_enabled" in inputs:
        if "gateway_enabled" in inputs or type(inputs["caddy_ingress_enabled"]) is not bool:
            raise ValueError("INFRASTRUCTURE_INPUT_FIELDS_REJECTED")
        inputs["gateway_enabled"] = inputs.pop("caddy_ingress_enabled")
    fields = (
        BASE_FIELDS | {"application_create_federated_users", "application_tenancy_onboarding"}
        if environment == "development"
        else HOSTED_FIELDS | {"application_tenancy_onboarding"}
    )
    if environment == "staging":
        fields |= {"sso_identity_domain_url"}
    if not isinstance(inputs, dict) or not inputs or inputs.keys() - fields:
        raise ValueError("INFRASTRUCTURE_INPUT_FIELDS_REJECTED")
    if (
        "application_create_federated_users" in inputs
        and type(inputs["application_create_federated_users"]) is not bool
    ):
        raise ValueError("INFRASTRUCTURE_INPUT_FIELDS_REJECTED")
    if (
        "application_tenancy_onboarding" in inputs
        and type(inputs["application_tenancy_onboarding"]) is not bool
    ):
        raise ValueError("INFRASTRUCTURE_INPUT_FIELDS_REJECTED")
    if "gateway_enabled" in inputs and type(inputs["gateway_enabled"]) is not bool:
        raise ValueError("INFRASTRUCTURE_INPUT_FIELDS_REJECTED")
    target = inputs.get("target")
    if (
        not isinstance(target, dict)
        or target.keys() != {"environment", "tenancy_ocid", "object_storage_namespace", "region"}
        or target["environment"] != environment
        or target["region"] != "us-ashburn-1"
        or not isinstance(target["tenancy_ocid"], str)
        or re.fullmatch(r"ocid1[.]tenancy[.]oc1[.][.][a-z0-9]{1,200}", target["tenancy_ocid"])
        is None
        or not isinstance(target["object_storage_namespace"], str)
        or re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,254}", target["object_storage_namespace"]) is None
    ):
        raise ValueError("INFRASTRUCTURE_TARGET_REJECTED")
    if environment != "development":
        admin = inputs.get("database_administrator")
        if not isinstance(admin, dict) or admin.keys() != {"username"}:
            raise ValueError("HOSTED_DATABASE_ADMINISTRATOR_REQUIRED")
    if environment == "staging":
        # Existing sealed inputs may still carry app settings. Exclude them from the staging
        # Terraform inputs so infrastructure planning needs only the workflow exchange identity.
        inputs.pop("sso_identity_domain_url", None)
        inputs.pop("atlas_sso", None)
        return inputs
    # New production inputs omit SSO. Validate legacy metadata before discarding it.
    if environment == "production" and "atlas_sso" not in inputs:
        return inputs
    refs = inputs.get("atlas_sso")
    if (
        not isinstance(refs, dict)
        or not isinstance(refs.get("corporate_idp_id"), str)
        or not re.fullmatch(r"[a-f0-9]{32}", refs["corporate_idp_id"])
    ):
        raise ValueError("ATLAS_SSO_REFERENCES_REQUIRED")
    if environment == "development":
        if refs.keys() - {"corporate_idp_id", "adopt_group_ocid"} or (
            "adopt_group_ocid" in refs
            and (
                not isinstance(refs["adopt_group_ocid"], str)
                or not GROUP_OCID.fullmatch(refs["adopt_group_ocid"])
            )
        ):
            raise ValueError("ATLAS_SSO_REFERENCES_REQUIRED")
    else:
        if (
            refs.keys() != {"corporate_idp_id", "callback_url"}
            or not isinstance(refs["callback_url"], str)
            or not re.fullmatch(
                r"https://(?:[a-zA-Z0-9-]+[.])+[a-zA-Z0-9-]+/api/auth/sso/callback",
                refs["callback_url"],
            )
        ):
            raise ValueError("ATLAS_SSO_REFERENCES_REQUIRED")
    return inputs


# Fixed-host, verified-TLS requests are bounded and never redirect credentials or log response
# bodies.
def request_json(url, headers, body=None):
    context = ssl.create_default_context(cafile=certifi.where())
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=context), NoRedirect())
    request = urllib.request.Request(url, headers=headers, data=body)
    with opener.open(request, timeout=25) as response:
        return decode_json(response.read(131073))


# Generate a fresh RSA key pair with a PEM private key and base64 DER for OCI token exchange.
def signing_pair():
    executable = shutil.which("openssl")
    if not executable or not os.path.isabs(executable):
        raise ValueError("OPENSSL_REQUIRED")
    private = subprocess.run(  # nosec B603
        [executable, "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048"],
        check=True,
        capture_output=True,
        timeout=20,
        shell=False,
        env={"OPENSSL_CONF": os.devnull},
    ).stdout
    public = subprocess.run(  # nosec B603
        [executable, "pkey", "-pubout", "-outform", "DER"],
        input=private,
        check=True,
        capture_output=True,
        timeout=20,
        shell=False,
        env={"OPENSSL_CONF": os.devnull},
    ).stdout
    # SubjectPublicKeyInfo DER from OpenSSL begins with an ASN.1 sequence tag.
    if not private.startswith(b"-----BEGIN PRIVATE KEY-----") or not public.startswith(b"\x30"):
        raise ValueError("SIGNING_KEY_REQUIRED")
    return private, base64.b64encode(public)


# OCI validates the signed GitHub claims; local checks do not substitute for the configured
# trust/IAM.
def federate(directory, target, environment, values, *, lifetime_minutes=60):
    if type(lifetime_minutes) is not int or lifetime_minutes not in (60, 120):
        raise ValueError("BOUNDED_FEDERATION_LIFETIME_REQUIRED")
    domain = values.get("OTM_INFRA_IDENTITY_DOMAIN_URL", "")
    endpoint = urllib.parse.urlsplit(values.get("ACTIONS_ID_TOKEN_REQUEST_URL", ""))
    client_id, client_secret = (
        values.get("OTM_INFRA_CLIENT_ID"),
        values.get("OTM_INFRA_CLIENT_SECRET"),
    )
    bearer = values.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    if (
        re.fullmatch(r"https://[a-z0-9-]+[.]identity[.]oraclecloud[.]com", domain) is None
        or endpoint.scheme != "https"
        or not endpoint.hostname
        or not endpoint.hostname.endswith(".actions.githubusercontent.com")
        or endpoint.username
        or endpoint.password
        or endpoint.port
        or endpoint.fragment
        or not all(
            isinstance(value, str)
            and 0 < len(value) <= 8192
            and "\n" not in value
            and "\r" not in value
            for value in (client_id, client_secret, bearer)
        )
    ):
        raise ValueError("FEDERATION_CONFIGURATION_REQUIRED")
    audience = "otm-infrastructure-" + environment
    query = urllib.parse.parse_qsl(endpoint.query, keep_blank_values=True)
    if any(key == "audience" for key, _ in query):
        raise ValueError("OIDC_AUDIENCE_ALREADY_SET")
    jwt_url = urllib.parse.urlunsplit(
        endpoint._replace(query=urllib.parse.urlencode(query + [("audience", audience)]))
    )
    with plan_stage("github_oidc"):
        issued = request_json(jwt_url, {"Authorization": "Bearer " + bearer})
        token = issued.get("value") if isinstance(issued, dict) else None
        if not isinstance(token, str) or not 0 < len(token) <= 65536:
            raise ValueError("GITHUB_ID_TOKEN_REQUIRED")
    private, public = signing_pair()
    basic = base64.b64encode((client_id + ":" + client_secret).encode()).decode()
    body = urllib.parse.urlencode(
        {
            "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
            "requested_token_type": RPST_TYPE_URN,
            "subject_token_type": JWT_TYPE,
            "subject_token": token,
            "public_key": public.decode("ascii"),
            "res_type": "githubactions",
            "rpst_exp": str(lifetime_minutes),
        }
    ).encode()
    with plan_stage("oci_token_exchange"):
        exchanged = request_json(
            domain + "/oauth2/v1/token",
            {
                "Authorization": "Basic " + basic,
                "Content-Type": "application/x-www-form-urlencoded",
            },
            body,
        )
    with plan_stage("oci_session_validation"):
        rpst = exchanged.get("token") if isinstance(exchanged, dict) else None
        if not isinstance(rpst, str) or len(rpst) > 65536 or len(rpst.split(".")) != 3:
            raise ValueError("OCI_SESSION_TOKEN_REQUIRED")
        claims = decode_json(
            base64.urlsafe_b64decode(rpst.split(".")[1] + "=" * (-len(rpst.split(".")[1]) % 4))
        )
        # The response came from verified OCI TLS; inspecting its claims only fences target/lifetime
        # errors.
        if (
            not isinstance(claims, dict)
            or claims.get("res_tenant") != target["tenancy_ocid"]
            or type(claims.get("exp")) is not int
            or not time.time() + (lifetime_minutes - 25) * 60
            < claims["exp"]
            <= time.time() + (lifetime_minutes + 10) * 60
        ):
            raise ValueError("OCI_SESSION_TARGET_OR_LIFETIME_REJECTED")
    private_write(directory / "private.pem", private)
    private_write(directory / "rpst", rpst.encode())
    return {
        "OCI_RESOURCE_PRINCIPAL_VERSION": "2.2",
        "OCI_RESOURCE_PRINCIPAL_RPST": str(directory / "rpst"),
        "OCI_RESOURCE_PRINCIPAL_PRIVATE_PEM": str(directory / "private.pem"),
        "OCI_RESOURCE_PRINCIPAL_REGION": target["region"],
    }


# Fetch operator-visible values from a fixed GitHub API endpoint without expanding them in a step.
# Missing cloud-init or a staging image pin is allowed; other failed reads stop the plan.
def hosted_variables(values, environment, legacy_callback=False):
    token = values.get("OTM_HOSTED_INPUT_READER_TOKEN", "")
    if not token or len(token) > 8192 or any(char.isspace() for char in token):
        raise ValueError("HOSTED_INPUT_READER_REQUIRED")
    prefix = f"https://api.github.com/repos/{values['GITHUB_REPOSITORY']}/environments/{environment}/variables/"
    headers = {
        "Authorization": "Bearer " + token,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    inputs = {}
    optional = ("OTM_WORKER_CLOUD_INIT",)
    if environment == "staging":
        optional += ("OTM_STAGING_QUALIFIED_NODE_IMAGE",)
    required = ("OTM_ALLOWED_CIDRS",)
    if legacy_callback:
        required += ("OTM_PUBLIC_HOSTNAME",)
    for name in (*required, *optional):
        try:
            result = request_json(prefix + name, headers)
        except urllib.error.HTTPError as error:
            if name in optional and error.code == 404:
                continue
            raise
        if (
            not isinstance(result, dict)
            or result.get("name") != name
            or not isinstance(value := result.get("value"), str)
            or not value
        ):
            raise ValueError("HOSTED_INPUT_INVALID")
        inputs[name] = value
    return inputs


# Reuse existing private renderers; caller JSON cannot override auth, versions, compartment or
# cloud-init.
def render_inputs(directory, inputs, values):
    environment = inputs["target"]["environment"]
    candidate = {**inputs, "oci_auth": "ResourcePrincipal"}
    if environment != "development":
        hosted = hosted_variables(values, environment, "atlas_sso" in inputs)
        operator_pin = hosted.get("OTM_STAGING_QUALIFIED_NODE_IMAGE")
        if environment == "staging" and operator_pin is not None:
            pin = decode_json(operator_pin.encode(), limit=1024)
            if not isinstance(pin, dict) or set(pin) != {
                "image_ocid",
                "image_name",
                "kubernetes_version",
            }:
                raise ValueError("OPERATOR_IMAGE_PIN_INVALID")
            if any(not isinstance(value, str) or not value for value in pin.values()):
                raise ValueError("OPERATOR_IMAGE_PIN_INVALID")
            candidate["operator_qualified_node_image"] = pin
        hostname = hosted.get("OTM_PUBLIC_HOSTNAME")
        if (
            environment == "production"
            and "atlas_sso" in inputs
            and (inputs["atlas_sso"]["callback_url"] != f"https://{hostname}/api/auth/sso/callback")
        ):
            raise ValueError("HOSTED_CALLBACK_HOST_MISMATCH")
    if environment != "development":
        candidate.pop("atlas_sso", None)
    else:
        candidate["identity_domain_url"] = values["OTM_INFRA_IDENTITY_DOMAIN_URL"]
    private_write(directory / "inputs.tfvars.json", canonical(candidate))
    render_hosting_input(
        directory / "hosting.tfvars.json", values.get("OTM_HOSTING_COMPARTMENT_OCID")
    )
    if environment != "development":
        render_network_inputs(directory / "network.tfvars.json", hosted["OTM_ALLOWED_CIDRS"])
        render_platform_versions(
            directory / "versions.tfvars.json",
            values.get("OTM_OKE_KUBERNETES_VERSION"),
            values.get("OTM_POSTGRESQL_VERSION"),
        )
        if "OTM_WORKER_CLOUD_INIT" in hosted:
            render_worker_inputs(directory / "worker.tfvars.json", hosted["OTM_WORKER_CLOUD_INIT"])
    files = sorted(directory.glob("*.tfvars.json"))
    context_hashes = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in files}
    if environment != "development":
        context_hashes[f"{environment}-exchange-origin"] = hashlib.sha256(
            values["OTM_INFRA_IDENTITY_DOMAIN_URL"].encode()
        ).hexdigest()
    if environment == "production" and "atlas_sso" in inputs:
        context_hashes["legacy-login"] = hashlib.sha256(canonical(inputs["atlas_sso"])).hexdigest()
    digest = hashlib.sha256(canonical(context_hashes)).hexdigest()
    return files, digest


# Strip ambient Terraform/OCI overrides and secrets; only the newly minted file-backed signer
# survives.
def terraform_environment(directory, credentials, values):
    result = {
        key: value
        for key, value in values.items()
        if not key.startswith(("OCI_", "TF_", "OTM_", "GH_", "GITHUB_", "ACTIONS_"))
    }
    private_write(directory / "terraform.rc", b"")
    result.update(credentials)
    result.update(
        {
            "TF_DATA_DIR": str(directory / "terraform-data"),
            "TF_CLI_CONFIG_FILE": str(directory / "terraform.rc"),
            "TF_IN_AUTOMATION": "1",
            "TF_INPUT": "0",
            "TF_WORKSPACE": "default",
        }
    )
    return result


# Only repository-defined addresses and public SDK operation names may enter CI logs.
_PLAN_DIAGNOSTIC_ADDRESSES = {
    "oci_identity_policy.runtime_application",
    "oci_identity_group.database_provisioners",
    "module.network.oci_core_nat_gateway.private",
    "module.network.oci_core_service_gateway.regional",
    "module.secrets.oci_identity_policy.database_reader",
    "module.workload_vault_access.oci_identity_policy.application",
    "data.oci_objectstorage_namespace.target",
    "module.network.data.oci_core_services.regional",
    "module.network.oci_bastion_bastion.database[0]",
    "module.oke.data.oci_containerengine_cluster_option.supported",
    "module.oke.data.oci_containerengine_node_pool_option.supported",
    "module.oke.data.oci_containerengine_node_pool_option.supported[0]",
    "module.oke.data.oci_identity_availability_domains.hosting",
    "module.oke.oci_containerengine_cluster.app",
    "module.oke.oci_containerengine_node_pool.workers",
    "module.postgresql.data.oci_psql_shapes.available",
    "module.postgresql.data.oci_psql_default_configurations.available",
    "module.postgresql.oci_psql_db_system.app",
    "data.oci_identity_domains_groups.local_application",
    "oci_kms_key.application_software",
    "oci_kms_vault.application",
    "module.atlas_sso.oci_identity_group.users",
    "module.atlas_sso.data.oci_identity_domains_groups.atlas_users",
    "module.atlas_sso.oci_identity_domains_app.atlas_sso",
    "module.atlas_sso.oci_identity_domains_grant.atlas_assignment",
    *(
        f'module.atlas_sso.module.atlas_policies.oci_identity_domains_{kind}.atlas["{key}"]'
        for kind in ("condition", "rule")
        for key in ("discover", "allow", "deny")
    ),
    *(
        f"module.atlas_sso.module.atlas_policies.oci_identity_domains_policy.{name}"
        for name in ("idp", "signon")
    ),
}
# Image data sources are keyed by OCI IDs. Report their static address and discard the key.
_PLAN_DIAGNOSTIC_IMAGE_ADDRESSES = {
    "module.oke.data.oci_core_image.node",
    "module.oke.data.oci_core_image_shapes.node",
}
_PLAN_DIAGNOSTIC_OPERATIONS = {
    "CreateNatGateway",
    "CreateServiceGateway",
    "CreateGroup",
    "CreatePolicy",
    "CreateCluster",
    "CreateNodePool",
    "CreateDbSystem",
    "CreateBastion",
    "GetGroup",
    "GetNamespace",
    "GetClusterOptions",
    "GetNodePoolOptions",
    "GetImage",
    "ListImageShapeCompatibilityEntries",
    "ListAvailabilityDomains",
    "ListServices",
    "ListShapes",
    "ListDefaultConfigurations",
    "ListGroups",
    "GetApp",
    "GetGrant",
    "GetRule",
    "GetPolicy",
    "GetCondition",
    "GetVault",
    "GetKey",
    "ListKeyVersions",
    "GetKeyVersion",
}

_PLAN_DIAGNOSTIC_KINDS = {
    "Invalid value for input variable": "invalid_input",
    "Invalid value for variable": "invalid_input",
    "No value for required variable": "missing_input",
    "Reference to undeclared input variable": "undeclared_input",
    "Resource precondition failed": "precondition",
    "Resource postcondition failed": "postcondition",
    "Invalid function argument": "invalid_function_argument",
    "Invalid combination of arguments": "invalid_arguments",
    "Unsupported argument": "unsupported_argument",
    "Invalid for_each argument": "invalid_for_each",
    "Invalid count argument": "invalid_count",
    "Error acquiring the state lock": "state_lock",
    "Invalid index": "invalid_index",
}

# Only reviewed relative Terraform paths can appear in public diagnostics.
_PLAN_DIAGNOSTIC_FILES = {
    "atlas-sso.tf": "atlas-sso.tf",
    "main.tf": "main.tf",
    "security.tf": "security.tf",
    "variables.tf": "variables.tf",
    **{
        f"../../../modules/{name}/{filename}": f"modules/{name}/{filename}"
        for name, filenames in {
            "networking": ("main.tf", "database-bastion.tf", "oke-rules.tf"),
            "oke": ("main.tf", "image.tf"),
            "postgresql": ("main.tf",),
        }.items()
        for filename in filenames
    },
}


# Read Terraform JSON UI events individually so parallel resource failures retain their addresses.
# Unknown fields and entire provider messages stay private, even for malformed diagnostics.
def plan_diagnostics(output):
    rows = set()
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict) or event.get("type") != "diagnostic":
            continue
        diag = event.get("diagnostic")
        if not isinstance(diag, dict) or diag.get("severity") != "error":
            continue
        message = "\n".join(
            value for key in ("summary", "detail") if isinstance(value := diag.get(key), str)
        )
        operation = re.search(r"(?m)^Operation Name:[ \t]*(\w+)[ \t]*$", message)
        status = re.search(r"(?m)^([45][0-9]{2})-|Http Status Code: ([45][0-9]{2})[.]", message)
        addr = diag.get("address")
        safe_address = "unknown"
        if isinstance(addr, str):
            image_address = addr.partition("[")[0]
            if image_address in _PLAN_DIAGNOSTIC_IMAGE_ADDRESSES:
                safe_address = image_address
            elif addr in _PLAN_DIAGNOSTIC_ADDRESSES:
                safe_address = addr
        summary = diag.get("summary")
        kind = _PLAN_DIAGNOSTIC_KINDS.get(summary, "") if isinstance(summary, str) else ""
        location = diag.get("range")
        location = location if isinstance(location, dict) else {}
        filename = location.get("filename")
        source = _PLAN_DIAGNOSTIC_FILES.get(filename, "") if isinstance(filename, str) else ""
        start = location.get("start")
        line_number = start.get("line") if isinstance(start, dict) else None
        line_number = (
            line_number if source and type(line_number) is int and 0 < line_number <= 9999 else 0
        )
        rows.add(
            (
                safe_address,
                operation[1]
                if operation and operation[1] in _PLAN_DIAGNOSTIC_OPERATIONS
                else "unknown",
                int(status[1] or status[2]) if status else 0,
                kind,
                source,
                line_number,
            )
        )
    return [
        {
            "resource": addr,
            "operation": op,
            "http_status": code or None,
            **({"kind": kind} if kind else {}),
            **({"source": source, "line": line_number or None} if source else {}),
        }
        for addr, op, code, kind, source, line_number in sorted(rows)
    ]


# Capture raw provider output only in memory. Report only allowlisted diagnostics on failure.
def terraform(command, arguments, root, environment, deadline):
    remaining = int(deadline - time.monotonic())
    if remaining <= 0:
        raise TimeoutError("INFRASTRUCTURE_PLAN_BUDGET_EXHAUSTED")
    result = subprocess.run(  # nosec B603
        [command, *arguments],
        cwd=root,
        env=environment,
        capture_output=True,
        timeout=remaining,
        shell=False,
    )
    if result.returncode:
        if arguments[:2] in (["plan", "-json"], ["apply", "-json"]):
            key = f"terraform_{arguments[0]}_errors"
            print(json.dumps({key: plan_diagnostics(result.stdout)}))
        raise ValueError("TERRAFORM_PLAN_COMMAND_FAILED")
    return result.stdout


# Emit only action counts; all resource names, IDs, attributes and provider diagnostics stay
# private. Count only the scoped group adoption and retired key removal as state-only operations.
def change_counts(plan, *, allow_retired_development_key=False, adopt_group_ocid=None):
    if (
        not isinstance(plan, dict)
        or plan.get("errored") is True
        or not isinstance(plan.get("resource_changes", []), list)
    ):
        raise ValueError("TERRAFORM_PLAN_JSON_REQUIRED")
    result = {"create": 0, "update": 0, "delete": 0, "replace": 0}
    for resource in plan.get("resource_changes", []):
        change = resource["change"]
        actions = change["actions"]
        if change.get("importing") is not None:
            if (
                not isinstance(adopt_group_ocid, str)
                or not GROUP_OCID.fullmatch(adopt_group_ocid)
                or change["importing"] != {"id": adopt_group_ocid}
                or resource.get("address") != "module.atlas_sso.oci_identity_group.users"
                or resource.get("type") != "oci_identity_group"
                or resource.get("mode") != "managed"
                or resource.get("deposed") is not None
                or actions != ["no-op"]
                or "import" in result
            ):
                raise ValueError("UNEXPECTED_TERRAFORM_IMPORT")
            result["import"] = 1
        if (
            actions == ["forget"]
            and allow_retired_development_key
            and "forget" not in result
            and resource.get("address") == "oci_kms_key.application"
            and resource.get("mode") == "managed"
            and resource.get("type") == "oci_kms_key"
            and resource.get("deposed") is None
            and (change.get("before") or {}).get("protection_mode") == "HSM"
            and "after" in change
            and change["after"] is None
        ):
            result["forget"] = 1
        elif actions in (["create", "delete"], ["delete", "create"]):
            result["replace"] += 1
        elif actions in (["create"], ["update"], ["delete"]):
            result[actions[0]] += 1
        elif actions not in (["no-op"], ["read"]):
            raise ValueError("UNKNOWN_TERRAFORM_PLAN_ACTION")
    return result


# Keep deferred application identity work out of both saved staging plans and their consumers.
def validate_staging_infrastructure_scope(plan, environment):
    # A legacy production registration or reader needs a reviewed state handoff.
    if environment == "production" and any(
        item.get("mode") == "managed"
        and any(
            item.get(field, "").startswith(
                (
                    "module.atlas_sso.",
                    "module.atlas_sso[",
                    "oci_identity_group.database_provisioners",
                    "module.secrets.oci_identity_policy.database_reader",
                    "module.workload_vault_access.",
                )
            )
            for field in ("address", "previous_address")
        )
        for item in plan.get("resource_changes", [])
    ):
        raise ValueError("PRODUCTION_OPERATOR_HANDOFF_REQUIRED")
    if environment == "staging" and any(
        item.get("mode") == "managed"
        and (
            item.get("type", "").startswith("oci_identity_domains_")
            or item.get("type") in {"oci_identity_group", "oci_identity_policy"}
            or any(
                item.get(field, "").startswith(("module.atlas_sso.", "module.atlas_sso["))
                for field in ("address", "previous_address")
            )
        )
        for item in plan.get("resource_changes", [])
    ):
        raise ValueError("STAGING_APPLICATION_IDENTITY_OUTSIDE_INFRASTRUCTURE")


# The shared private bucket boundary is used for plan upload and later exact-plan consumption.
def plan_storage(credentials, target, environment, hosting_compartment):
    signer = oci.auth.signers.EphemeralResourcePrincipalSigner(
        session_token=credentials["OCI_RESOURCE_PRINCIPAL_RPST"],
        private_key=credentials["OCI_RESOURCE_PRINCIPAL_PRIVATE_PEM"],
        region=target["region"],
    )
    client = oci.object_storage.ObjectStorageClient(
        {"region": target["region"]},
        signer=signer,
        timeout=(10, 60),
        retry_strategy=oci.retry.NoneRetryStrategy(),
        log_requests=False,
    )
    namespace, bucket = target["object_storage_namespace"], "otm-" + environment + "-tfstate"
    metadata = client.get_bucket(namespace, bucket).data
    if (
        metadata.compartment_id != hosting_compartment
        or metadata.public_access_type != "NoPublicAccess"
        or metadata.versioning != "Enabled"
    ):
        raise ValueError("PRIVATE_ENVIRONMENT_PLAN_BUCKET_REQUIRED")
    # Earlier hosted roots have different state keys. Refuse split ownership until migration.
    if environment in {"staging", "production"}:
        for component in ("security", "platform"):
            legacy_key = f"{component}/{environment}/terraform.tfstate"
            page = client.list_objects(namespace, bucket, prefix=legacy_key, limit=1)
            objects = page.data.objects
            if any(item.name == legacy_key for item in objects):
                raise ValueError("HOSTED_STATE_MIGRATION_REQUIRED")
    return client, namespace, bucket


# Store secret-bearing plans only in the environment's verified private versioned state bucket.
def upload_plan(directory, credentials, target, environment, hosting_compartment, key):
    client, namespace, bucket = plan_storage(credentials, target, environment, hosting_compartment)
    with (directory / "plan.tar").open("rb") as stream:
        client.put_object(
            namespace,
            bucket,
            key,
            stream,
            if_none_match="*",
            content_type="application/x-tar",
            content_length=(directory / "plan.tar").stat().st_size,
        )


# Both plan and apply must use the exact checked-out workflow source and installed toolchain.
def checked_source(values):
    command = shutil.which("terraform")
    if not command or not os.path.isabs(command):
        raise ValueError("TERRAFORM_REQUIRED")
    git = shutil.which("git")
    if not git or not os.path.isabs(git):
        raise ValueError("GIT_REQUIRED")
    if (
        subprocess.check_output(  # nosec B603
            [git, "rev-parse", "HEAD"], cwd=ROOT, text=True, timeout=10, shell=False
        ).strip()
        != values["GITHUB_SHA"]
    ):
        raise ValueError("EXACT_WORKFLOW_SOURCE_REQUIRED")
    return command


# Initialize only this environment's fixed backend with the minted signer and readonly provider
# lock.
def initialize_terraform(
    directory, root, command, inputs, environment, credentials, values, deadline
):
    child_env = terraform_environment(directory, credentials, values)
    backend = {
        "bucket": "otm-" + environment + "-tfstate",
        "namespace": inputs["target"]["object_storage_namespace"],
        "region": inputs["target"]["region"],
        "auth": "ResourcePrincipal",
    }
    private_write(directory / "backend.json", canonical(backend))
    version = decode_json(terraform(command, ["version", "-json"], root, child_env, deadline))
    if version.get("terraform_version") != "1.15.5":
        raise ValueError("EXACT_TERRAFORM_VERSION_REQUIRED")
    terraform(
        command,
        [
            "init",
            "-input=false",
            "-lockfile=readonly",
            "-no-color",
            "-backend-config=" + str(directory / "backend.json"),
        ],
        root,
        child_env,
        deadline,
    )
    terraform(command, ["validate", "-no-color"], root, child_env, deadline)
    return child_env


# Development retains its IAM-authorized object prefix across the component rename.
def plan_object_key(environment, component, run_id, attempt):
    prefix = "custody" if environment == "development" else component
    return f"infrastructure-plans/{environment}/{prefix}/{run_id}/{attempt}/plan.tar"


# Compare the two directory read paths after a failed adoption plan. Only bounded
# statuses leave the runner. Each request targets the configured development group.
def group_read_checks(credentials, target, domain, group):
    options = {
        "signer": oci.auth.signers.EphemeralResourcePrincipalSigner(
            session_token=credentials["OCI_RESOURCE_PRINCIPAL_RPST"],
            private_key=credentials["OCI_RESOURCE_PRINCIPAL_PRIVATE_PEM"],
            region=target["region"],
        ),
        "timeout": (3, 8),
        "retry_strategy": oci.retry.NoneRetryStrategy(),
        "log_requests": False,
    }
    config = {"region": target["region"]}
    name = "otm-development-users"
    iam = oci.identity.IdentityClient(config, **options)
    scim = oci.identity_domains.IdentityDomainsClient(config, service_endpoint=domain, **options)

    # Report only whether a read matched the protected input or OCI denied the request.
    def check(read):
        try:
            return "matched" if read() else "mismatch"
        except oci.exceptions.ServiceError as error:
            return (
                error.status
                if type(error.status) is int and 400 <= error.status <= 599
                else "error"
            )
        except Exception:
            return "error"

    # Confirm the immutable adoption binding on the point read.
    def native_get():
        row = iam.get_group(group).data
        return row.id == group and row.name == name

    # A collection read has different IAM target context from a get by immutable OCID.
    def native_list():
        page = iam.list_groups(target["tenancy_ocid"], name=name, limit=2)
        return (
            not page.has_next_page
            and len(page.data) == 1
            and page.data[0].id == group
            and page.data[0].name == name
        )

    # Project only group identifiers and the display name, excluding member records.
    def domain_list():
        result = scim.list_groups(
            filter=f'ocid eq "{group}"', attributes="id,ocid,displayName", count=2
        ).data
        return (
            result.total_results == 1
            and len(result.resources) == 1
            and result.resources[0].ocid == group
            and result.resources[0].display_name == name
        )

    return {
        "native_get_group": check(native_get),
        "native_list_groups": check(native_list),
        "domain_list_groups": check(domain_list),
    }


# Probe catalog authorization with the same signed principal and exact staging target as Terraform.
# Use one application call per read without pagination or an application retry. Emit fixed outcomes.
def staging_catalog_checks(credentials, target, compartment, version):
    if not isinstance(version, str) or not re.fullmatch(r"v[0-9]+[.][0-9]+[.][0-9]+", version):
        raise ValueError("EXACT_KUBERNETES_VERSION_REQUIRED")
    # Sign with the same verified RPST and key while avoiding the SDK's 401 refresh and resend.
    token = Path(credentials["OCI_RESOURCE_PRINCIPAL_RPST"]).read_text()
    key = oci.signer.load_private_key_from_file(credentials["OCI_RESOURCE_PRINCIPAL_PRIVATE_PEM"])
    signer = oci.auth.signers.SecurityTokenSigner(token, key)
    options = {
        "signer": signer,
        "timeout": (10, 20),
        "retry_strategy": oci.retry.NoneRetryStrategy(),
        "log_requests": False,
    }
    region = {"region": target["region"]}
    identity = oci.identity.IdentityClient(region, **options)
    oke = oci.container_engine.ContainerEngineClient(region, **options)
    database = oci.psql.PostgresqlClient(region, **options)
    shape_id = "PostgreSQL.VM.Standard.E5.Flex"
    calls = {
        "get_tenancy": (identity.get_tenancy, {"tenancy_id": target["tenancy_ocid"]}),
        "get_compartment": (identity.get_compartment, {"compartment_id": compartment}),
        "get_node_pool_options": (
            oke.get_node_pool_options,
            {
                "node_pool_option_id": "all",
                "compartment_id": compartment,
                "node_pool_k8s_version": version,
                "node_pool_os_arch": "X86_64",
                "should_list_all_patch_versions": True,
            },
        ),
        "list_postgres_shapes_scoped": (
            database.list_shapes,
            {"compartment_id": compartment, "id": shape_id},
        ),
        "list_postgres_shapes_regional": (database.list_shapes, {"id": shape_id}),
    }
    known_codes = {
        "InvalidParameter",
        "NotAuthorized",
        "NotAuthorizedOrNotFound",
        "NotAuthenticated",
        "RelatedResourceNotAuthorizedOrNotFound",
        "TooManyRequests",
    }
    result = {}
    for name, (request, arguments) in calls.items():
        try:
            response = request(**arguments)
        except oci.exceptions.ServiceError as error:
            row = {
                "status": error.status,
                "code": error.code if error.code in known_codes else "other",
            }
            if (
                isinstance(error.message, str)
                and "unable to retrieve required tenancy details" in error.message.lower()
            ):
                row["reason"] = "oke_tenancy_details"
            result[name] = row
        except oci.exceptions.RequestException:
            result[name] = {"status": "transport_error"}
        else:
            result[name] = {"status": response.status}
    return result


# Prove staging can use the actual GitHub-issued assertion and read only its own state boundary.
# This path creates no Terraform plan, lock, or saved object and does not enable plan or apply.
def verify_staging_exchange(environment, component, values, *, catalog=False):
    with plan_stage("workflow_preflight"):
        inputs = context(environment, component, values, verify_exchange=True)
        checked_source(values)
    target = inputs["target"]
    with tempfile.TemporaryDirectory(prefix="otm-staging-exchange-") as temporary:
        credentials = federate(Path(temporary), target, environment, values)
        with plan_stage("state_bucket"):
            client, namespace, _ = plan_storage(
                credentials, target, environment, values["OTM_HOSTING_COMPARTMENT_OCID"]
            )
        with plan_stage("state_isolation"):
            try:
                client.get_bucket(namespace, "otm-development-tfstate")
            except oci.exceptions.ServiceError as error:
                if error.status not in (403, 404):
                    raise
            else:
                raise ValueError("CROSS_ENVIRONMENT_STATE_READ_ALLOWED")
        if catalog:
            with plan_stage("staging_catalog"):
                catalog_results = staging_catalog_checks(
                    credentials,
                    target,
                    values["OTM_HOSTING_COMPARTMENT_OCID"],
                    values.get("OTM_OKE_KUBERNETES_VERSION"),
                )
    return {
        "status": "diagnosed" if catalog else "verified",
        "check": "staging_catalog" if catalog else "staging_exchange",
        **({"catalog": catalog_results} if catalog else {}),
        "staging_state": "verified",
        "development_state": "not_readable",
    }


# Generate a plan without applying; shared setup does not introduce a mutable command selector.
def prepare_plan(environment, component, values):
    with plan_stage("workflow_preflight"):
        inputs = context(environment, component, values)
        command = checked_source(values)
    root = ROOT / "infra/environments" / environment / component
    previous_umask = os.umask(0o077)
    stage = "protected_inputs"
    try:
        with tempfile.TemporaryDirectory(prefix="otm-infrastructure-") as temporary:
            directory = Path(temporary)
            files, digest = render_inputs(directory, inputs, values)
            stage = "federation"
            credentials = federate(directory, inputs["target"], environment, values)
            # Verify bucket placement and privacy before Terraform can create a lock.
            stage = "state_bucket"
            plan_storage(
                credentials, inputs["target"], environment, values["OTM_HOSTING_COMPARTMENT_OCID"]
            )
            deadline = time.monotonic() + 1200
            stage = "terraform_setup"
            child_env = initialize_terraform(
                directory, root, command, inputs, environment, credentials, values, deadline
            )
            stage = "terraform_plan"
            try:
                terraform(
                    command,
                    [
                        "plan",
                        *(["-json"] if environment in {"development", "staging"} else []),
                        "-input=false",
                        "-no-color",
                        "-lock-timeout=60s",
                        "-out=" + str(directory / "plan.tfplan"),
                        *["-var-file=" + str(path) for path in files],
                    ],
                    root,
                    child_env,
                    deadline,
                )
            except ValueError:
                group = inputs.get("atlas_sso", {}).get("adopt_group_ocid")
                if environment == "development" and group:
                    try:
                        checks = group_read_checks(
                            credentials,
                            inputs["target"],
                            values["OTM_INFRA_IDENTITY_DOMAIN_URL"],
                            group,
                        )
                    except Exception:
                        checks = {"status": "unavailable"}
                    print(json.dumps({"group_read_checks": checks}))
                raise
            stage = "plan_receipt"
            plan = decode_json(
                terraform(
                    command,
                    ["show", "-json", str(directory / "plan.tfplan")],
                    root,
                    child_env,
                    deadline,
                ),
                limit=16777216,
            )
            changes = change_counts(
                plan,
                allow_retired_development_key=environment == "development",
                adopt_group_ocid=inputs.get("atlas_sso", {}).get("adopt_group_ocid"),
            )
            validate_staging_infrastructure_scope(plan, environment)
            receipt = {
                "status": "planned",
                "environment": environment,
                "component": component,
                "source_sha": values["GITHUB_SHA"],
                "run_id": values["GITHUB_RUN_ID"],
                "attempt": values["GITHUB_RUN_ATTEMPT"],
                "inputs_sha256": digest,
                "plan_sha256": hashlib.sha256((directory / "plan.tfplan").read_bytes()).hexdigest(),
                "changes": changes,
            }
            key = plan_object_key(
                environment, component, values["GITHUB_RUN_ID"], values["GITHUB_RUN_ATTEMPT"]
            )
            with tarfile.open(directory / "plan.tar", "w") as archive:
                archive.add(directory / "plan.tfplan", arcname="plan.tfplan", recursive=False)
                member = tarfile.TarInfo("receipt.json")
                body = canonical(receipt)
                member.size, member.mode = len(body), 0o600
                archive.addfile(member, io.BytesIO(body))
            stage = "plan_upload"
            upload_plan(
                directory,
                credentials,
                inputs["target"],
                environment,
                values["OTM_HOSTING_COMPARTMENT_OCID"],
                key,
            )
            return {**receipt, "object_key": key, "applied": False}
    except PlanStageError:
        raise
    except Exception as error:
        raise PlanStageError(stage, error) from error
    finally:
        os.umask(previous_umask)


# Only exact local validation codes may be public. Never forward parser or provider text.
PREFLIGHT_GUIDANCE = {
    "INFRASTRUCTURE_DISABLED": (
        "For an approved run, set OTM_INFRASTRUCTURE_ENABLED to true in the target "
        "GitHub environment. Leave apply disabled for planning."
    ),
    "PROTECTED_INFRASTRUCTURE_CONTEXT_REQUIRED": "Dispatch the workflow from master.",
    "FIXED_INFRASTRUCTURE_TARGET_REQUIRED": "Check the fixed workflow environment and component.",
    "INFRASTRUCTURE_INPUT_FIELDS_REJECTED": "Check fields in OTM_INFRASTRUCTURE_INPUTS_JSON.",
    "INFRASTRUCTURE_TARGET_REJECTED": "Check target tenancy, region, environment and namespace.",
    "HOSTED_DATABASE_ADMINISTRATOR_REQUIRED": "Check database_administrator.username.",
    "ATLAS_SSO_REFERENCES_REQUIRED": "Check SSO references for the selected environment.",
    "BOUNDED_JSON_REQUIRED": "Check OTM_INFRASTRUCTURE_INPUTS_JSON presence and size.",
    "INVALID_INPUT_JSON": "Check OTM_INFRASTRUCTURE_INPUTS_JSON for malformed JSON.",
    "TERRAFORM_REQUIRED": "Check the pinned Terraform installation and PATH.",
    "GIT_REQUIRED": "Check the Git installation and PATH.",
    "EXACT_WORKFLOW_SOURCE_REQUIRED": "Check that the checkout matches the dispatched commit.",
}


# Public diagnostics never include private values, command output, credentials or raw provider
# errors.
def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--environment", choices=ENVIRONMENTS, required=True)
    parser.add_argument("--component", choices=(COMPONENT,), required=True)
    verification = parser.add_mutually_exclusive_group()
    verification.add_argument("--verify-exchange", action="store_true")
    verification.add_argument("--verify-catalog", action="store_true")
    options = parser.parse_args(argv)
    values = dict(os.environ)
    try:
        if options.verify_exchange or options.verify_catalog:
            result = verify_staging_exchange(
                options.environment, options.component, values, catalog=options.verify_catalog
            )
        else:
            result = prepare_plan(options.environment, options.component, values)
    except Exception as error:
        report = {
            "status": "fail",
            "code": "STAGING_EXCHANGE_FAILED"
            if options.verify_exchange or options.verify_catalog
            else "INFRASTRUCTURE_PLAN_FAILED",
            "stage": error.stage if isinstance(error, PlanStageError) else "unknown",
            "guidance": "Use the failure stage to troubleshoot. No infrastructure was applied.",
        }
        if isinstance(error, PlanStageError) and error.stage == "workflow_preflight":
            cause = error.__cause__
            code = "INVALID_INPUT_JSON" if isinstance(cause, json.JSONDecodeError) else str(cause)
            if code in PREFLIGHT_GUIDANCE:
                report.update(code=code, guidance=PREFLIGHT_GUIDANCE[code])
        if isinstance(error, PlanStageError) and error.http_status is not None:
            report["http_status"] = error.http_status
        print(json.dumps(report))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
