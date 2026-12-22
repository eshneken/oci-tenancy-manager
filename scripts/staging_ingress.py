"""Run a fixed, credential-free ingress probe from the approved staging infrastructure job."""

import base64
import ipaddress
import json
import os
import re
import signal
import socket
import tempfile
import time
from pathlib import Path

import jwt
import oci
import requests

from otm import infrastructure_plan as infra
from otm.kubernetes_release import configure_feed, metadata, pod_spec
from otm.providers.read_backoff_oci import retry_refresh_read
from otm.release_verification import verify_run

NAMESPACE = "otm-staging"
NAME = "otm-ingress-probe"
SERVICE = f"/api/v1/namespaces/{NAMESPACE}/services/otm-edge"
DEPLOYMENT = f"/apis/apps/v1/namespaces/{NAMESPACE}/deployments/{NAME}"
LABELS = {"app.kubernetes.io/name": "otm", "app.kubernetes.io/component": "api"}
OWNER = "otm.io/qualification"
REPOSITORY = "eshneken/oci-tenancy-manager"
AUDIENCE = "otm-staging-ingress"
# Pin the verified native AMD64 build and its complete signed release descriptor.
BUILD = 50157048144
FINGERPRINT = "63c444358bb7d89982a2e7b7f4ecd130eb328593167860d716ac5d5a3366eeb1"


# Separate fixed diagnostic codes from arbitrary exception messages.
class ScopeError(ValueError):
    pass


# Honor runner termination while unwinding the admission cleanup block.
def interrupted(signum, frame):
    raise SystemExit(128 + signum)


# Reject unexpected scope before submitting any mutation, including when Python optimizes asserts.
def require(valid, reason):
    if not valid:
        raise ScopeError(reason)


# Bind one signed image to one isolated Job. A separate operator check uses the same
# locked pod template with each routine identity, without authorizing Actions there.
def database_job(image, role="bootstrap"):
    require(
        role in ("bootstrap", "otm_api", "otm_worker", "otm_migration", "migrate"),
        "database_role",
    )
    if role == "bootstrap":
        name = account = "otm-database-bootstrap"
    elif role == "migrate":
        name, account = "otm-migrate", "otm-migration"
    else:
        name, account = "otm-check-" + role[4:], role.replace("_", "-")
    namespace = "otm-staging-bootstrap" if role == "bootstrap" else NAMESPACE
    spec = workload(image, "v1")["spec"]["template"]["spec"]
    spec.update(
        serviceAccountName=account,
        restartPolicy="Never",
        automountServiceAccountToken=True,
        volumes=[{"name": "binding", "configMap": {"name": "otm-database-binding"}}],
    )
    container = spec["containers"][0]
    del container["ports"], container["readinessProbe"]
    container.update(
        name=name,
        command=["python", "-I", "-B", "-m", "otm.database_job"],
        env=[
            {"name": "OCI_OKE_WORKLOAD_REFRESH_ENABLED", "value": "false"},
            {"name": "OTM_DATABASE_TASK", "value": role},
            {"name": "OTM_DATABASE_ENVIRONMENT", "value": "staging"},
            {"name": "OCI_RESOURCE_PRINCIPAL_REGION", "value": "us-ashburn-1"},
        ],
        volumeMounts=[
            {"name": "binding", "mountPath": "/etc/otm/database", "readOnly": True}
        ],
        resources={
            "requests": {"memory": "256Mi", "cpu": "100m"},
            "limits": {"memory": "512Mi", "cpu": "1"},
        },
    )
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": name, "namespace": namespace},
        "spec": {
            "backoffLimit": 0,
            "activeDeadlineSeconds": 360,
            "template": {"spec": spec},
        },
    }


# Never reattach to or replace an existing privileged Job. Operator cleanup is required
# between proofs so a previous success cannot stand in for the requested invocation.
def provision(binding, ca, image, role="bootstrap"):
    require(role in {"bootstrap", "migrate"}, "database_role")
    job_spec = database_job(image, role)
    meta = job_spec["metadata"]
    path = f"/apis/batch/v1/namespaces/{meta['namespace']}/jobs/{meta['name']}"
    require(kube(binding, ca, path) is None, "database_job_exists")
    job = kube(binding, ca, path, "PATCH", job_spec)
    uid = job["metadata"]["uid"]

    # Treat failure as terminal and pin observation to the acknowledged Job.
    def completed(obj):
        require(obj["metadata"]["uid"] == uid, "database_job_changed")
        status = obj.get("status", {})
        require(not status.get("failed"), "database_job_failed")
        return status.get("succeeded") == 1

    observe(lambda: kube(binding, ca, path), completed, "database_job_timeout")
    if role == "migrate":
        # Release the fixed Job name only after success. Keep failed Jobs for inspection.
        kube(
            binding,
            ca,
            path,
            "DELETE",
            {
                "apiVersion": "v1",
                "kind": "DeleteOptions",
                "propagationPolicy": "Foreground",
                "preconditions": {"uid": uid},
            },
        )
        observe(
            lambda: {"absent": kube(binding, ca, path) is None},
            lambda v: v["absent"],
            "migration_cleanup_timeout",
        )
    print(f"database_{role}=verified", flush=True)


# Build only a non-root static responder. It never reflects headers, request bodies or identifiers.
def workload(image, marker):
    labels = {**LABELS, OWNER: NAME}
    server = Path(__file__).with_name("staging_responder.py").read_text()
    container = {
        "name": NAME,
        "image": image,
        "imagePullPolicy": "Always",
        "command": ["python", "-I", "-S", "-B", "-c", server, marker],
        "ports": [{"name": "http", "containerPort": 8080}],
        "readinessProbe": {"httpGet": {"path": "/health/ready", "port": "http"}},
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        },
        "resources": {
            "requests": {"cpu": "25m", "memory": "32Mi"},
            "limits": {"cpu": "250m", "memory": "96Mi"},
        },
    }
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": NAME, "namespace": NAMESPACE, "labels": labels},
        "spec": {
            "replicas": 2,
            "revisionHistoryLimit": 1,
            "selector": {"matchLabels": {OWNER: NAME}},
            "template": {
                "metadata": {"labels": labels},
                "spec": {
                    "nodeSelector": {
                        "kubernetes.io/os": "linux",
                        "kubernetes.io/arch": "amd64",
                    },
                    "automountServiceAccountToken": False,
                    "enableServiceLinks": False,
                    "securityContext": {
                        "runAsNonRoot": True,
                        "runAsUser": 10001,
                        "seccompProfile": {"type": "RuntimeDefault"},
                    },
                    "containers": [container],
                },
            },
        },
    }


# Accept only the Terraform handoff for this exact private Service and no extra forwarding ports.
def service(binding, compartment):
    obj = binding["service"]
    meta, spec = obj["metadata"], obj["spec"]
    annotations = meta["annotations"]
    # Older protected environment inputs predate the local health port. Preserve all other
    # bindings and still require the live Service to match the new policy before rollout.
    if (
        spec.get("externalTrafficPolicy") == "Cluster"
        and "healthCheckNodePort" not in spec
    ):
        spec = dict(spec, externalTrafficPolicy="Local", healthCheckNodePort=31081)
        obj = dict(obj, spec=spec)
    prefix = "service.beta.kubernetes.io/oci-load-balancer-"
    require(
        obj["kind"] == "Service"
        and obj["apiVersion"] == "v1"
        and meta["name"] == "otm-edge"
        and meta["namespace"] == NAMESPACE
        and binding["compartment"]
        == compartment
        == annotations["oci.oraclecloud.com/compartment-id"]
        and annotations[prefix + "internal"] == "true"
        and annotations[prefix + "subnet1"] == binding["subnet"]
        and annotations["oci.oraclecloud.com/oci-network-security-groups"]
        == binding["flb_nsg"]
        and annotations["oci.oraclecloud.com/reserved-private-ips"]
        == binding["private_ip"]
        and ipaddress.IPv4Address(binding["private_ip"]).is_private
        and annotations["oci.oraclecloud.com/load-balancer-type"] == "lb"
        and annotations["oci.oraclecloud.com/security-rule-management-mode"] == "None"
        and annotations[prefix + "security-list-management-mode"] == "None"
        and annotations[prefix + "shape"] == "flexible"
        and annotations[prefix + "shape-flex-min"] == "10"
        and annotations[prefix + "shape-flex-max"] == "100"
        and len(annotations) == 11
        and set(obj) == {"apiVersion", "kind", "metadata", "spec"}
        and set(meta) == {"name", "namespace", "annotations"}
        and spec
        == {
            "type": "LoadBalancer",
            "externalTrafficPolicy": "Local",
            "healthCheckNodePort": 31081,
            "selector": LABELS,
            "ports": [
                {
                    "name": "http",
                    "port": 8080,
                    "targetPort": "http",
                    "nodePort": 31080,
                    "protocol": "TCP",
                }
            ],
        },
        "service_scope",
    )
    return obj


# Require the same protected ref in both the caller and reusable workflow claims.
def verify_claims(claims):
    prefix = REPOSITORY + "/.github/workflows/"
    expected = {
        "repository_id": "1447218976",
        "environment": "staging",
        "event_name": "workflow_dispatch",
        "ref": "refs/heads/master",
        "workflow_ref": prefix + "infra-staging.yml@refs/heads/master",
        "job_workflow_ref": prefix + "qualify-staging.yml@refs/heads/master",
    }
    for key, value in expected.items():
        if claims.get(key) != value:
            suffix = "missing" if key not in claims else "mismatch"
            if (
                key == "job_workflow_ref"
                and claims.get(key)
                == prefix + "qualify-staging.yml@" + os.environ["GITHUB_SHA"]
            ):
                suffix = "pinned_sha"
            raise ScopeError("oidc_" + key + "_" + suffix)


# Fetch signing keys only from the fixed issuer. Cache public keys for this job, never tokens.
ISSUER = "https://token.actions.githubusercontent.com"


# Verify the exact token sent to OKE without trusting URLs from its unverified header.
def validate_token(token, keys):
    header = jwt.get_unverified_header(token)
    require(header.get("alg") == "RS256", "oidc_algorithm")
    (key,) = [k for k in keys if k.get("kid") and k["kid"] == header.get("kid")]
    claims = jwt.decode(
        token,
        jwt.PyJWK.from_dict(key, algorithm="RS256").key,
        algorithms=["RS256"],
        audience=AUDIENCE,
        issuer=ISSUER,
        options={"require": ["exp", "iat", "sub"]},
    )
    verify_claims(claims)


# Use a fresh GitHub JWT for each short Kubernetes exchange. No persistent kubeconfig is needed.
def kube(binding, ca, path, method="GET", body=None):
    url = os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"]
    token = infra.request_json(
        url + ("&" if "?" in url else "?") + "audience=" + AUDIENCE,
        {"Authorization": "Bearer " + os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]},
    )["value"]
    validate_token(token, binding["issuer_keys"])
    headers = {"Authorization": "Bearer " + token}
    if method == "PATCH" and isinstance(body, list):
        headers["Content-Type"] = "application/json-patch+json"
    elif method == "PATCH":
        headers["Content-Type"] = "application/apply-patch+yaml"
        path += "?fieldManager=otm-staging-qualification"
    response = requests.request(
        method,
        binding["endpoint"] + path,
        headers=headers,
        json=body,
        verify=str(ca),
        allow_redirects=False,
        timeout=(5, 15),
    )
    if method == "GET" and response.status_code == 404:
        return None
    require(
        200 <= response.status_code < 300,
        "kubernetes_" + method.lower() + "_" + str(response.status_code),
    )
    return response.json()


# Prove the live identity cannot read credentials, grant roles or deploy outside its namespace.
def verify_role(binding, ca):
    for ns, group, resource, name, verb in [
        ("otm-staging-bootstrap", "batch", "jobs", "unrelated", "create"),
        (NAMESPACE, "batch", "jobs", "otm-database-bootstrap", "create"),
        ("otm-staging-bootstrap", "", "secrets", NAME, "get"),
        (NAMESPACE, "", "secrets", NAME, "get"),
        (NAMESPACE, "rbac.authorization.k8s.io", "rolebindings", NAME, "create"),
        ("default", "apps", "deployments", NAME, "patch"),
        (NAMESPACE, "apps", "deployments", "unrelated", "patch"),
        (NAMESPACE, "", "services", "otm-edge", "delete"),
    ]:
        result = kube(
            binding,
            ca,
            "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews",
            "POST",
            {
                "apiVersion": "authorization.k8s.io/v1",
                "kind": "SelfSubjectAccessReview",
                "spec": {
                    "resourceAttributes": {
                        "namespace": ns,
                        "group": group,
                        "resource": resource,
                        "name": name,
                        "verb": verb,
                    }
                },
            },
        )
        status = result["status"]
        require(
            status["allowed"] is False and not status.get("evaluationError"),
            "excess_kubernetes_access",
        )


# Use only observation retries after a write. A failed or ambiguous write is never reissued.
def observe(read, ready, reason):
    for delay in [2, 4, 8] + [15] * 36:
        value = read()
        if value and ready(value):
            return value
        time.sleep(delay)
    raise ScopeError(reason)


# Never send operator traffic through an unexpected listener, selector or network binding.
def check_service(existing, manifest):
    require(
        existing["spec"]["selector"] == LABELS
        and existing["spec"]["type"] == "LoadBalancer"
        and existing["spec"]["externalTrafficPolicy"] == "Local"
        and existing["spec"].get("healthCheckNodePort") == 31081
        and not existing["spec"].get("externalIPs")
        and all(
            existing["metadata"]["annotations"].get(k) == v
            for k, v in manifest["metadata"]["annotations"].items()
        )
        and len(existing["spec"]["ports"]) == 1
        and all(
            existing["spec"]["ports"][0].get(k) == v
            for k, v in manifest["spec"]["ports"][0].items()
        ),
        "service_changed",
    )


# Never reuse a deleted immutable ConfigMap name while kubelets still mount its old contents.
def application_binding(values):
    revision = values.get("OTM_APPLICATION_BINDING_REVISION", "")
    require(re.fullmatch("[a-f0-9]{12}", revision), "application_binding_revision")
    return f"otm-api-binding-{revision}"


# Run the same signed image on all three replicas. Secret values come only from workload identity.
def api_manifest(image, private_ip, config_name):
    obj = workload(image, "v1")
    labels = {**LABELS, "otm.io/release": "api"}
    obj["metadata"].update(name="otm-api", labels=labels)
    spec = obj["spec"]
    spec["replicas"] = 3
    spec["selector"]["matchLabels"] = labels
    spec["template"]["metadata"]["labels"] = labels
    pod = spec["template"]["spec"]
    pod.update(
        serviceAccountName="otm-api",
        automountServiceAccountToken=True,
        terminationGracePeriodSeconds=110,
        volumes=[
            dict(name="database", configMap={"name":"otm-database-binding"}),
            dict(name="api", configMap={"name":config_name}),
        ],
        topologySpreadConstraints=[
            dict(
                maxSkew=1,
                topologyKey="kubernetes.io/hostname",
                # Count only this revision. Old pods disappear after surge scheduling.
                matchLabelKeys=["pod-template-hash"],
                minDomains=3,
                whenUnsatisfiable="DoNotSchedule",
                labelSelector={"matchLabels": labels},
            )
        ],
    )
    c = pod["containers"][0]
    c.update(
        name="api",
        command=[
            "python",
            "-I",
            "-B",
            "-m",
            "otm.hosted_runtime",
            "api",
            "--config",
            "/etc/otm/api/application.toml",
            "--expected-environment",
            "staging",
        ],
        volumeMounts=[
            dict(name=name, mountPath="/etc/otm/" + name, readOnly=True)
            for name in ("database", "api")
        ],
        env=[
            # Both switches must be set before SDK import to prevent implicit write replay.
            dict(name="OCI_OKE_WORKLOAD_REFRESH_ENABLED", value="false"),
            dict(name="OCI_HEADER_PARSING_ERROR_MAX_RETRIES", value="0"),
            dict(name="OCI_RESOURCE_PRINCIPAL_REGION", value="us-ashburn-1"),
            # Exact private listener IPv4 from the verified staging Service reservation.
            dict(name="OTM_FLB_IP", value=private_ip),
            dict(name="OTM_HOSTED_LOGIN_FILE", value="/etc/otm/api/login.json"),
        ]
        + [
            dict(
                name=name,
                valueFrom={"configMapKeyRef": {"name": config_name, "key": name}},
            )
            for name in (
                "OTM_MFA_SECRET_OCID",
                "OTM_APPLICATION_VAULT_OCID",
                "OTM_APPLICATION_VAULT_COMPARTMENT_OCID",
            )
        ],
        resources={
            "requests": {"cpu": "100m", "memory": "384Mi"},
            "limits": {"cpu": "1", "memory": "1Gi"},
        },
        livenessProbe={
            "httpGet": {"path": "/health/live", "port": "http"},
            "initialDelaySeconds": 60,
            "timeoutSeconds": 5,
        },
    )
    c["readinessProbe"].update(timeoutSeconds=5, periodSeconds=10)
    return obj


# The worker consumes the same signed image but never matches the web Service selector.
def worker_manifest(image, config_name):
    obj = workload(image, "v1")
    labels = {
        **LABELS,
        "app.kubernetes.io/component": "worker",
        "otm.io/release": "worker",
    }
    obj["metadata"].update(name="otm-worker", labels=labels)
    spec = obj["spec"]
    spec.update(
        replicas=1,
        strategy={"type": "Recreate"},
        minReadySeconds=30,
        selector={"matchLabels": labels},
    )
    spec["template"]["metadata"]["labels"] = labels
    pod = spec["template"]["spec"]
    pod.update(
        serviceAccountName="otm-worker",
        automountServiceAccountToken=True,
        terminationGracePeriodSeconds=300,
        volumes=[
            dict(name="database", configMap={"name": "otm-database-binding"}),
            dict(
                name="worker",
                configMap={
                    "name": config_name,
                    "items": [{"key": "application.toml", "path": "application.toml"}],
                },
            ),
        ],
    )
    container = pod["containers"][0]
    del container["ports"], container["readinessProbe"]
    container.update(
        name="worker",
        command=[
            "python",
            "-I",
            "-B",
            "-m",
            "otm.hosted_runtime",
            "worker",
            "--config",
            "/etc/otm/worker/application.toml",
            "--expected-environment",
            "staging",
        ],
        volumeMounts=[
            dict(name=name, mountPath="/etc/otm/" + name, readOnly=True)
            for name in ("database", "worker")
        ],
        env=[
            dict(name="OCI_OKE_WORKLOAD_REFRESH_ENABLED", value="false"),
            dict(name="OCI_HEADER_PARSING_ERROR_MAX_RETRIES", value="0"),
            dict(name="OCI_RESOURCE_PRINCIPAL_REGION", value="us-ashburn-1"),
        ]
        + [
            dict(
                name=name,
                valueFrom={"configMapKeyRef": {"name": config_name, "key": name}},
            )
            for name in (
                "OTM_APPLICATION_VAULT_OCID",
                "OTM_APPLICATION_VAULT_COMPARTMENT_OCID",
            )
        ],
        resources={
            "requests": {"cpu": "100m", "memory": "384Mi"},
            "limits": {"cpu": "1", "memory": "1Gi"},
        },
    )
    return obj


# Reject an unrelated deployment before applying the same migration-tested release to the worker.
def deploy_worker(binding, ca, image, config_name):
    path = f"/apis/apps/v1/namespaces/{NAMESPACE}/deployments/otm-worker"
    obj = worker_manifest(image, config_name)
    current = kube(binding, ca, path)
    if current:
        require(
            current["spec"]["selector"] == obj["spec"]["selector"]
            and current["spec"]["template"]["spec"].get("serviceAccountName")
            == "otm-worker",
            "foreign_worker",
        )
        obj["metadata"]["resourceVersion"] = current["metadata"]["resourceVersion"]
    applied = kube(binding, ca, path, "PATCH", obj)

    # A stable singleton is deployment evidence only. A queued event proves actual consumption.
    def available(value):
        meta = value["metadata"]
        pod = value["spec"]["template"]["spec"]
        require(
            meta["uid"] == applied["metadata"]["uid"]
            and meta["generation"] == applied["metadata"]["generation"]
            and pod["serviceAccountName"] == "otm-worker"
            and len(pod["containers"]) == 1
            and pod["containers"][0]["image"] == image,
            "worker_replaced",
        )
        status = value.get("status", {})
        return status.get("observedGeneration") == meta["generation"] and all(
            status.get(key) == 1
            for key in ("updatedReplicas", "availableReplicas", "replicas")
        )

    observe(lambda: kube(binding, ca, path), available, "worker_rollout_timeout")
    print("worker_rollout=available", flush=True)


# Only the protected environment supplies the approved package, endpoint and trust anchor.
# Runtime credentials and private TLS material are installed separately by the operator.
def feed_resources(image, config_name, release, environment):
    import ssl

    require(environment in ("staging", "production"), "feed_environment")
    ns = "otm-" + environment
    data = json.loads(release)
    require(
        set(data) == {"environment", "namespace", "image", "root", "ca"}
        and data["environment"] == environment,
        "feed_scope",
    )
    target, package = data["namespace"], data["image"]
    require(re.fullmatch(r"[a-z][a-z0-9-]{0,39}-org-connector", target), "feed_namespace")
    require(
        re.fullmatch(
            r"ghcr\.io/[a-z0-9-]+/" + re.escape(target) + r"@sha256:[0-9a-f]{64}", package
        ),
        "feed_image",
    )
    require(re.fullmatch(r"https://[a-z0-9.-]+/[a-zA-Z0-9_/-]+", data["root"]), "feed_root")
    require(
        re.fullmatch(
            r"-----BEGIN CERTIFICATE-----[a-zA-Z0-9+/=\n]+-----END CERTIFICATE-----\n?", data["ca"]
        ),
        "feed_ca",
    )
    ssl.create_default_context(cadata=data["ca"])
    labels = {"app.kubernetes.io/name": "otm", "app.kubernetes.io/component": "org-feed"}
    spec = pod_spec(image, config_name, "org-feed")
    template = dict(metadata=dict(labels=labels), spec=spec)
    service = configure_feed(template, ns, environment)
    # Project only the application settings and database CA. No browser bindings or Vault access.
    for volume in spec["volumes"]:
        if volume["name"] == "settings":
            volume["configMap"]["items"] = [dict(key="application.toml", path="application.toml")]
        if volume["name"] == "database-ca":
            volume["configMap"] = dict(
                name="otm-database-binding", items=[dict(key="ca.pem", path="ca.crt")]
            )
    receiver = dict(
        apiVersion="apps/v1",
        kind="Deployment",
        metadata=metadata("otm-org-feed", ns, "org-feed"),
        spec=dict(replicas=1, selector=dict(matchLabels=labels), template=template),
    )
    trust = dict(
        apiVersion="v1",
        kind="ConfigMap",
        metadata=metadata("connector-otm-ca", target, "connector"),
        data={"ca.crt": data["ca"]},
    )
    container = dict(
        name="connector",
        image=package,
        args=["submit", "--secret-dir", "/run/fabric"],
        securityContext=spec["containers"][0]["securityContext"],
        resources=dict(
            requests=dict(cpu="100m", memory="128Mi"), limits=dict(cpu="1", memory="512Mi")
        ),
        env=[
            dict(
                name="JOB_NAME",
                valueFrom=dict(
                    fieldRef=dict(fieldPath="metadata.labels['batch.kubernetes.io/job-name']")
                ),
            ),
            dict(name="IMAGE_DIGEST", value=package.split("@")[1]),
            dict(name="ENVIRONMENT", value=environment),
            dict(name="FABRIC_BASE_URL", value=data["root"]),
            dict(
                name="OTM_FEED_URL",
                value=f"https://otm-org-feed.{ns}.svc/internal/v1/organization/feeds",
            ),
            dict(name="OTM_CA_FILE", value="/run/otm/ca.crt"),
        ],
        volumeMounts=[
            dict(name="fabric", mountPath="/run/fabric", readOnly=True),
            dict(name="trust", mountPath="/run/otm", readOnly=True),
            dict(name="client", mountPath="/run/client", readOnly=True),
        ],
    )
    job_pod = dict(
        restartPolicy="Never",
        enableServiceLinks=False,
        automountServiceAccountToken=False,
        nodeSelector=spec["nodeSelector"],
        securityContext=spec["securityContext"],
        imagePullSecrets=[dict(name="connector-ghcr")],
        containers=[container],
        volumes=[
            dict(name="fabric", secret=dict(secretName="connector-fabric", defaultMode=0o440)),
            dict(name="trust", configMap=dict(name="connector-otm-ca")),
            dict(name="client", secret=dict(secretName="connector-client", defaultMode=0o440)),
        ],
    )
    job = dict(
        backoffLimit=0,
        activeDeadlineSeconds=900,
        # Bound terminal Job and pod retention even when the schedule stays suspended.
        ttlSecondsAfterFinished=86400,
        template=dict(metadata=dict(labels=dict(app=target)), spec=job_pod),
    )
    cron = dict(
        apiVersion="batch/v1",
        kind="CronJob",
        metadata=metadata(target, target, "connector"),
        spec=dict(
            schedule="0 3 * * *",
            timeZone="Etc/UTC",
            suspend=True,
            concurrencyPolicy="Forbid",
            startingDeadlineSeconds=900,
            jobTemplate=dict(spec=job),
        ),
    )
    return [
        (f"/api/v1/namespaces/{ns}/services/otm-org-feed", service),
        (f"/apis/apps/v1/namespaces/{ns}/deployments/otm-org-feed", receiver),
        (f"/api/v1/namespaces/{target}/configmaps/connector-otm-ca", trust),
        (f"/apis/batch/v1/namespaces/{target}/cronjobs/{target}", cron),
    ]


# OKE defaults these fields when persisting workload templates. Only tolerate the exact
# values at their expected paths. A new server default must be reviewed before activation.
_FEED_DEFAULTS = {
    "dnsPolicy": "ClusterFirst",
    "schedulerName": "default-scheduler",
    "terminationGracePeriodSeconds": 30,
    "restartPolicy": "Always",
    "serviceAccount": "otm-org-feed",
    "containers/0/terminationMessagePath": "/dev/termination-log",
    "containers/0/terminationMessagePolicy": "File",
    "containers/0/imagePullPolicy": "IfNotPresent",
    "containers/0/env/0/valueFrom/fieldRef/apiVersion": "v1",
    "containers/0/env/4/valueFrom/fieldRef/apiVersion": "v1",
    "containers/0/ports/0/protocol": "TCP",
    "containers/0/readinessProbe/periodSeconds": 10,
    "containers/0/readinessProbe/timeoutSeconds": 1,
    "containers/0/readinessProbe/successThreshold": 1,
    "containers/0/readinessProbe/failureThreshold": 3,
    "volumes/1/configMap/defaultMode": 0o644,
}


# Require exact executable templates including container commands, identity and secret mounts.
# Resource metadata, status and allocated Service addresses are owned by Kubernetes.
def feed_matches(expected, live, path=""):
    if isinstance(expected, dict):
        if not isinstance(live, dict):
            return False
        if path.startswith("spec/jobTemplate") or path.startswith("spec/template"):
            for key in live.keys() - expected.keys():
                location = path + "/" + key
                if location == "spec/jobTemplate/metadata" and live[key] == {}:
                    continue
                prefix = "spec/template/spec/"
                is_job = location.startswith("spec/jobTemplate/")
                if is_job:
                    prefix = "spec/jobTemplate/spec/template/spec/"
                if not location.startswith(prefix):
                    return False
                field = location.removeprefix(prefix)
                if field == "serviceAccount" and is_job:
                    return False
                if field not in _FEED_DEFAULTS or live[key] != _FEED_DEFAULTS[field]:
                    return False
        return all(
            key in live and feed_matches(value, live[key], (path + "/" + key).lstrip("/"))
            for key, value in expected.items()
        )
    if isinstance(expected, list):
        return isinstance(live, list) and len(expected) == len(live) and all(
            feed_matches(value, live[index], f"{path}/{index}")
            for index, value in enumerate(expected)
        )
    return expected == live


# Never run an import as a side effect of deploying the connector.
def deploy_feed(binding, ca, image, config_name, release, environment, *, schedule="preserve"):
    require(schedule in {"preserve", "enable", "pause"}, "feed_schedule")
    resources = feed_resources(image, config_name, release, environment)
    for path, obj in resources:
        old = kube(binding, ca, path)
        if schedule == "enable" or (schedule == "pause" and obj["kind"] == "CronJob"):
            require(old is not None, "feed_not_installed")
        if old is not None:
            meta = old["metadata"]
            require(
                not meta.get("deletionTimestamp")
                and meta.get("labels", {}).get("app.kubernetes.io/managed-by") == "otm-release",
                "foreign_feed",
            )
            if obj["kind"] == "CronJob":
                spec = old["spec"]
                if schedule != "pause":
                    require(not old.get("status", {}).get("active"), "feed_busy")
                if schedule == "preserve":
                    obj["spec"]["suspend"] = spec["suspend"]
                if schedule == "enable":
                    # Resuming during the missed-start window can immediately publish a feed.
                    now = time.gmtime()
                    require(now.tm_hour != 3 or now.tm_min > 15, "feed_catchup")
                    obj["spec"]["suspend"] = spec["suspend"]
            if schedule == "enable":
                require(feed_matches(obj, old), "feed_changed")
                if obj["kind"] == "Deployment":
                    status = old.get("status", {})
                    require(
                        status.get("observedGeneration") == meta["generation"]
                        and status.get("availableReplicas") == status.get("updatedReplicas")
                        == status.get("replicas") == 1,
                        "feed_unavailable",
                    )
            if obj["kind"] == "Service":
                require(
                    old["spec"]["type"] == "ClusterIP" and not old["spec"].get("externalIPs"),
                    "feed_exposed",
                )
            obj["metadata"]["resourceVersion"] = meta["resourceVersion"]
    if schedule != "preserve":
        # Fence the only write against concurrent releases and controller status changes.
        path, cron = resources[-1]
        suspended = schedule == "pause"
        version = cron["metadata"]["resourceVersion"]
        patch = [
            dict(op="test", path="/metadata/resourceVersion", value=version),
            dict(op="replace", path="/spec/suspend", value=suspended),
        ]
        result = kube(binding, ca, path, "PATCH", patch)
        require(result["spec"]["suspend"] is suspended, "feed_schedule")
        return
    for path, obj in resources:
        result = kube(binding, ca, path, "PATCH", obj)
        if obj["kind"] == "Deployment":
            # Only the acknowledged receiver generation can satisfy this rollout.
            def ready(current, expected=result["metadata"]):
                require(
                    current["metadata"]["uid"] == expected["uid"]
                    and current["metadata"]["generation"] == expected["generation"],
                    "feed_changed",
                )
                status = current.get("status", {})
                return (
                    status.get("observedGeneration") == expected["generation"]
                    and status.get("availableReplicas")
                    == status.get("updatedReplicas")
                    == status.get("replicas")
                    == 1
                )

            observe(lambda path=path: kube(binding, ca, path), ready, "feed_unavailable")
        if obj["kind"] == "CronJob":
            require(result["spec"]["suspend"] is obj["spec"]["suspend"], "feed_schedule")


# Fail closed on a retained migration, service drift or a different Deployment owner.
def deploy_application(binding, ca, manifest, image, config_name, *, worker=False):
    existing = kube(binding, ca, SERVICE)
    require(existing is not None, "service_missing")
    require(
        [
            r.get("ip")
            for r in existing.get("status", {})
            .get("loadBalancer", {})
            .get("ingress", [])
        ]
        == [binding["private_ip"]],
        "service_address",
    )
    # Only the first release has a temporary patch grant. Validate the complete proposed
    # listener first and let Kubernetes reject a replaced or concurrently edited Service.
    spec = existing["spec"]
    if spec["externalTrafficPolicy"] == "Cluster" and "healthCheckNodePort" not in spec:
        desired = dict(spec, externalTrafficPolicy="Local", healthCheckNodePort=31081)
        check_service(dict(existing, spec=desired), manifest)
        meta = existing["metadata"]
        existing = kube(
            binding,
            ca,
            SERVICE,
            "PATCH",
            [
                {"op": "test", "path": "/metadata/uid", "value": meta["uid"]},
                {
                    "op": "test",
                    "path": "/metadata/resourceVersion",
                    "value": meta["resourceVersion"],
                },
                {
                    "op": "replace",
                    "path": "/spec/externalTrafficPolicy",
                    "value": "Local",
                },
                {"op": "add", "path": "/spec/healthCheckNodePort", "value": 31081},
            ],
        )
        require(existing["metadata"]["uid"] == meta["uid"], "service_replaced")
    check_service(existing, manifest)
    path = f"/apis/apps/v1/namespaces/{NAMESPACE}/deployments/otm-api"
    current = kube(binding, ca, path)
    obj = api_manifest(image, binding["private_ip"], config_name)
    if current:
        require(
            current["spec"]["selector"] == obj["spec"]["selector"]
            and current["spec"]["template"]["spec"].get("serviceAccountName")
            == "otm-api",
            "foreign_api",
        )
    provision(binding, ca, image, "migrate")
    refreshed = kube(binding, ca, SERVICE)
    require(
        refreshed and refreshed["metadata"]["uid"] == existing["metadata"]["uid"],
        "service_replaced",
    )
    check_service(refreshed, manifest)
    require(
        refreshed["status"]["loadBalancer"]["ingress"]
        == existing["status"]["loadBalancer"]["ingress"],
        "service_address",
    )
    if worker:
        deploy_worker(binding, ca, image, config_name)
    # Status may advance during migrations. Refresh the write fence only for the same release.
    latest = kube(binding, ca, path)
    if current is None:
        require(latest is None, "api_changed")
    else:
        require(
            latest
            and latest["metadata"]["uid"] == current["metadata"]["uid"]
            and latest["metadata"]["generation"] == current["metadata"]["generation"]
            and not latest["metadata"].get("deletionTimestamp")
            and latest["spec"] == current["spec"],
            "api_changed",
        )
        obj["metadata"]["resourceVersion"] = latest["metadata"]["resourceVersion"]
    applied = kube(binding, ca, path, "PATCH", obj)

    # Observe only the exact acknowledged generation and digest.
    def ready(v):
        require(
            v["metadata"]["uid"] == applied["metadata"]["uid"]
            and v["metadata"]["generation"] == applied["metadata"]["generation"],
            "api_replaced",
        )
        containers = v["spec"]["template"]["spec"]["containers"]
        require(len(containers) == 1 and containers[0]["image"] == image, "api_image")
        status = v.get("status", {})
        return status.get("observedGeneration") == v["metadata"]["generation"] and all(
            status.get(k) == obj["spec"]["replicas"]
            for k in ("updatedReplicas", "availableReplicas", "replicas")
        )

    observe(lambda: kube(binding, ca, path), ready, "api_rollout_timeout")
    print("api_rollout=verified", flush=True)


# Verify controller assignment and rollout status independently; retain the Service across cleanup.
def deploy(binding, ca, manifest, mode, image):
    current = kube(binding, ca, DEPLOYMENT)
    if current:
        require(current["metadata"]["labels"].get(OWNER) == NAME, "foreign_workload")
    if mode == "remove-probe":
        if current:
            kube(
                binding,
                ca,
                DEPLOYMENT,
                "DELETE",
                {
                    "apiVersion": "v1",
                    "kind": "DeleteOptions",
                    "propagationPolicy": "Foreground",
                    "preconditions": {"uid": current["metadata"]["uid"]},
                },
            )
            observe(
                lambda: {"absent": kube(binding, ca, DEPLOYMENT) is None},
                lambda v: v["absent"],
                "cleanup_timeout",
            )
        return
    existing = kube(binding, ca, SERVICE)
    if existing is None:
        existing = kube(binding, ca, SERVICE, "PATCH", manifest)
    check_service(existing, manifest)
    obj = workload(image, "v2" if mode == "upgrade-probe" else "v1")
    if current:
        obj["metadata"]["resourceVersion"] = current["metadata"]["resourceVersion"]
    applied = kube(binding, ca, DEPLOYMENT, "PATCH", obj)
    observe(
        lambda: kube(binding, ca, DEPLOYMENT),
        lambda v: (
            v["metadata"]["uid"] == applied["metadata"]["uid"]
            and v.get("status", {}).get("observedGeneration")
            == applied["metadata"]["generation"]
            and all(
                v["status"].get(k) == 2
                for k in ["updatedReplicas", "availableReplicas", "replicas"]
            )
        ),
        "rollout_timeout",
    )
    observe(
        lambda: kube(binding, ca, SERVICE),
        lambda v: (
            v["metadata"]["uid"] == existing["metadata"]["uid"]
            and v["spec"] == existing["spec"]
            and [
                r.get("ip")
                for r in v.get("status", {}).get("loadBalancer", {}).get("ingress", [])
            ]
            == [binding["private_ip"]]
        ),
        "flb_timeout",
    )


# Identify only this run's ingress receipt. A cleanup dispatch may reconcile an interrupted run.
def owned_rules(net, nsg, marker):
    items = []
    page = None
    for _ in range(20):
        response = retry_refresh_read(
            lambda page=page: net.list_network_security_group_security_rules(
                nsg,
                direction="INGRESS",
                page=page,
                retry_strategy=oci.retry.NoneRetryStrategy(),
            ),
            lambda: require(bool(nsg and marker), "missing_target"),
        )
        items.extend(response.data)
        page = response.next_page
        if not page:
            break
    else:
        raise ScopeError("admission_page_limit")
    owned = []
    for rule in items:
        if rule.description != marker:
            continue
        port = rule.tcp_options.destination_port_range
        require(
            rule.protocol == "6"
            and port.min == port.max == 6443
            and ipaddress.IPv4Network(rule.source).prefixlen == 32
            and rule.source_type == "CIDR_BLOCK"
            and not rule.is_stateless,
            "admission_drift",
        )
        owned.append(rule.id)
    require(len(owned) <= 1, "ambiguous_admission")
    return owned


# Delete only a verified one-run admission. Never remove a foreign or changed rule.
def cleanup(net, nsg, marker, expected=None):
    ids = owned_rules(net, nsg, marker)
    if expected:
        require(ids == [expected], "admission_changed")
    if ids:
        net.remove_network_security_group_security_rules(
            nsg,
            oci.core.models.RemoveNetworkSecurityGroupSecurityRulesDetails(
                security_rule_ids=ids
            ),
        )
        observe(
            lambda: {"ids": owned_rules(net, nsg, marker)},
            lambda v: not v["ids"],
            "cleanup_unverified",
        )
    print("runner_admission=closed", flush=True)


# Use a bounded HTTPS lookup from the runner itself. Do not put its address into logs.
def runner_ip():
    r = requests.get("https://checkip.amazonaws.com", timeout=8, allow_redirects=False)
    addr = ipaddress.IPv4Address(r.text.strip())
    require(r.status_code == 200 and addr.is_global, "runner_address")
    return str(addr) + "/32"


# Refuse admission outside the verified staging cluster's dedicated deployment group.
def admit(net, nsg, marker):
    require(not owned_rules(net, nsg, marker), "admission_exists")
    m = oci.core.models
    port = m.PortRange(min=6443, max=6443)
    rule = m.AddSecurityRuleDetails(
        direction="INGRESS",
        description=marker,
        source=runner_ip(),
        source_type="CIDR_BLOCK",
        protocol="6",
        is_stateless=False,
        tcp_options=m.TcpOptions(destination_port_range=port),
    )
    added = net.add_network_security_group_security_rules(
        nsg, m.AddNetworkSecurityGroupSecurityRulesDetails(security_rules=[rule])
    ).data.security_rules
    require(len(added) == 1, "admission_receipt")
    observe(
        lambda: owned_rules(net, nsg, marker),
        lambda ids: ids == [added[0].id],
        "admission_unverified",
    )
    return added[0].id


# Freeze the RPST so the SDK cannot transparently refresh and resend a 401 mutation.
def client_options(credentials):
    token = Path(credentials["OCI_RESOURCE_PRINCIPAL_RPST"]).read_text()
    key = oci.signer.load_private_key_from_file(
        credentials["OCI_RESOURCE_PRINCIPAL_PRIVATE_PEM"]
    )
    return {
        "signer": oci.auth.signers.SecurityTokenSigner(token, key),
        "log_requests": False,
        "timeout": (3, 10),
        "retry_strategy": oci.retry.NoneRetryStrategy(),
    }


# Use the existing protected infrastructure exchange solely for runner admission and readback.
def clients(directory, inputs, values, binding):
    target = inputs["target"]
    print("stage=federation", flush=True)
    credentials = infra.federate(directory, target, "staging", values)
    region = target["region"]
    opts = client_options(credentials)
    net = oci.core.VirtualNetworkClient({"region": region}, **opts)
    ce = oci.container_engine.ContainerEngineClient({"region": region}, **opts)
    print("stage=cluster_read", flush=True)
    cl = retry_refresh_read(
        lambda: ce.get_cluster(binding["cluster"]),
        lambda: require(
            binding["compartment"] == values["OTM_HOSTING_COMPARTMENT_OCID"],
            "compartment",
        ),
    ).data
    print("stage=nsg_read", flush=True)
    group = retry_refresh_read(
        lambda: net.get_network_security_group(binding["deployment_nsg"]),
        lambda: require(
            binding["deployment_nsg"] in cl.endpoint_config.nsg_ids, "deployment_nsg"
        ),
    ).data
    require(
        cl.name == "otm-staging"
        and cl.lifecycle_state == "ACTIVE"
        and cl.compartment_id == group.compartment_id == binding["compartment"]
        and group.display_name == "otm-staging-deployment"
        and group.vcn_id == cl.vcn_id
        and group.id in cl.endpoint_config.nsg_ids
        and binding["endpoint"] == "https://" + cl.endpoints.public_endpoint
        and cl.options.service_lb_subnet_ids == [binding["subnet"]],
        "cluster_binding",
    )
    return net


# Check the API server from this runner after the network change without retrying any writes.
def connected(endpoint):
    try:
        with socket.create_connection(
            (endpoint.removeprefix("https://").split(":")[0], 6443), timeout=4
        ):
            return True
    except OSError:
        return False


# Require the independent hosted runner to be denied before sending any HTTP requests.
def verify_perimeter(host):
    require(
        re.fullmatch(
            r"[a-z0-9-]+\.apigateway\.us-ashburn-1\.oci\.customer-oci\.com", host
        ),
        "gateway_hostname",
    )
    address = socket.gethostbyname(host)
    require(ipaddress.IPv4Address(address).is_global, "gateway_address")
    for port in (80, 443):
        try:
            with socket.create_connection((address, port), timeout=5):
                raise ScopeError("unexpected_gateway_access")
        except (TimeoutError, ConnectionRefusedError):
            continue
    print("runner_gateway=denied", flush=True)


# Emit only reviewed setting names. No values, lengths or provider payloads enter diagnostics.
def validate_settings(values):
    fields = (
        "OTM_STAGING_INGRESS",
        "OTM_HOSTING_COMPARTMENT_OCID",
        "OTM_INFRASTRUCTURE_INPUTS_JSON",
        "OTM_INFRA_IDENTITY_DOMAIN_URL",
        "OTM_INFRA_CLIENT_ID",
        "OTM_INFRA_CLIENT_SECRET",
    )
    missing = [key for key in fields if not values.get(key)]
    if missing:
        print("missing_staging_inputs=" + ",".join(missing), flush=True)
        raise ScopeError("missing_inputs")


# Bound every invocation to one protected environment, current workflow and immutable target.
def run(values):
    require(
        values["GITHUB_REPOSITORY"] == REPOSITORY
        and values["GITHUB_REPOSITORY_ID"] == "1447218976",
        "repository",
    )
    print("stage=protected_context", flush=True)
    validate_settings(values)
    inputs = infra.context(
        "staging",
        "infrastructure",
        values,
        verify_exchange=values["OTM_PROBE_MODE"] == "close-admission",
    )
    print("stage=service_binding", flush=True)
    binding = infra.decode_json(values["OTM_STAGING_INGRESS"])
    manifest = service(binding, values["OTM_HOSTING_COMPARTMENT_OCID"])
    mode = values["OTM_PROBE_MODE"]
    require(
        mode
        in {
            "deploy-probe",
            "upgrade-probe",
            "remove-probe",
            "close-admission",
            "bootstrap-database",
            "deploy-application",
            "deploy-feed",
        },
        "mode",
    )
    receipt = (
        values["OTM_ADMISSION_RECEIPT"]
        if mode == "close-admission"
        else values["GITHUB_RUN_ID"] + "-" + values["GITHUB_RUN_ATTEMPT"]
    )
    require(re.fullmatch(r"[1-9][0-9]{0,19}-[1-9][0-9]{0,5}", receipt), "receipt")
    marker = "otm-staging-ingress-" + receipt
    nsg = binding["deployment_nsg"]
    image = None
    if mode in {"deploy-probe", "upgrade-probe"}:
        verify_perimeter(binding["hostname"])
        print("stage=verify_release", flush=True)
        report = verify_run(
            repository=REPOSITORY, run_id=BUILD, staging_fingerprint=FINGERPRINT
        )
        require(report["staging_eligibility"] == "eligible", "eligibility")
        image = "ghcr.io/" + REPOSITORY + "@" + report["image_digest"]
    if mode in {"deploy-application","deploy-feed"}:
        config_name = application_binding(values)
    if mode in {"bootstrap-database", "deploy-application","deploy-feed"}:
        build = values["OTM_DATABASE_BUILD"]
        fingerprint = values["OTM_DATABASE_FINGERPRINT"]
        require(
            re.fullmatch(r"[1-9][0-9]{0,19}", build)
            and re.fullmatch("[0-9a-f]{64}", fingerprint),
            "database_release",
        )
        report = verify_run(
            repository=REPOSITORY, run_id=int(build), staging_fingerprint=fingerprint
        )
        require(
            report["staging_eligibility"] == "eligible"
            and report["source_sha"] == values["GITHUB_SHA"],
            "database_eligibility",
        )
        image = "ghcr.io/" + REPOSITORY + "@" + report["image_digest"]
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        print("stage=cluster_binding", flush=True)
        net = clients(folder, inputs, values, binding)
        if mode == "close-admission":
            cleanup(net, nsg, marker)
            return
        print("stage=issuer_keys", flush=True)
        binding["issuer_keys"] = infra.request_json(ISSUER + "/.well-known/jwks", {})[
            "keys"
        ]
        ca = folder / "cluster.pem"
        ca.write_bytes(base64.b64decode(binding["ca"], validate=True))
        # Signal the fallback step before egress, including interruption during the first write.
        with Path(values["GITHUB_OUTPUT"]).open("a") as output:
            output.write("admission_started=true\n")
        print("stage=admission", flush=True)
        expected = None
        try:
            expected = admit(net, nsg, marker)
            observe(lambda: connected(binding["endpoint"]), bool, "runner_unreachable")
            print("stage=rbac", flush=True)
            verify_role(binding, ca)
            print("stage=workload", flush=True)
            if mode == "bootstrap-database":
                provision(binding, ca, image)
            elif mode == "deploy-feed":
                deploy_feed(
                    binding, ca, image, config_name, values["OTM_FEED_RELEASE"], "staging",
                    schedule=values.get("OTM_FEED_SCHEDULE", "preserve"),
                )
            elif mode == "deploy-application":
                worker = values.get("OTM_WORKER_ENABLED", "false")
                require(worker in {"true", "false"}, "worker_setting")
                deploy_application(
                    binding, ca, manifest, image, config_name, worker=worker == "true"
                )
            else:
                deploy(binding, ca, manifest, mode, image)
        finally:
            cleanup(net, nsg, marker, expected)
    print("staging_probe=complete", flush=True)


if __name__ == "__main__":
    try:
        signal.signal(signal.SIGTERM, interrupted)
        run(os.environ)
    except Exception as exc:
        # Never echo provider bodies, private settings, headers or an arbitrary exception string.
        if isinstance(exc, oci.exceptions.ServiceError):
            print("oci_http_status=" + str(int(exc.status)), flush=True)
        reason = (
            str(exc)
            if isinstance(exc, ScopeError) and re.fullmatch("[a-z_0-9]{1,45}", str(exc))
            else type(exc).__name__
        )
        print("staging_probe=failed code=" + reason)
        raise SystemExit(1) from None
