"""Synthetic staging-only runner and ingress safety checks."""

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import oci
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("probe", ROOT / "scripts/staging_ingress.py")
probe = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(probe)
CONFIG = "otm-api-binding-012345abcdef"


# Restrict delegation to the exact job, a named probe and one retained Service.
def test_scoped_qualification():
    job = yaml.safe_load((ROOT / ".github/workflows/qualify-staging.yml").read_text())
    caller = yaml.safe_load((ROOT / ".github/workflows/infra-staging.yml").read_text())["jobs"][
        "ingress"
    ]
    assert caller["uses"] == "./.github/workflows/qualify-staging.yml"
    assert caller["secrets"] == "inherit"
    assert set(job[True]) == {"workflow_call"}
    cleanup = job["jobs"]["qualify"]["steps"][-1]
    assert "steps.probe.outputs.admission_started == 'true'" in cleanup["if"]
    assert job["jobs"]["qualify"]["environment"] == "staging"
    ns, role, binding = yaml.safe_load_all(
        (ROOT / "infra/kubernetes/staging-ingress-bootstrap.yaml").read_text()
    )
    assert ns["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] == "restricted"
    assert [r["resourceNames"] for r in role["rules"]] == [[probe.NAME], ["otm-edge"]]
    assert "delete" not in role["rules"][1]["verbs"]
    assert binding["subjects"][0]["name"] == "otm-staging-ingress:1447218976"
    obj = probe.workload("fixture", "v1")
    pod = obj["spec"]["template"]["spec"]
    assert pod["nodeSelector"] == {"kubernetes.io/os": "linux", "kubernetes.io/arch": "amd64"}
    assert not pod["automountServiceAccountToken"]
    (container,) = pod["containers"]
    assert container["securityContext"]["readOnlyRootFilesystem"]
    assert "env" not in container and "volumes" not in pod


# A throttled list retries the same read only. Verify both the add and revoke receipts.
def test_scoped_admission(monkeypatch):
    net = Mock()
    monkeypatch.setattr(probe, "runner_ip", lambda: "192.0.2.1/32")
    monkeypatch.setattr(probe.time, "sleep", lambda _: None)
    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", lambda _: None)
    empty = SimpleNamespace(data=[], next_page=None)
    rule = oci.core.models.SecurityRule(
        id="rule",
        description="owner",
        source_type="CIDR_BLOCK",
        protocol="6",
        source="192.0.2.1/32",
        is_stateless=False,
        tcp_options=oci.core.models.TcpOptions(
            destination_port_range=oci.core.models.PortRange(min=6443, max=6443)
        ),
    )
    found = SimpleNamespace(data=[rule], next_page=None)
    net.list_network_security_group_security_rules.side_effect = [
        empty,
        oci.exceptions.ServiceError(429, "TooManyRequests", {}, "slow"),
        empty,
        found,
        found,
        empty,
    ]
    net.add_network_security_group_security_rules.return_value.data.security_rules = [rule]
    probe.admit(net, "nsg", "owner")
    probe.cleanup(net, "nsg", "owner")
    net.add_network_security_group_security_rules.assert_called_once()
    net.remove_network_security_group_security_rules.assert_called_once()
    assert net.remove_network_security_group_security_rules.call_args.args[1].security_rule_ids == [
        "rule"
    ]


# Refuse an existing public service or a service bound to another compartment.
def test_public_service_rejected():
    meta = {
        "name": "otm-edge",
        "namespace": "otm-staging",
        "annotations": {
            "oci.oraclecloud.com/compartment-id": "fixture",
            "service.beta.kubernetes.io/oci-load-balancer-internal": "false",
        },
    }
    binding = {
        "compartment": "fixture",
        "service": {"kind": "Service", "apiVersion": "v1", "metadata": meta, "spec": {}},
    }
    for compartment in ["fixture", "elsewhere"]:
        with pytest.raises(ValueError, match="service_scope"):
            probe.service(binding, compartment)


# Verify a missing deployment is harmless and no cleanup operation can delete the Service.
def test_cleanup_is_exact(monkeypatch):
    current = {"metadata": {"uid": "test", "labels": {probe.OWNER: probe.NAME}}}
    client = Mock(side_effect=[current, {}, None])
    monkeypatch.setattr(probe, "kube", client)
    probe.deploy({}, None, None, "remove-probe", None)
    call = client.call_args_list[1]
    assert call.args[2:4] == (probe.DEPLOYMENT, "DELETE")
    assert call.args[-1]["preconditions"]["uid"] == "test"
    assert all(c.args[2] == probe.DEPLOYMENT for c in client.call_args_list)
    current["metadata"]["labels"] = {}
    client.side_effect = [current]
    with pytest.raises(ValueError, match="foreign_workload"):
        probe.deploy({}, None, None, "remove-probe", None)


# Simulate rollout, delayed replica readiness and the reserved load balancer address.
def test_probe_rollout(monkeypatch):
    monkeypatch.setattr(probe.time, "sleep", lambda _: None)
    applied = {"metadata": {"uid": "probe", "generation": 1}}
    ready = {
        **applied,
        "status": {
            "observedGeneration": 1,
            "updatedReplicas": 2,
            "availableReplicas": 2,
            "replicas": 2,
        },
    }
    service = {
        "metadata": {"uid": "svc", "annotations": {}},
        "spec": {
            "ports": [{"port": 8080}],
            "type": "LoadBalancer",
            "externalTrafficPolicy": "Local",
            "healthCheckNodePort": 31081,
            "selector": probe.LABELS,
        },
    }
    lb = {**service, "status": {"loadBalancer": {"ingress": [{"ip": "10.0.0.9"}]}}}
    client = Mock(side_effect=[None, None, service, applied, applied, ready, lb])
    monkeypatch.setattr(probe, "kube", client)
    probe.deploy({"private_ip": "10.0.0.9"}, None, service, "deploy-probe", "fixture")
    assert [c.args[2] for c in client.call_args_list if len(c.args) > 3] == [
        probe.SERVICE,
        probe.DEPLOYMENT,
    ]


# Exercise the pinned SDK dispatch layer and forbid hidden refresh of a rejected write.
def test_mutation_auth_failure_is_single_send(monkeypatch, tmp_path):
    token, key = tmp_path / "token", tmp_path / "key"
    token.write_text("synthetic-token")
    key.write_bytes(probe.infra.signing_pair()[0])
    options = probe.client_options(
        {"OCI_RESOURCE_PRINCIPAL_RPST": str(token), "OCI_RESOURCE_PRINCIPAL_PRIVATE_PEM": str(key)}
    )
    client = oci.core.VirtualNetworkClient({"region": "us-ashburn-1"}, **options)
    send = Mock(side_effect=oci.exceptions.ServiceError(401, "NotAuthenticated", {}, "private"))
    monkeypatch.setattr(client.base_client, "request", send)
    monkeypatch.setattr(probe, "owned_rules", lambda *a: [])
    monkeypatch.setattr(probe, "runner_ip", lambda: "192.0.2.1/32")
    with pytest.raises(oci.exceptions.ServiceError):
        probe.admit(client, "nsg", "owner")
    assert send.call_count == 1
    monkeypatch.setattr(probe, "owned_rules", lambda *a: ["id"])
    with pytest.raises(oci.exceptions.ServiceError):
        probe.cleanup(client, "nsg", "owner", "id")
    assert send.call_count == 2


# A replacement with a copied description must never be revoked by the normal job.
def test_reject_changed_receipt(monkeypatch):
    net = Mock()
    monkeypatch.setattr(probe, "owned_rules", lambda *a: ["other"])
    with pytest.raises(probe.ScopeError, match="admission_changed"):
        probe.cleanup(net, "nsg", "owner", "expected")
    net.remove_network_security_group_security_rules.assert_not_called()


# Independent denial requires successful DNS resolution before either port can count as blocked.
def test_denial(monkeypatch):
    host = "fixture.apigateway.us-ashburn-1.oci.customer-oci.com"
    monkeypatch.setattr(probe.socket, "gethostbyname", lambda _: "1.1.1.1")
    connect = Mock(side_effect=TimeoutError)
    monkeypatch.setattr(probe.socket, "create_connection", connect)
    probe.verify_perimeter(host)
    assert [call.args[0][1] for call in connect.call_args_list] == [80, 443]
    with pytest.raises(probe.ScopeError, match="gateway_hostname"):
        probe.verify_perimeter("another.example")


# Termination after an acknowledged admission must unwind without retrying the deployment.
def test_interrupted_run_closes_only_own_rule(monkeypatch, tmp_path):
    values = {
        "GITHUB_REPOSITORY": probe.REPOSITORY,
        "GITHUB_REPOSITORY_ID": "1447218976",
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "OTM_INFRASTRUCTURE_INPUTS_JSON": "{}",
        "OTM_INFRA_IDENTITY_DOMAIN_URL": "fixture",
        "OTM_INFRA_CLIENT_ID": "fixture",
        "OTM_INFRA_CLIENT_SECRET": "fixture",
        "GITHUB_RUN_ID": "123",
        "GITHUB_RUN_ATTEMPT": "2",
        "OTM_PROBE_MODE": "remove-probe",
        "OTM_STAGING_INGRESS": '{"deployment_nsg":"sg","endpoint":"endpoint","ca":"Y2E="}',
        "OTM_HOSTING_COMPARTMENT_OCID": "fixture",
    }
    monkeypatch.setattr(probe.infra, "context", Mock(return_value={}))
    monkeypatch.setattr(probe.infra, "request_json", Mock(return_value={"keys": []}))
    monkeypatch.setattr(probe, "service", Mock(return_value={}))
    monkeypatch.setattr(probe, "clients", Mock(return_value="net"))
    monkeypatch.setattr(probe, "admit", Mock(return_value="id"))
    monkeypatch.setattr(probe, "connected", Mock(return_value=True))
    monkeypatch.setattr(probe, "verify_role", Mock())
    monkeypatch.setattr(probe, "deploy", Mock(side_effect=SystemExit(143)))
    monkeypatch.setattr(probe, "cleanup", Mock())
    with pytest.raises(SystemExit):
        probe.run(values)
    assert (tmp_path / "output").read_text() == "admission_started=true\n"
    probe.deploy.assert_called_once()
    probe.cleanup.assert_called_once_with("net", "sg", "otm-staging-ingress-123-2", "id")


# Exercise the responder on loopback with the real paths without binding an external listener.
def test_disposable_routes(monkeypatch):
    import http.client
    import sys
    import threading

    spec = importlib.util.spec_from_file_location(
        "responder", ROOT / "scripts/staging_responder.py"
    )
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    monkeypatch.setattr(sys, "argv", ["probe", "v2"])
    with server.HTTPServer(("127.0.0.1", 0), server.Probe) as listener:
        thread = threading.Thread(target=listener.serve_forever, daemon=True)
        thread.start()
        try:
            for path in [
                "/",
                "/assets/probe.txt",
                "/health/ready",
                "/api/probe?check=1",
                "/api/probe?check=2",
                "/unknown",
            ]:
                client = http.client.HTTPConnection(*listener.server_address, timeout=3)
                client.request("GET", path)
                r = client.getresponse()
                expected = path not in {"/api/probe?check=2", "/unknown"}
                assert r.status == (200 if expected else 404)
                assert r.read() == (b"OTM staging ingress v2\n" if expected else b"")
                client.close()
        finally:
            listener.shutdown()
            thread.join(timeout=2)


# Refuse deployment when an unrelated role provides even one unintended privilege.
def test_excess_kubernetes_access(monkeypatch):
    client = Mock(return_value={"status": {"allowed": False}})
    monkeypatch.setattr(probe, "kube", client)
    probe.verify_role({}, None)
    assert client.call_count == 8
    client.return_value = {"status": {"allowed": True}}
    with pytest.raises(probe.ScopeError, match="excess_kubernetes_access"):
        probe.verify_role({}, None)


# Empty action secrets must fail before decoding configuration or reaching any provider.
def test_missing_handoff_reports_names_only(capsys):
    with pytest.raises(probe.ScopeError, match="missing_inputs"):
        probe.run(
            {
                "GITHUB_REPOSITORY": probe.REPOSITORY,
                "GITHUB_REPOSITORY_ID": "1447218976",
                "OTM_INFRA_CLIENT_ID": "never-print-this",
                "OTM_INFRASTRUCTURE_INPUTS_JSON": "",
            }
        )
    message = capsys.readouterr().out
    assert "OTM_INFRASTRUCTURE_INPUTS_JSON" in message
    assert "OTM_INFRA_CLIENT_ID" not in message and "never-print-this" not in message


# Prove the actual JWT signature, protected ref and audience checks with disposable signing keys.
def test_runner_oidc_evidence(monkeypatch):
    import json
    import time

    from cryptography.hazmat.primitives import serialization

    key = serialization.load_pem_private_key(probe.infra.signing_pair()[0], password=None)
    keys = [
        dict(json.loads(probe.jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())), kid="fixture")
    ]
    prefix = probe.REPOSITORY + "/.github/workflows/"
    claims = {
        "iat": int(time.time()),
        "exp": int(time.time()) + 120,
        "iss": probe.ISSUER,
        "aud": probe.AUDIENCE,
        "sub": "fixture",
        "repository_id": "1447218976",
        "environment": "staging",
        "event_name": "workflow_dispatch",
        "ref": "refs/heads/master",
        "workflow_ref": prefix + "infra-staging.yml@refs/heads/master",
        "job_workflow_ref": prefix + "qualify-staging.yml@refs/heads/master",
    }
    token = probe.jwt.encode(claims, key, algorithm="RS256", headers={"kid": "fixture"})
    probe.validate_token(token, keys)
    monkeypatch.setenv("GITHUB_SHA", "a" * 40)
    with pytest.raises(probe.ScopeError, match="job_workflow_ref_pinned_sha"):
        probe.verify_claims(
            dict(claims, job_workflow_ref=prefix + "qualify-staging.yml@" + "a" * 40)
        )
    with pytest.raises(probe.ScopeError, match="environment_mismatch"):
        probe.verify_claims(dict(claims, environment="other"))
    with pytest.raises(probe.jwt.InvalidAudienceError):
        probe.validate_token(
            probe.jwt.encode(
                dict(claims, aud="other"), key, algorithm="RS256", headers={"kid": "fixture"}
            ),
            keys,
        )


# A rejected Kubernetes review must report its status without exposing the server body.
def test_rejected_review_code(monkeypatch):
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", "https://example.invalid")
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "fixture")
    monkeypatch.setattr(probe.infra, "request_json", Mock(return_value={"value": "fixture"}))
    monkeypatch.setattr(probe, "validate_token", Mock())
    monkeypatch.setattr(
        probe.requests, "request", Mock(return_value=SimpleNamespace(status_code=401))
    )
    with pytest.raises(probe.ScopeError, match="kubernetes_post_401"):
        probe.verify_role({"issuer_keys": [], "endpoint": "https://example.invalid"}, None)


# A stale completed job or an interrupted run must never count as a new proof.
def test_bootstrap_dispatch(monkeypatch):
    job = probe.database_job("signed")
    pod = job["spec"]["template"]["spec"]
    assert pod["serviceAccountName"] == "otm-database-bootstrap"
    assert pod["restartPolicy"] == "Never" and job["spec"]["backoffLimit"] == 0
    assert job["metadata"]["namespace"] == "otm-staging-bootstrap"
    assert "alembic" not in str(job)
    assert {"name": "OCI_OKE_WORKLOAD_REFRESH_ENABLED", "value": "false"} in pod["containers"][0][
        "env"
    ]
    _, _, role, _ = yaml.safe_load_all(
        (ROOT / "infra/kubernetes/staging-database-bootstrap.yaml").read_text()
    )
    assert role["metadata"]["namespace"] == "otm-staging-bootstrap"
    assert role["rules"] == [
        dict(
            apiGroups=["batch"],
            resources=["jobs"],
            resourceNames=["otm-database-bootstrap"],
            verbs=["get", "create", "patch"],
        )
    ]
    done = {"metadata": {"uid": "one"}, "status": {"succeeded": 1}}
    request = Mock(side_effect=[None, done, done, done])
    monkeypatch.setattr(probe, "kube", request)
    probe.provision({}, None, "signed")
    with pytest.raises(probe.ScopeError, match="database_job_exists"):
        probe.provision({}, None, "signed")
    assert len([c for c in request.call_args_list if "PATCH" in c.args]) == 1


# Application releases must never execute a migration with the isolated bootstrap identity.
def test_release_migration_template():
    job = probe.database_job("signed", "migrate")
    assert job["metadata"] == {"name": "otm-migrate", "namespace": "otm-staging"}
    pod = job["spec"]["template"]["spec"]
    assert pod["serviceAccountName"] == "otm-migration"
    assert job["spec"]["backoffLimit"] == 0 and pod["restartPolicy"] == "Never"
    (container,) = pod["containers"]
    assert container["image"] == "signed"
    assert {"name": "OTM_DATABASE_TASK", "value": "migrate"} in container["env"]
    assert "secretKeyRef" not in str(job)


# The protected release must run the migration before updating the API using the same digest.
@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("transition", [False, True])
@pytest.mark.parametrize("change", ["initial", "status", "replacement", "edit", "appeared"])
def test_release_rollout_sequence(monkeypatch, failed, transition, change):
    manifest = {"metadata": {"annotations": {}}, "spec": {"ports": [{"port": 8080}]}}
    live = {
        "metadata": {"annotations": {}, "uid": "edge"},
        "spec": {
            "ports": [{"port": 8080}],
            "selector": probe.LABELS,
            "type": "LoadBalancer",
            "externalTrafficPolicy": "Local",
            "healthCheckNodePort": 31081,
        },
        "status": {"loadBalancer": {"ingress": [{"ip": "10.0.0.1"}]}},
    }
    api = probe.api_manifest("signed", "10.0.0.1", CONFIG)
    pod = api["spec"]["template"]["spec"]
    assert pod["serviceAccountName"] == "otm-api"
    assert pod["containers"][0]["image"] == "signed"
    assert pod["containers"][0]["command"][-1] == "staging"
    assert all("password" not in str(item).lower() for item in pod["containers"][0]["env"])
    assert api["spec"]["replicas"] == 3
    (spread,) = pod["topologySpreadConstraints"]
    assert spread["whenUnsatisfiable"] == "DoNotSchedule"
    assert spread["matchLabelKeys"] == ["pod-template-hash"]
    assert spread["minDomains"] == 3 and spread["maxSkew"] == 1
    assert spread["topologyKey"] == "kubernetes.io/hostname"
    assert {"name": "OTM_FLB_IP", "value": "10.0.0.1"} in pod["containers"][0]["env"]
    api["metadata"].update(uid="new", generation=1)
    api["status"] = dict(observedGeneration=1, updatedReplicas=3, availableReplicas=3, replicas=3)
    job = {"metadata": {"uid": "job"}, "status": {"failed": 1} if failed else {"succeeded": 1}}
    initial = []
    if transition:
        legacy = dict(live["spec"], externalTrafficPolicy="Cluster")
        del legacy["healthCheckNodePort"]
        initial.append(
            dict(live, spec=legacy, metadata=dict(live["metadata"], resourceVersion="7"))
        )
    old = dict(api, metadata=dict(api["metadata"], resourceVersion="8"))
    fresh = dict(api, metadata=dict(api["metadata"], resourceVersion="9"))
    if change == "replacement":
        fresh["metadata"]["uid"] = "different"
    if change == "edit":
        fresh["spec"] = dict(api["spec"], replicas=4)
    if change in ("initial", "appeared"):
        old = None
    if change == "initial":
        fresh = None
    request = Mock(
        side_effect=[*initial, live, old, None, job, job, {}, None, live, fresh, api, api]
    )
    monkeypatch.setattr(probe, "kube", request)
    binding = {"private_ip": "10.0.0.1"}
    if failed:
        with pytest.raises(probe.ScopeError, match="database_job_failed"):
            probe.deploy_application(binding, None, manifest, "signed", CONFIG)
    elif change not in ("initial", "status"):
        with pytest.raises(probe.ScopeError, match="api_changed"):
            probe.deploy_application(binding, None, manifest, "signed", CONFIG)
        assert not any(
            c.args[4].get("kind") == "Deployment"
            for c in request.call_args_list
            if "PATCH" in c.args and isinstance(c.args[4], dict)
        )
        return
    else:
        probe.deploy_application(binding, None, manifest, "signed", CONFIG)
        if change == "status":
            assert request.call_args_list[-2].args[4]["metadata"]["resourceVersion"] == "9"
    changes = [c.args[4] for c in request.call_args_list if "PATCH" in c.args]
    if transition:
        assert request.call_args_list[1].args[2] == probe.SERVICE
        assert changes.pop(0) == [
            {"op": "test", "path": "/metadata/uid", "value": "edge"},
            {"op": "test", "path": "/metadata/resourceVersion", "value": "7"},
            {"op": "replace", "path": "/spec/externalTrafficPolicy", "value": "Local"},
            {"op": "add", "path": "/spec/healthCheckNodePort", "value": 31081},
        ]
    assert [v["kind"] for v in changes] == (["Job"] if failed else ["Job", "Deployment"])
    assert changes[0] == probe.database_job("signed", "migrate")
    deletes = [c.args[4]["preconditions"] for c in request.call_args_list if "DELETE" in c.args]
    assert deletes == ([] if failed else [{"uid": "job"}])


# The release delegate cannot amend its bindings, the Service or unrelated workloads.
def test_release_delegate():
    role, binding = yaml.safe_load_all((ROOT / "infra/kubernetes/staging-release.yaml").read_text())
    assert (
        binding["metadata"]
        == role["metadata"]
        == dict(namespace="otm-staging", name="otm-staging-release")
    )
    assert binding["roleRef"]["name"] == role["metadata"]["name"]
    assert [s["name"] for s in binding["subjects"]] == ["otm-staging-ingress:1447218976"]
    assert role["rules"] == [
        dict(apiGroups=[""], resources=["services"], resourceNames=["otm-edge"], verbs=["get"]),
        dict(
            apiGroups=["apps"],
            resources=["deployments"],
            resourceNames=["otm-api", "otm-worker"],
            verbs=["get", "create", "patch"],
        ),
        dict(
            apiGroups=["batch"],
            resources=["jobs"],
            resourceNames=["otm-migrate"],
            verbs=["get", "create", "patch", "delete"],
        ),
    ]


# Start a fresh interpreter so the SDK reads the manifest settings before importing its clients.
# Real SDK clients use a signer mock constrained to the workload class. No token or live call.
def test_api_manifest_enforces_single_send():
    container = probe.api_manifest("signed", "10.0.0.1", CONFIG)["spec"]["template"]["spec"][
        "containers"
    ][0]
    env = {key: value for key, value in os.environ.items() if not key.startswith("OCI_")}
    env.update({item["name"]: item["value"] for item in container["env"] if "value" in item})
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            """
from unittest.mock import Mock
import oci
from otm.providers.oci_write_transport import harden_write_transport
signer = Mock(spec=oci.auth.signers.OkeWorkloadIdentityResourcePrincipalSigner)
options = dict(signer=signer, retry_strategy=oci.retry.NoneRetryStrategy())
config = {"region": "us-ashburn-1"}
harden_write_transport(oci.identity.IdentityClient(config, **options))
harden_write_transport(oci.identity_domains.IdentityDomainsClient(
    config, service_endpoint="https://idcs-example.identity.oraclecloud.com", **options
))
""",
        ],
        env=env,
        timeout=30,
        check=True,
    )


# Only one native worker may consume this release and it cannot receive browser traffic.
@pytest.mark.parametrize("fault", [None, "foreign", "changed"])
def test_worker_rollout(monkeypatch, fault):
    worker = probe.worker_manifest("signed", CONFIG)
    spec = worker["spec"]
    pod = spec["template"]["spec"]
    assert spec["replicas"] == 1 and spec["strategy"] == {"type": "Recreate"}
    assert spec["selector"]["matchLabels"]["app.kubernetes.io/component"] == "worker"
    assert pod["serviceAccountName"] == "otm-worker"
    assert pod["terminationGracePeriodSeconds"] == 300
    (container,) = pod["containers"]
    assert "ports" not in container and "worker" in container["command"]
    assert "login.json" not in str(pod) and "MFA" not in str(pod)
    worker["metadata"].update(uid="stable", generation=2, resourceVersion="7")
    worker["status"] = dict(
        observedGeneration=2, replicas=1, availableReplicas=1, updatedReplicas=1
    )
    existing = probe.worker_manifest("signed", CONFIG)
    existing["metadata"].update(resourceVersion="6")
    if fault == "foreign":
        existing["spec"]["template"]["spec"]["serviceAccountName"] = "unrelated"
    observed = (
        dict(worker, metadata=dict(worker["metadata"], uid="changed"))
        if fault == "changed"
        else worker
    )
    request = Mock(side_effect=[existing, worker, observed])
    monkeypatch.setattr(probe, "kube", request)
    if fault:
        with pytest.raises(
            probe.ScopeError, match="foreign_worker" if fault == "foreign" else "worker_replaced"
        ):
            probe.deploy_worker({}, None, "signed", CONFIG)
    else:
        probe.deploy_worker({}, None, "signed", CONFIG)
    changes = [c.args[4] for c in request.call_args_list if "PATCH" in c.args]
    assert len(changes) == (0 if fault == "foreign" else 1)
    if changes:
        assert changes[0]["metadata"]["resourceVersion"] == "6"


# The two roles must switch every reference together while retaining the database binding.
def test_immutable_application_revision():
    name = probe.application_binding({"OTM_APPLICATION_BINDING_REVISION": "012345abcdef"})
    assert name == CONFIG
    for obj in (
        probe.api_manifest("signed", "10.0.0.1", name),
        probe.worker_manifest("signed", name),
    ):
        pod = obj["spec"]["template"]["spec"]
        assert [v["configMap"]["name"] for v in pod["volumes"]] == ["otm-database-binding", name]
        refs = [
            v["valueFrom"]["configMapKeyRef"]["name"]
            for v in pod["containers"][0]["env"]
            if "valueFrom" in v
        ]
        assert refs and set(refs) == {name}
    for revision in ("", "old", "012345abcdef/other", "012345ABCDEF"):
        with pytest.raises(probe.ScopeError, match="application_binding_revision"):
            probe.application_binding({"OTM_APPLICATION_BINDING_REVISION": revision})


# Use synthetic installation data to exercise the exact chart-free deployment in both environments.
@pytest.mark.parametrize("environment", ["staging", "production"])
def test_feed_deployment(monkeypatch, environment):
    import json
    import ssl

    ns = "otm-" + environment
    data = dict(
        environment=environment,
        namespace="test-org-connector",
        image="ghcr.io/fixture/test-org-connector@sha256:" + "a" * 64,
        root="https://example.test/ords/fake",
        ca=ssl.DER_cert_to_PEM_cert(ssl.create_default_context().get_ca_certs(binary_form=True)[0]),
    )
    image = "ghcr.io/fixture/app@sha256:" + "b" * 64
    release = json.dumps(data)
    args = (None, None, image, CONFIG, release, environment)
    applied = []

    # Simulate the one observed generation while keeping submitted manifests separate.
    def request(binding, ca, path, method="GET", body=None):
        if method == "PATCH":
            applied.append(body)
            return dict(body, metadata=dict(uid="receiver", generation=2))
        if len(applied) == 2:
            return dict(
                metadata=dict(uid="receiver", generation=2),
                status=dict(
                    observedGeneration=2, updatedReplicas=1, availableReplicas=1, replicas=1
                ),
            )
        return None

    monkeypatch.setattr(probe, "kube", request)
    probe.deploy_feed(*args)
    service, receiver, trust, cron = applied
    assert service["spec"]["type"] == "ClusterIP"
    assert service["metadata"]["namespace"] == ns
    pod = receiver["spec"]["template"]["spec"]
    assert pod["automountServiceAccountToken"] is False
    assert pod["containers"][0]["image"] == image
    assert pod["containers"][0]["readinessProbe"] == {"tcpSocket": {"port": "https"}}
    assert pod["containers"][0]["command"][-1] == environment
    assert pod["volumes"][0]["configMap"]["items"] == [
        dict(key="application.toml", path="application.toml")
    ]
    assert trust["data"] == {"ca.crt": data["ca"]}
    assert cron["spec"]["suspend"] and cron["spec"]["concurrencyPolicy"] == "Forbid"
    job = cron["spec"]["jobTemplate"]["spec"]
    assert job["ttlSecondsAfterFinished"] == 86400
    assert job["backoffLimit"] == 0
    connector = job["template"]["spec"]
    assert connector["automountServiceAccountToken"] is False
    assert connector["containers"][0]["image"] == data["image"]
    assert f"https://otm-org-feed.{ns}.svc/internal/v1/organization/feeds" in str(connector)
    assert "otm-org-feed-database" not in str(connector)
    for damage in (
        dict(environment="development"),
        dict(namespace="default"),
        dict(image="ghcr.io/fixture/test-org-connector:latest"),
        dict(root="http://example.test"),
        dict(ca="invalid"),
        dict(command="other"),
    ):
        with pytest.raises(probe.ScopeError):
            probe.feed_resources(image, CONFIG, json.dumps(dict(data, **damage)), environment)
    for index, code in ((0, "feed_exposed"), (1, "foreign_feed"), (3, "feed_busy")):
        objects = json.loads(json.dumps(applied))
        for obj in objects:
            obj["metadata"]["resourceVersion"] = "1"
        objects[0]["spec"]["type"] = "LoadBalancer" if index == 0 else "ClusterIP"
        if index == 1:
            objects[1]["metadata"]["labels"] = {}
        objects[3]["status"] = {"active": [{"name": "in-progress"}]}
        calls = Mock(side_effect=objects)
        monkeypatch.setattr(probe, "kube", calls)
        with pytest.raises(probe.ScopeError, match=code):
            probe.deploy_feed(*args)
        assert all(len(c.args) == 3 for c in calls.call_args_list)

    # Toggling the installed release never creates a Job or patches the receiver.
    objects = json.loads(json.dumps(applied))
    for obj in objects:
        obj["metadata"].update(resourceVersion="17", generation=2, uid="receiver")
    objects[1]["status"] = dict(
        observedGeneration=2, updatedReplicas=1, availableReplicas=1, replicas=1
    )
    clock = SimpleNamespace(tm_hour=1, tm_min=30)
    monkeypatch.setattr(probe.time, "gmtime", lambda: clock)
    for mode, suspended in (("enable", False), ("pause", True)):
        calls = Mock(side_effect=[*objects, {"spec": {"suspend": suspended}}])
        monkeypatch.setattr(probe, "kube", calls)
        probe.deploy_feed(*args, schedule=mode)
        assert calls.call_count == 5
        assert calls.call_args.args[2].endswith("/cronjobs/test-org-connector")
        assert calls.call_args.args[3:] == (
            "PATCH",
            [
                dict(op="test", path="/metadata/resourceVersion", value="17"),
                dict(op="replace", path="/spec/suspend", value=suspended),
            ],
        )
        objects[3]["spec"]["suspend"] = suspended

    # API defaults may be present, but executable drift must prevent every patch.
    template = objects[3]["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    template["dnsPolicy"] = "ClusterFirst"
    assert probe.feed_matches(cron, objects[3])
    for fault, code in (
        ("missing", "feed_not_installed"),
        ("changed", "feed_changed"),
        ("init", "feed_changed"),
        ("command", "feed_changed"),
        ("unready", "feed_unavailable"),
        ("late", "feed_catchup"),
    ):
        live = json.loads(json.dumps(objects))
        if fault == "missing":
            live[3] = None
        elif fault == "changed":
            live[3]["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"].append({})
        elif fault == "init":
            live[3]["spec"]["jobTemplate"]["spec"]["template"]["spec"]["initContainers"] = [
                {"name": "unexpected"}
            ]
        elif fault == "command":
            pod = live[3]["spec"]["jobTemplate"]["spec"]["template"]["spec"]
            pod["containers"][0]["command"] = ["unexpected"]
        elif fault == "unready":
            live[1]["status"]["availableReplicas"] = 0
        else:
            clock.tm_hour, clock.tm_min = 3, 10
        calls = Mock(side_effect=live)
        monkeypatch.setattr(probe, "kube", calls)
        with pytest.raises(probe.ScopeError, match=code):
            probe.deploy_feed(*args, schedule="enable")
        assert all(len(call.args) == 3 for call in calls.call_args_list)

    objects[3]["spec"]["suspend"] = False
    calls = Mock(side_effect=[*objects, objects[0], objects[1], objects[1], objects[2], objects[3]])
    monkeypatch.setattr(probe, "kube", calls)
    probe.deploy_feed(*args)
    assert calls.call_args.args[4]["spec"]["suspend"] is False


# Feed rollout must use the verified release, skip migrations and close runner admission.
def test_feed_dispatch_only(monkeypatch, tmp_path):
    values = dict(
        GITHUB_REPOSITORY=probe.REPOSITORY,
        GITHUB_REPOSITORY_ID="1447218976",
        GITHUB_SHA="a" * 40,
        GITHUB_OUTPUT=str(tmp_path / "output"),
        GITHUB_RUN_ID="123",
        GITHUB_RUN_ATTEMPT="1",
        OTM_INFRASTRUCTURE_INPUTS_JSON="{}",
        OTM_INFRA_IDENTITY_DOMAIN_URL="fixture",
        OTM_INFRA_CLIENT_ID="fixture",
        OTM_INFRA_CLIENT_SECRET="fixture",
        OTM_PROBE_MODE="deploy-feed",
        OTM_STAGING_INGRESS='{"deployment_nsg":"sg","endpoint":"endpoint","ca":"Y2E="}',
        OTM_HOSTING_COMPARTMENT_OCID="fixture",
        OTM_DATABASE_BUILD="123",
        OTM_DATABASE_FINGERPRINT="b" * 64,
        OTM_APPLICATION_BINDING_REVISION="012345abcdef",
        OTM_FEED_RELEASE="private fixture",
    )
    monkeypatch.setattr(probe.infra, "context", Mock(return_value={}))
    monkeypatch.setattr(probe.infra, "request_json", Mock(return_value={"keys": []}))
    for name in (
        "service",
        "clients",
        "admit",
        "connected",
        "verify_role",
        "deploy_feed",
        "provision",
        "deploy_application",
        "cleanup",
    ):
        monkeypatch.setattr(probe, name, Mock())
    report = dict(
        staging_eligibility="eligible", source_sha="stale", image_digest="sha256:" + "d" * 64
    )
    monkeypatch.setattr(probe, "verify_run", Mock(return_value=report))
    with pytest.raises(probe.ScopeError, match="database_eligibility"):
        probe.run(values)
    probe.admit.assert_not_called()
    report["source_sha"] = values["GITHUB_SHA"]
    probe.run(values)
    probe.deploy_feed.assert_called_once()
    assert probe.deploy_feed.call_args.kwargs == {"schedule": "preserve"}
    assert probe.deploy_feed.call_args.args[2:] == (
        "ghcr.io/" + probe.REPOSITORY + "@" + report["image_digest"],
        CONFIG,
        "private fixture",
        "staging",
    )
    probe.provision.assert_not_called()
    probe.deploy_application.assert_not_called()
    probe.cleanup.assert_called_once()
