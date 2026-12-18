# Staging PostgreSQL access with pgAdmin

Use desktop pgAdmin on the same computer as the tunnel. The database remains private.
The [operator script](../../scripts/staging_pgadmin.py) needs no Terraform files or Vault access.

## Before connecting

- Use an approved source network and your own OCI login in the staging tenancy.
  You need permission to list staging DB systems and Bastions, read PostgreSQL connection
  details, create/list/read/delete Bastion sessions, and read their work requests.
  Database login is separate. Obtain an authorized database role and password through
  the approved channel. The database provisioning group alone does not grant tunnel access.
- Install OCI CLI, uv, OpenSSH (ssh and ssh-keygen) and desktop pgAdmin.
  Run from the checkout root in macOS Terminal or a Linux shell.
- Copy the staging compartment OCID from OCI Console → Identity → Compartments.
  Keep it local. Do not publish connection output, credentials or local configuration.

## Open a tunnel

Sign in when your CLI session is missing or expired. Use a dedicated local profile;
select the staging tenancy in the browser.

```sh
oci session authenticate --region us-ashburn-1 --profile-name otm-staging-pgadmin
```

Open a terminal in the repository root, where `backend/pyproject.toml` and
`scripts/staging_pgadmin.py` exist. If you are in a subdirectory, run
`cd "$(git rev-parse --show-toplevel)"` first. Paste the staging compartment OCID
at the prompt.

```sh
printf 'Staging compartment OCID: '
read -r staging_compartment
uv run --project backend --frozen python scripts/staging_pgadmin.py \
  --profile otm-staging-pgadmin --compartment "$staging_compartment"
```

Wait for SSH to connect. On first use verify the regional Bastion host key fingerprint
with a trusted administrator before accepting it. Stop on a mismatch. Keep the terminal
open. SSH normally stays silent. A new session may briefly reject its key even
after OCI marks it Active. The helper retries only that rejection after 2, 4, 8 and
16 seconds, using the same key and session. Wait for the listener before connecting. The script refreshes the database CA at the same
ignored path on every launch. It creates a temporary SSH key, not a database certificate.

## Register once

In pgAdmin choose **Servers → Register → Server**.

| Tab | Setting | Value |
| --- | --- | --- |
| General | Name | OTM Staging |
| Connection | Host name/address | Database hostname printed by the helper, not localhost |
| Connection | Port | 15432 |
| Connection | Maintenance database | postgres |
| Connection | Username and password | Your authorized database login; leave Save password off |
| Parameters | Host address (hostaddr) | 127.0.0.1 |
| Parameters | SSL mode | verify-full |
| Parameters | Root certificate | Absolute postgres-ca.pem path printed by the helper |
| SSH Tunnel | Use SSH tunneling | Off |

The hostname verifies the server certificate; hostaddr routes the connection locally.
Use **Test Connection**, then **Save**. Confirm encryption in Query Tool:

```sql
SELECT ssl, version, cipher FROM pg_stat_ssl WHERE pid = pg_backend_pid();
```

Expect one row with ssl true. Disconnect in pgAdmin and press Ctrl+C in Terminal.
The script requests deletion of its session on SSH exit. Sessions expire within
30 minutes. If interrupted during creation or cleanup, inspect the Bastion session
list before retrying; never remove another operator's session.

## Inspect the application database

After [one-time bootstrap](database-bootstrap.md), keep your saved
server, tunnel, certificate and existing provisioning administrator login. Refresh
**Databases**, select **otm_staging**, and
open **Schemas → public → Tables** or **Views**. Open Query Tool on that database,
not on `postgres`. No API, worker or migration password is needed.

Check the connection and find missing object grants without reading application data:

```sql
SELECT current_database(), current_user,
       has_schema_privilege('public', 'USAGE') AS schema_access;

SELECT relname, relkind
FROM pg_class
WHERE relnamespace = 'public'::regnamespace
  AND relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
  AND NOT CASE WHEN relkind = 'S' THEN has_sequence_privilege(oid, 'SELECT')
               ELSE has_table_privilege(oid, 'SELECT') END;
```

Expect `otm_staging`, your existing login and schema access set to true.
Before the first release the schema should be empty. Check the default privileges now.
Both rows should show SELECT for your login.

```sql
SELECT d.defaclobjtype, a.privilege_type
FROM pg_default_acl d CROSS JOIN LATERAL aclexplode(d.defaclacl) a
WHERE d.defaclnamespace = 'public'::regnamespace
  AND d.defaclrole = 'otm_migration'::regrole
  AND d.defaclobjtype IN ('r', 'S')
  AND a.grantee = current_user::regrole AND a.privilege_type = 'SELECT';
```

After the first release expect application objects and zero missing grants. If anything is missing, ask the bootstrap operator
to check the migration owner and reapply the reviewed grants. These grants add
inspection privileges; the existing administrator account retains its other powers.
Row-level security still applies. Do not export sensitive rows into tickets or logs.

## Database bootstrap checklist

During one-time bootstrap, establish default inspection privileges as the migration owner
before the first application deployment creates tables. The bootstrap Job never invokes
Alembic. Use these checks for independent verification or authorized repair.

1. Verify the staging endpoint and the dedicated application database independently.
   The database owner must ensure the existing provisioning login has CONNECT.
   Use the exact login from the staging provisioning record, never a runtime role.
   Keep all application objects in the migration owner's dedicated public schema.
2. Only for authorized repair, run the [inspection grants](../../infra/postgresql/staging-inspection.sql) as the
   actual object creator from a trusted bootstrap session using verified TLS.
   Supply the reviewed names locally; the script cannot identify the OCI environment
   from SQL alone. From the repository root, with the three names set in the shell:

   ```sh
   psql -X --dbname="$app_db" --username="$migration_owner" \
     -v app_db="$app_db" -v migration_owner="$migration_owner" \
     -v inspection_login="$inspection_login" -f infra/postgresql/staging-inspection.sql
   ```

3. Verify the checks above as the provisioning login. Create a disposable table with
   a serial column and a view as the migration owner. Confirm the administrator can
   select from both and inspect the sequence, then remove the probe objects as their
   owner. Repeat the missing-grant check after subsequent migrations and restores.
   [Default privileges](https://www.postgresql.org/docs/18/sql-alterdefaultprivileges.html)
   follow the creating role. Review grants before introducing other creators or schemas.

## Reconnect or troubleshoot

- Restart the helper and reconnect to the saved server. Use the same checkout so
  the certificate path stays valid. Recently closed connections can drain while
  the helper reopens the same local port. An active listener still blocks startup.
  Recheck the hostname after a database replacement.
- If uv cannot find `backend`, return to the repository root.
- If all five SSH attempts fail, confirm your current network is allowed and inspect
  the Bastion session. Do not weaken SSH algorithms or host-key checking. A host-key
  mismatch, occupied port or dropped connection stops the helper immediately.
- Connection refused: confirm SSH is running and pgAdmin uses 15432, not remote port 5432.
  Check the listener with `lsof -nP -iTCP:15432 -sTCP:LISTEN`. Do not kill an unknown process.
- OCI errors: check the session, compartment, permissions and approved source network.
  Renew the CLI session if expired. For certificate errors check the hostname and CA
  path rather than reducing SSL verification. For password errors check your database role.
