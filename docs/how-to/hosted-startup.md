# Hosted startup foundation

The Milestone 3 staging release runs the migration Job and three API replicas. The worker requires the separate activation below. Use the [separate organization release](kubernetes-workloads.md#release-the-organization-connector) after manual seeding.

## Review the settings before release

Compare the [staging template](../../backend/config/staging.application.toml) or
[production template](../../backend/config/production.application.toml) with the private
render for that environment. Only the templates belong in Git. The application image
packages its public branding assets. The deployment explicitly selects the mounted settings file.

1. Check the OCI tenancy, region, OKE workload identity, local recovery workspace and
   issuer. Match the public HTTPS origin to the gateway and the sign-in callback.
2. Check the private proxy sources separately from the approved recovery networks.
   Verify the recovery ranges against the environment's current `OTM_ALLOWED_CIDRS`.
   Keep notifications disabled while the sender and test recipient are placeholders.
3. Compare the reviewed file byte for byte with the `application.toml` entry in the
   immutable `otm-api-binding-<revision>` ConfigMap. Review `login.json` for the same environment.
   Only references to Vault credentials belong in these bindings. Keep the render and
   any local manifests under ignored `.local-dev/`. Never print them in Actions.
4. Install the reviewed binding before deploying. Actions mounts the ConfigMap
   read-only at `/etc/otm/api`. Editing a template or deploying a new image alone
   leaves the binding unchanged. For a settings change, drain the API first, retain
   the prior binding privately for rollback, replace the exact environment's binding,
   and restart all replicas. Verify readiness and sign-in before reopening traffic.

### Update hosted instance branding

The Staging and Production templates configure Alchemy Forge. If a previously reviewed settings
file omits `[branding]`, the hosted API uses Forge when the release includes the Forge hammer asset.
An explicit `[branding]` block takes precedence, including a text-only configuration. The release
image packages the hammer for the sign-in logo and browser icon, along with the sidebar artwork.

After the merge produces a signed application release, use the protected Staging
`deploy-application` workflow with that release. The existing settings file can be reused if it
omits `[branding]`. For a site-specific override, provision a fresh immutable settings revision.
Follow the [Staging rollout runbook](staging-rollout.md).

After rollout, check the public `/api/branding` response for the environment and display name.
Open the sign-in screen to check the lockup and browser icon. After signing in, check the
sidebar artwork and the environment label. Qualify Staging before promoting the same image
digest to Production with its own reviewed binding and release approval.

## Explicit settings and dependencies

Use the staging or production application profile, with an explicit recovery identity in
`local_auth` and the following nonsecret `[hosted]` settings. No laptop profile or simulator is
selected implicitly. Secrets must come from explicit runtime dependencies, never this TOML file.

| Field | Meaning |
| --- | --- |
| `public_origin` | Required exact public HTTPS origin; loopback/unspecified addresses are rejected; notification links must agree |
| `trusted_proxy_cidrs` | Required 1–64 bounded CIDRs. Corporate sign-in validates the private FLB peer here and discards forwarding headers. Only the legacy proxy path accepts them from trusted peers. |
| `database_pool_size` | 1–16 connections per API, worker or receiver SQLAlchemy pool, default 2; no overflow |
| `worker_shutdown_seconds` | 1–240 seconds, default 120, within the worker pod's 300-second termination grace |

Public templates contain synthetic origins/networks. Replace them with reviewed environment
values. Configure the ingress proxy networks here, rather than the end-user access allowlist.
`hosted_settings` also enforces the existing release, recovery-network and email-routing policies.

## Initial organization mapping and import

Use `[hosted.organization_source]` from the [staging](../../backend/config/staging.application.toml)
and [production](../../backend/config/production.application.toml) templates. Set an approved
`source_id` and a `population_id` for each environment. Keep both IDs stable after the first mapping Apply.
Set `max_age_seconds` to the maximum observation age from receipt for new uploads or source
capture for historical inputs. The screen uses a separate 48-hour freshness window. Leave
`census_contract_confirmed = false` until the source is approved as authoritative for absence
review. A CSV marked complete cannot confer that authority by itself.

- **Staging** mirrors the approved real directory and organization mapping in its own database.
  Set `testing.email_override` to the controlled test mailbox. The source policy uses that mailbox
  for its alert address. Keep delivery disabled until the notifier and worker are qualified with the
  same routing policy as the hosted app. The existing OCI email builders enforce that policy in
  local tests. Hosted OCI activation and contact integration still require qualification.
- **Production** uses its approved directory export, mapping, and non-personal operations mailbox
  in `administrator_alert_email`. The production profile excludes testing overrides.

Before using the UI, have the approved database operator review and apply the
[organization API grants](../../infra/postgresql/hosted-organization-api-grants.sql) to the target
database in one transaction. This assumes the post-migration table owner, the restricted
`otm_api` role, and existing authentication and audit grants. Review the exact role identifier if
the deployment uses a different role name. The startup path itself does not grant privileges.

In each environment, sign in as an administrator. Open **Application Settings → Organization
Mapping** and enter the real root and segment leaders. Select **Preview changes**, review the
proposed mapping, then select **Apply changes**. From **Organization**, upload the CSV through
the authenticated **Upload CSV** action using a current full export. Verify that the
employee count and segment assignments match the approved export and mapping.

Keep employee feeds and person-level mappings in approved private storage and the app database.
Use deployment-owned source metadata and the designated mailbox in settings. Keep employee rows,
manager emails and names out of source control, deployment inputs and CI artifacts. Startup and
page loads create no organization rows. Once saved, the database owns the mapping and associated
source policy. Changing the TOML template or restarting the service leaves that saved policy in
effect. A source-policy change after setup requires a separately reviewed data change.

For a new workspace, `manual_receipt_census` and `connector_receipt_census` under
`[hosted.organization_source]` each default to false. Enable a channel only when its
delivery time is approved as census evidence and `census_contract_confirmed` is true.
Enablement affects absence review. Full metadata intake works with both disabled.
See [internal receiver setup](kubernetes-workloads.md#internal-organization-receiver).

## Database connections and migrations

`otm.hosted_database.hosted_engine` requires an explicit PostgreSQL DNS endpoint, database, role,
password and absolute CA file. It rejects URL options, libpq `PG*` environment overrides, IP/loopback
targets and absent/invalid trust material. TLS uses `verify-full`: encryption alone is insufficient.
Connection, query, lock and pool waits are bounded; failures do not expose connection strings.

Supply separate runtime API, worker and migration role credentials. Runtime readiness rejects
superuser, role/database creation, RLS bypass, public schema creation and membership in the
application table-owner role. Effective grants still need staging validation. API authentication
requires its narrowly scoped row-lock/update grants as well as reads; workers need queue access.
The migration role must own the application schema without being a superuser or role/database creator.

Bootstrap establishes [inspection grants](staging-pgadmin.md#database-bootstrap-checklist) before any tables exist. Each application deployment runs Alembic and verifies the grants before starting the application.

The staged deployment template uses `python -I -B -m otm.database_job` with
`OTM_DATABASE_TASK=migrate` and service account `otm-migration`. Its read-only
database binding supplies the primary hostname, CA, inspection login and secret IDs.
It reads only the migration password from Vault. The Actions deployment trigger is implemented. Live qualification is pending.
Never substitute the bootstrap task or use a second password source on failure.

The existing standalone migration command below runs Alembic alone. It does not
perform the staging release's grant checks and cannot authorize a rollout.

```sh
python -m otm.hosted_runtime migrate --config /etc/otm/application.toml --expected-environment staging
```

Provide `OTM_DATABASE_URL` and `OTM_DATABASE_CA_FILE` through private runtime secret/configuration
references, not command arguments or checked-in files. The packaged Alembic configuration is resolved
relative to the installed package, never the current directory. A transaction-scoped PostgreSQL
advisory lock allows one migration runner; failure rolls back the transaction. Only upgrade to the
bundled head is supported. API startup performs no DDL and never seeds administrators.

## API and worker composition

The hosted API launcher composes the API-role pool and one OKE workload signer for application
Vault reads and authenticated parent-tenancy discovery. The command below describes the process
entry point for staging qualification. The release bundle still holds both deployments.

```sh
python -m otm.hosted_runtime api --config /etc/otm/application.toml --expected-environment staging
```

Supply the following bindings for that API process:

- For hosted SSO set `OTM_HOSTED_LOGIN_FILE` to a read-only immutable
  JSON mount. Its `target` contains `environment` (staging or production), `workspace`, `domain`
  (Default OCID), `issuer` (application namespace), `app`, `group` (SCIM GUIDs) and
  `oidc_client_id`. Its `oidc` contains `provider_origin`, `installation_origin` (gateway),
  `wire_issuer`, `client_id`, `domain_claim`, `corporate_idp` and `group`. Match the
  registered client, group and provider against the environment assignment before rollout.
  The final field `client_secret_id` is an application Vault secret OCID distinct from MFA.
  Grant the API workload metadata and bundle reads on those exact secrets. Read the
  client secret at callback only. Keep credentials out of files and deployment logs.
- With this mount the Ashburn hosted API reads its own database password from Vault
  using the immutable `/etc/otm/database/binding.json` and sibling `ca.pem`. Supplying
  `OTM_DATABASE_URL` simultaneously stops startup. The original profile without that
  mount uses `OTM_DATABASE_URL` and `OTM_DATABASE_CA_FILE` for the API role and TLS CA.
- `OTM_APPLICATION_VAULT_OCID` and `OTM_APPLICATION_VAULT_COMPARTMENT_OCID` select the exact
  application Vault and compartment. The release profile supplies the OCI region and configured
  parent tenancy. OKE projects the token and region for that environment.
- `OTM_MFA_SECRET_OCID` selects the existing recovery-administrator seed in that Vault. The
  database credential record must pin a numeric version as
  `oci-vault:<secret-ocid>:<version-number>`. An operator must provision that existing seed
  and the credential record separately. The launcher only reads the pinned version.
- `OTM_FRONTEND_DIST` selects the packaged frontend and defaults to `/opt/otm/public`.

The API rechecks administrator authority before each OCI attempt and before publishing the parent
inventory. One unpaginated inventory takes four reads: `GetTenancy`, `ListOrganizations`,
`ListOrganizationTenancies`, and `ListRegionSubscriptions`. Additional pages repeat only the
relevant list call. Bounded backoff applies to the affected read, under the existing 30-second
inventory deadline. The IAM statement for parent and region reads is enabled independently of
onboarding. A sign-in-only deployment keeps child compartment discovery and OCI mutations disabled.

### Worker activation

1. Use the same reviewed private application TOML for the API and worker. Configure the
   hosted organization source, recovery console, parent, USD creation profile and custody
   key. Exclude laptop signer settings. Keep new child creation disabled until mail passes.
   Confirm the worker service account can read its own database password and can submit email
   through OCI workload identity. Verify it cannot read login credentials. Verify parent and child custody access
   before admitting any child operation.
2. Follow the [sender setup](lifecycle-email-runbook.md#staging-mailbox-qualification).
   Enable notifications with the approved sender, OCI SDK submission over HTTPS and the application
   origin. For staging, confirm the designated test mailbox. Production has no override.
3. In staging and production, choose a fresh revision for each configuration change
   with `openssl rand -hex 6`. Create the immutable `otm-api-binding-<revision>` in the
   target namespace from the private inputs. Set the GitHub environment variable
   `OTM_APPLICATION_BINDING_REVISION` to those 12 lowercase hexadecimal characters.
   Never delete and recreate a mounted immutable ConfigMap under the same name.
   A node can keep serving the original contents to new pods. Keep the old binding until
   both deployments have switched and no live workload references it. Use the same
   revision for an unchanged configuration. The separate database binding stays fixed.
4. Set the protected staging Actions variable `OTM_WORKER_ENABLED` to `true` for each
   worker release. The default `false` skips rollout and leaves any running worker unchanged.
   When changing a binding with a running worker, enable its rollout or pause admissions
   and drain the worker before scaling to zero. Otherwise the API and worker can use
   different profiles. Production must enforce this same revision input before its
   deployment workflow is activated. Only the staging workflow is currently wired.
   The release migrates first, rolls out one `otm-worker` using Recreate, then the API
   with the same signed digest. The migration grants [workflow privileges](../../backend/src/otm/lifecycle_grants.py)
   to both roles. The API enqueues jobs. Only the worker updates queue state. Neither
   runtime can perform schema DDL. Verify the worker cannot read recovery login credentials.
5. Confirm the worker remains available for 30 seconds. Check consumption separately with
   one controlled queued operation, matching its receipt to the mailbox and operation page.
   Confirm drain and redelivery do not repeat side effects before opening admissions.

Worker startup reads one CURRENT database bundle. Enable submission with `application_login.email_delivery`. Separately enable child provisioning grants with
`application_login.worker_key_id` set to the application encryption key in the matching
bootstrap root. One message requires one signed HTTPS SubmitEmail call, no Vault reads,
no pagination and no polling. The SDK cannot replay the submission. Suppression and
explicit refusals stop delivery. Ambiguous responses require review before any further action.

`serve_hosted_api` binds one process to port 8080 inside the pod, disables Uvicorn's implicit proxy
trust and access logging, and allows 90 seconds for graceful shutdown within the 120-second pod grace.
`/health/live` is independent of PostgreSQL. `/health/ready` is unauthenticated, non-cacheable and
returns only ready/unavailable. It checks TLS, restricted role and exact bundled Alembic head;
failed checks return 503 without database diagnostics. Shutdown disposes the owned pool.

Exact-head readiness means a schema-changing migration can make older API pods unready. The owner approved a brief maintenance window for schema-changing V1 releases. Drain API/worker
activity before migration, then start the matching release and verify readiness before reopening
access. Do not weaken exact-schema checks or claim zero downtime for these releases. Releases
without schema changes can roll normally. Follow the [release sequence](hosted-administration.md#schema-changing-application-release).

`run_hosted_worker` requires explicit trusted task registration before consuming the existing
workspace queue. All operation handlers and the retained notification handler must be present with
the correct queue and no native retry policy. There is no adapter registry, dynamic import or
simulator fallback. Procrastinate owns its verified-TLS native pool (1–2 connections), one execution
slot per pod, polling and signal handling. SQLAlchemy remains a separate bounded application pool.
Native job records are retained. Graceful shutdown finishes within the configured drain deadline
and releases both pools; deployed signal behavior still requires qualification.

With `database_pool_size = 4`, three staging API pods allow twelve application connections.
One worker adds up to four application and two native queue connections. These are limits,
not a count of currently open connections. Budget additional
connections for migrations, maintenance, rollout surge and operators.

## Stale database connections

Staging and production validate reused API and worker database connections at checkout.
The worker also checks its separate queue connection before use. A dead idle connection
is replaced before work starts. A disconnect during a transaction still fails the attempt.
Connection checks never replay application statements or OCI calls.

If a native job failed while its operation still shows queued, compare the worker error,
job arguments, operation history, steps and provider receipts. Only retry the original
failed job after proving it failed before dispatch, confirming no competing job or
cancellation, and rechecking the unchanged records under lock. If the write outcome
is uncertain, reconcile it before taking further action. Never submit another creation
request to recover the original.

## Qualification and remaining work

Synthetic unit tests cover invalid settings/connections, readiness failures, startup composition,
migration ownership/locking and worker handler/drain contracts. The dedicated disposable TLS
PostgreSQL tests exercise hostname/CA rejection, real restricted-role authentication, transactional
migration failure and a real Procrastinate queue round trip. No cloud resources or saved demo data
are involved. These tests do not replace the full milestone integration gate.

Before activation, qualify managed PostgreSQL grants/CA delivery, Vault readers and the
[implemented token/IAM source](oke-workload-identity.md), OCI handlers,
OCI notification composition, ingress trust boundaries, network failures, signal drain, migration
release sequencing and restore in staging. Track those in the
[real OCI manifest](real-oci-test-manifest.md#hosted-startup-and-database-qualification).
No database tables or ER relationships were added by this checkpoint.

## Source validation receipt — 13 November 2026

The complete backend unit gate passed 2,702 cases with no failures/errors/skips and 95.32%
complete-source line coverage across 191 modules. Focused startup/bootstrap units passed 68 cases.
Four disposable TLS PostgreSQL cases passed. Native Kubernetes schema validation passed all 18
resources plus its invalid-field negative control. Ruff, inline-purpose, Bandit, documentation/link,
publication and credential checks passed. Independent documentation/security reviews completed;
stale implementation-status wording and the CLI example were corrected. No UI was changed, so
no UI review was required. The full integration/Playwright suite remains a milestone/PR gate, not
a result claimed by this source checkpoint. Saved Forge 8443 was not updated.

## OCI client startup

For staging and production, set `OCI_HEADER_PARSING_ERROR_MAX_RETRIES=0` and
`OCI_OKE_WORKLOAD_REFRESH_ENABLED=false` on both API and worker containers before Python imports
the OCI SDK. Keep these deployment safeguards in place to prevent automatic replay
of writes after a 401 or header parsing failure.

Each process shares an OKE signer across its OCI clients. Before signing each request,
the SDK checks the cached token locally. On the first request past half its lifetime,
the SDK obtains a fresh token and key before sending the request. Idle processes need
no renewal job. A failed renewal stops signing. Check workload identity and service
account access before retrying an operation, and reconcile any uncertain writes first.
Local development uses a named API key profile and does not exercise this renewal path.

## Diagnose a corporate sign-in failure

Use the attempt time in UTC to compare Oracle Audit with the API pod warnings.
Collect only the diagnostic fields for the affected interval. Keep HTTP access
logging disabled. Never collect callback URLs, cookies, codes or token payloads.

```sh
kubectl --context "$CONTEXT" -n "$NAMESPACE" logs -l otm.io/release=api --timestamps --prefix --since=15m --tail=-1 |
  grep -oE '^\[pod/otm-api-[a-z0-9-]+/[a-z0-9-]+\] [0-9TZ:.-]+ (sso_callback_failed stage=[a-z_]+ reason=[a-z0-9_]+ elapsed_ms=[0-9]+|vault_read_retry operation=GetSecret(Bundle)? retry=[1-3] reason=[a-z0-9_]+)$'
```

One warning per failed callback identifies the last stage reached. The elapsed
milliseconds cover the whole server callback, excluding browser sign-in time.

- For `provider_rejection`, check the identity provider audit. For `browser_cookie`,
  `callback_validation` or `attempt_consumption`, start one fresh attempt in one tab.
- For `discovery`, check provider connectivity and pinned metadata. For
  `client_credential`, compare workload identity renewal and the two Vault reads.
  A `workload_auth` failure stops before signing. Missing Vault audit events alone
  cannot establish a timeout.
- For `token_exchange`, `token_header`, `signing_keys` or `token_verification`,
  check the registered client, provider status and expected identity claims.
  Never replay an authorization code.
- For `session_issuance`, check administrator eligibility and database health.

Each guarded Vault GET has up to three retries for transient failures, with
jittered waits capped at 1, 2 and 4 seconds. The `vault_read_retry` warning
identifies the GET and retry number. The callback keeps verified metadata during
bundle retries. Authentication and the authorization-code POST are never replayed.
Correlate by pod and time, allowing for concurrent requests.

The reason is a fixed category or numeric HTTP status. Successful callbacks use
the existing sign-in audit event. Requests that never reach the callback do not
produce a callback warning. The same procedure applies in staging and production.

## Grant release access

Verify the signed build and protected workflow revision. Check the staging namespace
has no probe or bootstrap delegation. Install the [staging release role](../../infra/kubernetes/staging-release.yaml)
only for the approved run. Its subject can change pod templates and therefore select
workload identities. Treat it as privileged. Keep other dispatches stopped and revoke
the RoleBinding immediately after success, cancellation or failure. Verify the subject
can no longer patch either resource. Production needs its own reviewed subject and
namespace with equivalent controls.

The migration Job uses the signed API image with the migration identity. Actions removes
only the acknowledged successful Job by UID. A failed or uncertain Job blocks rollout.
Inspect the Job and schema revision before authorizing cleanup or another release.
