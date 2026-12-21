# Operator runbook

Choose the task below and confirm the target environment before starting. The database bootstrap procedure covers staging and production readiness. Desktop pgAdmin instructions apply to staging.

Use the [production parity checklist](staging-rollout.md#production-parity) for each
release and the [first administrator procedure](hosted-administration.md#first-administrator-in-staging-and-production)
for a fresh environment.

## Hosted infrastructure

Review the [staging application rollout plan](staging-rollout.md) for the proposed deployment sequence and acceptance checks.

| Task | Procedure |
| --- | --- |
| Initialize an empty application database before the first release | [One-time database bootstrap](database-bootstrap.md) |
| Install the private feed receiver, verify mutual TLS or run the first feed manually | [Organization connector release](kubernetes-workloads.md#release-the-organization-connector) |
| Connect to PostgreSQL, verify TLS or troubleshoot a refused connection | [Staging pgAdmin access through OCI Bastion](staging-pgadmin.md) |
| Review an infrastructure change or reconcile an interrupted apply | [Infrastructure plans and applies](infrastructure-plans.md) |
| Inspect current and future application tables with the existing administrator | [pgAdmin checks](staging-pgadmin.md#inspect-the-application-database) and [bootstrap checklist](staging-pgadmin.md#database-bootstrap-checklist) |
| Check database networking, backups and maintenance settings | [Managed PostgreSQL](managed-postgresql.md) |

## Tenancy operations

| Task | Procedure |
| --- | --- |
| Coordinate an external import | [Operator handoff](external-tenancy-import-operator.md) |
| Check required accounts | [Required users](required-users-runbook.md) |
| Investigate configuration changes | [Configuration drift](configuration-drift-runbook.md) |
| Roll out a published configuration | [Baseline updates](baseline-update-runbook.md) |
| Review automation credentials | [Signing key rotation](signing-key-rotation-runbook.md) |

Check each guide’s provider and qualification status. A simulator rehearsal does not
establish that a procedure is available in a hosted environment.

## Planned hosted procedures

[Hosted administration](hosted-administration.md) covers application releases, maintenance
and restore. These procedures still require staging qualification before live use.

[All procedures](README.md) · [Documentation home](../README.md)
