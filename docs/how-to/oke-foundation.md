# Enhanced OKE and worker bootstrap

**Implemented source; live qualification Pending.** The platform roots now compose network and
Enhanced OKE and [managed PostgreSQL](managed-postgresql.md) resources. No OCI cluster, VM,
database or application was created during these source slices. Database provisioning needs approved
private Vault references and explicit UTC windows. [Scoped workload IAM/token projection](oke-workload-identity.md) and optional [held managed gateway source](managed-ingress.md) are implemented. Full service launch, activation, deployment/promotion workflows and live qualification remain separate work. Keep the running local Forge instance unchanged.

For version variables, automatic image resolution and exact staging selection, use the
[platform version guide](platform-versions.md).

## Cluster and worker configuration

The shared hosted defaults are three E5 Flex workers with 1 OCPU (two vCPUs) and 8 GiB each.
Both roots use identical sizing for promotion. Development has no managed node pool.
For the A1 migration review the existing pool update, its new workers name, exact x86 image,
IMDSv2 requirement and unchanged private bootstrap. The change from zero to `0%` unavailable
requests instance replacement with a one-node surge through OCI provider 9.15. Verify the
cycling work request and each instance independently. A changed pool template alone is insufficient.

Before cycling, remove the disposable ARM probe through its workflow after operator inspection.
Retain the Service. After cycling require all three nodes Ready on `linux/amd64`, one per AD,
with the reviewed image, E5 sizing, legacy metadata disabled and sensor verified. Verify a signed
AMD64 release and update the probe digest binding before redeploying. Keep the old ARM artifacts
for inspection only once E5 is active. Stop on failed drain or health checks.


`infra/modules/oke` creates one `ENHANCED_CLUSTER` and one managed `VM.Standard.E5.Flex` node pool.
The Kubernetes API endpoint has a public IP, uses the API subnet and attaches both API and
deployment NSGs. Its subnet uses the internet gateway without a service-gateway route, avoiding
OCI's documented asymmetric-routing problem on public subnets. Nodes and pods attach their exact
private subnets/NSGs; the database subnet remains private. IPv6 is disabled throughout.

`OTM_ALLOWED_CIDRS` supplies the same approved human sources for app HTTPS, recovery-console
policy and Kubernetes TCP6443. The deployment NSG has no Terraform-managed admission rule. The [staging qualification job](managed-ingress.md)
may add only its temporary runner `/32` on TCP6443 and must clean it up on completion,
failure and interruption. It must not modify the human rule, app/recovery variable or authorize the
whole published GitHub runner range. Static dedicated runner egress is an alternative. Live evidence belongs in the qualification manifest. OCI IAM, Kubernetes RBAC and valid credentials remain required.

The platform root takes `oke_kubernetes_version` from the protected Actions variable. It injects
that into the module's `oke.kubernetes_version`; do not maintain a second nested root version.
The `oke` configuration otherwise has these fields, requiring staging qualification:

| Field | Meaning and bounds |
| --- | --- |
| `kubernetes_version` | Required exact `vMAJOR.MINOR.PATCH`; review newest GA supported in target region, then pin; never resolve floating latest during apply |
| `node_os_major` | Explicit Oracle Linux major `8` or `9`. Staging defaults to `9`. Production uses the major recorded in its approved staging image handoff. |
| `availability_domains` | Required 1–3 distinct tenancy-specific AD names, checked against discovery; each placement includes all three fault domains |
| `node_count` | Integer3–9, default3; node distribution/capacity and one-node-loss behavior require live tests |
| `node_ocpus` | Integer1–8 per node, default1 |
| `node_memory_gib` | RAM8–64GiB per node, default8, constrained to at most64GiB/OCPU |
| `boot_volume_gib` | Integer50–500GiB per node, default50; OS/images only, not the managed database |
| `max_pods_per_node` | Integer1–31, default31; pod subnet must accommodate the whole pool plus one surge node and reserved addressing |
| `services_cidr` | Canonical private IPv4 `/16`–`/24`, default `10.96.0.0/16`; must not overlap VCN; independently check enterprise routes |

Cluster options use the pinned OCI region and omit the optional compartment filter. Node-pool
options use the same region and the approved hosting compartment. The hosted workflow grant
permits compartment inspection for that exact catalog operation. Availability-domain discovery
and resource operations also use the hosting compartment. Cluster options must include the
selected patch and VCN-native CNI. Node-pool options filter the exact version and x86_64 architecture.
Compute verifies E5, the Oracle Linux major and available state.
The unique newest eligible image is resolved by parsed creation timestamp. Missing/malformed/ambiguous
catalogs fail closed. Production requires the whole staging-qualified selection and revalidates
eligibility instead of silently choosing a newer image. Preserve the approved saved plan. See the
[selection algorithm and provenance boundary](platform-versions.md) for the exact contract.
These capability checks do not establish GA status, Falcon compatibility, image hardening or E5
capacity. Review [supported OKE versions](https://docs.oracle.com/en-us/iaas/Content/ContEng/Concepts/contengaboutk8sversions.htm)
at qualification time; no live discovery was performed during this source checkpoint.

Node metadata hardcodes `areLegacyImdsEndpointsDisabled = "true"` at launch, following
[OCI's OKE IMDS guidance](https://docs.oracle.com/en-us/iaas/Content/ContEng/Tasks/contengconfiguringimds.htm).
There is no public node/pod address, supplied SSH key or arbitrary metadata override. Paravirtualized
attachments request encryption in transit; service-managed encryption is the initial configuration,
with no speculative customer KMS dependency. Live compute options/metadata must confirm enforcement.

Changes to images, versions or bootstrap use explicit `INSTANCE_REPLACE` cycling with one surge
node, zero unavailable, a 30-minute non-forced drain and no force delete/action. This is a rolling
replacement request, not a zero-downtime guarantee. Staging must prove work draining, capacity,
disruption budgets and new-node initialization. The cluster has `prevent_destroy`; the native
negative journey checks that replacement is blocked. Privileged direct OCI changes/configuration
removal are outside that Terraform guard. See [OCI node replacement](https://docs.oracle.com/en-us/iaas/Content/ContEng/Tasks/replace-worker-node-top.htm).

## Operator-owned cloud-init and Falcon

Set custom cloud-init in the hosted GitHub Environment variable `OTM_WORKER_CLOUD_INIT`.
The infrastructure workflow reads it in memory from the GitHub API. Omitting the variable uses
OCI’s native OKE bootstrap with IMDSv1 still disabled. A malformed supplied script fails planning.
The module accepts only
plain Bash starting with `#!/bin/bash` and a newline, no NULs, with encoded base64 length at most
16,384 bytes (12KiB raw UTF8). This leaves room under OCI's combined metadata limit; actual OKE-added
metadata size still needs live qualification. Do not include credentials or real installer URLs in
repository examples/tests. Public fixtures contain only harmless synthetic scripts.

The script is privileged operator code. It must retain the documented OKE bootstrap retrieval and
execution, using IMDSv2, as well as the approved private sensor installation. Review `set -euo pipefail`,
bounded TLS-verified downloads, safe temporary paths, integrity/version validation and exit status.
Avoid shell tracing and verbose download output that could expose credential-bearing URLs. A
pre-authenticated Object Storage URL is a bearer credential; keep its scope/expiry controlled and
do not publish it. The reference installer supplied privately is not copied, fetched or executed by
this implementation.

**The sensor's x86_64 support is unknown.** Before deploying application workloads, qualify the
private installer and sensor on E5 with the pinned OKE image/kernel; verify service startup,
management-console registration, health and recreation on replacement nodes. An OKE Ready node
does not prove Falcon is healthy. The supplied reference sequence starts OKE before sensor setup,
so a node may join before installation finishes. Staging acceptance must account for that interval;
do not claim this source enforces sensor-before-join. This remains a production go-live prerequisite.
The same interval affects existing workloads during replacement and scale-out, so initial staging
success does not establish continuous sensor-before-workload protection. Verify every new node;
any stronger scheduling gate or reordered bootstrap must be reviewed and qualified separately.

Assign an infrastructure owner to installer credential expiry. That owner must refresh the private
script/secret before its PAR expires, review the new candidate and test it in staging, accounting
for unplanned node recreation as well as scheduled cycling. A successful earlier install does not
make an expired download credential usable for replacement nodes. Prefer an approved immutable or
integrity-checked installer and record its lifecycle privately.

From a trusted environment already holding the secret, render a private candidate:

Use the operator/infra runner's pinned Python environment with `/bin/bash` available. This offline
helper is not invoked by the API/worker and does not require adding Bash to the minimal app image.

```sh
uv run --project backend python -m otm.worker_bootstrap_release \
  --output /absolute/private/path/worker.tfvars.json
```

The renderer bounds/validates the script and runs `/bin/bash --noprofile --norc -n` with script bytes
on stdin and Bash startup-file variables disabled. It **does not execute the installer**. Syntax
checking has a five-second limit, and errors are fixed/non-disclosing. Valid input exclusively creates
a new owner-only `0600` JSON file; existing files/symlinks are refused. Its receipt contains only a
SHA256 fingerprint, not the script or download URL. Syntax/fingerprint validation does not prove the
script's safety, bootstrap semantics, downloaded content or runtime success.

Set the variable from a private operator shell:

```sh
# Run only in a private operator shell, with a private local script file.
gh variable set OTM_WORKER_CLOUD_INIT --env staging < "$OTM_PRIVATE_WORKER_SCRIPT"
```

Set production’s variable separately. Keep the script, encoded value, binary plan, state and
node console diagnostics private. The standard installer download can print its URL into node
cloud-init output. Do not export raw node logs to Actions.

## Access and qualification

### Prior OKE/cloud-init source verification — 13 November 2026

Before the image-resolution follow-up, seven native Terraform suites passed: 19 bootstrap, 23 network, 16 OKE and 10 platform-root
cases. Both state-bucket and cluster replacement negative journeys reject destruction for the
expected lifecycle reason. Backend unit-only validation passes 2,446 tests without skips and
95.14% complete-source line coverage; the worker-input renderer has 100% line/branch coverage.
Lint, inline-purpose, publication, credential and Bandit checks pass. Independent security review
approved only the two exact B404/B603 exceptions for the fixed nonexecuting Bash parser; no global
scanner rule was disabled. Documentation and independent design reviews retain the live gaps above.
Complete required PostgreSQL/browser/frontend and other milestone gates still precede the combined
milestone PR. No saved Forge snapshot, real script, OCI resource or hosted deployment was changed.

After approved staging provisioning and OCI/Kubernetes grants, Lens and kubectl can reach the public
API directly from an approved source. Generate an environment-specific kubeconfig using OCI's
supported CLI flow; retain certificate verification and short-lived authentication. The local Forge
recovery administrator is not an OCI/Kubernetes administrator. The PostgreSQL Bastion is separate
from Kubernetes access. No private runner
is required for the approved public endpoint design. Application builds remain standard hosted CI;
production deployment authority is limited to reviewed environment-bound jobs.

Use the [traffic matrix](oke-network-traffic.md), [network/state procedures](network-foundation.md)
and [pending OKE/sensor qualification](real-oci-test-manifest.md#enhanced-oke-and-worker-bootstrap).
[Workload IAM/token projection](oke-workload-identity.md), held [application manifests](kubernetes-workloads.md) and optional [private FLB backend/health rules](managed-ingress.md) exist as source. Hosted schedules, deployment admission cleanup, full launch composition and actual provider/service behavior remain separate implementation/qualification work.
