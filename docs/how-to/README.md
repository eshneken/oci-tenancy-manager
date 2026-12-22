# How-to and review procedures

[Finalization and notice checks](real-oci-test-manifest.md#readiness-renewal-and-email-context)

[Activation administrator as accountable owner](real-oci-test-manifest.md#activation-administrator-as-accountable-owner) covers account reuse, grant verification and bootstrap cleanup.

[Hosted lifecycle permissions and child deletion safeguards](oke-workload-identity.md#identities-and-authority) · [Versioned application configuration](hosted-startup.md#worker-activation) [Hosted Forge branding](hosted-startup.md#update-hosted-instance-branding).

Start with the [operator runbook](operator-runbook.md) for staging access and common tenancy tasks.

- [One-time database bootstrap](database-bootstrap.md) — staging procedure and production prerequisites.
- [Staging application rollout plan](staging-rollout.md) — [environment audit](staging-rollout.md#environment-audit-and-remaining-checks), hosted deployment, [staging mailbox checks](lifecycle-email-runbook.md#staging-mailbox-qualification), [organization connector](staging-rollout.md#5-integrate-the-organization-connector), [daily connector schedule](kubernetes-workloads.md#daily-connector-schedule), [manual feed execution and receiver logs](kubernetes-workloads.md#release-the-organization-connector) and scheduling.

- [External OCI tenancy import operator handoff](external-tenancy-import-operator.md) — invitation verification, bootstrap handoff and individual or shared owner mapping.

- [OCI recovery repair qualification](real-oci-test-manifest.md#full-oci-recovery-replacement-qualification) — account replacement, canonical Console names and detached Console cleanup and recovery write backoff.

[Shared OCI write backoff qualification](real-oci-test-manifest.md#shared-oci-write-backoff-qualification) tracks live results for the newly connected writes.

- [Exact retired Vault version cleanup](../reference/oci-read-retry-audit.md#exact-retired-vault-version-cleanup--3-december-2026) — predecessor receipt, one-send scheduling and separate cleanup disposition; [live qualification Pending](real-oci-test-manifest.md#retired-vault-version-worker-cleanup--3-december-2026).
- [Parent Vault cleanup after OCI termination](../reference/tenancy-deletion.md#parent-vault-cleanup) — verified user removal, Vault retention, and runtime signer qualification.
- [Post-merge Vault policy qualification](laptop-oci-development.md#post-merge-vault-cleanup-policy-qualification) — verify the existing development grant in the protected Terraform plan.

- [Simplified signing rotation](../reference/oci-read-retry-audit.md#simplified-signing-rotation--3-december-2026) — current four-GET candidate proof, one-send CURRENT/retirement and 41-GET source model; [live qualification Pending](real-oci-test-manifest.md#simplified-signing-rotation--3-december-2026).

- [Candidate proof endpoint propagation](real-oci-test-manifest.md#candidate-proof-endpoint-propagation--3-december-2026) — exact-candidate authentication recovery across proof reads.

- [Staging exception recovery and held resume](real-oci-test-manifest.md#staging-exception-recovery-and-original-operation-resume--3-december-2026) — original version reconciliation, guarded resume and live qualification.

- [Confirmed signing-key CURRENT publication](real-oci-test-manifest.md#confirmed-signing-key-current-publication--3-december-2026) — exact confirmed version, one conditional promotion and read-only replay.

- [Automatic signing propagation qualification](real-oci-test-manifest.md#automatic-signing-rotation-propagation--3-december-2026) — bounded native deferral, exact receipts and pending live verification.

- [Vault retirement readback correction](real-oci-test-manifest.md#vault-retirement-readback-correction--2-december-2026) — verified live scheduling propagation and retained acknowledgement qualification.
- [Second-child completion and owner restoration](real-oci-test-manifest.md#second-child-finalization-and-owner-restoration--2-december-2026) — verified cleanup, preserved history and pending fresh-flow qualification.
- [Bootstrap credential order qualification](real-oci-test-manifest.md#bootstrap-credential-order-qualification--2-december-2026) — full setup with bootstrap, permanent verification before retirement, and preserved live review state. [Bounded verification](../reference/tenancy-onboarding.md#bounded-finalization-verification) documents the separate baseline and access windows.

- [Approved quota recovery qualification](real-oci-test-manifest.md#approved-quota-retry-and-finalization-review--2-december-2026) — original token and audit preservation, finalization review, and the unresolved authentication cause.

- [First manual child checkpoint](laptop-oci-development.md#optional-laptop-creation-composition) — earlier 8445 installation with a pinned signer and dedicated worker through verified handoff.
- [First-child operator recovery procedure](laptop-oci-development.md#first-child-operator-recovery-procedure) — one-time Vault Console checks, undisclosed password replacement and retirement prerequisites. Pending integration and live execution.
- [Existing-child setup qualification](laptop-oci-development.md#existing-child-setup-qualification) — receipt-bound eligibility and fresh handoff on 8445.
- [Per-operation setup and Vault custody follow-up](real-oci-test-manifest.md#per-operation-setup-and-vault-custody-follow-up) — observed Vault throttling and the installed readback changes.
- [Recovery group ownership qualification](real-oci-test-manifest.md#recovery-group-ownership-qualification) — verified zero-owner behavior and the new setup recipe.
- [Repaired child finalization](real-oci-test-manifest.md#repaired-child-finalization-and-matched-8445-installation) — verified cleanup, activation and the matched 8445 installation after recovery.
- [Clean laptop creation qualification](real-oci-test-manifest.md#clean-laptop-creation-qualification--2-december-2026-et) — 43 verified steps and Active registration in Phoenix.
- [Development IAM and disposable Vault qualification](laptop-oci-development.md#development-iam-and-vault-qualification--30-november-2026) — observed live scope and held GitHub input synchronization.

Use a deliberate local installation and preserve saved user data. Tests that mutate state use
isolated synthetic fixtures; private enrollment factors do not belong in reports or chat.

- [Stakeholder demo script](stakeholder-demo.md) — natural 30-minute flow, 12-minute route, presenter cues and three synthetic CSVs; preserve saved data and rehearse installed capabilities

- [Real OCI manual test manifest](real-oci-test-manifest.md) — maintain pending live-only cases for every slice
- [Transferred child tenancy deletion qualification](real-oci-test-manifest.md#transferred-child-tenancy-deletion)
- [Full OCI recovery replacement qualification](real-oci-test-manifest.md#full-oci-recovery-replacement-qualification) — managed policy, missing grants, missing account and Vault CURRENT cases.
- [Pending shared-import adoption qualification](real-oci-test-manifest.md#shared-import-existing-user-adoption) — exact existing users, multiple/shared scopes, full lifecycle and read-only drift
- [Employee offboarding with OCI associations](real-oci-test-manifest.md#employee-offboarding-with-oci-associations) — reviewed child actions, partial completion and operator recovery.
- [Hosted administrator enrollment and runbooks](hosted-administration.md) — design-stage application, infrastructure, combined/settings updates and backup/restore procedures; implementation and staging walkthrough required before live use
- [Terraform state bootstrap](terraform-state-bootstrap.md) — operator setup, [exchange rollover](terraform-state-bootstrap.md#github-exchange-client-rollout), [GitHub identity policy ownership](terraform-state-bootstrap.md#domain-owned-github-identity-policy), [named development workflow subject](terraform-state-bootstrap.md#named-development-workflow-subject), [runtime application policy delegation](terraform-state-bootstrap.md#runtime-application-policy-delegation), and [hosted reader-policy permissions](terraform-state-bootstrap.md#hosted-reader-policy-writes)
- [Staging pgAdmin access](staging-pgadmin.md) — Bastion SSH readiness, TLS and [pre-migration inspection grants](staging-pgadmin.md#database-bootstrap-checklist).
- [Network foundation](network-foundation.md) — subnet/routing/NSG source, private shared-input rendering and platform initialization; OKE/managed PostgreSQL and optional [held managed ingress](managed-ingress.md) source; live qualification pending
- [Enhanced OKE and worker bootstrap](oke-foundation.md) — source-restricted public API, private E5 node/pod bindings, optional cloud-init via protected Environment variables and pending Falcon AMD64 qualification
- [OKE traffic matrix](oke-network-traffic.md) — explicit control/CNI/DNS/egress rules, private FLB default and optional backend/health rules and pending job-specific admission
- [Platform versions and image selection](platform-versions.md) — OKE `v1.37.1` and PostgreSQL `18` pins, automatic image resolution, staging operator pins and private staging-to-production image handoff
- [Pending credential-security qualification](real-oci-test-manifest.md#credential-security-lifecycles) — recovery-console CIDR boundary and 30-day automation-key retirement
- [Local review: Required users and manual Check now](required-users-runbook.md) — fresh simulated create/import, result provenance and historical unqualified records; [inventory summary follow-up](required-users-runbook.md#inventory-summary-source-checkpoint) is ready in the upgraded main preview
- [Replace the automation account](required-users-runbook.md#replace-the-automation-account) — guided OCI replacement, signing cutover and user recheck.
- [Manual check: baseline updates](baseline-update-runbook.md)
- [Manual review: configuration drift visibility](configuration-drift-runbook.md), including
  [pending real-OCI drift/repair tests and automated coverage](configuration-drift-runbook.md#pending-real-oci-manual-validation),
  plus [pending required-user presence cases](configuration-drift-runbook.md#pending-required-user-presence-qualification)
- [Local review: lifecycle email and environment routing](lifecycle-email-runbook.md), including [OCI development and staging qualification](lifecycle-email-runbook.md#6-qualify-oci-lifecycle-notices) and [additional lifecycle notices](lifecycle-email-runbook.md#additional-lifecycle-notices)
- [Local quality checks](local-quality-checks.md) — current backend/frontend gates and disposable integration
- [Organization Mapping — manual test runbook](organization-mapping-runbook.md), including [return/consent correction checks](organization-mapping-runbook.md#return-and-destructive-consent-correction-review-after-installation) after deliberate installation
- [Retired parallel Alchemy Forge Test instance](parallel-local-instance.md) — historical instructions only; current local use is8443 only, with no new instance creation
- [Manual review: administrator responsibility takeover](responsibility-runbook.md)
- [Manual review: tenancy detail, shared access and onboarding](tenancy-refinements-runbook.md)

Cloud bootstrap, managed services and scheduled drift acquisition have separate qualification
requirements in [the build order](../engineering-design/18-database-ci-and-build-order.md).
These procedures do not authorize deployment, repository publication or live OCI changes.

- [GitHub checkpoints and CI definitions](github-checkpoints.md) — backend unit and PostgreSQL/browser gates, including [integration lane evidence](github-checkpoints.md#backend-partition-and-evidence)

Workflow definitions are repository artifacts; hosted runs, branch protection and deployment
qualification must be verified separately. This guide does not authorize cloud deployment.

- [Manual review: current-month cost visibility](test-cost-visibility.md)

The [required-user runbook](required-users-runbook.md) now uses one Refresh user data action for provider acquisition, with automatic progress updates.

The [live OCI manifest](real-oci-test-manifest.md#pending-explicit-owner-retention-and-identity-removal)
includes replacement verification, identity retention/removal and manual resource-cleanup qualification.

- [Recovery-policy UI checkpoint](recovery-policy-ui-checkpoint.md): safe local inspection of independent user and console-policy controls.

- [Review contextual operation Back links](operation-navigation.md) — source navigation follow-up; check its separate validation/install receipt before manual main review

- [Managed signing-key rotation local review](signing-key-rotation-runbook.md): newly onboarded simulated child, original schedule, guarded manual expedite and immutable history; use after confirmed installation.

- [Container development](container-development.md) — installed image, SQLite exception, private build-context checks and disposable image qualification

- [Managed PostgreSQL foundation](managed-postgresql.md) — private two-node service, optional Bastion and pgAdmin, recovery policy and upgrade safeguards; live qualification pending

- [Vault custody foundation](vault-foundation.md) — composed hosted Vaults, software-protected keys, service-generated database credential and reader IAM

- [Hosting compartment input](hosting-compartment.md) — required per-environment Actions Secret, private renderer and one-compartment placement across infrastructure roots

- [Hosted Kubernetes workload bundle](kubernetes-workloads.md) and [internal organization receiver](kubernetes-workloads.md#internal-organization-receiver) — disabled API/worker/migration manifests, immutable settings, credential references and strict schema checks; startup mechanics implemented; hosted composition/activation pending.

- [Hosted startup](hosted-startup.md) — [database connection recovery](hosted-startup.md#stale-database-connections), [private settings review](hosted-startup.md#review-the-settings-before-release), [SSO diagnostics](hosted-startup.md#diagnose-a-corporate-sign-in-failure), [workload credential renewal](hosted-startup.md#oci-client-startup), TLS and roles, readiness, migration, [OKE-backed API launcher and worker composition](hosted-startup.md#api-and-worker-composition), and [initial organization setup](hosted-startup.md#initial-organization-mapping-and-import).

- [Schema-changing release maintenance](hosted-administration.md#schema-changing-application-release) — approved V1 drain/migrate/start/reopen procedure; unchanged-schema releases roll normally.


- [Laptop OCI development](laptop-oci-development.md) — named API-key profiles, parent-tenancy drift, the real-creation implementation boundary, Terraform bootstrap, and [bounded browser-client activation](laptop-oci-development.md#development-forge-browser-client-activation).


- [Hosted workload identity and Vault IAM](oke-workload-identity.md) — security-root Vault handoff, cluster-bound policies, projected tokens and remaining live checks.


- [V1 NSG-only networking](nsg-only-networking.md) — network controls, relay inputs and pending live checks; pod policy engine deferred.

- [Managed ingress, staging origin checks and gateway permissions](managed-ingress.md) — inspect the HTTPS gateway, private listener and worker health.

- [Application release review](application-releases.md) — staging deployment preflight, SQLite eligibility and release failure diagnostics, manual or automatic three-file verification, qualified master-only Actions dispatch, required integration-lane results and publisher/signature evidence, intentional wrong-Checkpoint rejection and remaining acceptance/deployment/custody boundaries.

- [Review and apply an infrastructure plan](infrastructure-plans.md), including [one infrastructure plan per environment](infrastructure-plans.md#one-infrastructure-plan-and-apply-per-environment) — staging infrastructure scope and separate environment setup,
  private inputs, held plan/apply workflows, manual staging-test confirmation and single-attempt
  failure/recovery procedure and security-rule state reconciliation; live OCI qualification remains Pending.

Creation workflow: [proposed application IAM](laptop-oci-development.md#creation-workflow-iam-qualification-proposal) and [pending live qualification](real-oci-test-manifest.md#oci-creation-users-vault-and-baseline).

- [Finalization request reduction](real-oci-test-manifest.md#finalization-request-reduction) — rehearsal counts and live qualification status.

- [Completed first-child finalization](real-oci-test-manifest.md#completed-first-child-finalization--1-december-2026) — actual completion and request measurements, with remaining qualification kept explicit.

[General retirement and owner-profile follow-up](real-oci-test-manifest.md#general-retirement-and-owner-profile-follow-up--1-december-2026) records the current owner-profile and temporary-user cleanup qualification.

[Development welcome delivery and cleanup](real-oci-test-manifest.md#development-welcome-delivery-and-cleanup--2-december-2026)
records the completed isolated email test and the next-child setup checkpoint.

[Second creation observation and handoff recovery](real-oci-test-manifest.md#second-creation-observation-and-handoff-recovery--2-december-2026) records the asynchronous creation fix and pending setup checkpoint.

[Handoff propagation backoff checkpoint](real-oci-test-manifest.md#handoff-propagation-backoff-checkpoint--2-december-2026) records verification, retry qualification and the pending setup confirmation.

- [Duplicate-name fallback checkpoint](real-oci-test-manifest.md#duplicate-name-fallback-checkpoint--2-december-2026) — targeted 8445 qualification, laptop signup preflight and pending live qualification of duplicate responses and automatic bootstrap cleanup.

Initial identity readiness: [initial first-use pause](../reference/oci-read-retry-audit.md#initial-identity-propagation-pause--3-december-2026); one fresh 8445 rotation completed without intervention, with CURRENT promotion and old-key retirement independently verified.

[Fresh uninterrupted signing rotation](real-oci-test-manifest.md#fresh-uninterrupted-signing-rotation--3-december-2026) records the successful 8445 run and remaining diagnostic limits.

[Ten-second initial rotation pause](../reference/oci-read-retry-audit.md#ten-second-initial-pause-experiment) records four candidate 401 continuations and completion after one user resume.

[Thirty-second initial rotation pause preparation](../reference/oci-read-retry-audit.md#thirty-second-initial-pause-preparation) records five candidate continuations and completion after one user resume.

[Sixty-second initial rotation pause preparation](../reference/oci-read-retry-audit.md#sixty-second-initial-pause-preparation) records four candidate 401 continuations and completion after one user resume; the queued-resume status fix remains installed.

[Accepted OCI resume status](../reference/signing-key-rotation.md#accepted-oci-resume-status) keeps metadata polling active without changing held provider-read authority.

[120-second initial rotation pause preparation](../reference/oci-read-retry-audit.md#120-second-initial-pause-preparation) completed automatically on 8445 in 8:59 with four candidate 401 waits, CURRENT 8 and old-key retirement verified.

[120-second live result and client isolation](../reference/oci-read-retry-audit.md#120-second-live-result-and-client-isolation) records the five-run comparison and fresh-client regression.

[240-second initial rotation pause preparation](../reference/oci-read-retry-audit.md#240-second-initial-pause-preparation) records the next user-requested experiment and bounded four-minute browser check.
