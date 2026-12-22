# Documentation

[Finalization renewal](reference/oci-read-retry-audit.md#temporary-access-readiness-renewal) · [Tenancy email context](reference/lifecycle-email.md#tenancy-identification)

[Activation administrator as accountable owner](how-to/real-oci-test-manifest.md#activation-administrator-as-accountable-owner) covers account reuse, grant verification and bootstrap cleanup.

[Hosted lifecycle permissions and child deletion safeguards](how-to/oke-workload-identity.md#identities-and-authority) · [Versioned application configuration](how-to/hosted-startup.md#worker-activation)

- [Hosted Forge branding](how-to/hosted-startup.md#update-hosted-instance-branding) — release defaults, settings overrides and rollout checks.
- [One-time database bootstrap](how-to/database-bootstrap.md) — staging procedure and production prerequisites.
- [Staging application rollout plan](how-to/staging-rollout.md) — [environment audit](how-to/staging-rollout.md#environment-audit-and-remaining-checks), Actions deployment, operator parity, [mailbox qualification](how-to/lifecycle-email-runbook.md#staging-mailbox-qualification), recovery checks, [organization connector](how-to/staging-rollout.md#5-integrate-the-organization-connector), [daily connector schedule](how-to/kubernetes-workloads.md#daily-connector-schedule), [private feed deployment and receiver diagnostics](how-to/kubernetes-workloads.md#release-the-organization-connector) and recurring jobs.

- [OCI employee offboarding](how-to/real-oci-test-manifest.md#employee-offboarding-with-oci-associations) — existing OCI tenancy actions and partial-failure operator qualification.

- [OCI assigned baseline check](reference/configuration-drift.md#oci-assigned-baseline-check) — the read-only tenancy details check and its call budget.

- [Exact retired Vault version cleanup](reference/oci-read-retry-audit.md#exact-retired-vault-version-cleanup--3-december-2026) — predecessor receipt, one-send scheduling and separate cleanup disposition; [live qualification Pending](how-to/real-oci-test-manifest.md#retired-vault-version-worker-cleanup--3-december-2026).

- [300-second initial pause experiment](reference/oci-read-retry-audit.md#300-second-initial-pause-experiment) — latest 8445 timing change and baseline.
- [Simplified signing rotation](reference/oci-read-retry-audit.md#simplified-signing-rotation--3-december-2026) — current four-GET candidate proof, one-send CURRENT/retirement and 41-GET source model; [live qualification Pending](how-to/real-oci-test-manifest.md#simplified-signing-rotation--3-december-2026).

- [Candidate proof endpoint propagation](reference/oci-read-retry-audit.md#candidate-proof-across-independently-accepting-endpoints--3-december-2026) — exact-candidate authentication recovery across proof reads.

- [Staging exception recovery and held resume](reference/oci-read-retry-audit.md#staging-exception-recovery-and-held-resume--3-december-2026) — original version reconciliation, guarded resume and live qualification.

- [Confirmed signing-key CURRENT publication](reference/oci-read-retry-audit.md#confirmed-signing-key-current-publication--3-december-2026) — exact confirmed version, one conditional promotion and read-only replay.

- [Automatic signing propagation recovery](reference/oci-read-retry-audit.md#queued-propagation-recovery--3-december-2026) — bounded native deferral, exact receipts and pending live verification.

- [Vault retirement readback correction](how-to/real-oci-test-manifest.md#vault-retirement-readback-correction--2-december-2026) — synthetic and live disposable-secret qualification of automatic reads without repeated scheduling.

- [Second-child completion and owner restoration](how-to/real-oci-test-manifest.md#second-child-finalization-and-owner-restoration--2-december-2026) — verified cleanup, preserved history, timing fixes and pending fresh-flow qualification.

- [Bootstrap credential order qualification](how-to/real-oci-test-manifest.md#bootstrap-credential-order-qualification--2-december-2026) — full setup with bootstrap, permanent verification before retirement, and preserved live review state. [Bounded finalization verification](reference/tenancy-onboarding.md#bounded-finalization-verification) separates baseline observation from current access readiness.

- [Bootstrap through full setup](reference/tenancy-onboarding.md#bootstrap-through-full-setup--2-december-2026) — bootstrap writes all initial child setup; permanent access verifies before temporary retirement.

- [Approved quota recovery qualification](how-to/real-oci-test-manifest.md#approved-quota-retry-and-finalization-review--2-december-2026) — original token and audit preservation, finalization review, and the unresolved authentication cause.

- [OCI creation read retry audit](reference/oci-read-retry-audit.md) — shared retry ownership, exact guards, cache invalidation and intentional exceptions.

- [Temporary frontend dependency exception](reference/frontend-security-exception.md) — exact advisory acceptance approved for merging; existing update watch and all other security gates remain in force.

Use this index for the current application. Historical checkpoints explain past decisions; they
are not competing implementation instructions or proof of real OCI behavior.

**Current local environments — 30 November 2026:** the saved
[review simulator on8443](https://localhost:8443) is preserved separately from the explicitly approved
[OCI laptop development instance on8445](how-to/laptop-oci-development.md).
The [former8444 instance is retired](how-to/parallel-local-instance.md).
[OCI recovery replacement and canonical Console names](reference/recovery-network-repair.md#full-oci-recovery-replacement) and [recovery write backoff](reference/recovery-network-repair.md#recovery-replacement-write-throttling) have [pending operator cases](how-to/real-oci-test-manifest.md#full-oci-recovery-replacement-qualification). The [OCI write throttling inventory](reference/oci-read-retry-audit.md#explicit-oci-write-throttling) tracks the covered dispatch boundaries.

[Shared OCI write backoff qualification](how-to/real-oci-test-manifest.md#shared-oci-write-backoff-qualification) tracks live results for the newly connected writes.
Earlier dated preservation receipts remain historical evidence.

- [Refresh all tenancy data: fleet scope, progress and replay limits](reference/fleet-refresh.md) — targeted local qualification PASS; saved publication PASS.


| Need | Start here |
| --- | --- |
| Application screenshots and overview | [Main README](../README.md) and [synthetic screenshot provenance](screenshots/README.md) |
| Complete implemented ER and every table/column | [Full-size diagram](architecture/diagrams/implemented-full-er.svg) and [table directory](architecture/implemented-database.md) |
| OCI deployment context and logical software architecture | [Architecture overview](architecture/README.md) — current vs planned boundaries |
| Technology catalog and how each tool is used | [Grouped project technology catalog](../README.md#technology-catalog) |
| Product scope and acceptance criteria | [Product specification](product/oci-tenancy-manager-spec.md) |
| Present Alchemy Forge to stakeholders | [30-minute demo script, 12-minute route and synthetic CSV sequence](how-to/stakeholder-demo.md) |
| Current architecture and approved future design | [Engineering design](engineering-design/README.md) |
| Organization feed connectors | [OTM receiver, centralized deployment, manual Secrets, seeding and guardrails](engineering-design/27-organization-feed-connectors.md), [freshness and failed imports](engineering-design/27-organization-feed-connectors.md#organization-screen) and [V1 submission contract](contracts/organization-feed-v1.md) |
| Adopt existing shared-tenancy users | [Shared-import adoption and local publication receipt](engineering-design/24-imported-membership-adoption.md) — 477-test suite and saved8443 migration0029 publication PASS under explicit local risk acceptance; hosted checks remain required with the [exact owner-approved advisory exception](reference/frontend-security-exception.md), live OCI Pending |
| Remove adopted OCI members and transfer ownership | [Native lifecycle requirements](engineering-design/24-imported-membership-adoption.md#oci-removal-and-ownership-transfer-for-adopted-accounts) and [Current members](reference/required-users-screen.md#adopted-members) |
| Shared-root joining and replacement-owner access | [Later source follow-up](engineering-design/24-imported-membership-adoption.md#transfer-privilege-evidence-local-source-follow-up-and-real-adapter-gate) — [published local checkpoint](engineering-design/24-imported-membership-adoption.md#root-membership-and-owner-promotion-follow-up--17-november-2026) with targeted/retry qualification; fresh app1564f8c integration481 PASS, hosted checks require the [exact approved audit policy](reference/frontend-security-exception.md) |
| Lifecycle action/failure email | [OCI development and staging qualification](how-to/lifecycle-email-runbook.md#6-qualify-oci-lifecycle-notices), [responsible-only scope and parity](reference/lifecycle-email.md#lifecycle-notice-parity--6-november-2026), [source checkpoint](history/lifecycle-notice-parity-checkpoint-2026-11-06.md) |
| Find recorded work by type | [Operations filters](reference/operations.md#operation-type-filtering--10-november-2026), [checkpoint receipt](history/operations-filter-checkpoint-2026-11-10.md) |
| Recovery-window wait before key replacement | [Targeted correction qualified; saved republication PASS](reference/signing-key-rotation.md#recovery-window-waiting) |
| Signer setup authority and rotation regression scope | [Current authority checks](reference/signing-key-rotation.md#setup-authority-and-ship-regression-checks--10-november-2026) |
| Worker deployment sizing | [Staging/production targets and qualification](engineering-design/06-platform-and-delivery.md#accepted-initial-worker-sizing--10-november-2026) |
| Development Terraform ownership and SSO rollout | [Local bootstrap and GitHub Actions](how-to/laptop-oci-development.md#development-infrastructure-through-github-actions), [browser-client activation](how-to/laptop-oci-development.md#development-forge-browser-client-activation) |
| Paid OCI platform and candidate capacity | [Enhanced OKE, E5 nodes and managed PostgreSQL](engineering-design/06-platform-and-delivery.md#paid-tenancy-platform-direction-and-candidate-sizing--13-november-2026) |
| Ashburn backups and restore qualification | [V1 backup policy, sizing and regional boundary](engineering-design/06-platform-and-delivery.md#ashburn-v1-backup-policy-proposal--13-november-2026) |
| Staging, production and release promotion | [Common Terraform layout](engineering-design/24-environments-and-promotion.md#terraform-layout-for-each-environment), [isolated environments and build-once delivery](engineering-design/24-environments-and-promotion.md) |
| Operate staging infrastructure and manage tenancies | [Operator runbook](how-to/operator-runbook.md) |
| Hosted administrator updates, backup and restore | [Human-readable operating runbooks](how-to/hosted-administration.md) — design-stage procedures, pending staging qualification |
| Forge corporate sign-in and onboarding | [8445 pilot](reference/corporate-sso.md), [local milestone and hosted handoff](engineering-design/26-administrator-sso.md#local-milestone-and-hosted-handoff), [manual acceptance](how-to/real-oci-test-manifest.md#forge-administrator-sso-and-onboarding) |
| Terraform state foundation | [Implemented layout and mock-only tests](../infra/README.md), [operator bootstrap procedure](how-to/terraform-state-bootstrap.md), [named development workflow subject](how-to/terraform-state-bootstrap.md#named-development-workflow-subject) — live qualification pending |
| Network foundation | [Subnets, private OKE load balancer default, routing, protected source allowlist and private-input renderer](how-to/network-foundation.md) — OKE and managed PostgreSQL source attached; optional [held managed ingress](how-to/managed-ingress.md) and live qualification documented separately |
| Enhanced OKE, worker initialization and sensor | [Cluster/pool fields and private cloud-init procedure](how-to/oke-foundation.md), [NSG traffic matrix](how-to/oke-network-traffic.md) — live AMD64 sensor, deployment and connectivity qualification pending |
| Hosting compartment | [Protected environment input and single-compartment placement](how-to/hosting-compartment.md) — required reference in all infrastructure roots; live tenancy value pending |
| Vault custody foundation | [Single-compartment Vaults, software-protected keys and scoped database-reader IAM](how-to/vault-foundation.md) — source implemented; ingestion/effective permissions and live qualification pending |
| Managed PostgreSQL foundation | [Private database, credentials, backups and upgrade safeguards](how-to/managed-postgresql.md) — PostgreSQL 18 build target, optional Bastion and pgAdmin qualification; live recovery/HA/TLS qualification pending |
| OKE/PostgreSQL versions and node image resolution | [Protected variables, staging operator image pins and image promotion](how-to/platform-versions.md) — OKE `v1.37.1` and PostgreSQL `18` in both environments; live qualification pending |
| App ingress and recovery-console source restrictions | [Shared allowlist contract](engineering-design/06-platform-and-delivery.md#shared-inbound-source-allowlist--13-november-2026) — one private environment input; live enforcement pending |
| Create/import bootstrap handoff and copy fields | [Public bootstrap handoff](reference/tenancy-onboarding.md#public-bootstrap-handoff--12-november-2026), [complete action and field dictionary](reference/tenancy-onboarding.md#complete-contract-field-dictionary) |
| External OCI tenancy import | [Operator handoff and owner mapping](how-to/external-tenancy-import-operator.md), [destination membership verification](engineering-design/08-oci-sdk-call-design.md#external-import-destination-proof) |
| Maintained container base, isolated qualification and security gate | [Container development and image scan exceptions](how-to/container-development.md) |
| Run the application | [Local HTTPS setup](reference/local-application.md) — saved PostgreSQL 18.7 preview and separate [OCI development setup](reference/local-application.md#local-oci-provider-development) |
| Manual required-user presence checks | [Current check fields, authority and ER](reference/user-presence-checks.md) |
| Presence-only connection foundation | [Current fields, ER and qualification boundary](reference/user-presence-connections.md) |
| Compact required-user inventory summary | [Fields and state rules](reference/required-users-summary.md) — [local qualification/main update](history/required-users-summary-checkpoint-2026-11-06.md) |
| Review required user identities | [Screen and field map](reference/required-users-screen.md), [OCI tenancy detail](reference/required-users-screen.md#oci-tenancy-detail), [local runbook](how-to/required-users-runbook.md) |
| Replace the automation account | [Operator steps](how-to/required-users-runbook.md#replace-the-automation-account), [provider request audit](reference/oci-read-retry-audit.md#manual-automation-access-verification) |
| Canonical domain/user identities and ER | [Binding field guide](reference/managed-object-bindings.md) |
| Implemented fields, API behavior and limits | [Reference guides](reference/README.md) |
| Directory return and destructive consent correction | [Current source contract](reference/organization-workflows.md#destructive-consent-and-directory-return-correction--source-checkpoint) — locally qualified; main preview updated, live OCI pending |
| Review/test/operator procedures | [How-to guides](how-to/README.md) |
| Accepted engineering decisions | [D1–D17](decisions/engineering-review-decisions.md), [D18–D58](decisions/design-decisions.md) |
| Diagram source and generated views | [Architecture diagrams](architecture/diagrams/README.md) |
| GitHub checkpoints and CI definitions | [Checkpoint workflow guide](how-to/github-checkpoints.md), [isolated CI runners, required lanes and timing evidence](engineering-test-plan.md#current-local-cadence-and-integration-budget--9-november-2026), [responsive geometry checks](how-to/github-checkpoints.md#responsive-browser-geometry) |
| All pending real-OCI manual qualification | [Live test manifest](how-to/real-oci-test-manifest.md) |
| Pending real-OCI drift and repair validation | [Manual checklist and automated coverage](how-to/configuration-drift-runbook.md#pending-real-oci-manual-validation) |
| Required quality/security conventions | [Testing](engineering-test-plan.md), [security](security-review-policy.md), [code documentation](code-documentation-policy.md), [UI review](ui-ux-review-policy.md) |
| Visual and interaction authority | [UI baseline](../DESIGN.md), [screen authority](ui-screen-authority.md) |
| Former-owner retention/removal qualification | [Current workflow](reference/organization-workflows.md), [dated receipt](history/ownership-disposition-checkpoint-2026-11-07.md) |
| Saved costs and user results | [Read compatibility and persistence](reference/README.md), [qualified fix](history/persisted-read-compatibility-checkpoint-2026-11-07.md) — membership changes retain compatible dated database observations |
| Confirmed missing required-user notices | [Incident/routing model and full field dictionary](reference/required-user-alerts.md), [qualified checkpoint](history/required-user-alerts-checkpoint-2026-11-07.md) |
| Local build cadence | [Targeted UI checks, Mailpit diagnostics, full milestone/PR gates and the 15-minute budget](engineering-test-plan.md#current-local-cadence-and-integration-budget--9-november-2026) |
| Prior checkpoints | [Dated history](history/README.md) |

OCI creation implementation and pending live boundary: [users, Vault and pinned baseline](reference/tenancy-onboarding.md#oci-creation-implementation-boundary--30-november-2026), with an [explicit IAM qualification proposal](how-to/laptop-oci-development.md#creation-workflow-iam-qualification-proposal).
[Recovery password and ordered setup follow-up](reference/tenancy-onboarding.md#recovery-password-and-orchestration-qualification-follow-up) records the actual Default-domain canary results and held deployment boundary.
Conditional policy/user writes, worker-only pending registration and billing confirmation: [source qualification](reference/tenancy-onboarding.md#conditional-writes-and-pending-registry-source-follow-up).
Recovery predicate grammar, permanent-signer audit gate and held worker/transport composition: [qualification boundary](reference/tenancy-onboarding.md#recovery-signon-grammar-qualification).

- [First manual child checkpoint](how-to/laptop-oci-development.md#optional-laptop-creation-composition) — earlier 8445 source through creation and read-only handoff. Its first operation stopped before OCI egress. [Installed preflight follow-up](how-to/real-oci-test-manifest.md#creation-preflight-follow-up)
- [First-child operator recovery procedure](how-to/laptop-oci-development.md#first-child-operator-recovery-procedure) — approved one-time V1 check and undisclosed V2 replacement. Integration and live execution pending.
- [Existing-child setup qualification](how-to/laptop-oci-development.md#existing-child-setup-qualification) — receipt-bound eligibility, fresh handoff and conditional cleanup consent on 8445.
- [Per-operation setup and Vault custody follow-up](how-to/real-oci-test-manifest.md#per-operation-setup-and-vault-custody-follow-up) — observed throttling, installed allowlist removal and bounded readback.
- [Recovery group ownership qualification](how-to/real-oci-test-manifest.md#recovery-group-ownership-qualification) — verified zero-owner readback and the new journaled setup step.
- [Repaired child finalization](how-to/real-oci-test-manifest.md#repaired-child-finalization-and-matched-8445-installation) — verified cleanup, atomic activation and the matched local installation after recovery.
- [Clean laptop creation qualification](how-to/real-oci-test-manifest.md#clean-laptop-creation-qualification--2-december-2026-et) — user-initiated creation in Phoenix reached Active with 43 verified steps and no holds or repairs.
- [Development IAM and disposable Vault qualification](how-to/laptop-oci-development.md#development-iam-and-vault-qualification--30-november-2026) — policy-only apply, zero-change plan, scheduled test-secret deletion and remaining creation gates.
- [Tenancy deletion](reference/tenancy-deletion.md), [member removal and ownership transfer](reference/organization-workflows.md) preserve employee status without reopening setup.
- [Parent Vault cleanup after OCI termination](reference/tenancy-deletion.md#parent-vault-cleanup) — verified user removal, delayed whole-secret schedules and live qualification.
- [Active import lifecycle parity](reference/tenancy-deletion.md#active-import-lifecycle-parity)
- [Post-merge Vault policy qualification](how-to/laptop-oci-development.md#post-merge-vault-cleanup-policy-qualification) — verify the existing development grant in the protected Terraform plan.

## Source of truth

[Selected credential security design](engineering-design/22-credential-security-lifecycles.md):
recovery-only MFA exemption with configurable console CIDRs and 30-day automation-key retirement.
User-selected design; local policy checks, perimeter-only repair,
[password custody/rotation](reference/recovery-password-access.md) and
[managed signing-key rotation](reference/signing-key-rotation.md) have their separately recorded
local qualification. Full milestone and live OCI qualification remain separate.

Current [manual required-user checks](reference/user-presence-checks.md) connect the internal presence
boundary, exact identity mappings and one selected simulated connection to asynchronous acquisition
and dated per-account results. Local qualification and the main-preview upgrade pass with all existing data preserved; [the dated receipt](history/manual-presence-checkpoint-2026-11-06.md) records the complete results and unchanged parallel preview. Live OCI presence, permissions and credentials remain unqualified.

Earlier checkpoints remain historical context: [internal boundary](history/required-user-presence-checkpoint-2026-11-06.md),
[onboarding capture](history/onboarding-user-capture-checkpoint-2026-11-06.md),
[canonical bindings](history/managed-identity-bindings-checkpoint-2026-11-06.md),
[identity-record screen](history/required-users-screen-checkpoint-2026-11-06.md) and
[connection foundation](history/presence-connection-checkpoint-2026-11-06.md). Their earlier no-check
statements do not supersede the current check reference or qualify actual OCI behavior.
Current configuration work includes [guarded selected-object repair](reference/configuration-repair.md)
through the existing durable operation worker, with [all-category/override regression coverage](reference/configuration-repair.md#all-category-repair-qualification--6-november-2026). Its [local checkpoint](history/configuration-repair-checkpoint-2026-11-06.md)
records qualification and remaining deployment boundaries.


The [provider file-separation decision](engineering-design/02-operations-and-provider.md#provider-contract-and-implementation-files--5-november-2026)
records the contract/simulator/real-adapter layout. The [implemented provider layout](reference/provider-layout.md)
describes the extracted files and qualification limits.

Application source, frozen migrations and qualified tests describe implemented behavior. Python
models and validators generate backend/contracts/ and frontend types; exported schemas do not encode
every cross-field or transaction rule. Reference guides explain these boundaries. Engineering chapters
and accepted decisions also describe future OCI/hosting capabilities; a design approval is not runtime
qualification. Static walkthroughs illustrate their declared design subset and do not override the
current React implementation. The earlier prototype and its operating guides are retired; use the current application references.

Private evidence and HR inputs are intentionally not distributed. Public validation requirements
must not depend on those files. The bounded [C5 static-contract receipt](contracts/receipts/c5-contract-checks-2026-10-28.json)
is retained for reproducible contract checking, not as production/provider certification.


## Documentation directory contents

| Subdirectory | Contents |
| --- | --- |
| [product/](product/) | Product scope and acceptance criteria |
| [engineering-design/](engineering-design/README.md) | Approved architecture, journeys and future qualification boundaries |
| [reference/](reference/README.md) | Implemented API/model/settings reference |
| [how-to/](how-to/README.md) | Setup, development and manual/operator review procedures |
| [screenshots/](screenshots/README.md) | Reviewed synthetic application screenshots and capture provenance |
| [architecture/](architecture/README.md) | Architecture [diagram sources and generated views](architecture/diagrams/README.md) |
| [decisions/](decisions/README.md) | Accepted engineering decisions and supersessions |
| [contracts/](contracts/README.md) | Proposed design contracts, [examples](contracts/configuration-examples/) and [reviewed receipts](contracts/receipts/) |
| [walkthroughs/](walkthroughs/README.md) | Static illustrations of declared design flows |
| [history/](history/README.md) | Dated checkpoints and development records |

When adding, moving or removing documentation, update this table and the affected section indexes
in the same change. Each intentional subdirectory must remain discoverable; generated/private
outputs are not an excuse to leave a broken public link.

## Cost-visibility milestone

The [implemented current-month cost reference](reference/cost-visibility.md) covers the unified
Tenancies dashboard, durable reads, two financial tables, failure emails and deferred staging schedule.
See the [implemented ER](architecture/diagrams/financial-implemented.mmd) and
[manual cost test runbook](how-to/test-cost-visibility.md) and the [individual Tenancy Details operator tracker](how-to/real-oci-test-manifest.md#individual-tenancy-details-operator-tracker).

Financial validation and saved-data preservation: [5 November checkpoint](history/cost-visibility-checkpoint-2026-11-05.md).

Cost-refresh audit regression coverage: [Audit history](reference/audit-history.md#cost-collection-worker-events).

Root manager naming and paired settings controls are specified in the
[implemented Organization Mapping guide](reference/organization-mapping.md#root-manager-display-name).

Current directory-return and destructive-consent qualification: [6 November checkpoint](history/employee-restoration-consent-checkpoint-2026-11-06.md).

Tenancies dashboard: [Search by OCID](reference/organization-workflows.md#tenancy-inventory-search).

Normal-directory onboarding without provisioning: [Keep in organization without a tenancy](reference/organization-workflows.md#keep-in-organization-without-a-tenancy).

- [Keep in organization without a tenancy: local qualification and preserved main preview](history/keep-without-tenancy-checkpoint-2026-11-07.md)

Member management and provider refresh labels: [shared member entry](reference/organization-workflows.md#add-a-member-from-a-shared-tenancy), [required-user refresh](reference/required-users-screen.md#consistent-provider-refresh-terminology--7-november-2026).

- [Shared-member entry and single provider refresh: final qualification and main preview](history/shared-members-refresh-checkpoint-2026-11-07.md)

Compact create/import help: [Collapsed OCI operator checklist](reference/tenancy-onboarding.md#collapsed-oci-operator-checklist).

- [Compact operator help and consistent action emphasis: qualification and main preview](history/compact-help-action-emphasis-checkpoint-2026-11-07.md)

Owner retention, verified identity removal and manual cleanup: [explicit former-owner disposition](reference/organization-workflows.md#explicit-former-owner-disposition--7-november-2026).

- [Recovery console checks, private setup evidence and remaining credential milestone](reference/recovery-console-verification.md): private CIDR settings, exact setup capture, CIDR settings drift and independent policy/presence UI results.

- [Manual recovery-policy UI checkpoint](how-to/recovery-policy-ui-checkpoint.md): exercise separate presence/MFA/network results and stored refresh behavior in local simulation.

- [Recovery-policy UI qualification — 7 November](history/recovery-policy-ui-checkpoint-2026-11-07.md):402 complete integration cases, independent reviews and main-only preserved publication.

The [required-user presence reference](reference/required-user-presence.md#responsive-tenancy-detail-layout)
and [design baseline](../DESIGN.md#tenancy-detail-density--9-november-2026) describe the compact,
responsive tenancy detail layout for laptop and mobile screens.

The [UI review policy](ui-ux-review-policy.md#whole-page-section-rhythm--9-november-2026)
requires full-page spacing checks alongside cropped panel reviews.

- [Required-user administrator assignments](reference/administrator-assignments.md): scoped simulated group/role checks, evidence fields and local review.

- [Automation assignment UI checkpoint](history/automation-assignments-ui-checkpoint-2026-11-09.md): final qualification receipt and saved-preview preservation.

The [compact checked-date policy](ui-ux-review-policy.md#compact-checked-date-provenance--9-november-2026)
and [application settings, environment labels and local session defaults](reference/application-settings.md#local-eight-hour-sessions--9-november-2026)
record the date-footer and local-only eight-hour session refinements.

[Saved-preview publication safeguards](reference/local-application.md#saved-preview-publication-safeguards--9-november-2026) cover owned database ports, private backups and qualified asset snapshots.

- [Compact check-date and local-session checkpoint](history/check-date-footer-local-session-checkpoint-2026-11-09.md): qualification and preserved local preview.

The [Recovery overview row](reference/required-users-screen.md#recovery-overview-row--9-november-2026)
records the compact three-fact layout and aligned cost/override header actions.

The [Recovery overview and matching header actions checkpoint](history/check-date-footer-local-session-checkpoint-2026-11-09.md#recovery-overview-and-matching-header-actions) records final responsive qualification and unchanged data/settings.

- [Recovery assignments UI checkpoint](history/recovery-assignments-checkpoint-2026-11-09.md): independent recovery group/role results and compact permission summary.

The backend [implementation overview](../backend/README.md) and current required-user field dictionaries
were reconciled during the whole-milestone publication audit. Historical checkpoint counts retain
their original scope; current application metadata contains 29 OTM tables through migration 0028.

- [Guarded recovery-network repair](reference/recovery-network-repair.md): qualified simulated conditional perimeter-only repair and preserved main preview; live OCI pending.

The [recovery-network repair source subset](reference/recovery-network-repair.md) reuses existing operations, steps, audit and checks. Migration 0026 extends CHECK-constraint branches only; the 25 existing OTM tables were unchanged at that checkpoint. Full local UI/integration qualification and preserved main-preview publication pass; live OCI remains pending.

- [Recovery-network repair final checkpoint](history/recovery-network-repair-checkpoint-2026-11-09.md): 430 complete integration cases, independent reviews and preserved main data/settings.

- [Recovery-password source subset](reference/recovery-password-access.md): explicit simulator, version4 custody handoff and original-window rotation; qualification/install status is in its checkpoint receipt.

- [Recovery-password checkpoint](history/recovery-password-checkpoint-2026-11-09.md):440 clean-tree integration cases, independent reviews and preserved main installation; live OCI pending.

- [Access-panel and historical-check follow-up](history/recovery-password-checkpoint-2026-11-09.md#access-panel-and-recorded-results-follow-up): installed mini-panel layout and exact Operations results; combined438+2 integration evidence is separate from earlier clean440 receipts.

- [Password operation progress follow-up](history/recovery-password-checkpoint-2026-11-09.md#password-operation-progress-follow-up): installed original-window status panel;440 complete cases plus later explicitly targeted-qualified copy.

- [Context-sensitive operation returns](history/recovery-password-checkpoint-2026-11-09.md#operation-return-navigation-follow-up): recognized local origins, durable href context and exact result anchors; targeted validation and preserved main installation pass; no full native rerun.

- [Automation signing-key inventory source checkpoint](reference/automation-signing-keys.md): separate observation-only panel and original-time age; targeted qualification/main installation pass; rotation enforcement separate.

- [Signing-key inventory checkpoint status](history/automation-signing-key-inventory-checkpoint-2026-11-09.md): targeted public metadata/age checkpoint installed; no new full-suite/milestone/PR qualification.

- [Managed signing-key rotation](reference/signing-key-rotation.md): candidate 0028 head, field dictionary/ER, schedule, pause/drain and failure-email accounting; targeted local qualification/saved installation PASS; full-suite/PR/live Pending.

- [Signing-key rotation targeted checkpoint](history/signing-key-rotation-checkpoint-2026-11-10.md): nine targeted PG/native/SMTP/browser cases and source-unit gates pass; preserved saved publication PASS; full-suite/PR and live OCI Pending. [Operator review after installation](how-to/signing-key-rotation-runbook.md).

- [Create/import public bootstrap key and candidate-password refinement](reference/tenancy-onboarding.md#public-bootstrap-handoff--12-november-2026) — current bundle targeted qualification PASS; saved publication PASS.

- [Secret inventory, naming and version cleanup](reference/secret-lifecycle.md) — bootstrap attempt suffix, stable permanent names, exact legacy bindings and the keep-five policy. Live qualification of the new bootstrap naming remains pending.

- [Hosted Kubernetes workload bundle](how-to/kubernetes-workloads.md) — disabled API/worker/migration manifests, immutable settings, credential references and strict schema checks; hosted runtime/activation pending.

- [Hosted startup](how-to/hosted-startup.md) — [database connection recovery](how-to/hosted-startup.md#stale-database-connections), [private settings review](how-to/hosted-startup.md#review-the-settings-before-release), [SSO diagnostics](how-to/hosted-startup.md#diagnose-a-corporate-sign-in-failure), [workload credential renewal](how-to/hosted-startup.md#oci-client-startup), TLS and roles, readiness, migration, [OKE-backed API launcher and worker composition](how-to/hosted-startup.md#api-and-worker-composition), and [initial organization setup](how-to/hosted-startup.md#initial-organization-mapping-and-import).

- [Schema-changing release maintenance](how-to/hosted-administration.md#schema-changing-application-release) — approved V1 drain/migrate/start/reopen procedure; unchanged-schema releases roll normally.


- [OCI Vault retrieval and OKE identity](reference/vault-retrieval.md) — implemented read-only boundary; IAM/projection source is implemented; live deployment/networking/service wiring remain pending.


- [Laptop OCI development](how-to/laptop-oci-development.md) — explicit named API-key identity, parent-tenancy drift and the real-creation implementation boundary, local database and separate development/staging custody; no real tenancy required for source tests.


- [Hosted workload identity and Vault IAM](how-to/oke-workload-identity.md) — exact workload-read policies and explicit role-only token/CA projections; networking/activation remain pending.


- [V1 NSG-only networking](how-to/nsg-only-networking.md) — approved no-Calico model, no NetworkPolicy objects, explicit optional SMTP egress and accurate boundary limits.


- [Managed ingress, staging origin checks and gateway permissions](how-to/managed-ingress.md) and [network boundaries](engineering-design/25-https-ingress-and-certificates.md)


- [Immutable AMD64 release artifacts](reference/artifact-releases.md) and [operator review](how-to/application-releases.md) — staging deployment preflight, SQLite eligibility and release failure diagnostics, candidate/publisher plus read-only authenticated integrity verifier, exact public files and signed source/run/image/SBOM identity; genuine ARM publication/six signed-subject checks and hosted verification passed, including intentional wrong-Checkpoint rejection and registry cleanup; remaining custody, staging acceptance and OCI deployment stay Pending.

- [Staging pgAdmin access](how-to/staging-pgadmin.md) — Bastion SSH readiness, TLS and [pre-migration inspection grants](how-to/staging-pgadmin.md#database-bootstrap-checklist).
- [Private infrastructure plan contract](reference/infrastructure-plans.md) and
  [operator procedure](how-to/infrastructure-plans.md) — staging infrastructure scope, security-rule reconciliation and fixed-environment
  plan/review/apply workflows, short-lived federation, private plan custody and permanent single-attempt
  markers; production requires successful staging apply plus manual test confirmation. Live
  trust/IAM/state/storage/apply qualification remains Pending.

[Recovery access audit](reference/audit-history.md#recovery-access-audit) covers password requests and their rotation links.

- [Bounded finalization verification](reference/tenancy-onboarding.md#bounded-finalization-verification) — baseline once per run, access refresh, uncached cleanup readbacks and measured qualification.

- [Completed first-child finalization](how-to/real-oci-test-manifest.md#completed-first-child-finalization--1-december-2026) — verified cleanup, one-off approval scope and remaining provider qualification.


Current onboarding implementation notes include the normal temporary-user deletion request and
intent-pinned owner email/capability profile in [tenancy onboarding](reference/tenancy-onboarding.md#owner-identity-and-oracle-welcome-notifications).
The [historical follow-up](how-to/real-oci-test-manifest.md#general-retirement-and-owner-profile-follow-up--1-december-2026)
records the owner-profile change before isolated welcome delivery and clean laptop creation were qualified.

The [development welcome-email qualification](how-to/real-oci-test-manifest.md#development-welcome-delivery-and-cleanup--2-december-2026)
records confirmed pilot delivery, exact test-user deletion and the next operator-driven creation checkpoint.

[Asynchronous creation polling](reference/tenancy-onboarding.md#asynchronous-creation-polling) describes transient observation retries and verified handoff recovery.

The [second creation checkpoint](how-to/real-oci-test-manifest.md#second-creation-observation-and-handoff-recovery--2-december-2026) records the verified child, observation recovery and remaining handoff.

[Setup propagation backoff](reference/tenancy-onboarding.md#propagation-backoff-during-child-setup) documents visibility retries without mutation replay.

The [handoff backoff checkpoint](how-to/real-oci-test-manifest.md#handoff-propagation-backoff-checkpoint--2-december-2026) records the read-only retry qualification before setup starts.

- [Duplicate-name fallback checkpoint](how-to/real-oci-test-manifest.md#duplicate-name-fallback-checkpoint--2-december-2026) — targeted 8445 qualification, laptop signup preflight and pending live qualification of duplicate responses and automatic bootstrap cleanup.

Initial identity readiness: [initial first-use pause](reference/oci-read-retry-audit.md#initial-identity-propagation-pause--3-december-2026); one fresh 8445 rotation completed without intervention, with CURRENT promotion and old-key retirement independently verified.

[Fresh uninterrupted signing rotation](how-to/real-oci-test-manifest.md#fresh-uninterrupted-signing-rotation--3-december-2026) records the successful 8445 run and remaining diagnostic limits.

[Ten-second initial rotation pause](reference/oci-read-retry-audit.md#ten-second-initial-pause-experiment) records four candidate 401 continuations and completion after one user resume.

[Thirty-second initial rotation pause preparation](reference/oci-read-retry-audit.md#thirty-second-initial-pause-preparation) records five candidate continuations and completion after one user resume.

[Sixty-second initial rotation pause preparation](reference/oci-read-retry-audit.md#sixty-second-initial-pause-preparation) records four candidate 401 continuations and completion after one user resume; the queued-resume status fix remains installed.

[Accepted OCI resume status](reference/signing-key-rotation.md#accepted-oci-resume-status) keeps metadata polling active without changing held provider-read authority.

[120-second initial rotation pause preparation](reference/oci-read-retry-audit.md#120-second-initial-pause-preparation) completed automatically on 8445 in 8:59 with four candidate 401 waits, CURRENT 8 and old-key retirement verified.

[120-second live result and client isolation](reference/oci-read-retry-audit.md#120-second-live-result-and-client-isolation) records the five-run comparison and fresh-client regression.

[240-second initial rotation pause preparation](reference/oci-read-retry-audit.md#240-second-initial-pause-preparation) records the next user-requested experiment and bounded four-minute browser check.
