# Kubernetes workload bundle

The renderer produces **disabled review manifests**. The [hosted startup foundation](hosted-startup.md)
implements API, worker, readiness and migration mechanics. Full hosted Vault and OCI composition
and staging qualification are required before activation. Rendering and validation run locally
against synthetic settings.

## What the bundle contains

`backend/src/otm/kubernetes_release.py` generates standard Kubernetes JSON (`v1/List`). JSON is
accepted by Kubernetes tooling; there is no Helm dependency, custom controller or separate template
language. The renderer reuses the existing strict application/release settings validator.

| Resource | Purpose |
| --- | --- |
| One immutable ConfigMap | Exact nonsecret application.toml, named with its content hash |
| Three ServiceAccounts | API, worker and migration identities, with token automount disabled and no RBAC grants |
| API Deployment | Zero replicas; rolling-update contract, port 8080 and process/readiness probe contracts |
| Worker Deployment | Zero replicas; Recreate avoids overlapping old/new workers during rollout |
| Migration Job | Suspended, one completion/parallelism, no automatic retry, ten-minute deadline |
| Optional internal receiver | Dedicated ServiceAccount, zero-replica Deployment and HTTPS ClusterIP Service |
| API ClusterIP Service | Internal-only port 8080; no public load balancer or ingress |
| Network boundary | OCI NSGs only in V1; no NetworkPolicy or pod policy engine |

The base eight resources are namespaced: `otm-staging` or `otm-production`, selected independently of the
submitted settings. The environments still live in separate OCI tenancies/clusters. The platform
must create the namespaces and enforce Restricted Pod Security admission; the bundle grants no
cluster-wide privileges and does not claim that namespace admission enforcement already exists.

The base API/worker/migration containers explicitly override the image command with a fixed
`OTM_HOSTED_RUNTIME_NOT_QUALIFIED` failure. This is a temporary source-stage hold, not an activation
flag or new application subsystem. The held command still exits if someone scales a Deployment
or unsuspends the Job. Remove the hold as part of the qualified hosted rollout.

## Image, settings and credentials

Supply one registry-qualified `repository@sha256:<64 lowercase hex>` reference. Mutable tags are
rejected. All three roles use that exact image. Registry credentials, image provenance, tested AMD64
platform identity, production acceptance and live pull permissions still require delivery integration;
digest syntax alone proves none of them.

Settings must pass the existing staging/production release gate: matching environment, no local
server settings, required recovery-network policy and existing testing-email/SMTP rules. ConfigMaps
contain no credential values; unknown settings are rejected. Rendered output still contains private
operational settings such as approved networks and contacts: keep it local/private and out of public
CI artifacts. The CLI prints only a bundle hash and held status. It creates a new mode0600 file and
refuses existing outputs or output symlinks.

The settings hash names an immutable ConfigMap and appears on every consuming pod template, together
with an image/settings/environment release hash. A settings change therefore selects a new mount and
pod revision while retaining the image. Existing pods retain their old immutable settings. Do not
remove old ConfigMaps until old consumers/jobs have drained and rollback retention is satisfied.
The migration Job name is release-specific; repeated renders of the same candidate have the same
identity. Reapplying a Job is not permission to rerun a failed or already completed migration.

| Role | Required Secret reference | Key |
| --- | --- | --- |
| API | otm-api-database | url |
| Worker | otm-worker-database | url |
| Migration | otm-migration-database | url |

Only that role's credential reference enters each pod. No Secret object/value or migration credential
is copied into API/worker manifests. The `otm-database-ca` ConfigMap must supply `ca.crt`; mounts are
read-only at `/etc/otm-ca`. `OTM_DATABASE_CA_FILE` and `OTM_DATABASE_URL` are inputs to the future hosted
composition, which must enforce verify-full TLS and qualified least-privilege DB roles. Naming a
Secret does not create a DB login, connect Vault, encrypt Kubernetes storage or prove TLS enforcement.
Full Vault service composition and registry pull credentials remain pending.
[Explicit OCI workload token projection and read IAM](oke-workload-identity.md) are implemented as source; live qualification and network allows remain pending. No broad Secret-read RBAC or automatic token/fallback credentials are introduced.

## Pod security and initial sizing

Containers run as UID/GID 10001, non-root, with RuntimeDefault seccomp, all capabilities dropped,
privilege escalation disabled and a read-only root filesystem. Only the pod-local `/run/otm` temporary directory is writable
through a64Mi emptyDir, with TMPDIR and fsGroup10001 explicitly set. No host networking, privileged pod, hostPath or Docker socket is requested.
Scheduling selects Linux AMD64 nodes. The workload bundle never launches or changes a VM or IMDS.

| Role | CPU request / limit | Memory request / limit | Termination grace |
| --- | --- | --- | --- |
| API | 250m /1500m | 512Mi /1Gi | 120seconds |
| Worker | 500m /2CPUs | 512Mi /1Gi | 300seconds |
| Migration | 250m /1CPU | 256Mi /512Mi | 120seconds |

These are starting pod budgets, not measured capacity guarantees. The live staging rollout targets three API pods, one per worker. The held production preview still targets two API replicas and two worker pods with one
execution slot each. Their node/database sizing, software versions, pod budgets and security/rollout
controls match; qualify node-loss/surge headroom and both workers together in staging. The preview
Deployment annotations record target-replicas=2 for each role; actual replicas remain zero. The source bundle remains at zero. Authentication memory, database pools, worker
concurrency and total node allocatable resources must be measured together before activation.

`/health/live` is process-only. The [implemented startup mechanics](hosted-startup.md) provide
`/health/ready` with a bounded DB/schema/role check; deployed composition still needs qualification. Liveness must not
restart healthy processes merely because OCI or the database is temporarily unavailable. Worker
process exit is handled by Kubernetes; no fake import-only or database-only heartbeat probe claims
job progress. Worker stall monitoring and actual graceful Procrastinate drain must be qualified.
Termination grace alone does not prove safe shutdown, external-effect reconciliation or handoff.

## Render and validate locally

This is source inspection; no OCI tenancy or kubeconfig is needed. From the repository root, prepare
a private reviewed staging settings candidate using the existing release renderer. Set
`OTM_ALLOWED_CIDRS` privately and `OTM_IMAGE_DIGEST` to the selected digest-qualified image
reference; neither variable is supplied by an untrusted pull request.

```sh
umask 077
mkdir -p .local-dev/kubernetes
uv run --project backend otm-validate-release \
  --config backend/config/staging.application.toml \
  --expected-environment staging --release-kind application \
  --render-recovery-console-from-env .local-dev/kubernetes/staging.application.toml
uv run --project backend python -m otm.kubernetes_release \
  --config .local-dev/kubernetes/staging.application.toml \
  --expected-environment staging --image "$OTM_IMAGE_DIGEST" \
  --output .local-dev/kubernetes/staging.bundle.json
```

Inspect that private file in an editor. Do not publish its content or run kubectl apply. Rendering
fails if the output already exists; choose a new path for another candidate. Production rendering
uses its own reviewed production settings and independent `--expected-environment production`.

Run the synthetic automated checks:

```sh
uv run --project backend pytest -q backend/tests/test_kubernetes_release.py backend/tests/test_kubernetes_schema_check.py
uv run --project backend python scripts/check_kubernetes_bundle.py
```

The second command uses a uniquely owned disposable Docker container, not a new app instance or
Kubernetes cluster. It validates 54 synthetic resources across simulated, OCI and OCI with internal receiver candidates in both environments against strict Kubernetes 1.37.1 schemas and
requires rejection of one deliberately invalid Deployment field. Missing/skipped schemas, tool/network
failure and unexpected results fail the check. It accesses the public registry/schema service, with
normal TLS verification; it never receives operator settings or cloud credentials. Containers and
synthetic files are removed after each run. A schema pass is not API-server admission, CNI behavior,
OKE support for that patch or successful deployment.

The validator image version/digest lives in `tools/kubeconform/Dockerfile`, separately from the app
runtime and covered by the grouped weekly Dependabot image-update proposals. The existing required
Checkpoint documentation/contracts job runs this native schema gate on every build. Python unit
coverage includes the renderer; script regressions verify failure and negative-control enforcement.

## Before activation

Qualify the [implemented startup mechanics](hosted-startup.md), managed PostgreSQL TLS/role separation and migrations,
Vault/identity/registry integration, permitted DNS/DB/OCI/SMTP/ingress network paths and Pod Security
admission. Add API availability protection for the qualified active topology. Then rehearse migration
ownership, worker drain, identical two-API/two-worker/one-slot-per-worker staging and production behavior,
settings/app rollback and strict trusted-proxy/TLS
handling in staging. A separate delivery workflow must promote the exact accepted image/configuration
with human production approval. No apply, GitHub federation or release promotion is implemented here.

See [hosted administration](hosted-administration.md),
[environment/promotion design](../engineering-design/24-environments-and-promotion.md) and
[the real OCI qualification manifest](real-oci-test-manifest.md#hosted-kubernetes-workloads).

References: [Pod Security Standards](https://kubernetes.io/docs/concepts/security/pod-security-standards/),
[Deployments](https://kubernetes.io/docs/concepts/workloads/controllers/deployment/),
[Jobs](https://kubernetes.io/docs/concepts/workloads/controllers/job/),
[ConfigMaps](https://kubernetes.io/docs/concepts/configuration/configmap/),
[Kubeconform](https://github.com/yannh/kubeconform).


## Source qualification — 13 November 2026

The target for this historical qualification was Kubernetes 1.37.0, with matching staging/production activation
annotations of two API and two one-slot workers; actual replicas remain zero. All94 focused
bundle/schema/update/version/handoff unit cases passed. The complete backend unit suite passed2,641
cases without failures/errors/skips and95.27% complete-source line coverage across189 files. Native
Kubeconform0.8.0 passed18 strict resource validations plus the required invalid-field rejection.
All137 mocked Terraform cases and five negative replacement guards passed with the1.37.0 fixtures.

Inline-purpose, full backend/scripts Ruff, Bandit, documentation/contract, publication, credential
and whitespace checks passed. Independent documentation and security reviews passed, including
worker-topology parity and scoped fixed-argv subprocess scan annotations. No UI/DB/runtime process
changed; no OCI call, Kubernetes apply, migration execution or saved8443 publication occurred. The
full PostgreSQL/Playwright integration suite was not rerun for this source-only slice; complete
milestone/PR gates and the listed hosted qualification remain required before release.


The [14 November NSG-only decision](nsg-only-networking.md) supersedes earlier NetworkPolicy intent. Current bundles have eight resources; dated validation receipts below/above retain their historical counts.

## Ingress

Terraform provisions the [gateway](managed-ingress.md) and OKE manages the private load balancer. The held bundle keeps its internal Service. Deploy the separate private LoadBalancer Service from the Terraform handoff only after approval.


## Internal organization receiver

After migration 0083, refresh the [browser API grants](../../infra/postgresql/hosted-organization-api-grants.sql).
Provision a separate non-owner, non-inheriting login `otm_org_feed` without role memberships.
Apply [receiver grants](../../infra/postgresql/hosted-organization-feed-grants.sql) as table owner.
Provide the verified PostgreSQL URL as key `url` of Secret `otm-org-feed-database` and a Service
DNS certificate and key as `tls.crt` and `tls.key` of Secret `otm-org-feed-tls` in the application namespace.
Include the dedicated connector client CA as `client-ca.crt` in the same Secret. Only the
operator installs credentials. Use [the connector release procedure](#release-the-organization-connector).

Pass `--org-feed` to the existing bundle command with a complete hosted profile including
`local_auth.workspace_id` and `hosted.organization_source`. The optional zero-replica Deployment
runs `python -m otm.hosted_runtime org-feed` with the application config and expected environment.
The Downward API supplies `status.podIP` as `OTM_FEED_POD_IP`. The listener binds only that
address. Missing, malformed, wildcard, loopback, multicast and IPv4-mapped IPv6 addresses fail
startup. Its dedicated ClusterIP Service exposes HTTPS 443 to container port 8443. Keep the Service
and pod addresses reachable only from the trusted cluster. Verify external and cross-environment
isolation before scaling. The private FLB serves the separate browser application.

Save the mapping and publish a full CSV manually in each environment. Verify
`GET /health/live` and the [V1 contract](../contracts/organization-feed-v1.md) from inside
the cluster. Test a rejected push, exact replay and recovery before scheduling. During an
intentional reset suspend automation and settle active deliveries before manual publication.
A structural change clears the seed even if reverted. A label edit preserves it. Disable
the receiver by scaling its Deployment to zero. Hosted activation remains pending.

## Release the organization connector

Use the same receiver, connector digest, database privileges and manual test in each hosted
environment. Keep each cluster, credential set, trust chain and organization binding separate.
The current Actions entry point targets staging. Production application dispatch remains
deferred until production release controls are qualified. Never point staging at production.

1. Verify the active configuration contains the intended workspace, source and population.
   Confirm a published full manual CSV after the last structural edit. Read only aggregate
   counts and the presence of a seed in the intended workspace. If the seed is missing,
   repeat the full manual import. Never update the seed pointer directly.
2. Through the verified Bastion tunnel, create the restricted login above on the environment
   database system. As the migration owner, grant it CONNECT on this database only and apply
   the receiver grants. Install its URL with the private database hostname and port 5432.
   Confirm schema readiness and denial of mapping, manual seed and administrator updates.
3. Create the tokenless `otm-org-feed` service account in the application namespace. Issue a
   server certificate for `otm-org-feed.otm-<environment>.svc`. Use a separate private client
   CA that issues only this installation's connector certificate. Store signing keys offline
   or discard them after issuance. Monitor expiration. Rotate during a suspended window.
4. In the isolated connector namespace enforce restricted pod security. Install
   `connector-fabric` with the four upstream values, `connector-ghcr` with read-only package
   access and `connector-client` with `tls.crt` and `tls.key`. Keep all three out of Actions.
   Verify Secret names, required keys and ownership without printing contents.
5. Configure the protected environment secret `OTM_FEED_RELEASE` as JSON. Its five fields are
   `environment` (exact target), `namespace` (installation name ending in `-org-connector`),
   `image` (approved private GHCR package matching the namespace with immutable SHA-256 digest),
   `root` (connector-approved HTTPS source root) and `ca` (PEM server CA certificate only).
   Keep these private installation details out of the public repository and logs.
   Set this secret on the OTM deployment repository. The connector repository publishes
   the image. Anyone able to read the CronJob can see the source URL in
   `FABRIC_BASE_URL`, so never include credentials in the URL.
6. Verify the signed application build and its database fingerprint against protected master.
   Grant the deployment subject temporary named get/patch access to the receiver Deployment
   and Service, connector CronJob and `connector-otm-ca` ConfigMap only. For missing objects,
   include `create` with the same exact `resourceNames` restriction. Kubernetes checks
   create authorization on the named server-side apply request during first installation.
   Dry-run the apply as the deployment subject before dispatch. Run `deploy-feed`
   through the protected workflow with the verified build and fingerprint and the approved
   application configuration revision and `feed_schedule=preserve`. Remove temporary grants on
   every exit. New installations start suspended. Subsequent deployments preserve the live
   setting. Pause before changing connector credentials, source, trust or image.
7. Check one available receiver, private ClusterIP and no public route. Verify rejection
   without a client certificate, then check authenticated health from an isolated connector
   pod. Check the exact approved digest and `suspend: true` before a manual run.
   Keep schedules suspended and avoid overlapping manual Jobs. Use a fresh Job name starting
   with the connector name and a hyphen. Review the safe receipt, total, reporting paths
   and segment counts against the manual import. Keep raw files and person details private.
   Follow [V1 replay and recovery](../contracts/organization-feed-v1.md#replay-and-recovery)
   before replacing any uncertain delivery. Test conflicting payloads in isolation.

For the first manual submission, set `context` and `namespace` to the verified cluster
context and connector namespace. The CronJob has the same name as its namespace.
Confirm there are no active Jobs or concurrent CSV uploads. Run the create command once
only when ready to publish real organization data.

```sh
kubectl --context "${context:?}" -n "${namespace:?}" get cronjobs,jobs
job="$namespace-manual-$(date -u +%s)"
kubectl --context "$context" -n "$namespace" create job "$job" --from="cronjob/$namespace"
kubectl --context "$context" -n "$namespace" get job "$job" --watch
```

Successful and failed connector Jobs and their pods become eligible for cleanup
24 hours after completion, including manual Jobs copied from this template.
CronJob history limits can remove older Jobs sooner. Inspect pod logs promptly.
Kubernetes cleanup leaves the database receipt and applied organization intact.

Match the connector delivery UUID to the `organization_feed` event in the
`otm-org-feed` pod logs. Check the HTTP status, outcome, elapsed milliseconds and
parsed row count. For duplicates check the original state. For a rejection inspect
the code and any aggregate counts. Compare the root's direct reports and segment
leaders to the last published full input before approving a changed structure
through a manual upload. Direct reports without segments can name themselves or
the root in `TOP_MGR`. A rejected delivery keeps its original result on replay.

### Daily connector schedule

Use the same procedure independently for staging and production. Qualifying one environment
does not authorize enabling another. The staging entry point is **Staging infrastructure**
on protected master. Use `deploy-feed` with the verified build and fingerprint from step 6.
Grant only the temporary named access described there and revoke it on every exit.

- Keep the schedule suspended until the manual seed and manual run match the approved
  directory and an exact replay returns the original receipt without advancing freshness or
  duplicating reviews. Check for active manual Jobs separately. Kubernetes concurrency control
  covers scheduled Jobs only.
- Choose `feed_schedule=enable` outside 03:00–03:15 UTC. This checks the installed release
  and receiver readiness before changing only the existing CronJob suspension flag.
  Verify `suspend: false`, schedule `0 3 * * *`, time zone `Etc/UTC` and concurrency `Forbid`.
  There is no forced run. A missed start expires after 900 seconds. Jobs have a 900-second
  deadline and no automatic retries.
- After 03:00 UTC, check the last scheduled and successful times, one completed Job, and
  one matching published receiver receipt. Compare directory totals, reporting paths,
  segment assignments and open reviews. Investigate any rejection before re-submission.
  Enabling ingestion grants no census, absence-review or offboarding authority.
- Choose `feed_schedule=pause` to prevent future occurrences. Verify `suspend: true`.
  A pause does not terminate a running Job. Let it settle before maintenance or reseeding.

For rollback keep the CronJob suspended, settle outstanding Jobs and scale the receiver to
zero. Reapply only a known compatible signed release with its matching trust and configuration.
Keep existing manual publications and Secrets intact. Manual CSV remains available.
