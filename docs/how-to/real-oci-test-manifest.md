# Real OCI manual test manifest

Maintain this manifest with every development slice. Any behavior that cannot be verified locally
must have a pending live test before that slice is declared complete. Local simulator, PostgreSQL
and browser results remain separate evidence; they never qualify actual OCI behavior.

## Execution and evidence

For each pending case, retain prerequisites, administrator steps, expected results and status in
the linked procedure. Record the tested application/provider revision, test date, sanitized evidence
and result when executed. Use Pending, Passed, Failed or Blocked; a failed or blocked case remains
open until retested successfully. Record missing infrastructure or adapter support as a prerequisite,
not a passing result. Keep real account identifiers, employee data and secrets out of public evidence.

Run destructive or credential-changing cases only on approved disposable child tenancies with
independent recovery access. This manifest does not itself authorize live resource changes.

## Pending qualification groups

| Area | Procedure / expected qualification | Status |
| --- | --- | --- |
| Terraform state bootstrap | [Private bucket, target identity, local-state custody and future backend qualification](#terraform-state-bootstrap); mock plans are not live authorization or recovery evidence. | Pending |
| Forge administrator SSO and onboarding | [8445 smoke test and staged qualification](#forge-administrator-sso-and-onboarding). | Pending hosted qualification |
| App source allowlist | [Shared ingress contract](../engineering-design/06-platform-and-delivery.md#shared-inbound-source-allowlist--13-november-2026): permit HTTPS from each approved range/host and deny unapproved sources for UI and API. Inspect all NSG/security-list/controller rules for broad unions; reject missing/invalid input and ensure no alternate endpoint, NodePort, IPv6 or forwarded-header bypass. Qualify shared recovery-console propagation and lockout-safe updates independently. Network/allowlist and optional managed ingress source are implemented; full deployment/activation and effective live enforcement remain Pending. | Pending |
| Network foundation | [Source and operator procedure](#network-foundation): actual private subnet flags, closed default/attached lists, routing/service prefix, deployment runner reachability, pod-to-database NSG identity and state separation. | Pending |
| Enhanced OKE and private worker bootstrap | [Cluster, launch metadata, sensor and public-API qualification](#enhanced-oke-and-worker-bootstrap). AMD64 sensor compatibility is unknown and must be established before application deployment. | Pending |
| Secret version retention and cleanup | [Cleanup qualification](#secret-version-retention-and-cleanup): exact binding/IAM, keep-five retention, protected versions, conditional scheduling, quota pressure and actual purge. | Pending |
| Single hosting compartment input | [Placement/input qualification](#single-hosting-compartment-input): environment variable origin, tenancy/ancestry, all-resource placement and fail-closed targeting. | Pending |
| Vault custody foundation | [Vault/IAM qualification](#vault-custody-foundation): Vault-conditioned access isolation, group scope, OCI-side generation, key custody/rotation and actual provisioning. | Pending |
| Managed PostgreSQL foundation | [Database qualification](#managed-postgresql-foundation): private bindings/TLS, Vault provisioning, HA/load, backup/PITR and real provider upgrade/replacement behavior. | Pending |
| Platform version and image promotion | [Version/image matrix](#platform-version-and-image-promotion): real regional lookup, saved-plan pinning, full staging selection/provenance and safe future PostgreSQL-major changes. | Pending |
| Staging database bootstrap | [Existing administrator inspection](staging-pgadmin.md#database-bootstrap-checklist): verify existing and later migration objects through pgAdmin without runtime credentials. | Pending |
| Initial multi-worker production sizing | [Two-worker qualification](#initial-multi-worker-production-qualification): identical staging/production two one-slot workers; locks, child isolation, deadlines, crash recovery and connection budget. | Pending |
| Configuration drift and selected repair | [Live scenario matrix](configuration-drift-runbook.md#pending-real-oci-manual-validation): exact objects, override preservation, permissions, partial outcomes, concurrency and unrelated-resource protection. The [assigned-configuration read adapter](../reference/configuration-drift.md#oci-assigned-baseline-check) matched ten managed objects in a read-only live probe. Application-driven checks against live overrides and repair still require qualification. For fleet checks, verify eligible children in their home regions, preserve overrides and exact current assignments, and confirm a failed child read leaves other results intact. | Fleet check live qualification Pending |
| Tenancy overrides | [Single-tenancy OCI application](../reference/tenancy-overrides.md#single-tenancy-oci-application): independently qualify policy, quota, and budget update, clearing to the assigned baseline, scoped readback, and a Configuration check that reports exact overrides as matching. Use an approved disposable child and preserve its required access. | Pending |
| Required-user presence | [Live presence matrix](configuration-drift-runbook.md#pending-required-user-presence-qualification): exact domain/SCIM/OCI identities, qualified absence, independent subjects and stale authority. | Pending |
| Shared-import existing-user adoption | [Exact owner/member adoption and ongoing access evidence](#shared-import-existing-user-adoption): complete domain inventory, root/multiple scopes, ordinary lifecycle removal/transfer and preservation of shared resources. | Pending |
| Permanent-user capture during onboarding | Create and import a disposable child; retain provider-returned automation and recovery domain/SCIM/OCI identities independently. Verify durable values against OCI. Retry interrupted setup without adopting same-name/different-ID accounts or inventing bindings for older records. Preserve post-policy access checks before retiring temporary credentials. Version 3 implements simulated capture; qualification still requires a real adapter and approved disposable child. Saved previews must be deliberately upgraded before local UI review. | Pending |

## Shared-import existing-user adoption

Status: **Pending**. The [17 November source candidate](../engineering-design/24-imported-membership-adoption.md)
uses a synthetic inventory and existing onboarding/check workers. Local unit or disposable PostgreSQL
results do not qualify real identity-domain enumeration, permission evidence or destructive effects.
The saved 8443 installation is unchanged by authoring this contract. Run the following only with a
qualified adapter, approved disposable shared child, synthetic people and separately authorized
live changes; retain sanitized provider/application revisions and exact outcome evidence.

1. Import an existing owner and several selected human accounts. Enumerate all inventory pages,
   including multiple pages of users, groups/roles, policies and compartments. Verify completeness
   against the exact child/domain, distinguish OCI user OCIDs from SCIM and grant identifiers, and
   block denied, truncated, wrong-domain or unsupported results rather than assuming an empty set.
2. Exercise shared root, a shared non-root compartment and several scopes for one identity. Qualify
   effective administrator/group/role/policy evidence. Root is the exact child; scopes cannot bind a
   foreign compartment or turn shared resources into a disposable personal compartment.
3. Map exact identities explicitly to eligible employees, including an existing administrator for
   the chosen owner. Reject duplicate/foreign/protected identities and changed eligibility or
   inventory after preview. Verify independent pre-effect and final readback, replay and partial
   failure recovery. No name/email match, policy label or generic successful GET authorizes adoption.
4. Confirm adoption reuses the original human account IDs, credentials and current grants without
   provisioning replacements, resetting passwords or changing resource ownership. Establish OTM
   automation/recovery separately. Preserve unselected accounts as known unmanaged identities and
   retain complete reviewed scope/provenance in existing membership and audit records.
5. Exercise explicit removal/offboarding and ownership transfer under the same full-lifecycle rules
   as created users. Verify exact accepted identity/membership deletion and last-admin/target guards,
   with shared groups, root/other compartments, resources and unselected accounts preserved. Transfer
   an existing adopted member to owner, and retain a former owner as member where allowed; verify
   that exact bindings and all initial scope provenance survive. D22 requires full replacement-owner
   administrator grants and independent readback before successful transfer publication; an owner
   label or the current simulator's binding-continuity result is insufficient. Partial/unknown grants
   stay unverified; retained former-owner access follows its explicit accepted disposition.
6. Run ordinary Refresh user data independently of adoption. Qualify Matching, missing adopted user,
   changed groups/roles/scopes/policy and newly introduced unmanaged accounts. Initial unselected
   users and normal registered members must not appear as new unmanaged additions. Permission loss,
   incomplete pagination and context changes cannot establish Missing/Matching; stale evidence loses
   current-health labels. Checks never silently adopt, delete or repair accounts.
7. Qualify [current expected grants after transfer](../engineering-design/24-imported-membership-adoption.md#transfer-privilege-evidence-local-source-follow-up-and-real-adapter-gate)
   using immutable initial adoption provenance plus existing accepted/independently verified transfer
   evidence. A legitimate verified grant change becomes expected without rewriting `imported_access`;
   arbitrary newly observed or unrelated extra grants remain drift. Exercise success, partial/failed
   grants, replay, stale/concurrent transfer context and preserved former-owner access. The later
   follow-up implements simulated proof and authenticated current-expectation resolution; its
   [dated local checkpoint](../engineering-design/24-imported-membership-adoption.md#root-membership-and-owner-promotion-follow-up--17-november-2026)
   records targeted validation, successful focused retry and saved publication, not a clean full-suite
   milestone. The fresh app1564f8c integration run passed481 tests with zero failures/errors/skips. Actual SDK privilege behavior remains Pending before
   enabling a real adapter.

## Remaining provider and deployment qualification

These tests cover real effects that local simulations cannot establish. Some require future adapters
or deployment slices as well as tenancy access. Keep them Pending until those prerequisites exist;
linked local runbooks are preparation and comparison material, not live qualification receipts.

| Area | Live administrator steps and expected outcome | Preparation | Status |
| --- | --- | --- | --- |
| Create and activate child | Under the approved parent, verify actual child OCID, name, home region and parent through handoff. Verify baseline and replacement access before exact temporary-account retirement. A confirmed no-child duplicate preserves the failed operation and allows a different name on the same form. Reconcile ambiguous outcomes first. | [Onboarding](../reference/tenancy-onboarding.md) | [Clean laptop run passed](#clean-laptop-creation-qualification--2-december-2026-et). Live create-time duplicate handling, automatic cleanup after rejection and hosted qualification remain Pending. |
| Refresh required-user presence | Use one registered child automation connection and confirm both immutable identities. A throttled account read retries independently without rerunning the other account. | [Required-user refresh](../reference/oci-read-retry-audit.md#required-user-refresh) | Read-only adapter checked both identities in one active laptop child with five OCI reads and zero writes. Disposable PostgreSQL covered native admission, successful publication, and 429 recovery and exhaustion. Operator browser test on 8445 and hosted qualification remain Pending. |
| Refresh administrator assignments, Console policy, and signing keys | Reuse one scoped child connection and retain independent dated results. | [Required-user refresh](../reference/oci-read-retry-audit.md#required-user-refresh) | Read-only laptop OCI probe confirmed four direct assignments, the configured recovery policy, and one key on one inventory page. Full refresh used 26 reads and zero writes. Interactive operator and hosted qualification remain Pending. |
| Import child | Manually transfer a disposable child into the approved parent, then submit its exact OCID/bootstrap handoff. Reject a different parent or mismatched account; verify replacement setup and preserve unrelated administrators/resources. | [Tenancy refinements](tenancy-refinements-runbook.md) | Pending |
| Shared access and ownership | Add a member with a new compartment, then another with an existing compartment. Verify exact users/groups/compartment assignments. Remove one user and verify identity/group cleanup while resources remain for owner cleanup. Transfer ownership and check associations/accountability without deleting another member. Verify removal/transfer never offboards the employee or settles an independent absence review, including their last association; require fresh destructive consent for each new reviewed plan. | [Tenancy refinements](tenancy-refinements-runbook.md) | Pending |
| Initiate tenancy termination | On an approved disposable registered child, confirm the impact and initiate termination; verify OCI accepted it before releasing associations. Reject parent/unregistered targets. Exercise denied and ambiguous responses without falsely reporting success or blindly repeating an uncertain write. Every affected employee must retain their directory status and absence work, even when absent or losing their last association. Fresh full/partial employee returns must not recreate terminated infrastructure, identities or access. Final termination after the OCI hold is outside OTM scope. | [Deletion reference](../reference/tenancy-deletion.md) | Pending |
| Publish/apply baselines and overrides | Validate real policy/quota statements, root budget and tag definitions/defaults; apply to a disposable child and compare retained OCI object IDs/readback. Update individually and in bulk; resolve affected overrides first. Verify scope, partial failure/retry and unrelated objects remain safe. | [Baseline updates](baseline-update-runbook.md), [OCI execution and call inventory](../reference/configuration-updates.md#oci-execution), [repair matrix](configuration-drift-runbook.md#pending-real-oci-manual-validation) | Disposable PostgreSQL exercised both rollout scopes with a synthetic OCI client and required override review. Live individual and multi-child fleet qualification remain Pending. |
| Current-month costs | Read the child managed budget and compare budget/actual/forecast/currency/cycle with OCI. Exercise daily and manual reads, stale/unavailable data, retries and month rollover; refreshing must not imply OCI recalculation. Historical budget reporting remains V2. | [Cost visibility](test-cost-visibility.md), [individual operator tracker](#individual-tenancy-details-operator-tracker) | 8445 manual operator test pending. Scheduled acquisition remains a hosted qualification. |
| Recovery credentials | With independent recovery access, qualify per-child Vault secret custody, audited disclosure, required notices and four-hour password rotation. Verify the actual user and Vault CURRENT agree after rotation and that failures block unsafe disclosure. Exercise the approved manual restore/recovery procedure without publishing credential material. | [Access design](../engineering-design/12-access-health-and-repair.md) | Pending |
| Email and staging isolation | Qualify OCI Email Delivery with the approved staging sender. Verify interactive lifecycle notices reach the initiating administrator and that scheduled, employee and OCI contact notices reach only the designated test administrator. Verify bounded retries for create/import, deletion, shared membership, ownership transfer and offboarding. Routine successes and provider-only waits send nothing. Revoked or changed contacts must block queued delivery, and uncertain acceptance must prevent a repeat. Production must reject staging override configuration. | [Email runbook](lifecycle-email-runbook.md#6-qualify-oci-lifecycle-notices) | Pending in hosted staging |
| OKE schedules and recovery | Deploy reviewed infrastructure/configuration, verify daily drift/cost jobs and cleanup schedules run through the normal worker, and test least-privilege service access. Complete an in-region backup/restore drill against the 15-minute RPO/four-hour RTO targets. Verify corporate SSO and independent local recovery authentication in the hosted environment. | [Build/deployment design](../engineering-design/18-database-ci-and-build-order.md) | Pending |

## Individual Tenancy Details operator tracker

Work through these existing controls one at a time on 8445. Record a sanitized result and scope for
each operator run before marking it Passed. Use the individual flow and keep saved review data
isolated from live testing.

| Control | 8445 state | Operator verification |
| --- | --- | --- |
| Current month costs / Refresh costs | OCI implementation and operator display check. | Complete a source comparison against the child's managed OCI Budget for actual, forecast, budget, and calculation time. Use a child with computed spend and check that unavailable fields remain distinct from zero. |
| Required users / Refresh user data | Passed on 8445, 7 December 2026, for a healthy child. | The panel confirmed both users, their Administrators group and domain administrator role assignments, and the recovery Console MFA exemption and approved-network restriction. Signing-key inventory loaded, and the completed check and evidence were retained in PostgreSQL. The page-header Refresh rereads stored data. |
| Administrator access / Request password | Qualified disclosure and original-deadline scheduling on 8445, 7 December 2026. An earlier interrupted operation recovered to CURRENT 2 after fixing preflight retry and a 136 ms acknowledgment-clock difference. A fresh request then started automatically one second after its four-hour deadline. The worker completed without intervention 24 minutes and 38 seconds after the deadline, verified one accepted child password write, promoted Vault CURRENT from 2 to 3 and closed the disclosure window. Independent OCI metadata confirmed version 2 remained PREVIOUS and version 1 was DEPRECATED with deletion scheduled for 6 January 2027. | Verify physical removal of version 1 after OCI's retention period. |
| Add member | Passed on 8445, 4 December 2026 | Operator completed the slice. One new-compartment and one existing-compartment operation both succeeded under the consolidated profile. Worker readback verified one shared root policy with one `manage all-resources` statement per member. |
| Remove member | Standalone OCI removals completed on 8445, including 7 December 2026. | The worker verified the exact removal. For a dedicated last-member qualification, check the expired statement and add a member to verify that the same policy is reused. A disposable development policy confirmed OCI rejects an empty update and was deleted after the check. |
| Transfer owner | Both dispositions completed on 8445, 7 December 2026. | The fresh Remove from tenancy run completed on its first attempt. Independent OCI readback confirmed the replacement's Administrators group and Default domain admin role and the absence of the former owner's administrator assignments and account. The Keep as a member operation completed with the former owner retained in Forge. |
| Delete tenancy | Qualified on 8445, 7 December 2026. After an audited HTTP 400 cascade rejection on the first live purge, the same operation recovered with a fresh exact user revision check, three other users verified absent and both managed users retained. A fresh live child completed automatically in 11 seconds, with four users verified absent, both managed users retained and one cleanup job due 6 January 2027. A separate synthetic test used the deployed whole-secret scheduling code with the existing development signer and verified `PENDING_DELETION` with the scheduled time after one HTTP 200. | Qualify both [actual tenancy-secret schedules and final removal](../reference/tenancy-deletion.md#parent-vault-cleanup) after the suspension window. [Verify preservation of the existing live grant in the post-merge plan](laptop-oci-development.md#post-merge-vault-cleanup-policy-qualification). |
| Repair approved networks | OCI workflow pending | Detect approved-network drift independently, then verify the exact recovery Console network repair and preserved recovery access. |
| Employee-name action entry | Existing OCI actions are wired from the name shortcut. | Qualify the shortcut itself on a live row for both transfer and remove, including the inactive state. |

On OCI, **Refresh all data** in the Tenancies inventory queues eligible cost, required-user,
and assigned-configuration checks. Individual controls and the Configuration Drift fleet check
also remain available when their targets are eligible.

## Employee offboarding with OCI associations

Status: **Pending live operator qualification**. Use a verified departure already visible in
People from a qualified source and disposable OCI child tenancies. The standard laptop CSV
configuration accepts metadata and cannot establish departure by omitting a row.

1. From the person's absence review, open **Offboard employee** and select a disposition for each
   current association. Cover shared member removal and owner transfer, explicitly retain one
   association, and use a disposable individual child for the tenancy termination case.
2. Verify the offboarding operation stays open while tenancy operations run. In OCI, verify the
   selected access changes, replacement administrator grants before owner retirement, and the
   automation and recovery users retained if termination was selected.
3. If one child stops before an OCI write, confirm successful changes remain recorded and the
   absence review stays open. Reopen **Offboard employee** and review the associations that remain.
   The prior successful operations must incur no further OCI calls. An uncertain child attempt
   stays held for reconciliation through its original operation.
4. Confirm verified removal of the final association closes the absence review and offboards the
   employee. Explicitly retained associations keep the employee tracked outside the organization.

## Platform version and image promotion

Status: **Pending**. [Implemented selection/input contract](platform-versions.md) uses mock-tested
OCI option/Compute intersection; no live image or database upgrade was qualified.

- Verify Actions environment values reach exactly their fixed staging/production roots as strings.
  Rejected/missing/floating/malformed pins must not create a candidate or obtain deployment authority.
- Query actual version/X86_64/shape/OS options in Ashburn and verify the resolved image is the
  newest approved eligible image, with a correct timestamp and no architecture/OS fallback.
- Apply the exact reviewed saved staging plan and qualify actual AMD64 image/kernel, CNI, metadata,
  Falcon health and application workloads. A fresh plan selecting a new image needs new acceptance.
- Retain the whole selected image/version/architecture/OS record with trusted source/acceptance
  evidence. Verify artifact provenance before production credentials; raw JSON agreement is not proof.
- Exercise the implemented `otm.image_handoff` operator procedure against the accepted staging
  cluster output, retain its private digest/evidence, and plan production with the resulting tfvars.
  Confirm endpoints, state and worker cloud-init never enter the handoff or public workflow artifacts.
- Publish a newer same-version image between staging and production and prove the reviewed
  still-eligible staged image remains selected; reject missing/mismatched records and withdrawn IDs.
- With the implemented managed database module, qualify service-supported majors and explicit upgrade
  behavior, replacement prevention, backup/restore, extensions, migrations and matching CI coverage.
  The source now includes a real database resource, but source tests perform no live creation/upgrade.

## Enhanced OKE and worker bootstrap

Status: **Pending**. [OKE/bootstrap source procedure](oke-foundation.md) and
[traffic matrix](oke-network-traffic.md) are mock-tested intent, not live enforcement evidence.

- Qualify the newest approved regional GA patch, exact version/x86_64-filtered OKE image, OS/kernel,
  E5 availability and AD/fault-domain placement. Reject unavailable pins, never substitute silently.
- Provision only after explicit approval, with operator-reviewed private script and scoped IAM.
  Confirm `areLegacyImdsEndpointsDisabled=true` on every launched/replacement compute instance;
  verify IMDSv1 refusal, IMDSv2 availability, private node/pod VNICs and exact NSG attachments.
- Qualify public API TCP6443 access from approved human sources with certificate verification and
  actual OCI/Kubernetes authorization; deny unapproved sources. Verify external TCP12250/10250/22
  remain closed, API IGW-only routing, private node/pod routing and no IPv6/public workload bypass.
- Exercise node/pod registration, CNI, in-cluster DNS, kubelet inspection, OCI service access,
  HTTPS registries/API/installer access and PMTU. Read back the effective NSG/security-list union.
- **Falcon AMD64 compatibility is unknown.** Validate the private installer and sensor against E5,
  the exact OKE image/kernel and required prerequisites. Confirm sensor service health, registration
  and policy before application workloads; repeat for each replacement node. A Ready node alone is
  insufficient. The reference bootstraps OKE before installing the sensor; account for that interval.
- Confirm private full script retains OKE initialization, uses IMDSv2, has bounded verified downloads,
  correct exit/failure reporting and approved installer integrity/version. Validate cloud-init failure
  visibility and total metadata size, with no bearer URLs/secret script in public logs/artifacts.
  Private state/versions/backups, saved plans and node metadata retain recoverable script bytes.
- Change the approved script/image/version and prove `INSTANCE_REPLACE` cycling, one surge node,
  zero unavailable, sufficient pod IPs, non-forced draining and restored sensor health on every node.
- Qualify owned deployment `/32` admission, job identity/RBAC and cleanup after success/failure/
  interruption. No job admission or full GitHub CIDR rule is supplied by this source slice.
- Qualify the optional [managed gateway and private listener rules](managed-ingress.md), managed
  database/TLS, scoped [workload IAM](oke-workload-identity.md) and held application manifests before marking the full app deployable. Their source exists; full launch composition and activation remain pending.

## Network foundation

Status: **Pending**. [Implemented source and offline operator guide](network-foundation.md) add
network resources and the shared private-input renderer. The platform roots now also compose the
OKE cluster/workers, managed PostgreSQL and workload Vault-read IAM described above. No live
resource was created during source qualification. Native mocks verify plans only.

- Independently verify live target identity/compartment ancestry and regional service-prefix lookup;
  check enterprise routing overlap and pod-IP capacity before applying the address plan.
- Read back all subnet public-IP/internet-ingress flags, disabled IPv6, explicit security-list
  associations and both empty security lists. Verify Edge and API use internet-gateway routes,
  private nodes/pods route through NAT/services, and Database has no internet default.
- Compare actual remote backend key, tenancy, namespace and bucket with the selected root and
  independent bootstrap state. Test locking, interrupted operations and version recovery separately.
- With later resources attached, verify edge allowlist enforcement and absence of alternate paths;
  qualify required OKE/CNI/health-check egress and internal rules without broadening app admission.
- Qualify actual PostgreSQL source VNIC/pod NSG membership and TLS. A created NSG does not establish
  that a managed service honors the intended source path; never widen to whole-VCN/public access
  merely to pass a connectivity test.
- Qualify public endpoint administration/CI identity and narrowly scoped API access.
  The selected public API admits approved humans directly. Job-specific runner `/32` admission, cleanup and authentication remain pending; no private runner is required by this design.

## Terraform state bootstrap

Status: **Pending**. Source and mock-only checks are in [infra](../../infra/README.md);
the [operator procedure](terraform-state-bootstrap.md) requires approved tenancy access.

- Verify the actual short-lived principal, intended tenancy, compartment ancestry and namespace.
  Exercise a wrong namespace and a wrong-tenancy record, including a principal with access to
  multiple tenancies. Labels/OCID syntax must not be treated as authorization.
- Create staging's bucket first; verify private access, Standard storage, encryption, versioning
  and the expected compartment. Repeat independently for production only after approval.
- Protect and recover each environment's separate local bootstrap state and backup. Exercise
  interrupted creation without losing ownership or attempting an independent duplicate creation.
- Before remote delivery is enabled, qualify the later platform backend's separate state key,
  concurrent-writer locking, interrupted lock recovery, version restore and least-privilege IAM.
  Bucket creation alone does not establish these properties; no live retention lock is permitted
  on mutable state or lock objects.
- Verify deletion protections and access roles against direct OCI changes, not only Terraform's
  configuration-dependent `prevent_destroy`. Keep state, plans, identifiers and credentials out
  of public evidence and CI artifacts.

No OKE, database, federation or live state migration is implemented by this bootstrap checkpoint.

## Isolated environments and staging-first promotion

| Planned live scenario | Steps / expected outcome | Status |
| --- | --- | --- |
| Tenancy/identity/state isolation | Provision separate staging and production parent/child populations and hosting resources in Ashburn. Prove staging credentials cannot access production OCI/Kubernetes/DB/Vault/state resources, and production jobs do not load staging credentials. Validate per-environment trust subjects, approvals, private registry pulls, target preflights and mandatory staging email override / production override rejection. | Pending |
| Exact artifact promotion and negative gates | Build/attest one AMD64 release, deploy it to staging and complete applicable acceptance. Promote by release ID and confirm production uses the same image/platform and deployment-bundle identities, without rebuild. Reject arbitrary or mismatched source/run/artifacts, failed/incomplete acceptance, mutable-tag substitution, changed unreviewed inputs and wrong tenancy. Re-scan before promotion and reject newly blocking CVEs. Old candidate results cannot qualify another candidate. | Pending |
| Separate infrastructure/settings release and rollback | Qualify the same Terraform/module/provider-lock revision in staging, then generate/review a separate production plan against isolated state and inputs. Re-plan on drift; never reuse staging plans. Qualify settings changes using the deployed image and separately validated production profile. Verify per-environment serialization, migration/worker drain, compatibility, post-deploy smoke and rollback to a previously qualified digest without DB/OCI replay. | Pending |
| Administrator runbook walkthrough | After workflows and controls exist, an administrator other than the author follows the [hosted runbooks](hosted-administration.md) for application-only, infrastructure-only, combined and settings updates, manual backup and isolated restore without undocumented assistance. Replace proposed entry points with actual links/inputs/results; verify stop/recovery paths, irreversible-version handling and credential deadlines. Record observed duration, downtime, gaps and restricted evidence before go-live. | Pending |

See [the environment and promotion contract](../engineering-design/24-environments-and-promotion.md). These cases require hosted staging/production resources; no cloud or deployment gate is qualified by local simulation alone.

## Ashburn backup and restore qualification

| Planned live scenario | Steps / expected outcome | Status |
| --- | --- | --- |
| Managed backup/PITR configuration and cost | In `us-ashburn-1`, validate the proposed daily/35-day backup and 35-day PITR policy, actual recovery-window endpoints, pre-change checkpoint expiry, backup survival after approved DB deletion and encryption/restore permissions. Measure baseline, incremental, WAL/PITR and manual-checkpoint storage without double counting or assuming compression; verify independent failure/freshness/retention/cost monitoring and retained keys. No runtime or ordinary application-deploy identity can delete backups. | Pending |
| Full isolated in-region restore drill | Restore recent and older retained points across the drill program into explicitly owned private replacement systems, with sufficient quotas and no real child/email effects. Execute old-process fencing, endpoint/TLS/roles/schema/queue checks, invalidation of restored sessions, pending-work holds and OCI/Vault reconciliation under the existing manual restore runbook. Measure the 15-minute RPO / four-hour end-to-end RTO, retain evidence and remove owned drill systems only after review. No regional-loss recovery claim. | Pending |

See the [backup policy and sizing proposal](../engineering-design/06-platform-and-delivery.md#ashburn-v1-backup-policy-proposal--13-november-2026) and [manual restore procedure](../engineering-design/17-recovery-and-release.md#manual-database-restore-runbook). These scenarios require managed-service staging access and have not been exercised locally.

## Canonical binding qualification

| Planned live scenario | Steps / expected outcome | Status |
| --- | --- | --- |
| Fresh exact identity mappings | Complete approved disposable-child onboarding. Compare the domain and both user bindings with actual OCI/SCIM IDs and immutable capture provenance. Confirm each operational role identifies its intended managed account, distinct from the owner and temporary bootstrap/activation users; account presence alone does not establish that ownership or grant profile. Same-name unrelated accounts must never be adopted; historical unbound captures must remain unverified until a qualified reinspection is designed. | Pending |
| Failed setup and termination | Interrupt binding persistence and verify temporary cleanup does not proceed. Retry without duplicate mappings. Deny termination initiation and verify bindings remain; accept it and verify logical retirement preserves creation/source history, without waiting for final OCI termination. | Pending |

## Required users identity display

| Planned live scenario | Steps / expected outcome | Status |
| --- | --- | --- |
| Stored identities versus live presence | Compare the Required users cards and expanded identifiers with qualified fresh OCI onboarding. Refresh must only reload stored facts. Registration alone must never imply current presence or permissions. Current manual results use simulation fixtures; a future qualified live exact-subject check may update Presence, while Permissions remains Not checked until its separate probe is implemented and qualified. Retired registration does not assert OCI account deletion. | Pending |

## Presence-only automation connection

| Planned live scenario | Steps / expected outcome | Status |
| --- | --- | --- |
| Qualified connection and stale-result fencing | With the real adapter/credential resolver implemented, bind the exact canonical automation signer and child domain. Qualify reads for both user subjects; change/revoke the selected connection during a read and reject stale results. Authentication failure remains Unable to verify, never Missing. No parent/recovery fallback. Existing simulated records must not be promoted to live authority. | Pending |

## Per-slice maintenance

Add new live-only scenarios here or to a linked matrix in the same slice as implementation, including
failure/retry and authorization cases relevant to that change. Link the local automated coverage
separately and state what it cannot prove. In checkpoint reports, identify available local manual
checks and any new pending live cases. Keep earlier pending cases until they are actually qualified.

This is an ongoing qualification register, not evidence that every future design feature is already
implemented. Expand it as provider, credentials, scheduling and deployment slices are delivered.

## Manual presence acquisition qualification

The [manual simulated pipeline](../reference/user-presence-checks.md) is a source checkpoint, not
live qualification. Keep every case below Pending until a real adapter and approved disposable
children exist. The local [review runbook](required-users-runbook.md) exercises only producer fixtures.

| Case | Live prerequisites / expected outcome | Status |
| --- | --- | --- |
| Exact independent accounts | Authenticate the selected child automation connection and query exact qualified domain/SCIM subjects. Confirm Present/Missing independently, with actual observed IDs and capture times; same-name identities cannot substitute. | Pending |
| Authentication versus absence | Test missing/revoked signer, denied domain access, wrong-domain 404, partial inventory and delayed visibility. They must be Unable to verify, not false Missing. Never fall back to recovery/parent credentials. | Pending |
| Bounded I/O and context changes | Qualify SDK/network timeouts, interrupted reads and adapter cancellation/reconciliation separately from the local 30-second late-return fence. Rotate/revoke connection or alter lifecycle/bindings during reads; stale context cannot publish current success. | Pending |
| Ordering, freshness and retained evidence | Overlap acquisitions and reverse completion order; newest admitted context governs. Verify independent 24-hour freshness, dated last results, safe unavailable outcomes and immutable audit/operation links without certifying privileges. | Pending |

Daily scheduled checks remain deferred to staging/Kubernetes. Their noninteractive machine
admission/authorization must be qualified separately; an interactive admin session is not an
implemented scheduler identity. No scheduled deployment or lifecycle email is claimed by this row.

## Inventory presence-summary qualification

| Case | Required live qualification | Status |
| --- | --- | --- |
| Shared summary/detail truth | After a real adapter is qualified, compare each inventory summary with the exact child's account observations and UTC times. Confirm fresh absence, stale/unknown facts and context changes never become a false positive; pending context stays dated. Navigation/GET must not acquire provider facts or imply privilege checks. Current source uses simulation only. | Pending |

## Pending: persisted cost and required-user read compatibility

On a disposable real child, refresh costs and both required-user observations once. Record the
original retrieval/check times. Add and remove a shared member, navigate through Operations,
return to Tenancies/detail and reload the browser. Unchanged Budget and required-user identities
must retain the same dated facts without an additional provider acquisition. Then change a
qualified Budget/configuration or required-user/connection binding and verify old incompatible
facts cannot appear current. Existing unit, PostgreSQL and native-browser simulation regressions
cover the application path; actual OCI identities, permissions and calculation delays remain Pending.

## Pending: explicit owner retention and identity removal

Prerequisites: qualified real lifecycle facade, controlled disposable child/identity domain and
recorded distinct personal/replacement/automation/recovery identities. Never use employee production
accounts for destructive qualification. These cases remain Pending; simulator results do not close them.

1. Transfer shared ownership to an existing member with Keep. Verify the old user OCID, enabled state,
   groups, permissions, credentials and compartment scope remain unchanged; verify replacement full
   administration before success, with one accountable owner and both tracked members.
2. Transfer with Remove. Independently verify replacement administration first, then exact former
   user's group/user deletion and loss of that identity's access. Automation/recovery and other
   members must remain intact; no fallback credentials or guessed identity is allowed.
3. Confirm all resources, compartments and additional accounts remain; follow the displayed manual
   responsibilities, deleting only an empty dedicated compartment after owner review.
4. Exercise missing/reused/protected identities, changed recipient bindings and partial group/user
   failures. No premature relationship retirement or false success; uncertain effects retain pending
   scope and require reconciliation before any further write. Test qualified retry semantics.
5. Repeat for individual transfer (Remove only) and absent-owner offboarding, including shared Keep
   retaining an outside-directory obligation. Confirm live API permission/readback behavior and
   request replay do not duplicate provisioning or removal.


## Pending: confirmed missing required-user notices

With a controlled disposable real child and approved test mailbox routing, qualify exact Missing
versus denied/incomplete reads. Verify one scoped initial per subject, correct owner/manager/designee
and administrator contacts, unavailable-contact fallback evidence, repeated/Unknown suppression,
Present then relapse, disabled delivery, stale-role suppression and no retargeted retry. Compare
actual SMTP acceptance/uncertainty and staged redirection with immutable Operations/Audit evidence.
No identity repair, privileged probe or live outgoing notice is implied by simulator qualification.
Daily scheduled checks remain deferred until staging/Kubernetes qualification. Status: Pending.

## Credential security lifecycles

Status: **Pending**. The [selected chapter 22 design](../engineering-design/22-credential-security-lifecycles.md)
requires disposable-child qualification with synthetic identities and separately approved live mutations.
Use private approved source ranges, never publish operational CIDRs/secrets in receipts or CI artifacts.

1. Verify the exact recovery user can sign in without MFA from every approved CIDR and is denied
   elsewhere. Qualify rule priority/fallback, IPv4/IPv6, actual VPN/proxy egress and split tunneling.
   Owners/members/general administrators keep MFA. Profile/My Apps/API credentials and existing sessions
   are separate evidence, not assumed covered by console sign-on restrictions.
   Re-run recovery-user validation after re-enabling its MFA challenge, changing group membership,
   disabling/reordering its rules or widening/removing CIDRs. Verify drift and blocked readiness/new
   disclosure; denied/incomplete inspection stays Unable to verify. Repeat creation/recreation/import
   against exact bindings. Missing enrollment must not be mistaken for a verified exemption.
2. Exercise initial setup/import, multiple CIDRs, invalid/empty/all-Internet unions, widening/narrowing,
   rollback and an offline child. Keep deny-outside effective throughout changes. Record desired versus
   verified applied revisions; failed narrowing remains visible and affected new disclosure blocked.
3. Qualify configuration-only release with retained image, strict deployed-schema validation, environment
   lock, consumer rollout and per-child updates. Missing variables fail safely; editing GitHub alone
   does not apply. Stale/late writes reconcile before successor; no false fleet completion.
4. Use the SAME recovery user with independent password custody when OTM/automation are unavailable;
   record VPN/corporate identity dependencies. Verify D40 first-disclosure clock and four-hour child/Vault
   password rotation; boundary/exemption remain. Restore under maintenance and inspect actual policy
   and CURRENT before resuming. No extra human account, TOTP broker or public bypass is required.
5. Qualify domain key create/list/get/delete, exact IDs/fingerprints, permission/propagation and three-key
   capacity. Prove the new signer alone can operate, old use drains and exact old deletion is verified.
6. Exercise day 29/day 30, unknown creation age, occupied slots, upload/delete timeouts, candidate failure,
   overlapping scans and restore before activation. Never delete the sole working/unowned key or reset
   original age. Unresolved retirement remains overdue with scoped repair available. Inventory every
   registered managed automation principal and explicitly owned parent/hosting keys.

## Automation administrator assignment qualification

Pending a real provider and staging tenancy: independently discover the protected built-in
Administrators group and exact domain application/administrator role; verify SCIM IDs rather than
names or OCI IAM group OCIDs. Qualify direct and supported group role grants, complete pagination,
removed membership/role, disabled resources, denied/partial reads, wrong-app/group/user replacements
and connection changes during reads. Confirm Missing versus Unable to verify, separate user
presence, dated persisted list/detail consistency and no provider/list disclosure in public outputs.
Validate actual SDK authentication and identity-domain administration separately; assignment success
alone must not authorize credential disclosure, destructive workflows or claim all effective access.
No live cases in this section have been run by the local simulation slice.


Apply the administrator-assignment matrix independently to automation and recovery. Remove only
one subject’s membership/direct or group role grant and prove the other remains independently
verified. Qualify coherent shared group facts, recovery identity replacement, cross-purpose
substitution, stale connection/attempt publication, denied/partial coverage and persisted reload.
Recovery Assigned must never by itself authorize password disclosure or imply console readiness.
These cases remain pending real OCI; local fixtures do not qualify the live APIs.


## Recovery network repair qualification

**User deferral — 9 November 2026:** additional interactive recovery-network repair testing waits
for real OCI and an approved actual policy break/repair. Do not create another local installation
or manufacture drift in main 8443. The former8444 instance is retired;430-case automated simulator
qualification remains valid, while every live case below remains Pending.

All cases remain **Pending**. Local simulated repair is not provider/sign-in qualification.

| Live case | Required evidence | Status |
| --- | --- | --- |
| Exact conditional authority | Prove the automation signer can replace this owned perimeter; qualify exact domain/SCIM IDs, ownership and provider compare-token semantics. Presence/group membership is insufficient. | Pending |
| Narrow replacement and access | From confirmed network-only drift, preserve exact user/group, MFA exemption, application, policy and ordered allow/deny rules; verify allowed IPv4/IPv6 sources and denial elsewhere, including fallback rules. Never remove restrictions first. | Pending |
| Concurrent owner/operator edit | First edit networks externally, run a fresh complete check and qualify repair against that sealed actual state without rewriting setup. An unrefreshed third state or changed perimeter/rules after preview/admission must block; reject changed compare tokens or retain unknown effects without overwriting unrelated changes. | Pending |
| Readback and interruption | Qualify independent complete readback, propagation, lost write responses and process interruption. Unknown effects hold the operation; no blind duplicate write. | Pending |
| Desired/authority/lifecycle changes | Replace desired policy, signer, bound identity or child lifecycle during work. No stale write or obsolete readiness; retain known applied-but-superseded evidence when necessary. | Pending |
| Privacy and later checks | No CIDRs/rules in public responses/exports/errors; separate dated user/policy refresh reads actual applied facts. No password or credential action follows repair. | Pending |

Use only an approved disposable child. This flow does not qualify assignment repair, user recreation,
password custody, rotation or fleet rollout. See the [current source field map](../reference/recovery-network-repair.md).


## Shared OCI write backoff qualification

The [write authority inventory](../reference/oci-read-retry-audit.md#explicit-oci-write-throttling)
identifies each live 8445 write workflow. For a direct 429, confirm the same admitted operation
resumes with identical payload and request conditions, followed by its normal receipt and OCI
readback. Compare write attempts and preserve all verified effects. Confirm that an expired proof,
lost authority, 412, or uncertain response causes no further send. The pinned SDK tests cover
retry, exhaustion, expired authority and unchanged request content. Disposable PostgreSQL
covers the operation dispatch and persisted receipt paths. A naturally throttled live write in
each newly connected workflow remains Pending.

## Full OCI recovery replacement qualification

Use the designated development child and keep an independently verified owner session available.
For each break, run **Refresh user data**, review **Repair recovery access**, and verify the original
operation. Check the new account ID, both administrator grants, Console sign-in behavior, Vault
CURRENT, and the subsequent Forge user checks. The saved 8443 simulator is outside this test.

| Live case | Required evidence | Status |
| --- | --- | --- |
| Changed or deleted managed Console rule, MFA exemption or selector | Rebuild the recovery-only graph and preserve both seeded MFA rules. Verify approved-network sign-in and denial outside the approved ranges. | Pending |
| Missing or changed recovery administrator assignment | Recreate the account and verify both native Administrators membership and the direct Identity Domain Administrator grant. | Pending |
| Missing recovery account | Verify exact absence, then create the canonical account and bind its new SCIM ID and OCID. Verify Vault CURRENT on the existing secret. | Pending |
| Recovery repair during an open password window | Verify retrieval is blocked during repair, Vault CURRENT and its password stay unchanged, and the original rotation updates the replacement account at the same deadline. | Pending |
| Unrelated user occupies the recovery name | Block replacement without changing the unrelated account or publishing a new binding. | Pending |
| Direct recovery write throttling | Observe a direct 429 during user creation, Console creation, conditional update, and retirement. Verify the same operation resumes with the unchanged request, accepted steps are retained, and Vault CURRENT stays unchanged. | Verified on 8445 for two conditional PATCHes in one repair. OCI throttled a detached condition-group update and the canonical deny-rule rename. Each step retried once, and the operation completed in about 59 seconds without intervention. Direct 429s on new creates and DELETEs remain Pending. |
| Interrupted cutover | Confirm each accepted provider mutation is reconciled using the same attempt. Compare before/after Vault versions and operation steps. | Pending |
| Stable recovery perimeter and detached predecessors | Verify the environment-standard name and exact ID are retained through repeated repairs. On a legacy suffixed binding, verify the canonical perimeter is reassigned and the detached predecessor is removed only after Console readback. Record mutation, inventory, and propagation counts. | Pending |
| Old selector group and Console rules | After two successful repairs, confirm that each preceding selector group, both rules, both condition groups, and both conditions are absent. Verify the active group and Oracle MFA rules remain assigned. Confirm added members in the exact old Forge group are cleared while their accounts and unrelated group memberships are preserved. | Pending |
| OCI cascade leaves dangling condition references | Verify one temporary condition per affected detached group, a conditional link replacement, and exact absence of both after cleanup. Confirm no active rule ever refers to a temporary condition. | Pending |
| Canonical Console resource names | Verify the active selector group, both rules, both condition groups, and both conditions have their standard environment-scoped names after repair. Verify the renamed resources retain the replacement graph IDs and that occupied names block a conflicting rename. | Pending |

## Recovery password custody and original-window qualification

End-to-end operator cases remain **Pending**. The 8445 request uses isolated loopback mail capture
and the existing development override. Verify delivery in the capture inbox. Use the designated
development child and keep 8443 isolated. The disposable provider canary does not establish
Forge disclosure or Console sign-in.

| Live case | Required evidence | Status |
| --- | --- | --- |
| Version4 setup | Stage/allocate real custody and verify exact recovery user, child password and CURRENT before temporary cleanup; preserve old accepted versions/unrelated users. | Pending |
| CURRENT and references | Use actual returned Vault locator, CURRENT for normal reads and exact candidates for writes; no invented OCID, LATEST or historical DB fallback. | Pending |
| Original window | Persist request/audit/notices/due work before release; lost response and transient read failure preserve first-attempt+4h, joining requests never extend, unexpected version blocks. | Pending |
| Independent authority | Qualify automation context, exact recovery identity/assignments and MFA/CIDR controls. Stale/denied/incomplete facts are not readiness; no recovery signer fallback. | Pending |
| Coupled rotation | Stage recoverably, change only bound child user, independently verify candidate, conditionally promote CURRENT and read back; unknown effects never permit blind reset. | Pending |
| Vault version cleanup | Keep CURRENT and PREVIOUS. After a subsequent promotion, schedule deletion only for the exact older version when Vault confirms DEPRECATED, and verify its deletion timestamp with a read-only continuation. | Pending |
| Lifecycle and restore | Exercise concurrency, requester departure, target/connection replacement, busy child and paused worker; preserve original deadlines and D54 paused manual reconciliation. | Pending |
| Notices and disclosure | Other-admin/owner/direct-manager attempt notices, admin failure notices, frozen roles/routing and environment checks; no secret in email/audit/log/cache/export; exceptional response is authenticated/no-store. | Pending |
| Sign-in limits | Verify actual allowed-source sign-in/outside denial separately; rotation does not promise existing-session termination; preserve independent same-account manual recovery. | Pending |

[Recovery password access reference](../reference/recovery-password-access.md)


## Automation signing-key inventory qualification

All cases remain **Pending**; local inventory simulation cannot qualify real key/signer behavior.

| Live case | Required evidence | Status |
| --- | --- | --- |
| Exact key resource/subject | Normalize actual identity-domain SCIM/composite API-key resource ID and fingerprint; require exact automation domain/user context, not an OCID-shaped assumption or name match. | Pending |
| Complete list | Qualify pagination, authorization, supported lifecycle state, duplicates and bounds; complete empty differs from denied/partial/unavailable. Never truncate a list and certify zero or complete coverage. | Pending |
| Original creation evidence | Identify trustworthy provider key creation/upload timestamp and normalize UTC; absent/future/untrusted time yields Unknown age, never observation/user/connection/feed time or a new lease. | Pending |
| Repeated/historical views | Preserve original timestamps through refresh/restart; current server-time age and historical capture-time age remain explicitly distinct. Test exact day 29/day 30 and stale/clock boundaries. | Pending |
| No added authority | Inventory must not expose PEM/private material, select a signer, establish custody/compliance, rotate/delete, notify or block unrelated work. Existing parent/recovery fallback remains forbidden. | Pending |

Broader30-day rotation, key capacity, new-signer verification and verified old-key retirement remain
pending in chapter22’s separate matrix. See the [current source map](../reference/automation-signing-keys.md).

## Managed signing-key rotation qualification

Status: **Pending — real OCI and hosted execution**. The [targeted local checkpoint](../history/signing-key-rotation-checkpoint-2026-11-10.md)
uses nonusable simulator material and cannot establish any live behavior below. Use approved disposable
children/test mailboxes and exact scoped credentials; do not create another local saved instance.

| Live case | Required evidence | Status |
| --- | --- | --- |
| Fresh create/import enrollment | Exact canonical automation identity, real original keypair/material clock, source bindings, no legacy/inventory adoption or premature temporary-admin cleanup | Pending |
| Exact signer and Vault custody | Original exact immutable secret version, least required custody permissions, independently created candidate signer, no CURRENT/LATEST or old-signer fallback | Pending |
| Key CRUD/slots | Actual identity-domain key IDs/fingerprints, complete listing, occupied three-key capacity, inactive/unknown keys, no unowned/sole-working deletion | Pending |
| Upload and propagation | Before-dispatch persistence, lost response/restart, same candidate fingerprint reconciliation, absent-after-uncertain hold and no blind reupload | Pending |
| Candidate permissions | Fresh current OCI identity, identity-domain admin/group and root-configuration capability; removed grants/denied/incomplete reads cannot reuse retained onboarding proof | Pending |
| Activation and retirement | Exact-generation CAS, original old deadline across activation, exact old ID/fingerprint deletion/response loss, continuing replacement proof and full old absence | Pending |
| Native OKE execution | Day29 original ETA/day30 guard, scheduled/manual priority and same-operation locks, hourly bounded rescue deployment, no competing rotation, restart/crash manual recovery | Pending |
| Recovery-password overlap | Requested/due signing rotation waits with ordinary reads available before hard key retirement, blocks NEW windows, preserves same-window redisclosure deadline; only after closure does short I/O drain/reservation/replacement begin. No deadline extension, closure deadlock or unsafe signer fallback. | Pending |
| Isolation and notices | Cached views/other children continue; no raw key material; one original-operation/admin incident across holds/resume/activation with frozen routing and no uncertain resend | Pending |
| Lifecycle/restore | Confirmed termination tombstones only that child; pending termination defers; D54 paused restore reconciles actual key custody/provider effects before continuation, no resurrection | Pending |


## Initial multi-worker production qualification

**Pending — staging/OKE and real OCI required.** Qualify the same two-worker/one-slot-each
topology, node/database sizing and software versions in staging and production, from the
[accepted sizing decision](../engineering-design/06-platform-and-delivery.md#accepted-initial-worker-sizing--10-november-2026).
Measure queue wait/provider latency and database connection use. Confirm unrelated-child progress,
operation lock/claim exclusion, the per-child rotation pause, duplicate delivery, graceful and abrupt
worker death, and recovery-password closure while a signing rotation drains. No uncertain write may
be retried merely because a second worker is available. Local simulation is not evidence of live
permissions, provider propagation or production timing guarantees.


### Initial signer authority and overlapping closure

**Pending — approved real provider/staging environment required.** Revoke or change the responsible
onboarding administrator after signer setup admission but before execution, and hold the parent
operation; prove no enrollment or parent continuation. Explicitly transfer responsibility to a live
administrator and qualify the correct continuation. Verify a due password closure remains system-owned
after the requester loses access. Exercise a real open password window while signing rotation drains:
the closure must finish without losing its original deadline before key activation/old-key retirement.
Local setup/privilege/consumer and isolated drain tests do not qualify provider propagation or OKE
queue latency. Keep the existing fixed window and retirement deadlines during this exercise.

The [availability correction evidence](../reference/signing-key-rotation.md#availability-correction-targeted-evidence--10-november-2026) records passing local direct-worker PG overlap cases and separate native-browser journeys. These do not close any live OCI/OKE row above or prove simultaneous native-queue closure timing; saved republication PASS.


## Combined fleet refresh qualification

[Refresh all data](../reference/fleet-refresh.md) currently uses local simulated provider workflows.
The combined live-provider qualification below remains Pending; unit/source checks do not close it.

| Case | Required live evidence | Status |
| --- | --- | --- |
| Registered fleet read boundary | Include all eligible active registered children, including filtered-out and off-page rows; acquire costs, required-user presence/privileges/recovery controls/key inventory, and configuration against each assigned baseline/overrides. Verify independent partial failures, current-signer/busy/rotation guards, workspace-scoped status/cache/readback and dated results. No repair, key rotation, baseline application or organization synchronization may be triggered. | Pending |


## Bootstrap key and generated-password policy qualification

Local source implementation does not establish either live result below.

| Case | Required live evidence | Status |
| --- | --- | --- |
| Create/import bootstrap custody and installation | Qualify Vault-backed exact operation-scoped preparation/replay and loss recovery outside SQL transactions; expose public PEM only, install it on the exact temporary child identity, independently verify signer privileges/authentication, and retire only after replacement access is verified. No private material in API/log/audit. | Pending |
| Effective recovery-password policy | Resolve the exact child's effective identity-domain/custom/group password policy and user/history restrictions; verify newly randomized 32-character four-class candidates are accepted for setup/rotation. Preserve original CURRENT/candidate bytes on replay and original four-hour window/unknown-effect fences; no reset/backfill shortcut. | Pending |

## Container hosting qualification — Pending

- Deploy the installed image through the approved hosted composition; verify OKE nonroot/read-only
  execution, resource limits, ingress/TLS and authenticated readiness. Packaging smoke is not this test.
- Verify managed PostgreSQL with certificate/hostname validation, external secrets and distinct
  API/worker/maintenance roles. No local-loopback relaxation or implicit simulator fallback.
- Exercise API browser journeys, actual Procrastinate work, SIGTERM/drain/restart and due maintenance
  using the hosted image; confirm schedules, backup/restore and Vault behavior.
- Verify both supported target architectures before publishing a multiarchitecture release; local
  host image checks alone do not qualify another architecture.

- On the selected musl-based image, qualify the actual OCI SDK and any introduced native libraries,
  remote PostgreSQL verify-full/CA behavior and authenticated lifecycle worker operations. Current
  image probes cover generic native jobs and local simulator composition, not those provider calls.

## Managed PostgreSQL foundation

Status: **Pending**. The [implemented source module](managed-postgresql.md) is mock-tested only.

- Verify the approved major, E5 shape/resource bounds and uniquely compatible configuration against
  actual Ashburn service results; confirm plan pins and no version/shape fallback.
- Provision the strong initial administrator secret in the correct environment's Vault, verify exact
  version/requester reads and separate custodian key-use grants, and confirm no secret content is exposed in plans, state or outputs.
  Separately create least-privileged runtime/migration users; never use this provisioning login for pods.
- Verify actual private database subnet/NSG attachments, no public endpoint, pod-only TCP5432,
  rejection from other sources, FQDN/CA hostname-verified TLS and service SSL policy.
- Load-test real query/queue/connection/history/WAL behavior, HA placement/failover, transient retries
  and the initial two-node1OCPU/16GB capacity/performance choice before accepting cost/latency.
- Verify DAILY35-day retention semantics, STANDARD35-day PITR coexistence, usable recovery-window
  freshness, encryption/key custody, deletion survival, independent monitoring and backup cost.
- Complete an isolated restore/cutover drill against15-minute RPO/four-hour RTO and repeat quarterly;
  test both recent and older recovery points. Confirm backup/key permissions and replacement capacity.
- On a disposable live staging DB, prove an unapproved major change plans replacement and is blocked
  by prevent_destroy; mocks cannot exercise OCI custom diff. Qualify an explicit supported in-place
  major upgrade with target configuration, checkpoint, maintenance window, application/driver/queue/
  migration tests and opt-in reset. A downgrade must not silently replace the database.
- Qualify initial Vault reference and later administrator-password rotation separately; updating a
  secret or Terraform reference alone must not be assumed to rotate the existing database password.

## Vault custody foundation

Status: **Pending**. [Implemented security roots](vault-foundation.md) use mocked providers only.

- Verify independent staging/production tenancy, hosting ancestry, actual group membership/principal,
  state key/bucket grants and IAM propagation; no inherited policy may unintentionally bridge domains.
- Verify no child compartments are created; both DEFAULT shared Vaults and enabled software-protected AES-256 keys use the selected existing hosting compartment; no
  secret payload enters Terraform input, state, plan, GitHub logs/artifacts or public source.
- Through the approved custodian, ingest a strong initial database password into its exact DB Vault/key in the selected hosting compartment. Retain only private OCID/version references and verify real DB provisioning
  using the intended requester read grants; add no speculative broad service/tenancy fallback.
- Prove provisioning readers can read only the intended DB-Vault secrets/metadata via exact Vault-ID conditions and cannot create,
  update, move or delete them or read application-Vault secrets through other grants. Verify future workload
  identities cannot read initial provisioning credentials. Source policy text is not effective IAM proof.
- Verify manual master-key version rotation preserves decryption of retained old secrets and recovery
  dependencies. Qualify the custodian's schedule/runbook and deletion/disable alerts before go-live;
  shared Vaults do not claim private-vault automatic key rotation or cross-region recovery.
- Review Vault/key lifecycle protections and private state recovery; confirm no app
  deployment needs security-state or initial DB-administrator access. Terraform guards do not prevent
  direct privileged deletion/disablement or configuration removal.

## Single hosting compartment input

Status: **Pending**. [Implemented input/renderer](hosting-compartment.md) is offline-tested only.

- Configure each protected Environment's real OTM_HOSTING_COMPARTMENT_OCID only after verifying the
  approved existing compartment in that tenancy. No synthetic live value, default or PR/fork override.
- Confirm bootstrap bucket, all Vaults/keys/policies, networking, OKE and PostgreSQL are in that exact
  compartment with no children created. Tenancy/namespace/label agreement is not ownership proof.
- Verify workflow-sourced input/digest and reviewed saved plans; malformed/missing values stop before
  mutation. Wrong-tenancy or unauthorized targets must fail under the actual identity/IAM.
- With both Vaults in the same compartment, prove database readers can read the intended Vault's
  secret/versions/bundles but cannot read application-Vault secrets, with no broad fallback grant.
  Validate actual target.vault.id condition support for all required calls and effective inherited IAM.

## Secret version retention and cleanup

Status: **Pending**. The [keep-five planner/simulator/executor](../reference/secret-lifecycle.md)
has no live adapter, rotation hooks, durable cleanup dispatch or hosted schedule yet. Historical
retirement-proof and SQL projection experiments were removed following the owner's simplification.

- Qualify the exact registered application Vault/region/secret binding and actual name length/charset;
  platform/KMS/bootstrap secrets remain outside permanent child version retention.
- Create more than five versions and verify only the newest five unscheduled versions remain, plus
  protected CURRENT/PREVIOUS/PENDING and explicit operation pins. Unsorted inventory must not alter
  selection; only older unpinned DEPRECATED versions qualify.
- Force an unresolved/failed rotation and an execution pause: cleanup skips the secret. Qualify reuse
  of the existing per-tenancy rotation reservation, including overlapping worker requests and release
  after failures; no SQL transaction is held across SDK calls.
- Verify complete pagination and actual active/pending quotas; scheduled but overdue versions still
  count until purged. Confirm protected versions are never sacrificed to make room.
- Schedule eligible versions at the approved delay, verify CURRENT remains usable, observe actual
  irreversible purge and confirm capacity accounting. Never substitute whole-secret deletion.
- Force provider permission/transport/revision failures: cleanup retries safely without extending
  existing deadlines or misreporting a successful rotation as failed. Record scheduling/failures in
  existing audit and qualify email incidents/pressure alerts.
- Verify daily CronJob duplicate/missed-trigger handling and bounded durable worker work, including
  paused restore behavior. No historical-retirement reconstruction or additional journal is required.
- Qualify temporary bootstrap whole-secret cleanup separately after verified replacement access and
  temporary-account removal. Never infer numeric Vault versions from local counters or opaque saved
  simulator references.


## Hosted Kubernetes workloads

Status: **Pending**. The [disabled workload bundle](kubernetes-workloads.md) is source/schema-tested,
not an active hosted application. No cluster, hosted runtime or migration command is composed yet.

- Validate the actual selected OKE API version and Restricted Pod Security admission; qualify AMD64
  digest/pull identity and node resource/surge/loss headroom. Confirm API/worker/migration use the
  exact accepted image and environment-specific namespaces/settings.
- Qualify named OCI workload identities, Vault custody, registry pulls, role-specific Kubernetes
  credential references, PostgreSQL verify-full CA/hostname checks and migration/runtime SQL grants.
- Implement/qualify hosted API and worker composition with no laptop fallback; readiness must reject
  missing/wrong DB schema/role and use bounded checks. Liveness stays process-only. Measure password
  hashing memory and connection pools against initial requests/limits; qualify the identical
  two-worker/one-slot-each topology in staging before production deployment.
- Qualify effective NSG/security-list rules and approved ingress, DNS, database, OCI/Vault and email
  paths. Keep public application CIDRs restricted and trusted proxy/TLS boundaries explicit.
- Prove migration runs only as an approved single-owner release step, fails visibly without automatic
  retry/down-migration, and gates deployment. Reapplying the same Job must not silently rerun it.
- Qualify worker SIGTERM/drain/deadline handling and partial external effects, API surge/availability
  protection and immutable ConfigMap rollout/rollback. Verify no stale queued deployment wins.
- Remove source-stage held commands/zero replicas/suspension only after these prerequisites and
  staging acceptance are implemented. A local schema pass does not authorize production activation.


### Selected OKE 1.37.1 qualification

The initial target is `v1.37.1` for staging and production. Before applying in `us-ashburn-1`,
confirm the exact patch in the regional catalog and resolve the compatible AMD64 OKE image.
Qualify the add-ons, CNI and Falcon sensor on that image in staging, then use the accepted
image selection in the separate production plan. Live qualification remains Pending.
For future load balancers, explicitly size bandwidth and keep TLS Secret references in the same
namespace as the load balancer configuration.


## Staging composed infrastructure acceptance

The [common Terraform layout](../engineering-design/24-environments-and-promotion.md#terraform-layout-for-each-environment)
applies to all environments. Development retains its existing root and remote state. Production
requires its own protected plan and approved apply after qualified composed staging acceptance.
Both hosted deployments remain deferred.

Composed source is implemented. Live qualification requires separate approval. Starting from shared non-production
delivery/bootstrap and existing external Oracle SSO, verify that one protected Terraform plan
and one approved apply of its exact saved plan provision staging-specific resources from one
composed root and dedicated state. Record the plan hash, producer and apply runs, state scope
and resulting resource checks. Manual staging-specific provisioning and separate security or
platform applies do not qualify. See the [staging runbook](infrastructure-plans.md#staging-composed-plan-and-apply).

## Hosted startup and database qualification

Pending staging: verify managed PostgreSQL DNS/CA chain and separate API/worker/migration grants; reject wrong CA/hostname and excessive runtime authority. Rehearse migration ownership, competing migration rejection, failure rollback and exact-schema readiness. Verify the migration role can apply migration 0030, including use of the supported `pg_trgm` extension and creation of the OCID search index, and the administrator cleanup receipt and corporate audit
checks in migrations 0032 and 0033, while API and worker roles remain restricted. Confirm proxy trust/HTTPS, Vault MFA reader, complete OCI/mail task registration, queue TLS and one slot per worker. Exercise SIGTERM API/worker drain under load, bounded DB/network outage handling, restore and schema-changing release sequencing. Source-only disposable TLS tests are not deployed evidence. See [startup contract](hosted-startup.md).


## Vault retrieval and OKE identity

Pending: deploy explicit service-account token/CA mounts and workload IAM scoped by exact cluster, namespace, service account and application Vault. Verify permitted metadata/bundle reads, wrong Vault/compartment and unauthorized-secret denial; confirm no database-provisioning access. Exercise workload token refresh, denied/expired identity, network/TLS failures, CURRENT changes and exact version reads. Validate no credential-file/node/simulator fallback and no plaintext in logs. Qualify each service consumer separately before activating held manifests. [Source/test boundary](../reference/vault-retrieval.md).


## Laptop API-key development

The non-production tenancy and named profile support signed reads. Pending: qualify the dedicated development principal’s least-privilege Vault and parent authority, denial for staging Vault access, and revoked-key errors. Qualify all OCI-triggered activation/owner emails go to the configured test address. Confirm laptop/local database and hosted staging manage independent child inventories without sharing credentials or state. Review development custody plans privately and verify Vault/key guards and effective IAM. Full live service/launcher composition remains pending; synthetic profile tests do not prove live permissions. [Runbook and source boundary](laptop-oci-development.md).

On 30 November 2026, the developer applied the root-level `otm-development-organization-discovery`
policy through the shared development infrastructure Terraform state. The later consolidation
adopted the existing `otm-development-localapp` policy by immutable OCID, preserved its three
enrollment statements and added the two Organizations grants. After verifying the consolidated
policy, the operator deleted the redundant discovery-only policy. The laptop signer then
successfully queried OCI Organizations and tenancy inventory, observed five subscribed regions
and returned zero child tenancies. The full bootstrap follow-up proposed zero changes and the
development infrastructure follow-up had 14 managed no-ops. The GitHub delegation targets the
consolidated policy. Staging and production have equivalent inventory source for their own OKE
API identities and require independent live qualification. [Runtime policy ownership](terraform-state-bootstrap.md#runtime-application-policy-delegation)


The development state-bucket bootstrap passed on 24 November 2026. Development custody still requires qualification of exact
workflow claims for the protected `development` environment, private state and lock behavior,
and one approved Vault/key apply. The operator bootstrap manages the existing GitHub IAM policy,
which grants the shared OCI principal initial Vault/key creation. Verify the first plan has no
Vault/key effects. Verify that GitHub approval, separate apply enablement and exact-plan review
are enforced. Keep all live qualification cases Pending until evidenced.

<a id="atlas-administrator-sso-and-onboarding"></a>

## Forge administrator SSO and onboarding

**Development SSO closed on 27 November 2026.** The 8445 laptop pilot and the full
development bootstrap are qualified for the existing environment. New federated administrator
and hosted SSO and enrollment qualification remain pending in staging.

On 25 November 2026, the operator completed the 8445 smoke test using an existing OCI identity.
Corporate SSO and independent recovery sign-in worked. The operator exercised Forge revoke and
regrant, and verified that removing the OCI app-group membership directly blocked a subsequent
sign-in. Removing and re-adding the Forge grant restored the expected access. This is operator
smoke evidence for the development laptop. Identity details remain private.

| Case | Expected evidence | Status |
| --- | --- | --- |
| New federated administrator | With an approved test identity absent from the domain, confirm the exact work login and both profile names, verify notification suppression, sign in through corporate federation, and verify no OCI resource permissions through the app group or automatic domain memberships. Remove and regrant the Forge assignment while preserving the OCI account. | Pending in staging |
| Hosted SSO and enrollment | Verify independent dev/staging clients, groups, redirects and Forge grants, native-session denial, cross-replica callbacks, Vault credential rotation, independent recovery after restart, and exact membership changes with the OKE workload identity. Verify denial of unrelated writes and validate operation admission after revocation. | Pending in staging |
| Parent Tenancy Info screen | Open Application settings on the development laptop, compare the configured parent, organization and subscribed regions with OCI, and verify explicit refresh. Compare unregistered-child drift with OCI and the Forge registry; verify registered IDs are absent and a positive count appears in navigation. Automated fixtures cover both paginated panels, failed registry reads, responsive layouts and revoked sessions. Active-child compartment reads remain a separate provider qualification. | Pending operator screen acceptance and active-child read qualification |
| Development Terraform bootstrap | Adopted 14 existing OCI and GitHub resources, including the local-app service account, group, membership and public API key, the issuer trust and shared domain setting, and existing GitHub environment resources. Terraform refreshed five sealed GitHub environment secrets and set workflow apply to false. The untargeted bootstrap plan from `master` returned exit code 0 across all 23 managed resources, with zero planned changes, zero pending imports and zero drift. The existing exchange client is verified by metadata and referenced by bootstrap. | Pass for the full existing development bootstrap |
| Development Forge browser client under local operator | Locked OCI provider 9.13.0 created an inactive, unassigned client, updated its description and produced a no-change refresh plan. Projected responses and inspected state/plans excluded credential fields with values. Cleanup verified. | Pass for local operator |
| Development existing native group point read | Protected workflow plan used the exact group name and operator-verified native OCID in `inspect groups`. Ten creates and one no-op import were proposed, with no updates, deletes or Vault/key changes. Fresh-group read without the pin and SCIM writes remain pending. | Pass for existing group read and plan |
| Development inactive browser-client workflow create | On 27 November the protected apply created nine resources, including the replacement client. OCI rejected the grant to the inactive target. The temporary dynamic group and Application Administrator assignment were removed. | Partial apply, grant blocked |
| Development browser-client activation and assignment | Applied the reviewed in-place activation and exact group-to-app grant. Verified active state, the existing development group binding and credential exclusion. | Pass |
| Development replacement client cutover | The operator tested regular SSO on 8445 with an existing native OCI session. Removed the former manually managed browser App and its two policies after verification. | Pass |
| Development protected follow-up plan | Restoring the temporary role re-established `GetCondition`. The verified saved plan reported 13 managed no-op resources, zero imports and zero resource actions. Refresh reported only grant metadata changes in `idcs_last_modified_by`, `is_fulfilled` and `meta`. | Pass for zero planned resource actions |
| Development named IAM subject | Both policies use the verified named group. The exact development workflow planned successfully with all 13 managed resources unchanged. The separate domain role remains in place for operational plan reads. | Pass for development workflow. Denial and other environments require independent qualification. |
| Development named subject and role Terraform ownership | The scoped operator bootstrap adopted the verified native dynamic group and exact AppRole grant with two imports and zero OCI resource actions. Its scoped follow-up had zero imports and zero OCI resource actions. | Pass for those two resources. Other bootstrap resources were outside this verification. |
| Development Terraform ownership | After bootstrap reconciliation, the protected GitHub plan authenticated with the refreshed credentials and verified zero changes and zero drift across all 13 managed resources, including the Vault, software key, app, group, assignment, policies, rules and conditions. Greenfield qualification remains pending. | Pass for existing development infrastructure |

See [chapter 26](../engineering-design/26-administrator-sso.md#local-milestone-and-hosted-handoff)
for the milestone boundary and [the acceptance criteria](../engineering-design/26-administrator-sso.md#implementation-and-acceptance)
for the full qualification matrix.

## Hosted workload Vault identity

Pending Enhanced OKE access: confirm both role service accounts can exchange projected default-audience tokens and read only the intended application Vault; verify numeric-version/CURRENT reads. Run nonroot, wait past token expiry and confirm directory projection/signing refresh without restarts. Deny wrong cluster, namespace, service account, compartment/Vault; verify migration and node identity gain no grant from these policies. Audit other broader IAM grants independently. Confirm CA ConfigMap existence, actual mode/group readability, issuer/audience/expiry, IAM propagation and required network paths. Ensure no local config mount/fallback and no token/secret values in logs. Keep workloads held until launch/service/network/DB-secret composition and staging rehearsal pass. [Source contract](oke-workload-identity.md).


## NSG-only V1 network boundary

Pending staging: verify effective union of attached NSGs/security lists/routes; inbound allowlists; private PostgreSQL TCP5432; OKE/CNI/proxymux and regional/public HTTPS paths; the implemented optional [managed gateway load-balancer backend/health paths](managed-ingress.md), after approved staging activation. Confirm no Forge NetworkPolicy or policy-engine installation is expected; do not claim role/namespace network isolation. Audit actual metadata reachability, IMDSv1 disabled and node IAM lacking unintended Vault/parent privileges; NSGs do not filter link-local traffic. For SMTP, qualify approved relay IPs/port, matching app settings, verified TLS, routing and blocked unapproved destinations outside any other allowed rule. Removing an explicit relay rule must not be misreported as denying a broader overlapping OSN/CNI rule. See [approved source contract](nsg-only-networking.md).


## Managed ingress

Pending. Follow the [gateway qualification](managed-ingress.md), including independent denied-source checks before application launch.
Record approved dispatches, restricted role checks, temporary admission and cancellation cleanup,
three healthy backends, v1 → v2 → v1, retained private Service, probe removal and drift check.
Keep live endpoint details private.

## Immutable ARM64 release artifacts

Status: **Partially qualified — OCI and remaining cases Pending**.
[First native ARM release](https://github.com/eshneken/oci-tenancy-manager/actions/runs/43901645180)
passed protected Checkpoint, native ARM build/scan/publication and all five attestation steps.
The laptop consumer verified all six genuine signed subjects with ephemeral authenticated registry
access; real tampered-descriptor signature rejection and non-publishing-run rejection also passed.
Hosted manual verification also passed, including job-token registry access and cleanup; the
intentional wrong-Checkpoint case failed as expected. The [post-update native publisher](https://github.com/eshneken/oci-tenancy-manager/actions/runs/43928708074)
and [matching hosted verifier](https://github.com/eshneken/oci-tenancy-manager/actions/runs/43929086428) passed for protected source
`d0aa007fddd23d39338491053a6d0bc69c66a2d0`; the report remains integrity-only.
No OCI deployment or staging acceptance is implied. [Reference](../reference/artifact-releases.md) ·
[Procedure](application-releases.md). The checklist below retains its original scope. Only the cases explicitly recorded above have
passed; unexercised variants and the remaining hosted/OCI boundaries are Pending:

- Qualify the protected-master Checkpoint follow-on with exact standard SHA context and independent
  run/five-job API validation. Deny forks/PR/manual/spoofed runs, stale source and partial job evidence.
- On the actual native AMD64 runner, build each application image once, inspect architecture/installed
  migration/settings contract, scan saved image bytes with OS/language coverage and produce SBOMs.
  Reject high or critical application findings.
- Verify GHCR tag-to-digest/manifest identity and permissions, standard image/descriptor/public-source
  provenance and image-bound SBOM attestations. Verify expected repository/workflow/ref/source and
  exact subjects from trusted records; a matching JSON hash or arbitrary signed artifact is insufficient.
- Run the read-only verifier against genuine published files and all six authenticated subjects,
  including private registry authorization, exact signed run/attempt identity and mismatch rejection.
  Qualify exact publishing-attempt reads separately from conservative latest-success Checkpoint reruns;
  synthetic CLI output is not live signature evidence. No integrity report grants staging acceptance.
- Exercise partial build/push/attestation failures without producing a qualified release. Confirm only
  four public files upload, 90-day retention, no sensitive logs/config/image archives and separately
  retained long-term descriptor/archive/SBOM/verified-attestation custody. Missing evidence blocks use;
  never silently rebuild under old acceptance.
- Qualify private OCI AMD64 pulls, registry credentials/rotation, actual staging deployment/render/schema
  compatibility and trusted acceptance records. Verify production selects the exact accepted candidate
  without rebuild and rejects fingerprint/source/platform/artifact substitution. These deployment and
  authenticated acceptance workflows are not implemented by the current content-matching helper.

- **Passed for recorded cases:** master-only hosted verification succeeded after merge in the
  [first hosted check](https://github.com/eshneken/oci-tenancy-manager/actions/runs/43922343367) and the post-update check linked above. The
  [intentional wrong-Checkpoint check](https://github.com/eshneken/oci-tenancy-manager/actions/runs/43922642231) failed as expected, with registry
  cleanup succeeding. Successful output has nine integrity-only fields; no publication/OCI/environment
  authority or staging acceptance is granted. Other invalid-input/failure variants, remaining
  access/custody and OCI acceptance cases above remain Pending.

## Infrastructure plan/review/apply qualification

Status: **Pending for composed staging and production delivery**. The
[plan/review/apply source](../reference/infrastructure-plans.md) includes a reviewed-plan consumer.
Hosted deployment and staging acceptance remain unqualified. The earlier plan-only checkpoint
and the local operator's development browser-client test retain their separate evidence scopes.

| Case | Required hosted/OCI qualification | Status |
| --- | --- | --- |
| Environment protection and fixed source | Configure separate staging/production approvals and protected master restrictions. Reject non-master/manual spoof/fork contexts; confirm disabled/missing enablement makes no token request or cloud call. Verify exact checkout and no unintended privilege grant from an auto-created empty Environment. | Pending |
| GitHub-to-OCI trust | With separate restricted confidential clients, qualify the actual issuer/JWKS/audience and five exact repository/owner/environment/ref/workflow claims. Reject each mismatch, wrong OAuth client and wrong environment. Qualify trust-issuer uniqueness before adding later delivery workflows; do not weaken claims or invent domains/policies. | Pending |
| Common backend/provider signer | Verify RPST `res_tenant`, matching ephemeral key, file-backed ResourcePrincipal v2.2 and explicit region for both provider and native backend. Deny API-key/default-profile/node fallback. Rehearse representative planning within the 30-minute job and 60-minute issued session; expiry/errors fail closed. | Pending |
| State and private plan custody | Verify native state locking/conflicting plan rejection, separate fixed state keys and expected namespace. Inspect the private versioned bucket, environment compartment and effective IAM. Confirm two-file conditional plan upload, wrong-bucket/public/unversioned denial and no overwrite; inspect uncertain upload before any retry. | Pending |
| Least privilege and disclosure | Deny cross-environment state/plans, unrelated application secrets, trust administration and unapproved resource changes. Qualify separately enabled apply authority and plan-only read boundary. Confirm no token, PEM, cloud-init, raw plan/resource attributes or provider errors in public logs/artifacts. Check actual runner cancellation/loss cleanup separately from normal Python cleanup. | Pending |
| Reviewed own-environment plan | Privately inspect the exact binary with pinned source/toolchain. Authenticate its hash through successful exact GitHub run/attempt/single-job logs, then match receipt/current inputs/operator-reviewed digest. Reject unavailable logs, changed attempts, wrong source/hash/root and stale Terraform state. Production never accepts staging's binary plan. | Pending |
| Single apply attempt and failed-backend recovery | Prove conditional marker creation permits one consuming attempt per producer plan across reruns/concurrent jobs. Interrupt before/after provider mutation and during backend persistence; marker remains. Privately retain native errored.tfstate best effort; retention failure remains a failed apply. Investigate/reconcile manually, generate/review a fresh plan and never automatically replay, push state, force-unlock or clear the marker. | Pending |
| Staging-first production and parity | Apply staging successfully, perform required tests and explicitly confirm them before protected production approval. Reject missing/false confirmation, failed/wrong staging run/component/source, changed whitelisted sizing/version/placement/ingress fields and mismatched qualified or applied AMD64 image. Review non-whitelisted environment differences independently; no automated staging-test proof is claimed. | Pending |
| Apply identity lifetime and bounds | Qualify GitHub CLI 2.104.0+, own-environment backend/provider identity, 90-minute apply job, 120-minute issued session and shared 75-minute Terraform budget under representative latency. Expiry/interruption remains failed/uncertain with no refresh fallback or replay; plan bounds remain 30/60/20 minutes. | Pending |


### Real tenancy creation boundary — implementation in progress

The OCI creation adapter is covered with synthetic SDK tests only. The laptop UI and
worker are not connected to it yet. Pending qualification includes durable request admission,
unknown-outcome reconciliation, exact child-OCID binding and the existing activation/bootstrap
journey. The operator retains the first create/import/delete execution and naming decisions.
No live resources or activation emails were created by these tests. See the
[laptop implementation boundary](laptop-oci-development.md#what-is-implemented-and-what-comes-next).


On 30 November 2026, the parent-information and initial-baseline checkpoint passed 3,700 backend
unit tests (95.2555% complete-source line coverage), 683 frontend unit tests (96.13%) and all
490 disposable PostgreSQL/installer/browser integration checks. Independent security, inline
documentation and responsive UI reviews were completed. Local development migration 0034 and
the matched application update preserved business rows and left the saved review instance alone.
Operator acceptance of empty baseline authoring/publication remains pending. Full live creation,
child onboarding, Vault writes and applied-baseline proof remain pending; this is not a completed
real-creation qualification. No live OCI create/import/delete operation was performed.

## OCI creation, users, Vault and baseline

Status: **The first manual child checkpoint is installed and enabled on 8445. Scoped setup remains
pending qualification.** The installed checkpoint stops at verified handoff. The paired settings
for the existing-child setup follow-up are documented below. The onboarding IAM input defaults to
false. Development's
separately approved IAM update is recorded below.
Independent source review closed the marker-only identity adoption, stale email route,
SDK client configuration, resource-path, retired-tag and tag-interpolation findings. This
reviews the source only. Live permissions and the installed flow require separate qualification.
The [source boundary](../reference/tenancy-onboarding.md#oci-creation-implementation-boundary--30-november-2026)
distinguishes adapter tests from a usable creation workflow. The [permission proposal](laptop-oci-development.md#creation-workflow-iam-qualification-proposal)
was approved and qualified for development as recorded below; additional live changes require approval.

- Verify exact application-principal discovery, region, work-request and Vault/key permissions.
  Assert denial for unrelated Vault/key targets; retain sanitized method/status evidence.
- Establish an approved, reachable activation-delivery path before creating any child. The laptop
  capture mailbox is not an external OCI email inbox; a `.test` address cannot qualify activation.
  Do not substitute a real employee address or bypass the environment mail guard automatically.
- Have the operator choose the globally unique name and explicitly step through one create.
  Verify complete work-request/parent/organization/name/home-region binding, activation mail
  redirection and absence of duplicate requests after delayed delivery or worker restart.
- Prove bootstrap access belongs to the exact child/domain, then create the required accounts with
  notification suppression and purpose-only capabilities. Qualify exact group/domain-role and public
  key installation, independent permanent signer probes, and owner console setup. Do not infer
  account identity from an email, name or writable marker.
- Qualify Vault creation/reconciliation, immutable version retrieval, staged promotion with an
  expected predecessor, and unknown-outcome recovery with synthetic material first. Verify private
  material never enters DB, audit, jobs, API responses or provider request logs.
- Apply the published baseline and independently read policy statements, quotas, billing currency,
  monthly budget and non-retired tag definitions/defaults from the child. Prove unrelated resources
  remain unchanged. A partial apply must remain incomplete and retain exact resource bindings.
- Check that setup and resume use the approved environment for the recovery group and
  perimeter names. A different environment must fail before a write. On resume, confirm
  verified accounts and the installed password retain their original receipts.
- Verify effective recovery-console source restrictions and MFA behavior independently of the
  permanent automation signer. Retire only exact temporary bootstrap access after fresh automation,
  recovery and baseline proofs and persisted operator consent. Keep independent recovery available.
- Publish the registry/member association only from the qualified child identity and complete setup
  evidence. Keep actual create/import/delete operator-stepped and the saved simulator untouched.

### Development qualification — 30 November 2026

| Check | Observed result | Remaining boundary |
|---|---|---|
| Approved development IAM | Existing application policy updated5→9 statements through consolidated infrastructure/shared state; complete follow-up plan zero-change | GitHub sealed-input synchronization held until matching source is published; apply disabled |
| Application identity and parent reads | Non-admin application profile, parent GetTenancy, subscribed regions and organization discovery verified | No child operations performed |
| Disposable application Vault | One synthetic secret created; exact version1 read; version2 PENDING retained version1 CURRENT; version2 promoted; old version1 preserved | Immediate readback transiently failed, including429; original mutations reconciled without resend |
| Disposable-secret cleanup | Exact secret independently observed PENDING_DELETION for7 December2026 at18:49:29UTC | Scheduled deletion, not completed purge |
| OCI activation and account contacts | Operator explicitly approved an external recipient; privately retained only | No activation message sent. The installed composition still needs the actual child test |
| Work-request access | App ListWorkRequests404; operator200 with empty list | Exact GetWorkRequest requires a user-initiated request ID; no extra IAM granted |
| Wrong-Vault denial | No comparison Vault available | Pending; do not claim verified isolation from an allowed-target success |
| Durable bootstrap preparation | Source and disposable PostgreSQL exercise claim-before-write, uncertain readback/restart, ordered child claim, no-send failure and replay fences | Worker installed on 8445. Actual child flow remains pending |
| Recovery SignOn predicate | Inactive, unassigned Console rule independently read back as exact group AND `client.ip eq #inIPRange("<perimeter-guid>")`; all seven disposable objects deleted and absent | Grammar only; active origin enforcement and default MFA semantics remain Pending |
| Permanent signer source gate | Offline exact-key probe and authenticated audit gate; tests cover another operation’s locator, wrong clients, changed intent/approval, late cancellation, later failed probe and safe public history | Actual child authentication pending. Setup remains held on 8445 |
| Single-send local transport | Pinned SDK and HTTP-session tests send once on malformed headers and 307/308. The installed laptop launcher supplies the zero-header-replay setting | Actual child writes and OKE 401 refresh qualification pending |
| First manual child checkpoint | Installed and enabled on 8445 through operator create and read-only handoff verification, with bootstrap custody, work-request observation and pending registration in scope | Published OCI baseline v1 is available. The first operation stopped before OCI egress. Setup is hardcoded off. Temporary access stays in place and the child cannot become Active |
| Recovery password and child policy | Default-domain canaries confirmed passwordless creation and separate password installation with scoped metadata readback. `PasswordAuthenticator` was denied by policy | At this checkpoint the child policy and D41 Budget reads, fixed setup, interactive D40 recovery, durable retirement, credential genesis and rotation, disclosure and atomic activation were pending |
| Operator V1 recovery test | Approved one-time [first-child procedure](laptop-oci-development.md#first-child-operator-recovery-procedure). Source contracts bind the exact start, Console graph, timestamped reports and original four-hour deadline | Unmounted and outside the first manual child checkpoint. Keep temporary access and the password private. Verify allowed-source recovery, outside-source denial, continued MFA for another administrator and test-session closure when the pilot is enabled |
| Undisclosed rotation candidate | Laptop source wires the OCI adapter to the existing Vault and target protocols. Operator approved successful scoped PUT and exact candidate and password-state readback as the rotation gate | Deployment, runtime qualification and conditional `CURRENT` promotion remain pending. Uncertain writes block promotion, resend and disclosure. Ordinary OCI password disclosure stays disabled until four-hour rotation is qualified |
| Signing-key retirement replay | Offline rotation regression holds a dispatched old-key DELETE when inventory still lists it, with no resend. Later verified absence can reconcile | Live rotation and the separate first-child four-target retirement remain pending |

Actual tenancy creation, import and deletion remain reserved for the operator. No full live
onboarding result is claimed by these component qualifications. See the
[implementation boundary](../reference/tenancy-onboarding.md#oci-creation-implementation-boundary--30-november-2026).

### Installed 8445 first manual child checkpoint

8445 received matched API source, frontend assets and native worker, and advanced to forward schema
`0042_oci_recovery_install`. Migration and startup preserved public-table row hashes and the 8443
listener. The 8445 queue had zero jobs and there were no nonterminal operations before enablement.
Installation and enablement made no live OCI mutations.

| Check | Result |
| --- | --- |
| Backend unit tests | 4,618 passed, 95.2088% complete-source coverage |
| Frontend unit tests | 696 passed, 96.26% complete-source coverage |
| Full disposable integration | 510 passed, zero failures, errors or skips |
| Verified-handoff browser fixture rerun | One targeted case passed with the corrected verified-handoff state at 1280, 390 and 320 pixels |

On 1 December 2026, a follow-up verified that OCI baseline v1 had been published on 30 November at
16:23:33 UTC. The installation check incorrectly treated a null legacy workspace pointer as no
publication. Current selection reads the latest published baseline directly. No new initial baseline
publication is required.

The checkpoint ends at **Setup paused** after read-only handoff verification. The V1
operator procedure, undisclosed V2 replacement, credential genesis and rotation, retirement, normal
password disclosure and Active publication remain pending. [Operator runbook](laptop-oci-development.md#optional-laptop-creation-composition)

#### Organization directory hotfix on 1 December 2026

The directory failure was separate from baseline selection. The mounted OCI workflow returned
`provider_mode=oci`, which the directory response contract rejected. The hotfix admits `oci` in the
closed Python contract and generated JSON Schema and TypeScript types. The authenticated HTTP and
PostgreSQL regression changed from 503 before the fix to 200 afterward. It verifies that the
published OCI recipe remains selected with a null legacy pointer and that the directory read makes
no SDK calls or queue submissions.

The fix is installed on 8445. A read through the running API role projected five directory entries
with `provider_mode=oci`. Published baseline v1 remained byte-for-byte and model-equivalent. The
business-row hashes and configuration bytes were preserved, and the 8443 listener was unchanged.
The hotfix made no OCI mutations.

Targeted validation passed with 4,618 backend unit tests and 95.2088% complete-source coverage,
696 frontend unit tests and 96.26% coverage, and 21 PostgreSQL tests. The frontend build, inline
documentation, Ruff, documentation, publication and secret checks passed. The full integration
suite was not rerun for this targeted hotfix.

#### Creation preflight follow-up

The native creation job stopped on the old static-only tag validation before recording any steps.
The operation had no external effect. It prepared no Vault secret and sent no child-create request.
The approved change accepts the three documented OCI tag variables in literal default values and
rejects unsupported historical recipes at admission before enqueue. Offline SDK tests verified that
the authored variables reach the SDK unexpanded. Live child tag behavior remains pending. [Approved OCI tag variables](../reference/baseline-authoring.md#approved-oci-tag-variables)

The installed code records preclaim validation failure as a durable hold. The responsible administrator may
use **Retry creation** for the original operation only after current grant and pause checks and
authenticated no-effect worker evidence. The command and audit step use `retry_creation`; the
existing `retry_oci` remains reserved for reconciliation. Automatic redelivery cannot prepare a key
while the hold remains in force. A claimed or uncertain create cannot use this retry path.
Matched API source and frontend assets were installed on 8445 on 1 December 2026. The failed native
job remains failed. An audited SQL-only call to `preflight_failure` moved the original operation from
queued with zero steps and no effect to `needs_attention` with `oci_preflight`. It neither enqueued
work nor sent an OCI request. The worker was healthy with zero runnable jobs. The original operation
ID, baseline v1 templates, requested name and region, configuration and five directory entries were
preserved. The 8443 listener was unchanged. No OCI mutation occurred.

Targeted qualification passed with 4,654 backend unit tests and 95.2134% complete-source coverage,
699 frontend unit tests and 96.27% coverage, and 23 PostgreSQL tests. Regression coverage includes
preservation of the original intent and ID and rejection of `retry_oci` for the preflight hold. One
browser fixture passed at 1280, 390 and 320 pixels, including the OCI baseline editor help.
Independent security, UI and documentation reviews passed. This targeted qualification does not
establish a new full integration or live creation result.

At this checkpoint, the responsible administrator still needed to reload the original operation
and choose **Retry creation** explicitly. Setup remained held at verified handoff.

#### Existing-child setup qualification

The scoped setup follow-up was installed on 8445 on 1 December 2026 at 11:29 a.m. EST. The private
binding limits setup to the approved existing operation and its exact child OCID. Business-row
hashes and the published baseline were preserved. The 8443 listener was unchanged. Installation
made no OCI mutations, queued no jobs and created no tenancy. The onboarding view initially offered
**Verify handoff** with no issue shown.

Independent live reads verified the actual bootstrap public key, native **Administrators** membership,
effective **Identity Domain Administrator** role, stock Console policy graph and reserved-name checks.
Published baseline v1 has one policy statement, 24 quota statements and three tag defaults. Its USD
currency matches the confirmed billing currency. At installation, user provisioning, permanent
Vault credential creation and baseline writes were still unqualified on the actual child.

The responsible administrator must first refresh **Verify handoff** from `oci_qualification`.
Only fresh, audited handoff evidence can make that operation actionable in `onboarding_review`.
The updated **Start setup** review records conditional consent to retire the exact listed temporary
accounts after replacement access is verified. Earlier setup-only approvals remain valid for setup
without cleanup consent. The runtime recovery-pilot hold keeps both temporary administrators in
place. Retirement, credential genesis and Active publication remain outside the wired flow.

The first live **Start setup** attempt reached automation user creation. OCI audit recorded one
HTTP 400 for the missing structured SCIM `name`. Exact username and ownership-marker searches
returned no users. Forge recorded that attempt as uncertain and held it with no runnable setup
work. No users or permanent Vault credentials were created and no baseline writes ran in that
attempt. The corrected three-module API and worker update was installed on 8445 on 1 December
2026 at 12:17 p.m. EST. It supplies the required name fields, bounds each given and family name
to 150 characters, and can retain a bounded HTTP status and a SHA-256 digest of a bounded printable
ASCII request ID. These optional facts preserve the shape of legacy evidence when omitted.
Business-row hashes, the original uncertain attempt, configuration and the published baseline
were preserved. Installation queued no work, made no OCI writes and left 8443 unchanged.
After read-only settlement and separate operator approval, one audited successor created the
automation user. Readback verified its native group membership and effective domain role. The two
original audit records retained their hashes.

OCI Vault accepted the automation secret create asynchronously. Exact cryptographic readback later
verified the existing secret. No second secret create ran. Forge initially held the operation at
**Prepare OCI permanent credential** because it could not advance the operation after the read.
The update installed on 8445 at 12:40 p.m. EST on 1 December 2026 used a fresh operation revision to
resume by reading the existing credential. The operation detail request had also returned HTTP 500
on a one-off historical audit format. The same update installed a generic reader that checks the
record hash and worker provenance and uses a fixed label without displaying the payload or assigning
an outcome. It preserved all audit records. The Operations page uses **Operation** while the type
is unknown.

Setup then verified the automation and recovery Vault secrets, independently authenticated the
permanent automation key, and verified the recovery user, native group membership, effective domain
role and password installation. OCI accepted the Console group create, but readback held on Oracle's
documented group member metadata and the static membership extension that Oracle always returns.
The narrow adapter update installed on 8445 at 12:55:59 p.m. EST on 1 December requires the exact
static extension with no rule, checks the singleton user's SCIM value and type, and binds a returned
member OCID to that recovery user. It accepts `dateAdded`, `membershipOcid` and `name` only within
member records. Forge verified the original group by read at 12:56:09 p.m. EST, issued no duplicate group
create and queued the native worker to continue. Installation preserved the business rows,
configuration and published baseline. The 8443 listener was unchanged.

Forge verified all eight Console objects and the conditionally updated sign-on policy. The rule
readback fix limits read-only condition-group name handling to the allow and deny rules and keeps
the exact reference ID and type checks. The policy fix keeps consent and justification in the
frozen PATCH. Oracle treats both as write-only, so readback verifies the full rule graph, the
preserved stock MFA rule configuration and the changed policy version. Forge verified the original
policy update by GET without a repeat PATCH.

The original exact recovery `PasswordAuthenticator` request returned HTTP 401. Forge retained
`oci:verify_recovery` as unknown without a receipt. Oracle Domain Audit matched the exact
automation actor, recovery account in `adminValuesAdded`, and dispatch-to-failure interval. The
`admin.user.authentication.failure` event reported `error.common.signonPolicyAccessDeny` from
an observed source within the approved CIDRs. A username request, one explicitly approved
Console-context request, and an alternate HTTP Authenticator endpoint also returned HTTP 401.
No broader IAM or sign-on permissions were applied. The machine checks did not establish a
successful authentication or a common cause for all four responses. The operator reported
positive recovery sign-in from an approved source, denial outside approved sources, and continued
MFA for another administrator.

The operator approved fixed setup based on the accepted scoped password installation and fresh
readback, with the installed password unchanged and no supplemental Forge manual-test audit event.
The source checks the verified installation receipt, exact Vault `CURRENT` reference and pinned
digest, exact active recovery user, explicit `mustChange=false` and `expired=false`, and the
password-set timestamp within the original installation window. It repeats the read before owner
provisioning and after baseline application. The original failures remain in audit history.
`OCI_SETUP_NOT_REQUIRED` is a receipt-free disposition for only the obsolete automated check.
Its terminal guard prevents later receipt or verification publication for that attempt. The
installation-readback update was installed on 8445 at 1:35:35 p.m. EST on 1 December 2026.
It preserved the original automated failures and marked the retired requirement **Not required**.
The disposition records no successful authentication. The update preserved workspace rows,
configuration, the published baseline and the 8443 listener.

The native worker created the owner and verified the owner's native **Administrators** membership
and effective Identity Domain Administrator role. It also verified the baseline policy, quota,
budget and tag namespace. OCI accepted the first tag create, then readback failed locally because
the typed SDK `get_tag` rejected the strict URL encoding keyword. The correction uses the same
GET path, response model and path parameters through the SDK base client with strict encoding.
A real SDK offline regression and a live GET qualified that read path. After the matched API,
worker and assets were installed at 1:41:34 p.m. EST, the worker reconciled the existing tag by
reading it without resending the create.

The worker verified all ten baseline objects: one policy with one statement, one quota with
24 statements, one budget, one tag namespace, three tags and three tag defaults. It reached the
`oci_pilot` hold with no queued work. At 1:43:29 p.m. EST, independent GETs verified the exact
owner GUID and grants, all ten baseline bindings, their values, ownership markers and scope, and
the unchanged recovery installation against the exact Vault `CURRENT` reference. The bootstrap
and activation accounts remained active. The native queue was idle and the child stayed pending
in the Forge registry. Retirement and Active publication remain pending.

At 2:31:25 p.m. EST on 1 December 2026, a fresh read-only finalization preflight again
verified the owner and grants, all ten exact baseline objects and the unchanged recovery
installation against Vault `CURRENT`. The operator reported that the child Console checks
were complete and requested finalization. This is operator qualification, not a successful
machine password-authentication receipt. Both temporary administrators remain present.
At that checkpoint, independent security review confirmed that retirement dispatch, existing-
credential registration and atomic Active publication still needed wiring. The preflight made no
OCI changes. Ordinary Forge password disclosure and real credential rotation remain unqualified.

The operator approved an isolated future-rotation qualification using one temporary child user
without group assignments or resource grants. Both password PUTs succeeded with usable user-state
readback. The responses supplied no usable password revision or modification timestamp. Oracle
audit reported both successful changes. The exact canary was deleted and its absence was verified
through native IAM and SCIM. The current child's recovery password, temporary administrators and
pending registry remained unchanged.

The operator explicitly approved the manual credential exposure for the current child's Console
checks and directed Forge to preserve its existing password. The operator accepted successful
password PUT and exact subject, Vault candidate and password-state readback for future rotation
after the machine login API remained blocked. The observed user
revision and password timestamp bind the accepted installation evidence before conditional
`CURRENT` promotion. Another OCI administrator's concurrent reset within an indistinguishable
write window can still make that state ambiguous. The operator accepted this limit. An uncertain
write holds the original operation and prevents PUT resend, promotion and candidate disclosure.

The common readiness guard was corrected. Before the newer management runtime and signing
adapter work, targeted validation passed 173 focused tests, 4,848 backend unit tests with
95.2096% complete-source coverage, and 31 disposable PostgreSQL tests. The updated laptop source
wires existing-credential registration, the management and rotation tasks, retirement and atomic
Active publication. It has yet to be deployed to 8445. Migrations `0043_oci_retirement`,
`0044_oci_management` and `0045_oci_credentials` remain unapplied there. No live retirement or
activation has occurred. Ordinary OCI password disclosure and hosted qualification remain pending.

### Next operator creation run

Run this sequence only after the existing child's management and finalization checks pass.
The operator chooses an unused synthetic owner and approves the exact globally unique tenancy
name before submitting creation. Use an internal dash in that approved name to qualify the
already supported input format. Do not preallocate additional names for negative tests.

1. Confirm a published baseline, healthy organization view, usable parent discovery and subscribed
   region selection. Review the pinned baseline, owner, exact name, region and approved Oracle
   activation-contact route before submitting. Ordinary application email remains disabled.
2. Submit once. Refresh or reopen the operation and verify one creation request/work request,
   one activation email and one observed child. A duplicate click or worker restart must retain
   the same operation, child, public key and original Vault secret.
3. On that same child, verify that missing or incorrect bootstrap API key, missing native
   Administrators membership and missing Identity Domain Administrator role each stop handoff.
   Correct one condition at a time and recheck without another creation request. Cross-child
   account identifiers must be rejected before any child write.
4. Complete the correct handoff and review the exact temporary accounts scheduled for final
   retirement. Follow the existing setup progress through permanent API-key authentication,
   recovery installation and network policy, owner grants and every pinned baseline object.
   Verify human-readable secret names include the approved tenancy label.
5. Validate allowed and denied recovery Console access and preserved non-recovery MFA. Complete
   the existing finalization flow. Verify the temporary key and both temporary accounts are gone,
   only the original bootstrap secret has its deletion scheduled, permanent credentials remain
   usable, and tenancy/owner/operation completion and credential registrations agree.
6. Exercise the qualified management actions against the same child. Check signing-key
   replacement and exact old-key absence; check recovery-password access and its original
   four-hour rotation obligation only after real rotation verification is qualified. Reopening
   a page must not recreate credentials or schedule duplicate rotations.
7. Exercise known-name rejection before admission using the already registered name. For an approved
   OCI-only duplicate qualification, record the exact no-acceptance response and verify the original
   audit and custody binding are retained, the reservation is released and the same form shows
   **That tenancy name is taken**. Select **Close** to dismiss the notice. Verify that focus returns
   to the name, the form and its selections stay open, and the rejected name remains blocked. Confirm
   that a different name needs an explicit fresh submission. On the laptop, verify that a successful
   signup check followed by queue admission displays **Operation accepted**, with a link to that exact
   operation while the browser tracks the OCI create result. Verify that a signup duplicate or an
   unavailable response prevents a new admission.
   Ambiguous outcomes display **Creation could not be confirmed** with the original operation link
   for reconciliation. For a confirmed duplicate, verify **Change tenancy name** on the original
   operation reopens the same form with frozen choices and requires a different name.
   There is no automatic rename or resend. Do not create another child merely to prove a collision.
   Import and tenancy deletion remain separate operator-controlled flows.

Live cases remain Pending until the operator performs them. Automated synthetic/provider-failure
coverage is evidence for guards and ordering, not proof that the next live run is issue-free.

Targeted validation passed 4,798 backend unit tests with 95.1989% complete-source coverage,
702 frontend unit tests with 96.27% coverage, 167 focused tests, and 27 disposable PostgreSQL
tests. A Playwright fixture passed in 3.2 seconds at 1280, 390 and 320 pixels. Independent UI review
confirmed the neutral **Not required** state. All 86 contract checks and design documentation
checks passed. Full milestone integration was outside this targeted checkpoint.

The latest update passed 4,780 backend unit tests with 95.1907% complete-source coverage,
170 focused tests and 27 targeted disposable PostgreSQL tests in 17.28 seconds.

The group-readback update passed 4,773 backend units with 95.1911% complete-source coverage and
163 focused tests, including 93 adapter tests and the adjacent setup kernel. Independent security
and documentation reviews had no blocking findings. With no UI changes in this update, the prior
targeted checkpoint still applies for 701 frontend units with 96.27% coverage, 27 disposable
PostgreSQL tests and one responsive Playwright fixture. The full setup milestone remains pending.

The fix passed 4,743 backend unit tests with 95.1931% complete-source coverage and 26 targeted
disposable PostgreSQL tests, including bounded HTTP 400 evidence and replay prevention. Ruff,
inline documentation, design documentation and 86 contract checks passed. This update had no
UI changes. The full setup milestone remains pending.

Targeted checks passed with 4,722 backend unit tests and 95.1857% complete-source coverage,
701 frontend unit tests and 96.27% coverage, and 26 disposable PostgreSQL tests covering rejection
of changed IDs during requalification. One Playwright fixture passed the handoff, review and retry
flow at 1280, 390 and 320 pixels. Ruff, inline documentation, design documentation and independent
security, UI and documentation reviews passed. This was a targeted checkpoint. Full integration,
complete child setup and hosted qualification remain pending.

| Case | Expected outcome | Status |
| --- | --- | --- |
| Wrong or missing bootstrap key | Handoff holds. Attach the exact app-provided public PEM to the same bootstrap account and rerun **Verify handoff** on the same operation | Pending |
| Missing native Administrators membership | Handoff holds. Restore the exact approved child group assignment to the same bootstrap user, then re-verify | Pending |
| Missing effective Identity Domain Administrator role | Handoff holds. Restore the exact approved child role, then verify the user's effective `appRoles` entry. An empty Grants filter alone is inconclusive | Pending |
| Corrected handoff and conditional cleanup consent | Fresh readback advances the exact operation to review. An unrelated operation or child stays held. The review records consent for the exact accounts. The recovery-pilot hold prevents deletion and a retry cannot duplicate creation | Pending |
| Known or global name collision | Known collisions reject before admission. A confirmed no-child duplicate permits an explicit new operation after the name changes and preserves the original audit. For a new intent, qualify retirement of its exact unused bootstrap secret. Ambiguous outcomes retain custody and require reconciliation. Qualify the exact live OCI response and work-request evidence | Pending |
| Dashed tenancy name | Source accepts lowercase names with internal dashes up to 50 characters. Qualify actual OCI creation and readback with an approved dashed name | Pending |


OCI creation follow-up: [conditional writes and pending registry source evidence](../reference/tenancy-onboarding.md#conditional-writes-and-pending-registry-source-follow-up).
The inactive policy and credential-disabled user canaries were deleted after conditional-write
qualification. This does not mark the child creation, active recovery access, first-child cleanup or
hosted tests complete. USD was operator-confirmed for this parent only; actual budget amount remains
an administrator-authored baseline setting. The existing activation mailbox was explicitly approved for pilot Oracle account contacts.
Keep the frozen Oracle route separate from captured Forge mail; OCI does not accept the captured
`.test` address. Verify notification suppression and correct routing in the actual child pilot.


### Finalization request reduction

The local candidate verifies the full pinned baseline once per uninterrupted confirmed cleanup run,
coalesces identical verification reads and refreshes only access-critical evidence on expiry. No shared
quota tracking is implemented. See the [verification contract](../reference/tenancy-onboarding.md#bounded-finalization-verification).

Qualification on 1 December 2026 passed 235 focused unit cases and 20 disposable PostgreSQL cases.
The complete-source backend unit coverage gate passed at 95.024%. A real-read rehearsal of all four
cleanup steps completed with 148 modeled SDK requests, including 69 identity-domain requests. Of
these, 132 were actual read requests and 16 were simulated effects or their readbacks. No cloud write
was sent, and all local database changes were rolled back. These counts qualify the rehearsal, not
actual cloud deletion acceptance. The complete integration suite then passed 549 cases with no failures,
errors or skips, including database, native-worker, browser and installer coverage.

The qualified update was installed on the OCI laptop instance with unchanged configuration, business
rows, frontend assets and saved review instance. The real native cleanup run made 66 SDK requests in
18.665 seconds: 64 GETs and two DELETEs, including 29 identity-domain requests. It verified the full
baseline once, required no access refresh and performed no recovery-password write. The temporary
API key deletion returned 204 and was independently verified. User deletion returned HTTP 400; the
original failed attempt remains held without a receipt or automatic resend. A narrowly timed domain
audit lookup confirmed the rejection was an existing Administrators-group reference. The exact user
remains present; the activation administrator and bootstrap-secret deletion schedule are untouched.

Completion and the actual full-flow request total remain pending. A separately reviewed recovery must
retain the rejected attempt, correlate its provider audit event and revalidate exact account targets.
Oracle documents `forceDelete` for removing a user and its references, but that operation has not been
introduced or executed in this checkpoint. The real-read rehearsal total must not be presented as a
completed live cleanup measurement.


The subsequent approved force-delete checkpoint passed 5,091 backend unit tests at 95.0307%
complete-source coverage and all 549 integration cases. Production preflight now checks exact
references and complete credential inventories immediately before conditional temporary-user
deletion. A disposable PostgreSQL operator-recovery rehearsal covered one audited successor,
remaining cleanup, repeated completion reads and rejection of another successor. Native SDK tests
qualified request serialization and single-send redirect/header failure behavior without network.

Actual read-only checks passed for both temporary accounts. The protected rejection was correlated
to the exact user, permanent signer, domain, child and original dispatch interval. The rejected
attempt was preserved, and one approved successor was dispatched with `forceDelete=true` and a
fresh user `If-Match`. The live run made 89 requests in 24.204 seconds, including 43 identity-domain
requests, one baseline pass and one DELETE. OCI returned HTTP 400 during UsersGroup-entry cleanup
with an invalid If-Match diagnostic. No accepted deletion receipt was published and no request was
replayed. Both temporary users remain present with the reviewed references. The original recovery
password, prior audit hashes, future signing obligation and saved review instance are preserved.

Actual forced deletion, final activation and a completed live request total remain pending.
Dropping the compare header has not been authorized or implemented. It must not be treated as an
automatic fallback for a rejected conditional operation. No ordinary Forge email was enabled.


### Completed first-child finalization — 1 December 2026

The child-creation operation reached **Succeeded**, with its Forge registry and owner association both
**Active**. All four retirement receipts are verified. Independent reads confirmed both exact
temporary accounts absent, the original bootstrap secret in `PENDING_DELETION`, permanent signer
and administrator access intact, the original recovery password still in Vault `CURRENT`, and the
future signing-rotation obligation unchanged. All 165 audit records preceding the final read-only
resume retain their original hashes, including rejected attempts and their approved successors.
The API-role operation projection shows completion with zero attention items. The saved 8443 review
instance and ordinary application-email settings were unchanged.

The operator explicitly approved omitting `If-Match` for only these two temporary-user force
deletions after exact reference checks. The private, single-run transport exception rejected all
other mutations except scheduling deletion of the original bootstrap secret. It exited afterward;
the installed path at that checkpoint still sent `If-Match`. This exception is not authorization for other
children or hosted environments. General conditional cascading deletion remains a provider
qualification follow-up before claiming a fresh uninterrupted creation flow is complete.

The mutation run used 172 requests in 59.612 seconds, including 84 identity-domain requests,
one full baseline pass, one access-only refresh, two user DELETEs and one secret-scheduling POST.
OCI acknowledged the schedule but returned its timestamp truncated to milliseconds, causing the
initial exact-microsecond comparison to hold. The fix accepts only the original requested instant
or its exact millisecond truncation, while retaining secret ownership, original version and
`PENDING_DELETION` checks. New plans freeze whole seconds; the existing request and receipt were
not edited or rescheduled. The final reconciliation used 139 GETs, including 68 identity-domain requests, in 50.517 seconds
and zero OCI writes. These recovery-phase measurements exclude diagnostic/independent-verification reads and
earlier rejected attempts; they are not a clean first-pass creation benchmark. No shared quota
tracking or fixed per-operation waiting was introduced.

The timestamp correction passed 5,097 complete-source backend unit tests at 95.0309% coverage,
238 affected tests and 20 disposable PostgreSQL finalization/receipt tests. Thirteen offline
exception-scope tests and a disposable generation-three successor rehearsal also passed. The
preceding force-delete/reference implementation passed all 549 full integration cases, including
Playwright and installer checks. The subsequent timestamp-only correction used targeted
integration qualification; the whole integration suite was not repeated for that correction.
Independent security, design and documentation reviews recorded no remaining blocking finding
for this approved child cleanup. Hosted tests, abnormal activation/handoff cases and a fresh
uninterrupted creation remain pending.


### General retirement and owner-profile follow-up — 1 December 2026

The normal adapter now uses the qualified `forceDelete=true` request without `If-Match` for only
the two handoff-bound temporary users. It retains fresh exact-user/reference/credential checks,
latest consent, protected permanent identities, single-send transport, separate acknowledgement
and absence receipts, and durable no-resend holds. Other conditional writes retain their guards.
This supersedes the earlier note that only the private one-run exception omitted the header;
the failed attempts and approved completion history are not edited or replayed.

New owner requests use their original email login and all eight capabilities, and permit Oracle's
create-time Welcome notification. Existing accepted requests retain their frozen legacy profile.
Live delivery to the approved non-production contact, distinct from the login, remains **Pending**.
Do not advance the laptop exact-child setup binding or enable another non-production owner setup
until the isolated recipient-routing test is approved and passes. The existing child owner has not
been renamed, granted additional capabilities or sent an invitation by this source update.

The next real tenancy creation, import and deletion remain operator-driven. A fresh uninterrupted
creation benchmark and hosted-environment recipient qualification remain **Pending**. No existing
recovery password or secret-deletion schedule changes are part of this update.


This follow-up passed 5,133 complete-source backend unit tests at 95.0652% line coverage,
705 frontend unit tests at 96.28%, and all 554 disposable PostgreSQL, Playwright and installer
integration cases with no failures or skips. Positive owner readback covers a permitted secondary
email and exact primary contact. Legacy and email-profile recipe replay each issue one create.
The complete integration run preceded the final primary-versus-secondary readback refinement;
that refinement passed the final complete backend unit gate and focused recipe/readback tests.
Schema export, inline documentation, Ruff, design/contract predicates, publication and secret
checks passed. Independent security, design and documentation reviews recorded no outstanding
source blocker under the unchanged completed-child setup gate; welcome delivery remains pending.

The matched backend update was installed only on 8445 with private rollback backup and exact
business-row/configuration preservation checks. The frontend asset digest is unchanged. No OCI
mutation or job enqueue occurred; the completed child, original audit history, recovery password,
secret-deletion schedule and exact future signing job were preserved. The saved 8443 listener and
source snapshot were not modified. No new child operation was submitted.


### Development welcome delivery and cleanup — 2 December 2026

The operator approved one isolated child-domain user with a synthetic `.test` email login and the
approved redirected Oracle contact. The production owner writer sent one create with Welcome
suppression off. OCI returned HTTP 201. Independent reads verified the exact primary contact,
all eight capabilities, no native or SCIM group membership, no direct role grants and no API keys.
The operator confirmed receiving the Oracle welcome email at the approved pilot mailbox.

Only after that confirmation, the exact retained SCIM/native identity pair was rechecked in the
same child/domain, including current group/grant/key absence and protected permanent accounts.
One conditional, non-cascading user DELETE returned HTTP 204. Complete singleton inventories by
both immutable SCIM ID and exact username returned zero results. No existing owner, automation,
recovery account, password, baseline, deletion schedule or Forge audit history was changed.
The saved 8443 instance was untouched. Private qualification receipts remain outside source.

This qualifies receipt at the approved development contact for a distinct synthetic owner login.
It does not prove the absence of an attempted notification to another address or qualify staging
with real source identities. Hosted and exclusive-recipient routing evidence remain pending.
Ordinary Forge mail stays disabled, and production still rejects recipient overrides.

For the next operator-driven creation, retain the published OCI baseline and synthetic organization
owner, and choose the globally unique name explicitly in the existing flow. An internal dash is
accepted by Forge validation; actual OCI acceptance remains a manual test. Parent discovery checks
only the parent's inventory, not global name availability. Do not submit a second request while
an accepted creation is pending. The development setup qualifier remains pinned to the completed
first child. Before Start setup on the next child, bind it to that new operation's independently
verified child OCID and reload the matched API/worker configuration. No next child was created,
imported or deleted during this qualification.


### Second creation observation and handoff recovery — 2 December 2026

The operator submitted the next creation in a different subscribed region using an internal dash in
the requested name. The work request progressed to SUCCEEDED and the exact child became ACTIVE
in the expected parent inventory with its requested dashed name. The operator also confirmed the
Oracle activation email. These observations qualify dashed-name acceptance for this live request;
they do not establish global availability of any other name or completed child setup.

An earlier observation failure had stopped Forge after two reads, even though OCI was still
creating the child. The verified result was retained, but pending registration did not clear that
old observation hold. The general fix keeps transient reads in progress within a 60-observation,
30-second-spaced burst, avoids full parent discovery while the exact work request is pending, and
lets authenticated registration resolve the stale creation hold on first registration or replay.
It does not resend creation. Terminal failures and immutable-link mismatches still pause.

The fix passed 243 focused unit cases, 10 disposable PostgreSQL cases and the complete 5,147-test
backend unit gate at 95.062% complete-source line coverage. Ruff, inline documentation, documentation
links, publication and secret checks passed. Independent security and documentation review found
no blocking issue. This source-only checkpoint used targeted database integration; the full
PostgreSQL/Playwright/installer suite was not repeated. Frontend assets are byte-for-byte unchanged.

After matched 8445 deployment with private backup and exact data/config preservation, the existing
registry method was replayed against the verified child. It advanced to activation/bootstrap
handoff, and a second replay made no further transition. All prior audit hashes remain unchanged.
No new creation request or OCI mutation was sent by that recovery. Setup, user provisioning,
baseline application and final retirement for this child remain pending the operator's handoff
and explicit setup/finalization actions. The saved 8443 application remained untouched.


### Handoff propagation backoff checkpoint — 2 December 2026

The second child initially failed handoff inspection before any permanent-user or baseline write.
A subsequent read-only probe verified its original exact accounts, public key, Administrators
membership, identity-domain role and requested home region. A normal UI handoff retry then passed,
leaving the operation at setup review. The original exception was not retained with enough detail
to establish its cause, and the narrow regional audit lookup returned no matching evidence at the
time queried. Propagation remains a plausible explanation, not a verified root cause.

The operator requested bounded exponential read retries before starting setup. Read-only probes and
post-acknowledgement checks now have six attempts with 1/2/4/8/16-second delays, using the pinned SDK's
actual vendored timeout classes. Foreign bindings, TLS failures and other definitive validation
errors still stop immediately. Every delayed credential probe rechecks current authority and scope;
revocation/cancellation tests stop the second probe. Accepted writes and unknown effects are never
resent. Blocked handoffs now retain closed reason/status metadata without raw provider details.

Qualification passed the complete 5,184-test backend unit gate at 95.0597% complete-source coverage,
326 focused cases and 40 disposable PostgreSQL cases. The focused set includes a subsequently added
negative diagnostic-contract case. SQL cases verify one mutation despite transient absence reads,
one baseline pass, idempotent completion and unknown-outcome no-resend holds. Independent Astra,
security and documentation review findings were addressed. Ruff, inline documentation, schema,
publication, secret and documentation-link checks passed. This checkpoint used targeted database
integration; the full PostgreSQL/Playwright/installer suite was not repeated. Frontend assets are
unchanged, and no UI copy or workflow redesign was added.

The matched 8445 update preserved business rows, audit history, settings, baseline and the original
scheduled credential obligations. It enqueued no job and made no OCI mutation. Permanent users,
Vault setup, baseline application and recovery setup for this child remain pending the operator's
Start setup confirmation. The saved 8443 application remained untouched.


### Complete creation read audit — 2 December 2026

The [read retry inventory](../reference/oci-read-retry-audit.md) now covers preflight, accepted-write
readback, inter-step checkpoints and finalization. Timing is shared in one module with equal jitter
and one retry owner per small read group; SDK retries are explicitly disabled for those calls.
Successful HTTP 200 responses with stale state are refreshed from OCI instead of replayed from the
pass-local metadata cache. Verified baseline objects are not replayed. Original operation, signer,
approval, consent and readiness deadlines are rechecked before delayed credential/provider reads.

Concurrent Vault reconciliation preserves the winning receipt and parent operation: a superseded
reader cannot downgrade success or hold a newer setup phase. Both initial bootstrap and later setup
worker entry points treat that exact supersession signal as a no-op. The original create token,
secret version/material digest and audit evidence are retained; no mutation enters a retry closure.

Validation passed 5,220 backend unit cases at 95.0611% complete-source line coverage, the complete
557-case disposable PostgreSQL/browser/installer run, and the final 40 affected PostgreSQL cases.
The final worker supersession handling was also checked by focused worker/custody tests. There were
no failed or skipped required results. Independent Astra, security and documentation reviews found
no remaining blocker after fixes. Ruff, inline documentation, documentation links, publication and
secret checks passed. Unrelated pre-existing formatting differences were preserved.

The matched update was installed on 8445 with a private backup and exact business-row, baseline,
configuration and audit preservation checks. Frontend assets are unchanged. The update itself made
no OCI mutation and enqueued no job. Read-only reconciliation then verified the original automation
secret and queued the existing, operator-approved setup operation. No replacement secret or child
was created by reconciliation. Subsequent provisioning remains the original approved worker flow;
final retirement still requires the operator's separate confirmation. The saved 8443 application
remained untouched. Live propagation cases not observed remain pending; synthetic retry tests do
not establish that every OCI service has the same visibility delay.

Live continuation verified the permanent automation key, recovery and owner users, recovery Vault
material/password installation, recovery Console network/sign-on graph and baseline policy.
The same retained API key initially returned HTTP 401, later authenticated in the requested home
region, and still returned 401 from another region in the same diagnostic interval. This supports
regional propagation as an explanation without establishing its internal OCI cause. A 31-second
read window is insufficient for that observed initial-key activation case. A longer initial-key
policy remains pending; blocking the single worker for minutes would delay other credential work,
so it must be considered separately from ordinary short resource-read retries.

Quota creation returned HTTP 401 without a retained resource receipt and remains uncertain. Later
complete, read-only quota and budget inventories authenticated successfully and contained no exact
operation marker. This observation alone is not authority to resend an uncertain mutation. The
operation was held at that checkpoint pending an explicitly approved audited recovery of that exact
quota step; temporary administrators, retained credentials and all original attempts were preserved.


### Approved quota retry and finalization review — 2 December 2026

The operator approved one audited retry of the exact uncertain quota step with the original
idempotency token and frozen payload. A private one-shot procedure was rehearsed in disposable
PostgreSQL: five cases verified success, lost response, delayed readback, stale revision and busy
queue behavior. The live procedure quiesced only the OCI laptop API/worker, backed up its database,
authenticated the original two-event attempt, checked complete quota inventory for name or marker
collisions, and verified current quota/budget read access before claiming a successor.

Quota creation and exact-ID readback succeeded. The original attempt remains uncertain in immutable
history; the separately approved successor verified with the same request token and payload. All
89 pre-recovery audit hashes were preserved. The continuation then verified the remaining baseline
resources and reached finalization review with 36 verified steps and no unresolved effects. The
temporary administrators remain present pending separate finalization confirmation. Configuration,
application source/assets, recovery password and saved review instance were unchanged by recovery.

The production client factory resolves Identity, Quotas and Budget to the requested child's home
region. The earlier comparison against a different region was an isolated read-only diagnostic;
it does not explain the quota failure. The original same-region HTTP 401 root cause remains
unproven. Passing Identity authentication before the failed write did not independently qualify
Quota authentication. Future readiness work must address that gap without automatically resending
an uncertain write or silently changing regions.

A later read-only query in the child home region returned 135 audit events for the failure window,
but zero matching CreateQuota events and no exact request-digest correlation. This does not prove
that the request was never processed and does not establish OCI's internal authentication cause.


### Bootstrap credential order qualification — 2 December 2026

The operator approved retaining bootstrap for the complete initial child setup, then independently
qualifying permanent automation access before temporary retirement. The setup runner now uses the
same approved bootstrap writer for all user/assignment, recovery Console and baseline effects.
Verified role/key and custody receipts remain prerequisites. Permanent authentication moves to
consent-gated finalization; the original probe revision, selection/approval and consent are pinned
under the management-registration lock. Permanent quota and budget readback must pass before any
temporary-account deletion.

Phase guards prevent a delayed setup delivery from adopting a later revision to read or write with
bootstrap after finalization starts. This covers initial inspection, inter-step checkpoints and
post-acknowledgement readback. Accepted receipts remain retained on cancellation or phase changes;
the mutation is not resent. Synthetic regressions also verify the exact bootstrap writer at every
setup boundary, no early permanent probe, home-region client inheritance, zero retirement after a
failed quota/budget read, and registration rejection after source or consent changes.

Validation passed 5,245 complete-source backend unit cases at 95.0656% line coverage, 561 complete
disposable PostgreSQL/browser/installer cases and 44 focused PostgreSQL cases. There were no failed
or skipped required results. Astra, security and inline-documentation reviews found no remaining
blocker after the phase-race fixes. Ruff, inline comments, documentation links, publication and
secret checks passed. Application contracts, configuration fields, UI assets and Terraform did not
change.

The matched 8445 update preserved all business rows, original attempt/audit history, baseline,
configuration, existing credentials and scheduled obligations. It enqueued no work and made no
OCI mutations. The existing child remains at finalization review with 36 verified steps, no
unresolved effects and the normal Finalize setup action. No prior setup was replayed and no temporary
administrator was deleted. The saved 8443 instance was untouched.

A fresh live creation using this credential order remains pending the operator's next manual test.
The existing child completed setup under the previous order; its preserved records are evidence of
compatibility, not a retroactive live qualification of the new order.

### Second-child finalization and owner restoration — 2 December 2026

Finalization correctly stopped before retirement when the intended owner was missing. Read-only
child audit and complete scoped inventory corroborated the operator's confirmed manual deletion.
The operator approved restoration of the frozen intended owner. A private, single-send procedure
created a new native/SCIM identity with the original email username and restored only its original
administrator membership and identity-domain role. Three authenticated successor receipts replaced
the current owner projections; every original audit record remained intact. Five disposable
PostgreSQL rehearsal cases covered successful settlement, lost response, failed readback, stale
revision and concurrent work. This was an owned manual recovery, not an implemented UI repair flow.

Live finalization exposed a timing problem: complete provider verification took 31.88 seconds while
the access proof expired after 30 seconds. Baseline observation now has its own bounded deadline;
access verification retains its original 30-second deadline and true observation time. Lightweight
read guards retain live authority, original revision/consent/child and exact usable, unexpired key.
Full source/registry checks remain at readiness publication and destructive gates. Pre-claim access
refresh begins at 20 seconds to leave headroom without extending the hard write deadline.

Both temporary administrators and their bootstrap API key were removed and independently verified
absent. OCI acknowledged the bootstrap secret's exact deletion schedule, but immediate readback
held. Later readback verified `PENDING_DELETION`, the original version and exact frozen time. The
saved acknowledgement was reconciled through reads without resending the scheduling request.
The transient readback cause is unproven. In particular, an owned same-version secret reporting
`UPDATING` with the exact timestamp was a hard mismatch at that checkpoint. The subsequent
[Vault readback correction](#vault-retirement-readback-correction--2-december-2026) addresses that
classification; it does not establish the historical hold's cause.

The operation succeeded, registry and owner association became active, and all 120 pre-restoration
audit hashes were preserved. Independent checks authenticated completion, the permanent signer,
ten baseline resource receipts, original recovery-password version and future signing rotation job.
The secret is scheduled for deletion 16 December 2026. Ordinary Forge email stayed disabled; saved
8443, recovery password, configuration and unrelated business data were preserved.

Targeted validation passed 188 finalization/retirement unit cases, six disposable PostgreSQL cases,
Ruff and inline-documentation checks. Independent security and documentation reviews found no
blocking issue. This is targeted qualification, not a new full-suite milestone. The next fresh
operator-driven creation must qualify the complete happy path with these fixes; grouped guided
recovery UX and the Vault intermediate-state case remain pending. No UI change was made here.

### Vault retirement readback correction — 2 December 2026

Source qualification reproduced seven failing cases before repair: the documented
`SCHEDULING_DELETION` lifecycle and exact-timestamp `UPDATING` observations incorrectly stopped
instead of retrying metadata reads. The fix classifies only exact-owned, same-version transitional
responses with absent or exact accepted timestamps as pending. Verification still requires
`PENDING_DELETION`; identity, ownership, version and timestamp mismatches remain hard failures.

Synthetic SDK responses exercise absent, exact and millisecond-truncated times, bounded retry
exhaustion and wrong-target failures. Disposable PostgreSQL cases run the real Vault adapter through
the existing cleanup journal. They verify one scheduling request, automatic readback completion,
and recovery after exhausted reads with the original attempt and receipt. Duplicate delivery makes
no further scheduling request. No new queue, shared quota tracker, UI or infrastructure was added.

The earlier live hold's intermediate state was not captured, so its precise cause remains unproven.
These synthetic tests do not replace a fresh operator-driven child creation. The subsequent live
qualification below covers scheduling propagation; the next uninterrupted end-to-end creation
remains operator-driven and pending.

Validation passed all 5,275 backend unit cases with 95.0787% complete-source line coverage, eight
disposable PostgreSQL cases, Ruff, inline documentation, documentation links and publication
checks. Independent security/documentation reviews found no blockers. The matched 8445 update
preserved all business rows, configuration, baseline, audit history, existing credentials and
scheduled obligations. It made no live OCI mutation and enqueued no job; 8443 was untouched.
This is backend unit and targeted database qualification, not a new full integration milestone.

The operator then approved one disposable secret in the existing development Vault. The installed
Forge adapter used the existing scoped application profile, a fresh binding/request token and random
test data retained only in memory. A private single-send fence allowed one create and one conditional
deletion-scheduling call for that exact newly verified secret; all other writes were rejected.
No database or tenancy clients were used.

Live OCI returned five `SCHEDULING_DELETION` observations with the exact frozen deletion timestamp
and original version. The shared helper retried automatically and reached `PENDING_DELETION`
within 21.65 seconds. A separate fresh read confirmed the same schedule and version. Exactly one
create and one scheduling request were sent. The disposable secret remains scheduled for deletion
on 16 December 2026. Saved 8443, configuration and qualified source/assets were unchanged; existing
credentials were outside the permitted mutation targets. No tenancy was created or modified.

This qualifies the live `SCHEDULING_DELETION` response shape that the previous implementation
would have rejected.
`UPDATING` remains covered by synthetic tests rather than an observed live transition. The prior
hold's precise response remains unproven, and a fresh uninterrupted creation is still the next
manual acceptance test.

### Duplicate-name fallback checkpoint — 2 December 2026

Targeted validation passed 5,300 backend unit cases at 95.0881% complete-source line coverage,
711 frontend unit cases at 96.19%, 12 disposable PostgreSQL cases including the restricted worker
role, and nine Playwright cases including one real HTTPS case backed by PostgreSQL. Responsive
review passed at 1280, 390 and 320 pixels. This was a targeted checkpoint. A full milestone
integration run remains separate.

The matched 8445 installation preserved business rows, settings and the published baseline. The
saved 8443 instance was unchanged. In a separate, user-approved local maintenance step, the exact
original operation was cancelled after the user confirmed that no child was created. The cancellation
released its person reservation and retained the original unknown step and audit history. The local
procedure settled the operation. The installation and cancellation made no OCI calls or secret
changes.

Exact live OCI Organizations duplicate response semantics and automatic fallback qualification
remain Pending. See [the onboarding reference](../reference/tenancy-onboarding.md#import-target-continuity-and-name-conflict-coverage-2-november-2026)
for the confirmed duplicate and ambiguous-outcome paths.

The follow-up adds a credential-derived suffix for new bootstrap names and consent in new creation
intents to retire the exact verified unused bootstrap secret after a proven duplicate. For live
qualification, verify the exact frozen deletion schedule eight days ahead, one conditional request,
acknowledgement, bounded metadata reads, and `PENDING_DELETION` for the original version. Test a
non-propagating bootstrap readback failure for a custody hold without requeue. Ambiguous attempts
and legacy intents retain their bootstrap secret pending separate exact settlement. Live
qualification of this automatic path remains Pending.

The operator separately approved retirement of one exact owned historical bootstrap secret. The
eight-day deletion schedule was submitted and independently verified as `PENDING_DELETION`.
A separate blocked retry was proven to have stopped before child submission and was cancelled
locally. The cancellation released the person reservation and retained the original unknown
bootstrap step and audit history. Neither procedure submitted an OCI child creation request.

The scoped follow-up adds distinct accepted and unconfirmed receipts and a same-form correction
action on the authenticated duplicate operation. Its targeted checks passed 5,350 backend unit
cases at 95.0705% complete-source line coverage across 271 application files and 714 frontend unit
cases at 96.23%. Twelve bootstrap PostgreSQL cases, 12 rejection and correction PostgreSQL cases
including restricted-role coverage, and nine Playwright cases passed. The final browser run took
37 seconds and used both real HTTPS with PostgreSQL and route fixtures. The build, Ruff, inline
documentation across 590 Python files, documentation validation across 181 documents and 2,933
links, publication checks, and the credential scan of 1,269 Git candidates passed. Security and
independent Astra reviews closed their final findings.

The independent responsive review passed for the operation and modal at 1280, 390 and 320 pixels.
The matched API, worker and frontend snapshot was installed on 8445 and verified to preserve business
rows, settings, the published baseline, original audit history and the saved 8443 instance. The
installation made no OCI calls and enqueued no jobs. This is targeted validation within the existing
milestone. Exact live OCI duplicate wording and automatic bootstrap retirement remain Pending for
the next approved operator-driven test.

The candidate-only signup preflight is implemented for laptop OCI composition. It runs outside
the admission transaction before any new operation is queued and uses a fixed endpoint and Origin.
The request contains only the candidate name. The adapter reports advisory availability, duplicate
or unavailable. A read-only live check through the actual adapter matched two duplicate results
and one available result. The longest lookup took 228 milliseconds. The check made no child
creation request. The complete-source gate passed 5,375 backend unit cases with no skips and
95.0669% line coverage across 272 application files. All 716 frontend unit cases passed at
96.23% coverage. The final focused backend rerun passed 93 cases. All 14 targeted disposable
PostgreSQL cases and nine browser cases passed. Fresh responsive review passed for nine captures
at 1280, 390 and 320 pixels. Frontend build, Ruff, contract validation, documentation, publication
and credential checks passed.

The user approved the original Forge **Operation accepted** receipt with the exact operation link
and existing text that tenancy and access changes remain pending worker verification. Its
server-generated hint controls display. Admission and dispatch still enforce their existing
authority checks. Browser evidence covers continued fallback tracking after the immediate queued
receipt. An unavailable preflight blocks new admission.

Independent security and Astra reviewers flagged the fixed Origin as evidence of a caller
restriction on the signup endpoint. The repository owner explicitly approved retaining the
unsupported adapter in the creation release despite the independent finding. That decision accepts
the risk that the endpoint can change or become unavailable. Hosted use remains unqualified.
The exact live create-time duplicate response and its automatic cleanup remain Pending.

The matched API, worker and frontend snapshot was installed on 8445 and verified to preserve
business rows, settings, the published baseline and audit history. The saved 8443 instance was
unchanged. Installation made no OCI mutations and enqueued no jobs. This is a targeted checkpoint.
The user owns the next live creation test.

The operator confirmed no child was created for a later held request. A local closure released
its person reservation and preserved its original unknown step and audit history. The separately
approved retirement sent one request to schedule deletion of the exact unused bootstrap secret.
Readback verified the original secret reference and version in `PENDING_DELETION` with the frozen
schedule at 01:16:44 UTC on 11 December 2026. No other secret or tenancy writes occurred.

### Per-operation setup and Vault custody follow-up

While setting up a later child, the parent Vault returned HTTP 429 during recovery-secret readback.
An exact read verified the existing secret, and the same operation resumed using it. The workflow
did not create a second secret. Its finalization later held at bootstrap-user retirement with
`NOT_SENT`, before a deletion request was sent.

The installed follow-up removes the historical private setup operation and child allowlist. Each child
uses its own authenticated creation receipt and exact operation binding. A historical
`oci_qualification` hold requires a fresh handoff read. Finalization and readiness remain scoped to
the exact operation and allow multiple pending children in the same workspace to qualify separately.

The measured single-page reconciliation path made six requests, with three metadata reads, one
name inventory, one version inventory and one bundle read. The installed source reduces reconciliation to
five requests and exact-version material reads from three to two. It retains the ownership and
lifecycle metadata check after version inventory, before the digest-checked bundle. Custody
readback uses eight attempts with at most 127 seconds of equal-jitter waits plus request latency.
Other read groups keep their default. Write-retry, journal and shared-quota behavior are unchanged.

### Recovery group ownership qualification

The operator selected zero owners for the recovery group. On the existing child, an approved
conditional maintenance patch removed the exact temporary bootstrap owner. A fresh read verified
zero owners and the original recovery membership. The maintenance audit retains the verification.
The original bootstrap-user `NOT_SENT` evidence was preserved when an exact guarded retry was
later authorized.

An explicitly approved disposable-group test found that OCI assigned the creator even when the
creation payload supplied `owners: []`. The exact test group was deleted and verified absent. A
second approved test used the production-shaped `If-Match` PATCH to replace owners with `[]` using
the current SCIM version. A fresh read verified zero owners and unchanged empty membership. The
second test group was also deleted and verified absent. These tests made no tenancy creation request.

The new recipe freezes `ownerless=true` in the original group plan and requires an independently
receipted `group_ownership` step before perimeter creation. Every later Console plan follows that
authenticated recipe. Historical receipts omit the flag and keep their hashes. Installed migration
0047 extends only the permitted operation step-key constraint for this step. A fresh user-initiated
creation test remains Pending. See the
[ownerless group reference](../reference/tenancy-onboarding.md#ownerless-recovery-group).

### Repaired child finalization and matched 8445 installation

The repaired operation succeeded at 02:41:18 UTC on 3 December 2026. The registered child is
Active with 42 verified steps. Independent checks authenticated all four retirement events against
the step hashes and verified the Operations detail, absence of both temporary users and the
bootstrap secret deletion schedule. The path included a manual readback after Vault throttling,
the scoped group-owner repair, and an exact retry after the bootstrap-user `NOT_SENT` outcome.

The final readiness fix uses effect knowledge to decide whether bootstrap-user removal may have
started. `NOT_SENT` leaves the ordinary verified-key absence check in scope. Disposable PostgreSQL
rehearsal exercised the full cleanup through the original refusal, repair and fresh attempt to
completion. It preserved the refusal event hash and issued no duplicate key deletion.

Targeted validation passed 5,401 backend unit cases with no skips and 95.0619% line coverage
across 272 application files, 716 frontend unit cases at 96.23%, 58 disposable PostgreSQL cases,
and nine browser cases. Frontend build, Ruff, inline documentation, documentation links,
publication, and credential checks passed. Independent Astra and security reviews found no
remaining blocker for this checkpoint.

The matched 8445 release installed migration 0047 and the API, worker and frontend snapshot.
The final runtime verification completed at 02:43:14 UTC on 3 December 2026. Both installation
steps preserved business rows, configuration, the published baseline, audit history and 8443,
and made no OCI writes or job enqueues. The old per-test configuration fields are absent. This
is a targeted recovery and installation checkpoint. A fresh user-initiated uninterrupted creation
and hosted qualification remain Pending.

### Clean laptop creation qualification — 2 December 2026 ET

The user initiated creation on 8445 and completed the normal activation, handoff, setup and
finalization approvals. The child reached **Active** in the Phoenix home region. The operation
succeeded with 43 verified steps, including the required baseline, replacement access and all four
retirement steps. The static recovery group retained its sole recovery member and had zero owners.
Readback verified both temporary users absent and the original bootstrap secret scheduled for
deletion.

The audit retained one Organizations create dispatch, three credential-custody dispatches and 35
setup and retirement dispatches, each of the latter with its own acknowledgement and verification.
No mutation step had more than one attempt. The only step with multiple attempts was the expected
read-only creation observation, with 11 pending polls and one verifying read. Each of the two
temporary-user deletions had one attempt. The run completed with no holds, manual recovery or
repairs. Verification was read-only.

This qualifies an uninterrupted user-initiated laptop creation. Exact live Organizations duplicate
responses, rejection-triggered automatic cleanup and hosted qualification remain Pending.

### Isolated child credential and perimeter qualification — 3 December 2026 ET

Two approved canaries ran in a registered development child using its existing automation
signer. The egress guard permitted writes only to the canary resources and did not change the
existing recovery user or policy. Neither local app instance was restarted.

| Capability | Actual OCI evidence | Remaining qualification |
| --- | --- | --- |
| Password rotation | There were no direct domain grants or native group memberships on the temporary user. Installed a generated password, staged a different version in the dedicated secret, verified that the original remained `CURRENT`, and conditionally updated the temporary user. Verified the user version and password-state advancement before conditionally promoting the staged version. Independently verified the exact `CURRENT` bytes against the in-memory commitment. Deleted the temporary user and confirmed it was absent. The dedicated secret is pending scheduled deletion. | Forge disclosure, captured notices, original four-hour deadline and native worker orchestration were outside this canary. The test did not attempt a Console login. |
| Recovery network repair | On a new unassigned perimeter, the pinned SDK accepted an upper-case SCIM `REPLACE` of `ipAddresses`. Verified exact changed ranges and unchanged description, external ID and tags. Replayed the old ETag with a different requested range and received HTTP 412. Verified the previous successful ranges and current version again, then deleted the perimeter and confirmed it was absent. The successful canary used six GETs plus one create, one accepted PATCH, one rejected PATCH and one delete. The first disposable perimeter was also deleted after the SDK rejected the lower-case enum locally. | Forge now has a live adapter. An 8445 read-only probe verified the registered child's unchanged graph and compare token. The [operator test with confirmed network drift](../reference/recovery-network-repair.md#live-oci-behavior) and live enforcement after repair remain pending. |
| Signing-key rotation | At this historical canary checkpoint, laptop qualification was limited to one configured scheduled operation UUID. Accepted upload, retirement and Vault-staging visibility have bounded read-only settlement on a complete first page. | Authenticated live admission, phase-by-phase call counts and independent post-retirement verification remain pending. |


## Automatic signing rotation propagation — 3 December 2026

Status: **Passed for the fresh user-started 8445 rotation recorded below.** It completed without
a hold or manual resume. Earlier manual recovery remains separate evidence. See the
[retry audit](../reference/oci-read-retry-audit.md#queued-propagation-recovery--3-december-2026).

With a separately approved eligible disposable child on 8445, request its original scheduled
rotation and retain sanitized normal/retry request counts. Verify completion through delayed Vault
version visibility and first candidate-domain authentication without manual resume, exactly one
version stage, public-key upload and exact old-key retirement, and no unrelated writes. Check
exhaustion and authority revocation hold for review, restart and early duplicate deliveries preserve
receipts/ETA, and later denied reads do not become propagation waits. Do not induce drift or rotate
keys solely to test in the saved 8443 instance. Vault CURRENT promotion was outside the initial propagation update and is now covered by the follow-up below.


## Confirmed signing-key CURRENT publication — 3 December 2026

Status: **Passed for recovery and the fresh uninterrupted rotation recorded below.**
Independent read-only verification confirmed CURRENT and the selected signer both use version 3,
the signer has native/domain administrator and root configuration access, and the old public key
is absent. The original operation required two explicit resumes; this is recovery evidence.
Test the propagation and CURRENT fixes together on an
eligible disposable child through its existing Rotate key action. Follow the
[ordering and call inventory](../reference/oci-read-retry-audit.md#confirmed-signing-key-current-publication--3-december-2026).
Verify CURRENT becomes the exact confirmed candidate version, its Console label leaves Pending,
Forge's selected version agrees, and the old public key is absent only after pointer confirmation.
Retain sanitized source/operation receipts and normal/retry call counts. Expect one stage, upload,
CURRENT update and retirement. Confirm native replay/restart never resends a pointer update, wrong
CURRENT bindings hold, and expiry/revocation/TLS failures stop. Existing completed operations must
remain completed; this change does not retrospectively repair their labels. Preserve 8443.


## Staging exception recovery and original-operation resume — 3 December 2026

Status: **Passed for same-operation recovery.** The original staged version 3 was reused; the
completed secret inventory contains three versions with no duplicate stage. Independent verification
confirmed the replacement signer, CURRENT 3, old-key absence and a successor schedule. There was one
rotation request and two explicit resumes. The triggering OCI response remains unproven. The [corrected recovery boundary](../reference/oci-read-retry-audit.md#staging-exception-recovery-and-held-resume--3-december-2026)
adds narrow delayed reconciliation for accepted-write/read failures and restores the same held
rotation's read eligibility. Qualification installed the matched runtime and resumed the retained
operation through its existing action. The retained stage was reused and independent completion
checks passed, as recorded above. 8443 was preserved.


## Candidate proof endpoint propagation — 3 December 2026

Status: **Passed for the final resumed segment and the fresh uninterrupted rotation below.** The same operation completed automatically after
the second explicit resume. Independent read-only verification confirmed fresh candidate capability,
CURRENT 3 and exact old-key absence. That recovery evidence alone did not establish a fresh
uninterrupted rotation; the later run below now does.
Its first authorized resume recovered
and uploaded the original stage, then held during candidate verification. Read-only exact-candidate
inspection authenticated earlier endpoints but observed a later group-read 401. The
[candidate-proof follow-up](../reference/oci-read-retry-audit.md#candidate-proof-across-independently-accepting-endpoints--3-december-2026)
limits recovery to guarded uploaded-candidate proof GETs. Qualification resumed the same operation
without resetting its budget. Its final segment completed without further manual intervention,
with successful fresh capability proof, exact CURRENT promotion and old-key retirement. Inventory
and mutation denials remain fatal. 8443 was preserved.


## Initial identity propagation pause — 3 December 2026

Status: **Passed** for the fresh 8445 run recorded below. OCI and simulated application signing rotations defer
the first candidate authentication until at least one second after independent upload readback.
The sealed queue timestamp survives restart and early delivery, consumes no propagation retry
allowance, and preserves bounded exponential backoff for a longer delay. The recovered original
rotation had already passed this boundary before this change; it cannot qualify the new pause.
A fresh user-initiated 8445 rotation must complete from submission through CURRENT promotion and
old-key retirement without a hold or resume. Preserve 8443. See the
[implementation and scope](../reference/oci-read-retry-audit.md#initial-identity-propagation-pause--3-december-2026).


## Fresh uninterrupted signing rotation — 3 December 2026

Status: **Passed** on 8445, 12:24:54–12:31:19 p.m. ET (approximately 6 minutes 24 seconds).
The user submitted one rotation request. Immutable audit outcomes contain no attention or cancelled
state, and request evidence contains zero resumes. The original queued operation completed with
`SIGNING_KEY_ROTATED`, generation 4 usable and its successor scheduled.

Independent GET-only verification confirmed that the original secret has exactly versions 1–4,
version 4 is the operation-named confirmed candidate with LATEST/CURRENT and no PENDING stage, and
Forge selects that same version. The candidate independently authenticated native/domain
administrator and root configuration access. Exact public-key inventory contained only its active
key; the previous key was absent. No diagnostic mutation was sent. The saved 8443 listener retained
its original PID throughout. No runtime update or manual intervention occurred during the run.

Six automatic propagation continuations were recorded: two in staging, three in candidate
verification, and one after CURRENT dispatch. The verification-phase signal is emitted only for
HTTP 401 from the guarded candidate proof reads. The first failed proof was about two seconds after
upload readback; the first complete successful proof was about four minutes six seconds after that
readback. This establishes later acceptance, but neither identifies the exact rejecting endpoint
nor proves negative-authentication caching. Current diagnostics intentionally retain neither that
endpoint nor its OCI request ID, so the precise remote cause remains unverified. The second staging
wait's exact remote condition likewise is not retained. The initial minimum complements backoff;
one second alone did not establish readiness in this run.

This qualifies one fresh laptop rotation and its CURRENT/retirement flow. Synthetic exhaustion,
cancellation and redelivery tests remain distinct from this live case. Broader identity flows and
hosted environments remain outside this qualification.


## Ten-second initial rotation pause — 3 December 2026

Status: **Failed** for the zero-candidate-retry and uninterrupted-completion goals; **Passed**
for eventual CURRENT promotion and retirement after one user resume. The user requested ten seconds between independent public-key
upload readback and first candidate authentication, replacing the original one-second minimum.
The existing exponential backoff and retry budget remain unchanged. Start a new rotation only when
the user requests it; monitor holds/resumes, candidate-verification 401 continuations, CURRENT
promotion, old-key absence and elapsed time. The preceding successful run used one second and
remains separate evidence. Keep 8443 untouched.

For this experiment, success on the timing question means zero candidate-verification 401
continuations, alongside normal end-to-end completion. Compare against the preceding one-second
run's three candidate continuations and approximately 6 minutes 24 seconds. Report Vault staging
and CURRENT waits separately. The user plans a thirty-second initial-delay test if candidate
continuations remain; keep ten seconds installed until that subsequent request.


## Thirty-second initial rotation pause — 3 December 2026

Status: **Failed** for zero candidate retries and uninterrupted completion; **Passed** for
eventual CURRENT/retirement after one resume. The user requested a thirty-second
first-authentication minimum after the ten-second rotation. That operation has now completed after
one user resume, with CURRENT/retirement verified. Preserve its receipts. Continue to report
candidate-verification 401 continuations separately from staging/CURRENT waits and compare total
elapsed time. Retain the same child-specific verified home region, retry limit, authority and
exact-target checks. Do not start the next rotation automatically. Keep 8443 untouched.


## Ten-second live result and manual recovery — 3 December 2026

The run began at 12:40:01 p.m. ET, incurred four candidate-proof 401 continuations plus two staging
continuations, and held during activation after approximately 6 minutes 34 seconds. The shared
six-wait budget was exhausted before the CURRENT acknowledgement could schedule its mandatory
readback wait. Do not interpret this hold as proof that the accepted CURRENT write failed.

One user resume completed the same operation at 12:47:45 p.m. ET (7 minutes 44 seconds total,
including manual recovery). Independent GET-only verification confirmed selected/CURRENT 5,
candidate native/domain administrator and root configuration access, old-key absence, one active
key and a successor schedule. Compared with the one-second baseline, candidate continuations
increased from three to four; the ten-second pause did not avoid them in this sample.

The browser showed a stale attention view without Resume after completion; a page reload showed
generation 5 and the next schedule. The source-level status/polling race is documented in the
[retry audit](../reference/oci-read-retry-audit.md#ten-second-live-result-and-resumed-page-diagnosis).
No UI/status fix is included in the thirty-second preparation. Saved 8443 is unchanged.


## Sixty-second initial rotation pause — 3 December 2026

Status: **Failed** for zero candidate retries and uninterrupted completion; **Passed** for
CURRENT/retirement after one resume. The user requested sixty seconds
while the thirty-second run was active. That operation is now complete after one user resume;
independent checks confirmed CURRENT/selected version 6 and old-key absence. Continue measuring candidate-verification 401 continuations
and wall time separately from Vault waits; retain any manual recovery interval in the report.
The initial minimum changes, while retry limits, region selection and authority guards remain
unchanged. Start no next rotation automatically and preserve 8443.


## Thirty-second live result and resume-status repair — 3 December 2026

The thirty-second run used five candidate-verification 401 continuations and one staging wait, then
held after the accepted CURRENT update exhausted the shared six-wait limit. It held after 6:55 and
completed after one user resume in 8:39 overall, including recovery. Final GET-only checks confirmed
CURRENT/selected 6, the new signer's required access and exact old-key absence. The one- and
ten-second comparisons are recorded in the
[retry audit](../reference/oci-read-retry-audit.md#thirty-second-live-result-and-approved-resume-status-fix).

The user approved fixing the stale attention view after resume. Targeted unit, PostgreSQL and
browser regression checks exercise queued OCI resume as in progress, no duplicate action or read
grant, and automatic completion display without refresh. This UI/status correction still requires
live qualification on a later naturally occurring held resume; do not manufacture drift in 8443.


## 120-second initial rotation pause — 3 December 2026

Status: **Passed** for uninterrupted completion, CURRENT promotion and retirement; **Failed** for
zero candidate 401 retries. The user requested 120 seconds
while the sixty-second run was active. It has now completed after one user resume; independent
GET-only checks confirmed CURRENT/selected version 7 and exact old-key absence. Compare candidate-verification 401 continuations and elapsed
time with prior settings; identify manual recovery intervals and Vault waits separately. Keep the
existing budgets, proof lifetime and guards, start no next rotation automatically, and preserve
8443. The exact rejecting endpoint in earlier runs remains unknown because per-request worker
traces were not retained.


## Sixty-second live result — 3 December 2026

The run used four candidate-verification 401 continuations and two staging waits, held after 7:25
when CURRENT acknowledgement could not schedule another wait, and completed after one user resume
in 9:12 overall including manual recovery. Independent verification passed CURRENT/selected 7,
new-signer access, one active key and old-key absence. The per-request failing endpoint is unknown.
See the [four-setting comparison](../reference/oci-read-retry-audit.md#sixty-second-live-result).
No runtime change occurred during the active operation, and 8443 remained unchanged.


## 120-second live result — 3 December 2026

Status: **Passed** without a hold or resume. One user request ran from 1:47:56 to 1:56:55 p.m. ET
(8:59). Four candidate-proof 401 waits, one staging wait and one CURRENT wait consumed six slots.
Independent verification confirmed selected/CURRENT 8, required candidate access, exact old-key
absence, one active key and the successor schedule. No diagnostic mutation or manual resume was
sent. The saved 8443 listener remained unchanged. The zero-401 timing goal was not met.

A separate real-SDK offline regression confirms new signer/client/session/adapter construction
for old, candidate and candidate-retry calls, with actual prepared signatures verified. It adds no
live provider traffic and does not identify the live failing endpoint. See the
[comparison and isolation evidence summary](../reference/oci-read-retry-audit.md#120-second-live-result-and-client-isolation).


## 240-second initial rotation pause — 3 December 2026

Status: **Passed for the historical full-proof implementation.** The user requested a four-minute initial
pause after the prior 120-second run completed automatically with CURRENT/selected 8 and old-key
retirement independently verified. Measure candidate-proof 401 continuations and elapsed time,
keeping Vault waits and any manual recovery separate. Verify CURRENT matches the confirmed signer
and the exact old key is absent. The fresh-client construction and existing retry budget are
unchanged. Start no rotation automatically and preserve 8443.

The intervening user-started operation was explicitly recorded as a 120-second repeat. It
completed without a resume, with one verification 401 and one activation-proof 401, CURRENT 9
and old-key absence independently verified. The 240-second update was installed only afterward,
with no new operation started and 8443 preserved. Local value-only checks follow the user's
focused-unit/database cadence; required CI/milestone suites remain unchanged.


## Simplified signing rotation — 3 December 2026

Status: **Pending** live qualification. The preceding 240-second historical-path run completed
automatically in 562.383 seconds with two verification-phase 401 continuations, selected/CURRENT 10,
independently verified signer access, one active key and exact old-key absence. It does not qualify
the new simplified source. See the [current source model](../reference/oci-read-retry-audit.md#simplified-signing-rotation--3-december-2026).

For a future user-authorized rotation, retain phase and request counts separately from independent
diagnostics. Verify the four-GET candidate native/domain proof immediately precedes two promotion
preflight GETs and one CAS within the original proof deadline, dispatched promotion reconciles with
one CURRENT GET and no new child proof, and retirement uses the exact candidate, one old-key DELETE
and complete positive native key inventory. No full grant/root-policy audit is claimed by the
simplified candidate proof. Unknown extra keys remain untouched and hold completion, including when
discovered after the exact old-key deletion. Verify no repeated mutation, no duplicate staged
version, agreement between selected version and CURRENT, old-key absence and successor scheduling.

The original streamlined release modeled 40 GETs and four writes for the normal one-page path; extra pages, retries and
delayed phase attempts must be counted explicitly. The 240-second initial minimum is unchanged.
Do not start a live test automatically or change other identity flows. Preserve 8443.


On the first live run of the streamlined release, 8445 confirmed CURRENT 11 with zero proof 401
continuations. The run held after 299.442 seconds with both key slots still present. Child-home OCI
Audit recorded a retirement `ListApiKeys` 401 and did not surface a matching `DeleteApiKey` event.
The DELETE outcome remains unknown. The corrected source checks native inventory before dispatch,
defers only the exact retirement read on 401, and models 41 GETs and four writes on the complete
one-page path. The existing retirement checkpoint still permits read-only reconciliation only.


## Retired Vault version worker cleanup — 3 December 2026

Status: **Pending** live IAM application, worker deployment and qualification. Source follows only
an exact successful predecessor rotation receipt to its retired DEPRECATED version. The current
PREVIOUS version, CURRENT/PENDING stages and unrelated versions remain protected. Development and
hosted Terraform/IAM source checks passed; they do not authorize or establish a live apply.

For a separately authorized future qualification, confirm the worker selects the exact proven
predecessor, uses two metadata preflight GETs and one conditional version-deletion schedule with
OCI default retention, then yields. Verify two independent metadata reads establish owned CURRENT,
exact version and positive deletion time; no private bundle is read and interrupted/uncertain
scheduling never resends. Preserve an existing schedule. Confirm cleanup exhaustion or unavailable
permissions records unverified separately while retaining the successful signing/public-key
retirement result. Do not equate scheduled deletion with physical deletion after retention.

The normal eligible cleanup source model adds four GETs and one write to the core 41-GET/four-write
rotation. Keep worker evidence distinct from any operator backfill, and preserve 8443. See the
[exact cleanup contract](../reference/signing-key-rotation.md#retired-vault-version-cleanup) and
[retry inventory](../reference/oci-read-retry-audit.md#exact-retired-vault-version-cleanup--3-december-2026).


The authorized operator backfill independently verified deletion dates for deprecated versions 1–9
of the qualification signing secret, using OCI default 30-day retention. CURRENT 11 and PREVIOUS 10
were preserved. The first attempt for version 2 received a matched OCI Audit 409 IncorrectState.
A new conditional request was sent only after that rejection was established and owned secret
metadata again reported ACTIVE. No whole-secret scheduling or cross-region request was made. The
live development local app policy already grants secret-family management in its exact Vault; no
IAM change was required for this local rollout. Worker execution remains a separate qualification.


The same held rotation completed after the operator's separately authorized one-time DELETE of
the exact previous public key. OCI returned 204. Independent readback confirmed CURRENT 11 and
exactly one active child API key, the replacement. The original worker checkpoint reconciled to
success and found the eligible predecessor already scheduled for deletion. This validates
reconciliation and schedule readback, with a new automatic schedule still Pending. 8443 was untouched.

The fresh generation-12 live case on 8445 passed on 3 December 2026. The user requested one
rotation, and the worker completed in 413.019 seconds with no manual intervention or attention
outcome. Independent GET-only verification confirmed Vault CURRENT 12 and one active child API
key, the generation-12 replacement. The generation-11 public key was absent. The worker scheduled
the exact earlier retired Vault version 10 and read back the deletion date, 2 January 2027 at
15:34:50 New York time. The saved 8443 listener remained unchanged.

The 8445 generation-14 scheduled case passed on 3 December 2026. A one-time local maintenance
transaction advanced the unstarted original operation and its existing native job. The native job
started 0.455 seconds after the revised due time and completed in about 6 minutes 51 seconds.
History contains neither a manual Rotate nor a Resume request. Independent GET-only verification
confirmed CURRENT 14, one active child API key (generation 14), generation-13 public-key absence,
and deletion of deprecated Vault version 12 scheduled for 2 January 2027 at 16:00:12 New York
time. The next rotation's native job is queued for 1 January 2027 at 15:54:24 New York time.
The reference manifest covers the earlier due-time boundary, active intent revision, and original
expiry preservation. 8443 remained untouched.

## Manual automation access qualification

| Case | Expected result | Status |
| --- | --- | --- |
| Existing OCI automation user has a missing key or damaged assignments | The replacement dialog guides the operator through recreation of the whole user, both assignments and upload of the existing public key. Forge verifies the new account, adopts the new identifiers, and queues checks of both users and the child’s assigned configuration. | Pending |
| Original OCI automation user already deleted | The same dialog and verification work after the recovery operator creates the new account. OCI signing and the scheduled rotation use the new OCID, with the previous key version and due date preserved. | Pending |
| Automation account replaced during an open recovery window | The existing password job uses the original deadline and verifies the active automation replacement against its sealed onboarding-linked evidence. The waiting signing-key job proceeds after closure. | Passed for the resumed 8445 case, 9 December 2026. The original password delivery was retried after confirming it had stopped before OCI egress. The recovery window closed, and the original signing-key job then ran automatically. Independent Vault and OCI inventory reads confirmed CURRENT 4, an active generation-4 public key, and absence of generation 3 on the replacement account. |
| Wrong OCID, missing grant, or uncertain verification | No new binding or schedule is published. Correct the OCI configuration and verify again. | Pending |


## Transferred child tenancy deletion

Live qualification **Pending**. Use an approved, disposable transferred OCI child in
development. Confirm the exact tenancy and all-user purge in Tenancy Details. Verify
the acknowledged OCI work request or positive parent lifecycle change, the remaining
automation and recovery accounts, and both delayed Vault cleanup targets. Check that the
membership history and the employee records remain available. If OCI refuses deletion,
verify the child returns to Active and no user removal or Vault cleanup starts. See the
[deletion reference](../reference/tenancy-deletion.md#active-import-lifecycle-parity).

### Activation administrator as accountable owner

Pending live qualification in staging and production. For a new tenancy with the same
activation mailbox and original owner login, expect a read-only owner step. Verify the
approved activation OCID and SCIM ID, active local account, username, primary address,
Administrators membership and fulfilled Identity Domain Administrator grant. An inherited
grant must target that exact group. Redirecting another employee’s mail to the operator
does not select the operator as owner.

Setup uses three independent reads (GetUser, a membership page limited to two and a
grant page limited to 100). Reject incomplete pages. Retry eligible failures only on the
affected read. Replay verified receipts locally. A held duplicate create may be reconciled
only from the original audited conflict and positive evidence, without another POST.
Finalization independently checks the account and both grants with permanent credentials.
Verify only bootstrap key, user and secret retirement, then confirm the activation account
is the registered owner. A later explicit removal must preserve the shared group grant.

## Readiness renewal and email context

Live qualification pending. During an approved staging finalization, check that
an expired preflight records no send, acquires a new proof and finishes without
another click. Verify one acknowledged mutation per target, no repeated baseline,
and no activation deletion when the owner was retained. Check that a second expiry
or changed consent holds the operation. Use disposable tests for injected failures.
In the administrator mailbox verify a blank line after the environment, consecutive
tenancy and primary owner lines, then a blank line before the message. Confirm
the intended owner appears even when the recipient is a different administrator.
