# Staging application rollout

**Proposed 17 December 2026.** Deliver the operator capabilities of the 8445 OCI pilot through
GitHub Actions, then add recurring automation. Use one application image and the same domain
workflows. Keep the pilot available throughout. This plan does not authorize a deployment.

The first useful checkpoint is an authenticated application that can safely read the parent.
The first operational release adds the worker and completes a controlled child lifecycle.
Declare parity only after the capability matrix below passes. Record each result against the
exact release in the [OCI qualification manifest](real-oci-test-manifest.md).

## Production parity

Treat each staging decision as the production default. For every milestone, update the
shared implementation, both sets of inputs, tests and operator instructions together.
Record exceptions here before promotion. Use the same signed image digest, independently
approved production deployment and freshly verified production bindings. A staging
qualification never authorizes a production change.

| Capability | Both environments | What must differ |
| --- | --- | --- |
| Ingress | CIDR-restricted browser HTTPS, no public HTTP, private HTTP from gateway through private FLB to API. Confirm proxy trust and deny bypass paths. | Gateway, CIDRs, cluster, Service, private addresses and callbacks. |
| Deployment | Protected Actions, short-lived identity, isolated one-time database bootstrap, signed Alembic Job before API rollout, three staging API replicas. | Trust subject, approvals, state, namespace, service accounts, database, TLS CA and Vault bindings. |
| Administrator access | [Recovery first](hosted-administration.md#first-administrator-in-staging-and-production). Look up the exact work email in Default. Reuse a verified account or create a federated one after review. Grant only this environment's group and application role. | Independent recovery password and pinned MFA seed, OAuth client, group, issuer, upstream binding, workspace and audit history. |
| Session continuity | Shared PostgreSQL sessions, single-use cross-replica callbacks, durable reservations for unresolved account and group changes. | No shared database, encryption material or session authority. |
| Delivery and data | Exercise the same workflows before promotion. | Staging routes mail only to test administrators and uses approved test data. Production delivers to intended recipients. |

Production readiness requires a separate rehearsal of bootstrap, migration, enrollment,
replica replacement and revocation. Both registrations belong to operator bootstrap. Verify the exact gateway and
Default domain before promotion. Check for legacy infrastructure state first. Never let two roots manage one
registration. Keep production rollout disabled until these differences are resolved.

### Environment audit and remaining checks

The recovery Console setup and its retry must derive names from the same approved
resource environment. Test the three naming profiles together and reject a plan built
for another environment. The hosted API and worker must both select OCI and the
deployment target. Check the effective mail route without printing private bindings.

Remaining live checks before production qualification

- Verify missing-account alerts once per recipient and episode, suppression after recovery,
  signing-key failure and cost collection failure notifications. The OCI worker now uses
  the configured notifier for all three. Check staging admin routing and use synthetic
  recipients to verify production routing before release.
- During rollout, verify the API update tolerates status changes during migration and
  worker startup. Stop if the Deployment was replaced, is being deleted or has a changed spec.
- The production Actions workflow currently handles infrastructure. Qualify the application
  deployment procedure separately, including the production release role, verified image,
  database migration and rollback. Do not reuse staging credentials or cluster bindings.

## Starting point

| Area | Evidence and outstanding work |
| --- | --- |
| Platform | The 16 December 2026 staging replacement checks recorded three Ready ARM64 workers, IMDSv2, the private FLB subnet as the OKE default, active PostgreSQL, Bastion and API Gateway, and a clean Terraform plan. This historical infrastructure check does not establish current access, controller behavior, application TLS or sensor health. Recheck the replacement cluster ID everywhere. |
| Delivery | [Publication and verification](application-releases.md) produce and check signed AMD64 artifacts. [Staging preflight](../../.github/workflows/deploy-staging.yml) has no deploy credentials or write step. A successful build does not establish staging eligibility or acceptance. |
| Workloads | The [renderer](../../backend/src/otm/kubernetes_release.py) holds commands, sets zero replicas and suspends migration. The [image](../../Dockerfile) defaults to laptop startup. Use explicit hosted commands. No activation by simply increasing replicas. |
| Application | [Hosted startup](../../backend/src/otm/hosted_runtime.py) has migration, API, local authentication, organization, audit, operations and limited parent discovery. The hosted worker CLI shares the [pilot worker's task registration](../../backend/src/otm/local_oci_worker.py) with separate workload identity. Hosted execution and mail delivery still need live qualification. |
| Identity and configuration | [Workload IAM](oke-workload-identity.md) is reusable source. The [current staging root](../../infra/environments/staging/infrastructure/security.tf) provisions custody and the database administrator secret. It does not attach the workload policy. The [settings template](../../backend/config/staging.application.toml) omits real OCI and recovery bindings. Mail defaults to disabled. |

## Ownership and operating model

- **Protected master** builds once. An operator selects a successful run and reviewed fingerprint.
  Verify the candidate before approval and again after staging approval. Bind the digest,
  provenance, SBOM, settings hash, schema target, target environment and approved cluster.
  Reject stale inputs, altered artifacts and expired exceptions. The [SQLite exception](application-releases.md#staging-deployment-preflight)
  expires at 00:00 UTC on 30 December 2026. Prefer a patched candidate. Never extend it implicitly.
- **Terraform through Actions** owns durable IAM, federation, network, database, Vault, gateway
  and address reservations. Keep runtime grants separate from deployment and infrastructure
  grants. Use the exchange domain only for GitHub federation and Default for staging SSO.
  Expand the existing environment policy as capabilities are qualified.
- **Deployment Actions** own namespace bootstrap, workload manifests, migrations, verification
  and rollback. Keep privileged provisioning separate from routine releases. Serialize staging
  changes across deploy, migration and settings workflows. Do not cancel a migration in progress.
  No operator laptop, long-lived kubeconfig, manual SQL or hand-edited manifest in the normal path.
- **OKE** manages the private FLB and worker registrations through one retained Service.
  **PostgreSQL** owns durable work and scheduled deadlines. **Vault** owns secrets.
  Keep credentials, CIDRs, private endpoints, cloud-init, rendered private configuration, identity
  records and raw provider output out of logs and artifacts. Publish safe stage, error class,
  retry guidance and release evidence. Never give the build job runtime credentials.

## Delivery order

Treat each row as an operator checkpoint. Land implementation through protected PRs, then
run the staging workflow from master. Keep the next capability disabled until its prerequisites
pass. A merge alone must never trigger a staging mutation.

| Checkpoint | What the operator should see |
| --- | --- |
| Delivery | A reviewed run creates a private FLB, serves a harmless response and rolls it back |
| Data | Bootstrap leaves an empty schema and a second run preserves credentials and grants |
| Sign-in | The real UI opens at the gateway hostname, survives a restart and shows parent inventory |
| First operation | A disposable child becomes Active with permanent access, a verified baseline and one routed notice |
| Organization connector | A manual connector run updates the existing directory through the private receiver and a replay leaves it unchanged |
| Parity | The same capability checklist passes on staging without any dependency on the laptop |
| Scheduling | A scheduled occurrence runs once, reports failures and can be paused without losing queued work |

### 1. Prove Actions can deploy and withdraw a harmless workload

1. Revalidate the intended non-production tenancy, region, compartment, OKE version, three
   Ready nodes, agent health and database backups. Check Falcon installation and registration
   on all workers using approved evidence. Verify the new cluster ID against Terraform outputs,
   deployment grants and workload policies. Refresh stale references before granting access.
2. Establish the staging deploy workflow's own short-lived federation trust bound to the
   repository, master workflow and environment. Check that PR, wrong-environment and
   infrastructure identities cannot use it. Bootstrap the restricted namespace and scoped RBAC.
   Prove the deployer cannot write other namespaces or grant itself cluster administration.
3. Qualify [runner admission](oke-foundation.md) with a temporary runner /32 on TCP 6443
   in the deployment NSG only. Bind cleanup to the exact rule ID, test failure and cancellation,
   and reconcile abandoned rules independently. If runner egress is unstable, use fixed trusted
   egress. Never broaden the human allowlist or admit all hosted runners.
4. Prove digest-based AMD64 pulls from the registry on fresh nodes. Deploy a non-sensitive
   responder with the API labels, named HTTP port and readiness path. Apply the [internal Service](managed-ingress.md)
   from the reviewed infrastructure output once. Verify the private IP, health checks, backend
   membership and public gateway hostname. Test root, static assets, nested API paths, queries,
   methods, request limits and timeouts. Verify denied HTTPS from an independent unapproved source,
   closed public HTTP and no alternate public Service. Test runner cleanup and rollback.
5. Remove the responder before attaching the real API. Retain the Service. Replan for drift.
   Verify the Service selects no unrelated pods. Prove sensitive transport before real sign-in.
   The [current internal hops](../engineering-design/25-https-ingress-and-certificates.md)
   use private HTTP in staging and production. Verify gateway-only access to the private
   listener and FLB-only access to the NodePort before sending credentials.

**Exit** — Actions alone can deploy, verify, roll back and clean up. A denied release leaves
no changed workloads or open runner access. No real identities or business data are needed.

### 2. Establish database, secrets and hosted configuration

Start this implementation in parallel with connectivity once identity ownership is agreed.
Run the first privileged Job only after the deployment boundary is verified.

- Render reviewed settings from the staging template and environment inputs. Include the exact
  gateway origin, trusted proxy sources, OCI mode, region, parent, workspace, recovery policy,
  test administrator mailbox and organization source. Reuse OTM_ALLOWED_CIDRS for console and
  human ingress. Proxy trust is a separate setting. Reject laptop paths and simulator fallbacks.
- Provision dedicated workload bindings to the verified cluster, namespace and service accounts.
  Test allowed reads and denial across roles and environments. Prefer in-cluster Vault retrieval.
  The migration Job uses its projected OKE identity to read only its own credential. Keep the provisioning password outside API, worker and ordinary migration
  access. Restrict who can launch privileged Jobs or impersonate their service accounts.
- Run a separately approved, idempotent database bootstrap Job once per environment.
  Create only the dedicated database, migration owner, restricted API and worker logins,
  connection privileges and [default inspection grants](staging-pgadmin.md#database-bootstrap-checklist).
  Never run Alembic or grant application table access to runtime roles during bootstrap.
  Test a second run with the same Vault credentials and verify that it preserves existing data.
- Verify TLS host and CA validation, denial of runtime DDL, absence of application objects
  on first bootstrap and inspection privileges on a transactionally rolled-back test table.
  Budget connections for replicas, rolling updates, jobs and operator access.

**Exit** — Actions can establish an empty application database safely. Provisioning access
is unavailable to application and migration jobs. Repeating bootstrap never rotates passwords
or creates, migrates or removes application objects.

### 3. Deliver the first usable web application

**Local qualification in progress.** Staging bootstrap is complete. The operator verified
both default inspection grants in pgAdmin. No schema deployment is implied by bootstrap.
The first migration uses the `otm-migration` service account with the signed image's
`otm.database_job` entry point and `OTM_DATABASE_TASK=migrate`. It checks the staging
database and owner before Alembic. In the same transaction it checks the bundled head,
grants initial sign-in and audit access, and verifies inspection privileges. It leaves
queue submission disabled. The Job template alone cannot deploy an application.
Verify the private ingress boundary before admitting credentials. Keep the live release gate
closed until the protected workflow and roll-forward checks are qualified.

Before dispatch, [review the private settings](hosted-startup.md#review-the-settings-before-release)
and [check release access](hosted-startup.md#grant-release-access). Run the staging
infrastructure workflow on protected master with `deploy-application`. Supply the
signed application build run ID and reviewed release fingerprint in `database_build`
and `database_fingerprint`. Both workloads use the same verified digest. The workflow
does not upload a local TOML or copy secrets from the operator's machine.

- Every application deployment, including the first, runs the signed image's Alembic Job
  before rollout. Use the dedicated migration owner, verified TLS and no automatic replay.
  The first release creates the schema. Subsequent releases apply pending revisions only.
  Stop on failure and reconcile the actual schema before retrying. Verify the exact bundled
  head, runtime grants, Procrastinate access and administrator inspection of current and
  future tables. A release at head still checks privileges and readiness.
- Keep review rendering held by default. Add an explicit protected activation path for the
  approved roles. Verify three API replicas on distinct workers and availability domains. Serve the packaged UI and
  trusted origin. Test readiness, drain, static assets, session persistence and replica loss.
  [Verify Forge branding](hosted-startup.md#update-hosted-instance-branding) on the sign-in screen
  and in the authenticated sidebar before accepting the Staging release.
- Bootstrap the independent recovery administrator, pinned Vault MFA seed and audited access
  through a restricted procedure. Configure the separate staging SSO client, assignment group,
  callback, issuer, subject binding and session handling via the [SSO design](../engineering-design/26-administrator-sso.md).
  Test cross-replica callbacks, logout, revocation, CSRF, forged proxy headers, secure cookies,
  wrong-environment denial and recovery sign-in. Keep secrets and personal data out of CI.
- Verify real read-only OCI parent discovery, audit and operations. Expose no write that a
  qualified worker cannot finish. Use synthetic organization data first. Keep census authority,
  real outbound contacts and automatic fleet activity disabled.

**Exit** — An operator can open the gateway URL, sign in, see live parent inventory, inspect
audit history and sign out after a pod replacement. Recovery works without corporate SSO.

### 4. Bring up the worker and exercise one complete workflow

- Qualify [hosted worker startup](hosted-startup.md#worker-activation). Share the pilot's task registration and OCI workflows
  without its laptop signer, demo setup, local database or Mailpit. Validate the registered
  task set against the queue before starting. Begin with one worker and controlled concurrency.
- The operator confirmed receipt of the one-time staging SDK test on 18 December 2026.
  This qualified the sender and inbox. Worker delivery remains a separate check.
- Prove OCI Email Delivery through the OCI SDK, approved sender, worker identity
  and [test routing](../engineering-design/21-environment-email-policy.md). Use the verified
  initiating administrator where supported and the designated test administrator otherwise.
  Scheduled mail and provider contacts use the controlled destination. Fail closed on missing
  routing. Verify one captured delivery and its operation record before email-capable mutations.
  Complete the [staging mailbox checks](lifecycle-email-runbook.md#staging-mailbox-qualification)
  with the operator for every application notice type before closing this milestone.
- Publish an administrator-reviewed baseline. Use a disposable, approved staging child and
  test identities. Exercise create or import, handoff, setup, finalization, permanent access,
  baseline application and bootstrap retirement. Confirm operator and audit evidence.
  Kill a worker at an acknowledged step. Resume from durable receipts without duplicate writes
  or duplicate email. Verify pending operations survive an API and worker rollout.

**Exit** — A real browser operation completes through PostgreSQL, the worker and OCI using
staging identity alone. A second release and a deliberate failure recover predictably.

### 5. Integrate the organization connector

Qualify `oracle-org-connector` against the existing organization structure before
enabling any schedule. Use the same steps in staging and production with separate
credentials, workspaces, source and population bindings.

1. Confirm the saved root, segment leaders and designees with the operator. Verify a
   successful full manual CSV seed for the current mapping. If a structural edit cleared
   the seed, process a fresh full export before testing the connector.
2. Deploy the [private receiver](kubernetes-workloads.md#internal-organization-receiver)
   and connector through Actions. Verify HTTPS, dedicated database permissions and
   isolation from public ingress and other environments. Keep schedules suspended.
3. Trigger one complete extraction. Compare employee totals, reporting paths, segment
   membership and drift against the approved manual import. Reconcile expected changes
   with the operator. Keep employee data and raw exports out of logs and artifacts.
4. Verify [delivery and replay](../contracts/organization-feed-v1.md). Reject an invalid
   snapshot without changing the directory. Replay the original delivery without advancing
   freshness or duplicating reviews. Prove recovery with a new complete delivery.

5. After replay qualification, [enable the daily connector](kubernetes-workloads.md#daily-connector-schedule)
   through the protected release workflow. Verify the first scheduled occurrence separately.

**Exit** — The operator confirms the resulting structure and delivery receipts. Manual
CSV import remains available. Census authority and automated absence review stay disabled
until separately approved.

### 6. Close parity with 8445

Qualify each group through the existing screens. Keep separate status for deployed, exercised
and passed. Do not assume a shared Python handler proves hosted permissions.

| Order | Coverage | Required evidence |
| --- | --- | --- |
| 1 | Organization mapping, CSV import, directory and admin grants | Controlled accounts, stale feed refusal, two-admin responsibility transfer and revocation |
| 2 | Individual and shared create/import, ownership and membership | Adopt existing accounts, preserve shared resources, remove temporary credentials, verify replacement access first |
| 3 | Baseline publication, fleet and individual rollout, overrides, drift and repair | Correct effective configuration, missing-object recovery, partial-failure resume |
| 4 | Dashboard, user health, manual refresh, actual cost, forecast and budget | Real OCI results, timestamps, unavailable versus zero, consistent badges and clean rechecks |
| 5 | Automation replacement, key rotation, recovery access and notices | Vault CURRENT, old key retirement, deprecated version cleanup, delayed password closure across restarts |
| 6 | Offboarding and termination on disposable children only | Preserve unrelated access, resume partial work, verify retained identities and queued secret cleanup |

Use staging-owned children only. Development and staging share a parent, so distinguish visible
inventory from staging authority. Prove staging cannot adopt, mutate or schedule work against
development children. Never copy the pilot database, keys, sessions or operation queue.
Track long-duration checks separately. Simulated time tests do not prove live expiry.

### 7. Add recurring automation in small releases

Keep the migration Job, resident worker and per-operation deadlines in earlier milestones.
Existing key-rotation successors, four-hour recovery closure, retries and delayed Vault cleanup
must work as soon as the corresponding feature is enabled. Do not add a second timer for them.

1. Start with bounded session cleanup from the validated UTC settings.
2. Add daily configuration drift admission using the existing read-only checks.
3. Add the approved recurring inventory, required-user and cost collection schedules. Qualify
   source freshness, unavailable data, overlapping manual refreshes and alert deduplication.
4. Check the daily connector established in Milestone 5. Schedule any approved absence reviews separately.
   Keep ingestion private and census authority off until the feed is accepted. Never automate
   destructive offboarding or drift repair merely because a scheduled check detects a change.

Use the deployed image digest. Start suspended, trigger one controlled occurrence, then enable
one schedule at a time. Use explicit UTC slots, bounded fan-out, deadlines, concurrency controls,
durable occurrence keys and missed-run handling. Reuse the existing operation admission
and queue receipts. Let workers execute provider operations.
Test duplicate delivery, failure mid-run, overlapping triggers, pod loss and suspension. Monitor
queue age, last successful occurrence, stale data, failed tasks and undelivered notices.

## Release and recovery acceptance

For every milestone preserve sanitized run links, image digest, source revision, settings hash,
schema revision, approval, test results and outstanding gaps. Record environment acceptance
only after checks pass. Never equate eligibility with acceptance.

For a compatible release roll API replicas and drain the worker before replacement. Revert
to the previous compatible digest and settings on failure. For schema changes use the approved
[maintenance sequence](hosted-administration.md#schema-changing-application-release). Suspend
schedules, stop new work, drain active work, verify backup and recovery point, migrate once,
check readiness, then reopen traffic and schedules. A mismatched prior image cannot pass
exact-head readiness. Use a forward fix or a rehearsed isolated restore and reconciliation.
Never replay external effects after restoring a queue. Prove backup restore, alert delivery,
rollback and a second deployment without laptop assistance before considering production.

## Decisions before activation

- Verify the private HTTP boundary before credential-bearing traffic. Keep the public gateway
  name and service-managed certificate for the first staging release.
- For both hosted environments, verify the published OCI baseline and review the selected
  operator and disposable child before testing. Enable `oci_creation.enabled` and
  `oci_creation.allow_oracle_security_notices` together in the environment's private
  [release binding](hosted-startup.md#worker-activation). These gates expose both create
  and import. Verify staging activation and account contacts resolve to the designated
  administrator and lifecycle notices reach only the initiating or fallback administrator.
  Production requires separate approval and uses intended recipients.
- Confirm how to isolate child ownership across the shared non-production parent before
  permitting discovery-to-import or cleanup. Record the chosen enforcement and negative tests.
- Review recurring cadences and missed-run policy after interactive parity. Production promotion,
  custom DNS, corporate certificates and broad unattended changes remain separate decisions.
