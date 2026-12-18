# One-time database bootstrap

An operator starts bootstrap once per new environment, after managed PostgreSQL and
OKE are available and before the first application release. Terraform prepares access.
A protected GitHub Actions Job runs the SQL. Routine releases run Alembic independently.
Never run bootstrap to repair a migrated database, restore a backup or rotate a password.

| Binding | Staging | Production |
| --- | --- | --- |
| Database | `otm_staging` | `otm_production` |
| Runtime namespace | `otm-staging` | `otm-production` |
| Temporary namespace | `otm-staging-bootstrap` | `otm-production-bootstrap` |
| Delivery | Staging infrastructure → bootstrap-database | Pending production workflow and independent approval |

**Production is gated.** Use the same steps and checks below when the production
root, trusted workflow, namespace and image promotion are qualified. Never point
the staging Job at production. Bind fresh IDs, CA, credentials and approvals in
production. Development keeps its local database and has no hosted bootstrap.

Both operator bootstrap roots own the provisioning group, reader policy, routine database
credentials and workload grants. Before the first production plan verify no previous
infrastructure state owns the provisioning group or reader policy. If either exists,
stop and plan a separately reviewed state transfer without deleting either live object.
Never apply an infrastructure plan that would destroy an existing binding.

## Prepare the environment

1. Verify the exact cluster, compartment, database, primary DNS endpoint, CA and
   administrator Vault secret against the environment's reviewed infrastructure outputs.
   Keep connection files under ignored `.local-dev` with owner-only permissions.
   Confirm no release is running. Retire the probe and remove its RoleBinding first.
   Confirm the old identity cannot modify deployments. Retain the Service and private FLB.
2. In the staging operator bootstrap root retain `database_provisioning_vault_ocid`.
   Bind `database_workloads.cluster_id`, `key_id` and `administrator_id` to the verified
   cluster, original encryption key and provisioning secret. Apply the narrowed
   `oci_identity_policy.database_reader` first and confirm the group can read only
   the administrator secret. Then plan the database workload resources. Reject
   replacements, unrelated changes or credentials in outputs. Keep these inputs on
   subsequent plans. The operator owns this policy separately so application deploys
   cannot grant themselves database provisioning access.
3. Vault generates distinct credentials for `otm_migration`, `otm_api` and `otm_worker`.
   Enable `bootstrap_enabled` only for the provisioning window. Confirm each routine
   account can read just its own secret and the isolated bootstrap account can read
   all four. Use the dedicated namespace and restricted pod policy in
   [the staging manifest](../../infra/kubernetes/staging-database-bootstrap.yaml).
   Review the named Job delegation and install the RoleBinding last.
4. Mount an immutable ConfigMap named `otm-database-binding` in that namespace.
   Supply `ca.pem` and `binding.json`. Match `OTM_DATABASE_ENVIRONMENT` to the
   independent deployment target. The JSON contains `environment` (staging or production),
   `host` (primary FQDN),
   `administrator` (provisioning login) and `secrets` mapping the four login names
   to exact secret OCIDs. Never include passwords. Verify TLS with the database CA
   and hostname. Reserve two concurrent database connections for bootstrap and run
   the three role checks sequentially. Before app deployment budget for both old and
   new replicas, worker concurrency, migrations, scheduled tasks and operator headroom.

## Run and verify

1. Verify the signed AMD64 application release from the current protected master commit.
   Record the build run ID and staging fingerprint. Enable staging infrastructure
   admission. In **Actions → Staging infrastructure → Run workflow** choose master,
   select **bootstrap-database**, and enter those two values. Leave plan and
   admission-recovery inputs blank. Approve the staging deployment.
2. Require a completed Job and runner access cleanup. Four Vault CURRENT reads supply
   the passwords in memory. Only the individual transient read retries, up to three
   more attempts. The Job checks the logins, denies runtime schema creation and
   verifies inspection permissions with a table and sequence rolled back together.
   Expect an empty public schema with no Alembic version. See the
   [pgAdmin checks](staging-pgadmin.md#inspect-the-application-database).
3. For first qualification, record the completed Job UID and verify its owner and
   image. Remove only that completed Job and repeat with the same release. Check
   that secret versions and role identities are unchanged. For each routine account
   use the same image and binding in its runtime namespace with the corresponding
   task from `database_job` in `scripts/staging_ingress.py`. Require one successful
   read and login followed by three denied reads. Never grant the bootstrap runner
   permission to launch workloads in the runtime namespace.
4. On success **or failure**, revoke the temporary RoleBinding, remove the exact
   Job, bootstrap service account, Role and temporary configuration. Set
   `bootstrap_enabled = false` and apply the reviewed policy reduction. Verify
   only three routine grants remain, the temporary principal has no access and
   runner admission is closed. Disable infrastructure admission. Keep the database,
   Vault credentials, routine identities and inspection grants.

## Interrupted work

Check the recorded Job UID and status before repeating anything. An unknown result
requires reconciliation. Never delete a running Job to force a retry. Resolve network,
TLS or IAM failures before a new dispatch. Use the same secret IDs and CURRENT versions.
An interrupted create can leave the three marked roles. Inspect ownership and any
temporary SET privilege before resuming. Stop on unexpected grants, owners, objects
or credentials. Never drop a database, reset a password or adopt an unrelated role.
Record run links and sanitized results only.
