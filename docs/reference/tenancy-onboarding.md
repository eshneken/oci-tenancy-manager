# Guided tenancy onboarding

Simulator reference and real OCI creation implementation · Saved instances remain on their installed revision · See the live qualification manifest for verified and pending cases

[Journey design](../engineering-design/07-onboarding-journeys.md) ·
[SDK call map](../engineering-design/08-oci-sdk-call-design.md) ·
[Registry and field guide](organization-workflows.md) ·
[Implemented ER](../architecture/diagrams/organization-workflows-implemented.mmd)

## Bootstrap through full setup — 2 December 2026

The approved real creation flow uses the exact temporary bootstrap identity for the entire setup:
automation user/key/assignments, recovery and owner users, recovery Console configuration and the
published baseline. An uploaded automation key is a retained prerequisite, not authority to switch
credentials partway through setup. Bootstrap inspection and every delayed read retain current
approval, revision, exact child and verified home-region guards. Accepted setup receipts are reused
on resume without another user, secret, baseline object or notification request.

Permanent authentication happens during finalization after the separate confirmation. The exact
probed candidate, approval, operation revision and consent are rechecked at registration. A fresh
permanent-signer pass verifies the complete baseline, including quota and budget, before either
temporary administrator can be deleted. Failed access checks preserve temporary access. Entering
finalization prevents setup from reacquiring bootstrap credentials; retirement uses the permanent
signer exclusively. Historical early-signer audit events remain unchanged and do not authorize new
setup writes or bypass finalization readiness.

This is a credential-order change within the existing flow. It changes no screen, setting, OCI IAM
grant, resource name, secret binding, idempotency token or previously verified setup receipt. Live
qualification of a newly created child under this order remains an operator-led test; see the
[qualification manifest](../how-to/real-oci-test-manifest.md).

## Try the local journey

For the17 November shared-import local implementation, also follow the
[explicit existing-user adoption review](#existing-account-adoption-for-imports).
The sole saved8443 instance now includes this review for newly accepted shared imports after the
qualified migration0029 publication under scoped local risk acceptance. Historical accepted imports
keep their original approval/step graph; the hosted dependency gate remains Blocked and live OCI Pending.

1. Ensure Configuration has a published baseline. Only the latest published version in this
   workspace is the automatic default, including publications already present before the upgrade.
   No separate selection or new publication is required merely to adopt that latest existing recipe.
   Open an employee's associations or new-employee review.
   Choose Create tenancy or Import tenancy
   and select Individual/Shared. Create requires a requested tenancy name and home region before
   submission. Import asks for an exact simulated child OCID and discovers its existing metadata.
   The dialog shows the selected published simulated baseline; acceptance freezes it for that operation.
2. Follow View operation. The worker pauses at Administrator action required. The pending tenancy
   detail also contains this setup panel, so Operations is not the only way back to the work.
3. Choose Use simulated handoff to populate sample tenancy/bootstrap user OCIDs; create also includes
   the activation administrator's exact user OCID. Verify handoff. To test a failed verification,
   change the bootstrap ID to another `ocid1.user.oc1..otmsim...` ID first; correct it afterward.
4. The worker records discovered name/home region, parent, domain and OCI/SCIM account bindings.
   It pauses again for review. Refresh/reopen retains the same operation and verified facts.
5. Review the exact temporary accounts, explicitly confirm their cleanup, then Start setup.
   The worker establishes and independently checks permanent automation, models owner/recovery
   access, and checks required access. New version 2/3 work then applies and reads back the frozen
   baseline's four managed categories, reprobes automation/required access, and only then retires
   temporary access. Import preserves
   existing human administrators. Creation also retains the activation administrator when
   the original owner login matches the activation address and the exact handoff account
   passes both administrator checks. Otherwise the temporary activation administrator
   retires after independent verification of the separate owner. See the
   [owner reuse qualification](../how-to/real-oci-test-manifest.md#activation-administrator-as-accountable-owner).
6. Local setup verified activates the owner association. Owner first sign-in remains unconfirmed.
   The review does not return on ordinary subsequent feeds.

For **app-initiated creation**, requested name and home region are required before the operation
starts. Oracle's [Python SDK model](https://docs.oracle.com/en-us/iaas/tools/python/latest/api/tenant_manager_control_plane/models/oci.tenant_manager_control_plane.models.CreateChildTenancyDetails.html)
requires tenancy_name, home_region, parent tenancy OCID and administrator email. OCI-mode names
use lowercase letters, numbers and internal dashes, up to 50 characters. Local validation does not
establish global availability. The home region
must be one of the configured parent's subscribed regions. The first screen starts with neither
field selected. The API repeats validation before any operation/reservation/audit/job write.

The local facade supplies three **simulated** parent-subscription choices through
`PersonWorkflow.creation_regions`; these are fixtures, not queried OCI facts. The real adapter must
read parent subscriptions through the parent credential context (IdentityClient.list_region_subscriptions).
Admission rechecks the current server-owned choices, never a browser-provided allowed list.

Requested metadata is frozen in original operation intent. Handoff later reads and verifies actual
metadata through the bootstrap context; discovery complements the original inputs. Activation
instructions must not say the administrator first chooses the home region/name at that stage.
The simulator reads back the requested create region, including Phoenix, rather than hardcoding
Ashburn. It preserves compatibility for already accepted intents with missing historical metadata.

Import does not take requested name/home region. Even legacy API fields do not overwrite imported
metadata: the new intent stores null requested values, the pending registry has Pending setup /
Pending discovery labels and a synthetic OCID reservation, and inspection replaces those labels
with its simulated read-back. No simulator reservation is proof of an existing OCI child.

Every screen explicitly says Local simulation. No activation email, IAM creation or OCI SDK call is implied. The current [bootstrap handoff](#public-bootstrap-handoff--12-november-2026) prepares a real local RSA public/private pair; only its public PEM is returned. Recovery-password custody is a separate later simulator subset, not a live child password installation. The local recovery administrator has no verified corporate mailbox; show Not
configured instead of inventing one. A baseline is selected and pinned at new admission. New version 2/3 work also applies/reads back its
four authored categories in the local simulator and then repeats access checks. Actual OCI
configuration, identity probes and Vault custody remain unqualified. These local observations are
not a claim of production readiness; version 1 retains the earlier selection-only semantics.

## Existing-account adoption for imports

New individual and shared imports require an explicit account-adoption review after bootstrap
verification. Individual imports map only the accountable owner. Earlier individual imports
retain their accepted workflow.
**Existing users and access** shows the OCI first and last name when available, the username,
and observed scopes and privileges. Open **Identity identifiers** for the email and user OCID.
For an inventory captured before name collection was enabled, select **Refresh existing users**.
Start at
**Leave unmanaged**, select the current employee for each account to manage, and include an existing
administrator account for the chosen owner. Confirm full identity-lifecycle management as well as
temporary-access cleanup before **Start setup**. Refreshed existing-user discovery requires review;
names/emails never authorize automatic adoption. Existing account credentials and grants are preserved
during adoption; permanent automation/recovery setup remains independent.

Adopted accounts subsequently follow the same transfer, removal and offboarding/user-deletion rules
as created accounts. There is no permanent preserve-imported-account exemption. Root, shared
compartments, groups and resources are not personal cleanup targets. Unselected accounts stay
unmanaged, and adoption never changes an Atlas member's existing OCI privileges merely to match
its accountability label. All accepted scopes are retained even where compatibility fields show one.

See [the source contract and field authority](../engineering-design/24-imported-membership-adoption.md).
Migration 0029 adds nullable provenance to existing memberships, with no adoption/backfill of old
rows or operations. The477-test complete suite and matched saved8443 publication passed under
[explicit local dependency-risk acceptance](../engineering-design/24-imported-membership-adoption.md#scoped-local-development-risk-acceptance-and-follow-up). The hosted security gate remains Blocked;
this local simulation does not qualify live OCI behavior.

## OCI Console handoff instructions

The live setup panel carries a six-step checklist with direct Oracle links. These are documentation-backed
manual steps for the future OCI integration, not evidence that the current simulator has activated a child,
installed a key in OCI, granted privileges or tested live OCI. Local testing uses **Use simulated handoff** without
performing any of these OCI actions. Last checked against Oracle documentation on 31 October 2026.

1. **Create only:** use the activation message delivered to the initiating administrator's verified mailbox;
   finish activation, password setup and MFA, then enter the child Console. Requested name/home region were
   already supplied by OTM; do not issue another create request. See [Oracle's child creation guide](https://docs.oracle.com/en-us/iaas/Content/General/organization/child-tenancy-create.htm).
2. In the **child** profile menu, choose Tenancy and copy its OCID from Tenancy Information. For create,
   also open User settings as the activation administrator and copy that account's OCID. The work-request
   identifier is separate and is never substituted for the tenancy. See [locating OCI IDs](https://docs.oracle.com/en-us/iaas/Content/GSG/Tasks/contactingsupport_topic-Locating_Oracle_Cloud_Infrastructure_IDs.htm)
   and [user/key identifiers](https://docs.oracle.com/en-us/iaas/Content/API/Concepts/apisigningkey.htm).
3. Within the child, navigate Identity & Security → Domains → Default → Users → Create user. Choose a
   distinct username rather than the email-as-username option, use the displayed bootstrap username,
   complete the required identity/contact fields, assign Administrators and copy the resulting user OCID.
   Administrator contact details do not change the intended owner's identity. See [creating administrator users](https://docs.oracle.com/en-us/iaas/Content/GSG/Tasks/addingusers.htm).
4. In that same domain, open Administrators (some Console layouts place it under Security), find the
   Identity domain administrator role, and add the bootstrap user. This is separate from membership of
   the OCI Administrators group. See [assigning users to domain roles](https://docs.oracle.com/en-us/iaas/Content/Identity/users/assign-users-roles.htm).
   Actual bootstrap capability and replacement grants still require the qualified probes defined in C06/C10;
   following a checklist alone is not a verified privilege result.
5. On the bootstrap user's details, use API keys → Add API Key → Paste a public key and register the
   app-provided public PEM. Do not generate a replacement key pair in OCI, attach it to the human activation
   account, or enter private key material into the app. See [uploading public API keys](https://docs.oracle.com/en-us/iaas/Content/API/Concepts/apisigningkey.htm).
6. For create, enter tenancy/bootstrap-user OCIDs and activation-user OCID into the labeled fields.
   For import, the original tenancy OCID is already displayed read-only; enter only the bootstrap-user
   OCID. Select Verify handoff. Retain temporary accounts until replacement access is verified and exact cleanup is
   previewed. Passwords, OTPs and private keys are never requested here.

For **import**, skip activation and complete the appropriate manual transfer procedure first. Created
children require [approval for transfer using the CLI](https://docs.oracle.com/en-us/iaas/Content/General/organization/approve-createdchildtenancy-for-transfer.htm);
previously invited children follow [their separate removal and subscription procedure](https://docs.oracle.com/en-us/iaas/Content/General/organization/link-delete.htm).
The new parent [invites the existing tenancy](https://docs.oracle.com/en-us/iaas/Content/General/organization/sender-invitation-create.htm),
and an authorized administrator in the child [accepts the invitation](https://docs.oracle.com/en-us/iaas/Content/General/organization/recipient-invitation-accept.htm).
Confirm the exact child in the configured parent's Organization Management → Tenancies list before
bootstrap. The panel provides these separate procedure links rather than a universal detach instruction.
It does not automate transfer, presume every tenancy can become standalone, or alter subscription/governance
settings. Import preserves unrelated existing human administrators.

Creation handoff currently requires manual tenancy OCID entry; import carries the original selected
OCID forward read-only and cannot be retargeted at handoff. The real adapter may prefill a uniquely
verified child identifier from OCI work-request evidence when qualified; neither a correlation ID nor
an inferred name is sufficient. No schema or contract changes are needed for this copy update.

## State and failure behavior

| Operation state / phase | Meaning and action |
|---|---|
| queued / preparing | Durable initial acceptance; worker has not reached the handoff pause. |
| waiting / handoff | Manual activation/parent transfer/bootstrap prerequisite; submit exact IDs. |
| queued / configuring | A handoff or setup command was accepted; poll stored progress. |
| waiting / review | Read-only checks passed; review discovered identity and exact cleanup targets. |
| needs_attention / blocked | Check failed; temporary access is not declared retired. Correct handoff or retry the incomplete setup suffix. |
| succeeded / complete | All steps required by the accepted onboarding version passed and local ownership was published; version 2 includes baseline readback and post-baseline access checks. |
| cancelled | The existing no-effect local cancellation path stopped future simulation; never a tenancy-delete action. |

Only the currently responsible administrator sees enabled setup actions and may submit them.
Every command repeats live session/grant, workspace, policy/pause, source-person and preview checks.
The worker also repeats the exact original or valid replacement authority revision, target, parent
and reservation checks. A replacement requires the separately audited
[responsibility takeover](responsibility.md); viewing never changes that authority.
A returned facade identity must match the frozen target and submitted bootstrap/activation IDs before
inspection can become verified. A parent, foreign, differently bound or real target is not adopted.

A command carries operation revision and a request UUID. An unchanged retry recovers the accepted
operation instead of creating another tenancy. A changed body with the same request UUID is rejected.
New commands on stale revisions fail closed. Waiting finishes the native job and releases all worker
and transaction locks; resuming commits the command, audit and native UUID-only job together.
Verified setup steps are skipped on retry. A known setup effect blocks no-effect cancellation.
Changing organization membership or revoking the administrator cannot silently retarget pending work.

## Existing storage, no new tables

Historical migration **0010_guided_onboarding** extended three allowed-value constraints only and
retained14application tables. P3.1 later added the fifteenth baseline table;0012 added publication
metadata and0013_baseline_pinning now adds two columns to existing tables, without another table.
Frozen prior migrations and existing records are preserved. New create/import intents carry
`onboarding_version=3`; previously accepted version 2 retains its baseline/access graph, version 1 keeps its original access-only step graph and
an absent version keeps the historical one-step simulator. The browser cannot choose a compatibility
bypass. Migration 0017 expands existing allowed step/evidence values only; the current inventory
remains 18 application tables, with no new column or backfill.

| UI / input / evidence | Database authority |
|---|---|
| Current baseline preview | PersonWorkflow.current_baseline derives the latest published version_number in the workspace, not the deprecated stored current_baseline_id. The registry revision fences stale previews. |
| Frozen selected baseline | OrganizationIntent.baseline contains the complete server-selected BaselineVersion in original immutable operation_intent; OnboardingView.baseline reads that snapshot, not current/latest. |
| Registered tenancy pin | otm_tenancy.baseline_version_id → same-workspace published baseline; TenancyView.baseline_version_id reads it. Selection remains distinct from verified_baseline_version_id. |
| Simulated category state | Existing otm_tenancy.configuration_observation retains the policy/quota/budget/tags ManagedConfigurationObject records, including partial failure state. No separate onboarding object table. |
| Verified baseline and time | Existing otm_tenancy.verified_baseline_version_id / configuration_verified_at advance only after all four category readbacks pass. Their source is configure_baseline, not a confirmation checkbox or latest lookup. |
| Configured parent at handoff | `OnboardingView.expected_parent_tenancy_ocid` from frozen `intent.parent_tenancy_ocid`, separate from the discovered parent. |
| Requested create name/home region | OrganizationAction.name/home_region → immutable intent.name/home_region at acceptance; actual values separately verified at handoff. |
| Region selector | CreationRegion(identifier,name) tuples in PersonWorkflow.creation_regions, supplied by the parent-scoped facade. |
| Completed operation link | OperationSummary.result_tenancy_id, derived from an exact workspace+frozen-OCID join to otm_tenancy after successful lifecycle completion; no new column. |
| Owner, type, initiating admin, synthetic target | Immutable `audit_event.data.intent` in the original `operation_intent`. |
| Verified activation mailbox when available | `intent.activation_email`; null for local recovery identity. |
| Current action, revision, wait | `otm_operation.state`, `.stage`, `.revision`, `.wait_reason`. Reasons are `onboarding_handoff`, `onboarding_review`, `onboarding_check`. |
| Bootstrap username | Derived from operation UUID; display-only local instruction. |
| Submitted OCIDs / cleanup confirmation | Current `otm_operation_step.inputs` for `handoff`. |
| Discovered name, home region, parent, organization, domain, OCI/SCIM bindings | Typed `OnboardingDiscovery` in `inspect_bootstrap.inputs.discovery`; observed name/region also update the pending registry row. |
| Check status and timestamp | Current-intent step row `.state`, `.verified_at`, `.attempt_number`. |
| Previous handoffs and discovery | Append-only `onboarding_action` / `onboarding_outcome` audit events, typed `OnboardingEvidence`, including nonsecret handoff/discovery payloads. |
| Replay | Immutable accepted action's `client_request_key` and canonical request hash, scoped to operation/workspace. |
| Verified local completion | Existing `apply_lifecycle` outcome, active membership/user binding and tenancy verification timestamp. |

Logical onboarding step keys are `handoff`, `inspect_bootstrap`, `establish_automation`,
`verify_automation`, `configure_required`, `verify_required`, `configure_baseline`,
`verify_configured_access`, `capture_required_users`, `retire_temporary`. Capture applies only to
version 3. The two configuration/post-configuration keys apply to version 2/3 with a frozen baseline; version 1 keeps the original seven-key graph.
The `handoff` row's verified timestamp means **administrator input accepted**, not provider access
verified; only `inspect_bootstrap` establishes the separate inspection result. Audit retains every
attempt while the current logical step is updated in place. No credentials enter these payloads.

The simulator executes each queued phase atomically in PostgreSQL. A real network adapter must not
be dropped into that transaction: dispatch/reconciliation and provider evidence boundaries remain
as specified in chapters08/09 and require their own qualification. Real import's inspect-before-final-
adoption contract remains unchanged; this local exercise reserves a pending simulated child at start.
It does not qualify real migration/adoption, last-admin semantics, MFA or OCI root baseline deployment.
Version 2 does exercise simulated root-category application; that local milestone is separate from
real-provider qualification.

## API and UI contract

`GET /api/tenancy-onboarding/{operation_id}` returns `OnboardingView` only for current-workspace guided
organization actions. It never schedules work. `POST` on the same path accepts at most 65,536 bytes of
closed JSON `OnboardingCommand`: request UUID, positive revision, action `verify_handoff` with a
nonsecret handoff, `start_setup` with explicit cleanup confirmation, or `prepare_bootstrap_key`
without handoff/cleanup inputs for the explicit local key-preparation retry. The shared-import implementation also accepts refresh_import_inventory without a handoff/cleanup/adoption payload, and an optional import_adoption payload only with start_setup. The shared-import service requires fresh owner-inclusive lifecycle approval before its first setup continuation; later retries reuse accepted evidence. Arbitrary fields, credentials
and real bootstrap-user IDs are rejected. Queued acceptance returns202; a replayed terminal result
may return200. Both routes use normal session/Origin/CSRF guards and generic safe failure responses.

Generated Pydantic/TypeScript contracts remain authoritative. `TenancyDetail.onboarding_operation_id`
links pending guided setup; `OperationSummary.guided_onboarding` selects the progress panel. Phase,
available actions, discovered facts and check labels are server projections, not client authorization.
The server clears available actions for other administrators. No reason field or generic retry button
is introduced. Long IDs wrap; desktop/mobile controls retain the shared Field Console styling.

## Complete contract field dictionary

The six onboarding DTOs have 58 fields in the17 November local implementation; reused BaselineVersion is mapped separately in the
[baseline dictionary](baseline-authoring.md#complete-model-and-source-map), not counted as a seventh
onboarding model here. Nested models are included in the generated
[command](../../backend/contracts/onboarding-command.schema.json) and [view](../../backend/contracts/onboarding-view.schema.json)
schemas; immutable evidence remains server-side. Names below match the code exactly.

| Contract | Every field | Source, defaults and nullability |
|---|---|---|
| `OnboardingHandoff` (3) | `tenancy_ocid`, `bootstrap_user_ocid`, `activation_user_ocid` | Administrator input or explicit synthetic helper. Exact child target; bootstrap user must have the simulated-user prefix. Activation user is nullable for import and required for create by admission. |
| `OnboardingCommand` (6) | `import_adoption`, `client_request_key`, `revision`, `action`, `handoff`, `confirm_cleanup` | Browser request UUID and displayed positive operation revision. Action is verify_handoff/start_setup/prepare_bootstrap_key/refresh_import_inventory. import_adoption defaults null and is omitted when absent; it is allowed only for start_setup and required by new shared-import admission until a manifest has been accepted. It contains the exact inventory hash, owner-inclusive account/person choices and lifecycle_confirmed=true. An accepted manifest is reused on continuation; it cannot be replaced by another adoption command. Handoff is required only for verification and prohibited for other actions; cleanup defaults false and must be true only for start_setup. Key preparation and refresh_import_inventory use no handoff, cleanup consent or adoption payload. Refresh is offered only for eligible unaccepted shared-import inventory review; it schedules rediscovery rather than accepting the current choices. No secret or arbitrary SDK fields. |
| `OnboardingDiscovery` (10) | `tenancy_ocid`, `name`, `home_region`, `parent_tenancy_ocid`, `organization_id`, `domain_ocid`, `bootstrap_user_ocid`, `bootstrap_scim_id`, `activation_user_ocid`, `activation_scim_id` | Facade read-back checked against frozen child/parent/organization and submitted user bindings. Stored in inspection step and immutable discovery evidence. Activation fields are null for import; create requires the exact account and a SCIM binding. Other fields are required. |
| `OnboardingCheck` (4) | `key`, `label`, `state`, `verified_at` | Ordered server step catalog plus current step state/time. Missing steps project pending; verified_at is null until recorded verification. Fixed labels do not use employee data. |
| `OnboardingView` (24) | `import_review`, `email_contacts`, `baseline`, `operation_id`, `tenancy_id`, `revision`, `state`, `phase`, `origin`, `requested_name`, `requested_home_region`, `can_act`, `expected_parent_tenancy_ocid`, `owner_name`, `administrator_name`, `administrator_email`, `suggested_handoff`, `submitted_handoff`, `discovery`, `bootstrap_username`, `public_key`, `checks`, `issue_code`, `available_actions` | import_review defaults null; it contains the independently recorded inventory/hash, eligible person suggestions and chosen owner ID only for opted-in imports with verified bootstrap discovery and no accepted manifest. After acceptance or for historical/other work it remains null. available_actions adds refresh_import_inventory only where current server state permits it. baseline defaults null for historical operations; otherwise it is the complete immutable published BaselineVersion frozen at acceptance, never a fresh default lookup. It records selection, not application. IDs/revision/state come from accepted intent/operation; phase is derived from state/wait. Origin distinguishes create/import. requested_name/requested_home_region are nullable frozen create inputs; imports and missing historical values remain null, independently of observed discovery facts. can_act is false and actions empty for another responsible administrator. email_contacts is nullable for historical operations and otherwise returns exact frozen original/effective activation/bootstrap/owner/person routes; current global override never rewrites it. Parent comes from frozen intent; owner/admin labels are frozen snapshots, not browser claims. administrator_name is the original initiator and the create/import subtitle says Initiated by; current responsible is a separate OperationSummary projection. administrator_email remains the original activation contact, nullable with no verified local mailbox implied. Suggested handoff is deterministic simulation data; submitted handoff and discovery are null before their steps. Username is derived from operation UUID; public_key is the separately stored public PEM, or null before explicit preparation. GET does not generate keys or read private custody. Checks are ordered step projections; issue_code is nullable and closed. |
| `OnboardingEvidence` (11) | `import_inventory`, `import_manifest`, `contract_version`, `step`, `outcome`, `safe_code`, `client_request_key`, `request_hash`, `handoff`, `discovery`, `required_users` | Append-only typed audit payload; version onboarding-1. import_inventory and import_manifest default null and are omitted when absent to preserve historical bytes. Verified opted-in bootstrap discovery records import_inventory; accepted Start setup records the server-created import_manifest, including reviewed inventory and exact member/scope provenance. Subsequent processing authenticates that manifest against the immutable action event. Step/outcome/code are closed. Accepted human commands have request key/hash; worker evidence leaves these null. Exact nonsecret handoff/discovery/required_users payloads are nullable and populated only by their corresponding event. required_users records verified permanent user identities. No credentials are serialized. |

`can_act` and `available_actions` are affordances, not permission tokens; POST repeats current checks.
The discovery's parent is an observed simulator fact, while expected_parent_tenancy_ocid is the
independent configured target shown before handoff. Operation history is collapsed by default in
guided detail; the current action/checks remain primary. A phase change politely announces the new
heading and refreshes related persisted views; the same unchanged poll does not fan out refreshes.

## Checkpoint validation

The dated validation receipt (private historical evidence; not distributed)
records938passing backend/database/browser tests and separate786backend/147frontend units above95%.
It distinguishes actual installed-role HTTPS/Playwright evidence from local synthetic provider checks.
The existing laptop database was backed up and migrated without changing any application's rows.
No real tenancy, key, MFA setting, email or provider credential was touched.

## Create input and completion correction — 31 October2026

The original SDK design required initial requested name/home region. Their removal in the first
guided local UI was an implementation error, corrected here; earlier checkpoint screenshots record
that historical UI, not current behavior. Existing accepted operations are preserved rather than
rewritten. Successful lifecycle Operations now show one direct **Open tenancy** link in their
completion notice, including historical nonguided operations whose registry record still exists.
The lookup uses workspace plus frozen target OCID, never an owner's other tenancy or the operation
UUID. Queued/failed/unregistered results and inspection-only outcomes expose no result link.
Normal destination authorization remains required; person-wide operations without one target do
not invent a result tenancy. The embedded setup panel suppresses its duplicate completion link in
Operations; standalone setup retains its own link. No application table, column or migration is added.

## Import target continuity and name-conflict coverage (2 November 2026)

The import modal establishes the exact tenancy OCID. The setup panel displays that same server-derived
value in a labeled read-only input; it never asks the administrator to supply it again. The browser
constructs the handoff using the server target, and the server independently compares any submitted
OCID against the frozen operation. A forged client cannot change this binding. Create retains an
editable field because the child identity was not yet available when the request was accepted.
This changes input behavior only: existing handoff fields/storage and exact-target authorization remain.

**Implemented and exercised:** malformed names/unsupported regions are rejected before admission;
a name used by an active, pending or terminating OTM registry record is rejected before operation,
registry, audit or queue writes. The modal stays open, explains the local conflict, restores focus to
the name input, and retains owner/type/region choices. Editing starts a fresh request identity; an
unchanged accepted command replays the same operation. Disposable database tests confirm rollback
and a corrected retry, while browser integration verifies the read-only import field and successful
setup. Import tampering is also rejected against the real database; the correct handoff can still proceed.

**OCI duplicate handling:** the worker can close the original operation as failed when its fresh
parent inventory detects the name before submission or the exact create response confirms a duplicate
with no evidence of acceptance. It releases that operation's reservation, restores eligible reviews,
and retains the rejected request and audit. New bootstrap allocations carry a
[credential-derived attempt suffix](secret-lifecycle.md#readable-oci-secret-names), so a fresh
operation can use its own bootstrap name while earlier custody is retained or awaiting deletion.

After the browser refreshes the preview, the same form displays **That tenancy name is taken**,
focuses the name, and preserves the owner, tenancy type and home region. **Close** dismisses the
notice and returns focus to the name field. The form stays open with its current selections, and
the rejected name remains blocked. An administrator can enter a different name and explicitly
submit a new operation with a new request identity and provider retry token. Admission rechecks
current authority and context.

Local, signup and OCI-confirmed duplicates stay on the creation form. The laptop signup lookup
sends only the candidate name to a fixed endpoint before new admission, outside the transaction.
A duplicate or unavailable response blocks admission. If the signup lookup reports availability,
Atlas rechecks current authority and context before committing the operation. The standard
**Operation accepted** receipt immediately links to the queued operation for an admission with a
successful signup check. The browser continues tracking the OCI create result. Historical receipts
without the signup hint wait for OCI acceptance to display that result. Child verification and
setup follow independently.

The browser waits up to 60 seconds for initial creation evidence. An uncertain outcome or an
unconfirmed progress read shows **Creation could not be confirmed** with a **View operation**
link to the original operation. A late refresh cannot clear that result after the browser stops
waiting. Timeouts, generic conflicts, lost responses and contradictory acceptance evidence require
reconciliation. Ambiguous or historical attempts retain their custody for review.

The existing operation page offers **Change tenancy name** only for a confirmed duplicate. Atlas
authenticates the current attempt's immutable evidence, checks that it binds the original inputs
and phase, and requires that no child is linked and the person has no pending operation. The same
creation form opens with the original name, home region and tenancy type. The rejected name stays
blocked. A different name starts a fresh operation after current authority and context checks.

A new creation intent includes prospective consent to retire its unused bootstrap secret after
`OCI_CREATE_NAME_TAKEN`. The native worker must also prove exact operation ownership and verified
custody, with no linked child or later setup step. It records the deletion time eight days ahead
and a ten-minute processing deadline in the existing creation proof. The worker checks the exact
secret, original current version, scope and ETag, fences a single conditional scheduling request,
records the acknowledgement and verifies delayed deletion through bounded reads. An acknowledged
schedule can resume eligible reads within the original deadline. An interrupted send without an
acknowledgement stays held for review. Existing intent, audit and Vault names are preserved. An
older intent without this consent needs separate approval for exact cleanup.

When bootstrap creation readback reports a binding mismatch or another checked non-propagating
verification failure, the worker holds custody reconciliation and stops automatic requeueing. The
original claim and uncertain outcome stay available for review. Propagation reads retain their
existing bounded retry behavior.

The signup result is advisory and cannot reserve a name. OCI and local checks still apply, and the
fallback handles collisions that appear at submission. Hosted signup integration, exact live OCI
create-time duplicate response, work-request semantics and the resulting custody cleanup remain
Pending.

See the [SDK call design](../engineering-design/08-oci-sdk-call-design.md) and
[engineering test plan](../engineering-test-plan.md). The simulator exercises local registry
conflicts and guided setup.


## P3.2b baseline retained across manual waits

The latest published baseline in this workspace, ordered by version_number descending, is the only
default for new create/import operations. No older-version selector, Use for new command or stored
runtime default pointer is used after0014. The old current_baseline_id column/FK/guard remain as
unused historical metadata; selection ignores it. Published history remains read-only; opening a version does
not influence admission. Existing publications automatically participate in the latest lookup.

Publishing advances registry_revision in the same audited transaction. A stale employee workflow
preview must refresh rather than silently accept another recipe. Admission reads the latest
published snapshot under the workspace lock, freezes it in OrganizationIntent.baseline and reserves
the tenancy with its UUID. No baseline ID/content is added to public OrganizationAction; original
request-digest/replay shape remains intact. When no baseline is published, new create/import is rejected before any
operation/tenancy/audit/job write; joining/cleanup and nonprovisioning decisions retain independent rules.

If v1 was accepted before activation, a later v2 publication does not substitute v2 at handoff,
setup, retry or worker restart. Each worker attempt compares the full frozen snapshot with that exact
same-workspace published row/hash/mode and also requires the pending registry baseline_version_id
to match before a facade call. It never reselects latest for an accepted operation. Current
administrator/parent/runtime-policy guards remain live; a pin cannot bypass revocation or contradictory
evidence. Lost initial-response replay returns the original accepted operation/pin before checking a
newer preview/latest publication, after current authorization.

The setup notice links the frozen published version and explicitly labels simulation. Legacy intents
with absent/null baseline retain old behavior and say no version was attached retroactively. Existing
tenancy baseline_version_id values and accepted pins are preserved by0014, including older pins;
null legacy values stay null. Migration0014 preserves that deprecated workspace column and
its guard/FK and only increments registry_revision once to invalidate pre-change previews. It does not
rewrite immutable intent, audit, publication, recipe or assignment history. Historical
baseline_default_changed events remain readable but have no live selection authority.

At the historical latest-only correction, these fields proved selection only. The version 2
refinement below now adds simulated baseline application/readback; version 1 keeps its previous
semantics. configure_required/verify_required still concern identity/access, with separate
configure_baseline and verify_configured_access milestones. No OCI managed-object binding or real
provider qualification is implied. The prior P3.2b receipt (private historical evidence; not distributed)
qualifies its earlier explicit-default source; latest-only correction tests and both saved-instance qualifications pass. See the
correction receipt (private historical evidence; not distributed).


## Version 2: configure the pinned baseline before retiring temporary access

3 November 2026 · Local simulation qualified and installed in both saved instances. This supersedes selection-only behavior
for newly accepted create/import work, without changing previously accepted intents or receipt scope.

The service freezes the complete latest published BaselineVersion at admission, as before. The
worker validates that exact published snapshot and the pending registry pin on every attempt. A
later publication cannot substitute another recipe during activation, human review or retry.
After initial permanent/required access verification, configure_baseline uses the shared
ConfigurationFacade/configure_target path for policy, quota, monthly budget and tag defaults. It
uses the frozen publication, never current/latest. No policy parsing, override editing, live OCI
object or credential qualification is added here.

Partial category observations persist in the existing configuration_observation JSON. Retrying
reads already matching objects before skipping their writes; full category success alone advances
verified_baseline_version_id and configuration_verified_at. An identity/recovery failure after
that milestone does not turn a real completed baseline readback into an unknown one, but keeps
onboarding pending and temporary access retained. A verified baseline is not proof that the entire
onboarding operation succeeded. New onboarding starts with no tenancy-specific override revision;
existing desired_configuration_id/last_verified_configuration_id are not fabricated or backfilled.

verify_configured_access runs fresh verify_automation and verify_required facade probes after root
configuration, even though their earlier steps passed. Only that result permits retire_temporary
and subsequent active ownership publication. Failed category readback uses BASELINE_UNVERIFIED;
failed final access check uses REQUIRED_ACCESS_UNVERIFIED. Both remain bounded nonsecret outcomes.
Known partial effects prevent safe-no-effect cancellation. The simulator remains transactional local
state; a network adapter requires separate dispatch/reconciliation qualification before reuse.

| New evidence/behavior | Existing authority and bounds |
| --- | --- |
| OrganizationIntent.onboarding_version | Closed 1, 2 or 3, nullable for historical operations; server-selected 3 on new create/import. Version 2/3 validation requires create/import plus a non-null BaselineVersion with published_at; it cannot silently skip configuration by omitting the pin. |
| OnboardingEvidence.step | Versions 2/3 include configure_baseline and verify_configured_access; version 3 adds capture_required_users and its typed required_users evidence. |
| OnboardingEvidence.safe_code | Adds BASELINE_UNVERIFIED; no arbitrary SDK error or credential text. |
| OnboardingView.checks | Derived from the accepted version's step graph, preserving order/status/timestamp; same public fields. |
| Category readback | Four existing ManagedConfigurationObject records: category, object_ocid, payload and payload_hash. Synthetic IDs/data are local provider evidence only. |
| Existing baseline pin | Immutable intent snapshot + registry baseline_version_id, distinct from last full category verification and later override revisions. |

See the [six-change manual review](../how-to/tenancy-refinements-runbook.md) for new,
legacy, failure/retry and latest-publication-during-handoff scenarios. Qualification of this new
slice passes locally; earlier guided/baseline receipts remain historical.


### Local qualification results

The final combined backend/PostgreSQL/native-worker/HTTPS-browser run passes 1,237 cases with no
failures, errors or skips. Backend unit-only coverage is 6,405 of 6,673 lines (95.9838%) across all
90 runtime modules, from 1,002 unit tests. The 266 frontend unit tests cover 1,496 of 1,537 lines
(97.33%) across 28 files. A separate final actual HTTPS/browser/PostgreSQL check passes the native
selected-content existing/create/existing mode transition and successful assignment/removal after
the last picker fix; it is additional evidence, not a relabeled all-database test count.

All 59 generated schemas, 238 Python purpose-comment files, 213 formatted Python files, Ruff and
document links pass. Dependency audits, Bandit and scoped Gitleaks report zero findings. Independent
security, migration/installer and final actual-screen UI reviews pass. This qualifies local
simulation only. Both saved instances are upgraded from 0016 to 0017 with private 0600 backups. Old columns/rows
across all 18 application tables have identical fingerprints; baselines, pins and history are
preserved. The 18-table inventory and 20-column baseline table are unchanged; no table/column or
backfill was added. Matching per-instance frontend snapshots, API/worker liveness, current assets,
direct-route HTTP 200 and protected-API HTTP 401 checks pass on both ports.


Local qualification and saved-instance receipt (private historical evidence; not distributed).


## Qualified explicit responsible-administrator takeover

Local qualification and both saved-instance upgrades pass. An entitled different administrator can claim waiting/attention guided v1/v2
create/import through the operation's Administrator responsibility panel. The original initiator
and activation contact displayed by this setup view stay unchanged. The subtitle says Initiated by
for both create and import; it must not call that immutable creator the current responsible
administrator after a takeover. Only current responsible can submit verify_handoff/start_setup.
A validated immutable replacement-authority snapshot plus current grant check permits continuation
after creator revocation without changing provider intent, target, baseline or prior steps.
Claiming queues no setup job; actual resume remains a separate guarded action. External activation
account/mailbox recovery stays manual. [Exact fields and scope](responsibility.md).


Final application qualification and saved-instance receipt (private historical evidence; not distributed).


## Activation/bootstrap contact versus application lifecycle email

Authored notification/policy integration, validation pending. New configured create/import needs
explicit safe contact routing before acceptance even when application notifications are disabled.
Local/staging cannot fall back to an employee address without the configured test destination.
The preview and original 23-field OnboardingView (24 fields with the import-review source extension) distinguish immutable original contact from effective
delivery. Create labels Activation / bootstrap email; import labels Bootstrap contact email and
does not imply a new activation. The manual bootstrap username remains distinct from its guarded
contact. Legacy contacts=null preserve their accepted instructions.

Application action/failure notices can reach local SMTP capture, while the simulator sends no OCI
activation/invitation email and installs or authenticates no OCI key. The explicit laptop adapter
does prepare a real RSA bootstrap key pair in local custody for the public handoff. Owner invitation
contact is a future guarded
OCI path, not an extra SMTP recipient. Current notice routing follows the responsible admin; original
activation contact and provider intent stay unchanged through takeover.
[Field/policy/outbox guide](lifecycle-email.md) ·
[Capture and negative-test runbook](../how-to/lifecycle-email-runbook.md).


## Permanent-user capture — 6 November 2026

New create/import admissions use version 3. After the frozen baseline and fresh access probes,
**Record permanent user identities** reads the permanent automation and recovery users separately,
then stores their exact identifiers before **Retire temporary access**. A capture failure blocks
cleanup and publishes a closed `REQUIRED_ACCESS_UNVERIFIED` issue. Retry uses existing operation
steps; completed-work redelivery cannot overwrite the recorded evidence. Version 1/2 and absent-version
accepted intents retain their original graphs; no identity is inferred or backfilled for them.

The shared `OnboardingUsers` result is declared in the neutral lifecycle contract, with explicit
simulation in `lifecycle_simulator.py`. `onboarding_users.capture_users` validates the returned
workspace/organization/parent/child against the accepted intent and domain against discovery.
Both purposes require distinct nonnull OCI user OCIDs and SCIM resource IDs in that domain.
Neither may identify the bootstrap or activation administrator by either identifier.
Names are observed labels, never matching or adoption keys. Results forbid unrecognized fields.

| Model / field | Meaning and storage |
| --- | --- |
| OrganizationIntent.onboarding_version | Server-selected 3 for new create/import; persisted in immutable operation intent. Existing 1/2/absent values preserve accepted semantics. |
| OnboardingUsers.workspace_id, organization_id, parent_tenancy_ocid, tenancy_ocid | Exact accepted scope; parent cannot be its own child. |
| OnboardingUsers.domain_ocid | Exact domain discovered through bootstrap inspection. |
| OnboardingUsers.automation, recovery | Separate ObservedRequiredUser values: domain_ocid, scim_resource_id, nonnull provider_ocid and user_name. OCI and SCIM identifiers remain distinct. |
| OnboardingEvidence.required_users | Nonnull exactly on a verified capture_required_users outcome; forbidden on other/blocked outcomes. Omitted from historical outcomes when absent. |
| otm_operation_step.last_outcome | Typed capture evidence in the existing workspace/operation/intent/step row; evidence_event_id references the immutable audit outcome. No second identity registry is introduced here. |
| audit_event.data | Immutable onboarding_outcome containing the same capture payload, with existing operation/workspace provenance, timestamp and data hash. |

Migration **0022_onboarding_users** only extends the existing step-key constraint; it adds no
columns, tables, grants or backfill. Frozen earlier SQL remains unchanged. Existing ER relationships
remain accurate because capture uses the current operation-step/audit relationship.

These are onboarding provenance facts, **not** current managed-object binding/access-assignment heads,
credentials or proof of signer/privilege/console/MFA/recovery readiness. The later access-health slice
must establish canonical scoped binding heads and generation checks before using presence reads.
No required-user check, repair, password disclosure, scheduled scan or new Access screen is enabled.
The simulator returns only synthetic identities; no live user or key is created by this slice.

### Review locally versus OCI

After this source revision is deliberately installed in a local review instance, create or import a
simulated tenancy through the existing guided flow. Complete the handoff and cleanup confirmation;
**Record permanent user identities** should be verified before temporary cleanup and survive reload.
An existing completed operation need not gain this step. Do not expect a new primary menu or Access page.
The current saved previews are not automatically upgraded by development builds.

Automated unit cases cover exact identities, independent role scope, collisions with temporary users,
malformed/secret extras, closed failures and versioned step ordering. PostgreSQL cases check create
and import evidence, immutable audit agreement and successful-operation redelivery. Browser cases
check the capture step in the normal guided flow. These checks do not prove actual OCI readback,
eventual consistency or credential cleanup; see the
[real OCI manual test manifest](../how-to/real-oci-test-manifest.md).


## Canonical identity mappings after fresh capture — 6 November 2026

Newly executed version 3 captures now persist the
[domain and two required-user bindings](managed-object-bindings.md) atomically with their current
step/immutable evidence before temporary cleanup. Failed insertion blocks cleanup and rolls back
all three rows. Already-verified historical captures are skipped rather than silently backfilled.
This advances the earlier provenance-only checkpoint; current access assignments/check heads,
credentials and health checks are still separate future work. Migration 0023 and the implemented ER
are described in that field guide. Termination initiation retires mappings without deleting history.


The later [Required users identity-record view](required-users-screen.md) now exposes these stored
facts in tenancy detail. Earlier no-UI statements describe the prior checkpoint; live presence/
permission checks, authority heads, readiness and repair are still not composed by this read-only
section. See its field map and local test runbook for the implemented boundary.

## Manual presence checks — 6 November 2026 source checkpoint

The [manual check implementation](user-presence-checks.md) now connects the selected simulated
connection and exact bound automation/recovery identities to explicit authenticated Check now,
existing native operations/worker/audit and independent dated presence results. This supersedes
no-check/no-result/no-UI statements from the preceding foundation only for this presence-only path.
The [screen map](required-users-screen.md) has 22 effective display fields; Permissions remains
Not checked. Legacy unbound/unconfigured children cannot check. Simulation reconstructs authenticated
producer fixtures and does not verify live OCI. Assignments/profiles are deferred until separately
needed for privileges/repair; no credential IDs are fabricated. Daily scheduling, emails, credential
custody, readiness and repair remain outside this checkpoint. Local simulation qualification and the main-preview upgrade pass; the parallel preview is unchanged. [Final receipt](../history/manual-presence-checkpoint-2026-11-06.md).

## Collapsed OCI operator checklist

Create and import handoff screens show **OCI administrator checklist** in a default-closed
expand/collapse panel. Activate the summary by mouse or Enter/Space to read the complete OCI
procedure and its documentation links, then close it to return to the compact view. The same
handoff inputs, requested/discovered child information, activation contact, bootstrap username
and operation buttons stay visible while help is closed. Top simulation guidance explicitly
says to use simulated handoff rather than creating real OCI users/keys.

Disclosure does not submit a handoff, mutate an operation or satisfy cleanup consent. Current
errors, exact temporary-account review and confirmations remain outside optional help. Open
state is transient; a new mount starts closed and no database/API/ER field is added.


## Recovery-only policy capture — 7 November 2026

New local create/import intents optionally freeze the desired recovery-console fingerprint. When
configured, exact-user MFA exemption and allow-approved/deny-elsewhere rules are captured and assessed
before retiring temporary access. Current desired policy is rechecked at each simulator setup/readback/
cleanup boundary, so an accepted waiting operation cannot finish on obsolete cached settings.
`capture_required_users` retains the private normalized producer policy alongside exact identities;
public onboarding views do not return those rules or configured ranges. Legacy accepted operations
omit the new field and never gain automatic policy proof. See the [field map and current UI scope](recovery-console-verification.md).


## Background password-setup polling — source checkpoint

The signing-key checkpoint includes an existing onboarding-display correction: queued/running work
and `waiting` with phase `configuring` continue polling while system password setup runs. Human
waits and terminal phases stop polling. A completed operation must not leave a stale Setting up
access view. This is read-only progress acquisition, not another setup command, policy setting or
persistence field. Final qualification/install status is in the [qualified targeted signing-key receipt](../history/automation-signing-key-inventory-checkpoint-2026-11-09.md).


## Public bootstrap handoff — 12 November 2026

Current source bundle; targeted local qualification PASS; saved publication PASS. This applies to both
create and import. **Enter in OCI** keeps the operation-derived bootstrap username and public PEM
visible with separate Copy controls. Both fields use grey read-only styling; the public PEM field
grows to fit its wrapped contents without internal scrollbars, including after viewport changes.
Contacts and the operator checklist are separate collapsed help;
copying a field neither installs a key nor verifies access. Local tests still use simulated handoff.

The explicitly composed `BootstrapKeys` port has `prepare(workspace, operation_id)` and public-only
`public(workspace, operation_id)`. Laptop composition uses `LocalBootstrapKeys` with an operator-owned
ignored `bootstrap-key-custody` directory. Fixed OpenSSL arguments create RSA 2048-bit material once
per exact workspace/operation. Separate owner-only private/public JSON records hold respectively
`workspace`, `operation_id`, `private_pem` and `workspace`, `operation_id`, `public_pem`. No private PEM
enters PostgreSQL, audit, queue payloads, HTTP responses or logs. This is local file custody, not Vault.

The native first handoff prepares once. Public GET reads only the public record; it cannot allocate
or load the private record. Missing legacy public metadata exposes Generate bootstrap key in the UI. The explicit
`OnboardingCommand.action=prepare_bootstrap_key` remains idempotently admissible throughout handoff,
even when the public record already exists; existing responsible-administrator, revision,
current-context and request replay guards apply before preparation and audit. This action does not
reset handoff forms, restart onboarding or rewrite previous operation history. Explicit retry can
derive missing public metadata from retained private material; orphan public metadata cannot authorize
replacement of a lost private key. The existing `OnboardingView.public_key` remains nullable.

There is no new table or ER relationship. Bounded local file preparation currently runs inside the
existing simulated workflow transaction, an explicit laptop-only exception. Future Vault/network
effects must use the external-effect boundary outside database transactions. Real Vault custody, OCI
key installation, authentication, permissions and cleanup remain live qualification Pending.

The local RSA/SPKI public PEM format follows [OCI API signing-key requirements](https://docs.oracle.com/en-us/iaas/Content/API/Concepts/apisigningkey.htm), which require PEM-format RSA keys of at least 2048 bits. Documentation-backed format compatibility does not prove live installation, account binding or authenticated access.

This idempotent handoff action also recovers custody committed before its database audit write was
interrupted: it retains the same key pair, operation revision and handoff data, then records/replays
the existing request evidence. Existing public material does not authorize generation of a new pair.

Targeted bundle evidence: [fleet-refresh qualification scope](fleet-refresh.md#targeted-bundle-qualification--12-november-2026). Saved publication PASS.

For manual review on saved 8443, a fresh create/import prepares the public key automatically when
the native worker first reaches handoff. For an older operation **still waiting at handoff**, use
Generate bootstrap key once if its public PEM is missing, then copy the displayed username/public
key as needed. Completed operations are not reopened and have no preparation action. These controls
do not install a key in OCI; use simulated handoff for local workflow testing.


### Read-only public-key field sizing — 12 November 2026

The public PEM uses the same read-only grey colors as the bootstrap username and remains selectable.
It fits its wrapped contents, including borders, on value/width changes; it grows and shrinks without
internal scrollbars. A width-only observer avoids refitting on its own height updates. Copy retains
the exact PEM bytes. Frontend units PASS (650, 96.99% complete-source coverage), build PASS and
isolated actual-component Chromium geometry/visual checks PASS at 320/390/768/1280px, including
missing-to-present content and narrow-to-wide resizing. This cosmetic follow-up did not rerun the
full application integration suite. Saved 8443 matched-snapshot republication PASS, with all 34 public
tables, private settings and connection/password file preserved; no schema/data migration.

## OCI creation implementation boundary — 30 November 2026

The OCI adapter source now includes single-attempt child creation and work-request observation,
child-scoped Identity Domains user creation, application Vault secret creation/version staging/
promotion, and pinned baseline policy/quota/budget/tag writes with independent readback.
The laptop connects creation to the existing screens and a dedicated native worker. This checkpoint
is installed and enabled on 8445. The saved simulator remains a separate implementation and its
receipts cannot qualify OCI setup.

Creation dispatch uses the existing operation and step tables. Migration0035 permits one exact
`oci:create_child` step to retain an unknown external effect. Its immutable audit protocol is
`oci-creation-1`. An attempt is committed before egress, then authority, the pinned OCI baseline,
parent/organization and email routing are rechecked before the SDK write. Any previous attempt,
including one under an earlier intent revision, blocks automatic resubmission. An accepted request
is not a completed tenancy. The work request must identify one created child in the frozen parent,
organization and name; its requested home region still requires independent verification before
active registry publication. A pending OCI record may retain the explicitly requested region after
the child creation is independently observed. A late response is retained without reviving cancelled or superseded work. A lost submission or
work-request ID requires manual reconciliation; automatic rediscovery by name is not supported.

Bootstrap preparation now has its own exact `oci:prepare_bootstrap` step in the existing table
(migration0036, no new table/column/FK). It freezes a public RSA PEM, private-material SHA256
commitment, exact Vault/key scope, credential binding and deterministic request UUID before any
Vault mutation. Private PEM stays in memory and Vault. A lost response or rate-limited readback
uses the original token/digest to reconcile; another dispatch cannot create a replacement key.
A definitive authority failure before egress records terminal `OCI_BOOTSTRAP_NOT_SENT`, with no
effect and an owned manual recovery path rather than automatic resubmission. Child creation
requires authenticated verified custody under the same operation lock; a child attempt permanently
fences a new bootstrap claim. Late bootstrap receipts cannot overwrite an unresolved child effect.
Public-key retrieval is a read-only helper, not a mounted endpoint in the OCI workflow yet.

Child user readback requires actual domain, tenancy, native-user status, capabilities and the
immutable SCIM ID/OCI OCID pair. A writable/non-unique `externalId` marker alone cannot authorize
adoption after an ambiguous create. Recovery secrets remain wrapped as `SecretStr` outside the transient password-bearing SDK payload
and are excluded from command/audit payloads. The child client factory requires an explicit child API signer,
bounded timeouts, no SDK retries and disabled request logging. User notification suppression and
actual password/activation behavior still need live qualification before this adapter is enabled.

Vault recovery selects the exact request-named version and retained content commitment, never a
later CURRENT. Promotion requires the exact candidate and expected predecessor. Bootstrap-secret
retirement is delayed deletion, requires explicit consent, and must not be composed until permanent
automation, recovery and baseline proofs are independently retained. SDK failures after dispatch
remain uncertain and need exact-target reconciliation; they never authorize another resource by name.

Baseline application creates one policy containing the authored statements, one quota, one monthly
budget, and the OTM tag namespace/keys/defaults. Each logical object needs its own durable step and
actual provider identity. Currency must be independently qualified; a budget echo does not establish
billing currency. OCI tag-key syntax and the three approved tag variables are checked before
publication and dispatch. Atlas preserves the authored string for OCI to evaluate when applying
the tag to a resource. [OCI tag-default authoring](baseline-authoring.md#approved-oci-tag-variables)
Exact-resource GETs
verify child scope, ownership, hierarchy, active/non-retired state and desired content. This is a
new-resource adapter; existing-object adoption and overwrite are not automatic.

The source composes admission and name reservation, durable bootstrap custody, one child-create
request, work-request observation, pending registration and human handoff verification. Fixed setup
exists in source but the laptop composition holds it at verified handoff. Live child region,
activation and bootstrap still require an operator pilot. Effective recovery Console access remains
a separate qualification after the first manual child checkpoint.
Actual tenancy creation remains operator-stepped. Real import and deletion remain outside this
composition. See the [IAM qualification proposal](../how-to/laptop-oci-development.md#creation-workflow-iam-qualification-proposal)
and [live test manifest](../how-to/real-oci-test-manifest.md#oci-creation-users-vault-and-baseline).

Live development qualification on30 November verified the application policy-only update and an
untargeted zero-change infrastructure plan, followed by one synthetic disposable Vault secret.
Create, exact-version reads, PENDING staging and promotion used original request/version/commitment
evidence after transient read failures (including429). Delayed deletion was verified by exact-secret
state and scheduled-time readback. This does not establish immediate read-after-write consistency. The secret is `PENDING_DELETION` for7 December at18:49:29UTC.
The activation recipient was explicitly approved and retained privately; ordinary email remains
disabled. Exact Organizations work-request GET and child operations remain unqualified until a
user-initiated request supplies an actual work-request ID. No tenancy was created, imported or deleted.

### Recovery SignOn grammar qualification

An approved non-prod Console qualification created an empty group, a documentation-range network
perimeter, and a deactivated SignOn policy with no assigned applications. The Console generated
`client.ip` with operator `eq` and value `#inIPRange("<perimeter-guid>")`. An `and` condition group
combined that condition with the exact SCIM group-membership condition. The rule, condition group,
two conditions, policy, perimeter and empty group were removed by their retained exact identities;
independent GETs confirmed all seven were absent. Existing users, assignments and policies were not
modified. Private evidence remains excluded from publication.

This establishes predicate grammar only. Active recovery access from an approved source, denial
outside it, default-rule activation semantics, and continued MFA for another administrator remain
**Pending** for the real child pilot. The source compiler prepares a recovery-only rule graph and conditional Console-policy patch;
it has not been applied to a real child. Existing Console rule snapshots and consent do not qualify effective access by themselves.

### Ownerless recovery group

The recovery group keeps the recovery user as its sole static member and has zero owners. A live
disposable-group check found that OCI assigned the creator even when the create payload supplied
an empty owners list. A separate check used `If-Match` with the current SCIM version to replace the
owners list with `[]`. A fresh read verified zero owners and unchanged membership. Both disposable
groups were deleted and independently verified absent.

New setup freezes `ownerless=true` in the original recovery group plan. After group creation and
before creating the perimeter, `oci:console:group_ownership` conditionally clears ownership for
that exact group. The step verifies the retained group identity, static recovery membership and
that any existing owner is the exact temporary bootstrap creator. A separate read verifies zero
owners and the same recovery membership. The ownership step retains its own durable evidence.
Later Console plans inherit the initial group's authenticated recipe. Legacy plans omit the flag
and preserve their existing serialized hashes. Migration 0047 extends the step-key constraint to
admit this exact step and is installed on 8445. In the clean Phoenix creation on 2 December 2026
ET, readback verified zero owners and the original singleton recovery membership.
[Live qualification](../how-to/real-oci-test-manifest.md#clean-laptop-creation-qualification--2-december-2026-et)

### Child worker and transport source checkpoint

Create-only admission freezes the approved baseline, actual parent/organization, region, separate
activation/ordinary-mail routes, and recovery-network fingerprint. No tenancy/member record is
invented at admission. Handoff selection must match its immutable human submission before a child
signer is constructed. Setup additionally requires an immutable current-responsible-administrator
approval. [OCI responsibility takeover](responsibility.md) retains the original consent and
provider receipts. Continuing requires the replacement administrator's current grant and an
eligible operator action. OCI creation shows Waiting for OCI until the tenancy is registered and handoff
is ready for administrator action.
Migration0037 retains per-object setup receipts; migration0038 admits the two read-only observation
steps. Read failures retain the original accepted create and never resubmit it. Observation has a
bounded polling burst, audited manual read retries and native queue deduplication within a savepoint.
A newly accepted retry resumes machine polling without treating the previous failed read as a
current mutation failure.

The pinned OCI SDK has replay paths below `NoneRetryStrategy`. The laptop write transport therefore
requires process startup with `OCI_HEADER_PARSING_ERROR_MAX_RETRIES=0`, disables redirects on each
write client, checks zero adapter retries, and rejects signers the pinned SDK classifies for automatic401
refresh at the final write guard. Offline tests exercise real SDK and HTTP-session sends through an isolated recording adapter,
including malformed headers and307/308 redirects. Every affected writer retains this guard; injected
test clients explicitly supply their isolated guard. Hosted OKE write authentication remains pending
qualification of its independent401 refresh/replay path. These controls do not replace application
claim/receipt fencing, exact target checks or independent readback.

The following early-handover checkpoint is historical and superseded by
[bootstrap through full setup](#bootstrap-through-full-setup--2-december-2026).
Permanent authentication then had a separate read-only probe and audit gate. It rebuilds the exact
candidate from authenticated user/group/role/key receipts and the operation-derived immutable Vault
version, digest and public key. The automation identity and public key must differ from both temporary
accounts and bootstrap material. The probe uses only that permanent key to read the actual child,
home region, assignments and key inventory; both returned SDK clients must retain the exact permanent
signer. Evidence stores a candidate digest and timestamp rather than contact routes or private bytes.

Probe I/O runs outside SQL. Publication rechecks the locked operation revision, current intent,
approval/handoff and candidate; a late result cannot reopen cancellation or an unresolved mutation.
The audit revision orders success and failure even when their clocks coincide. Recovery-password
custody and non-automation child writes require that the newest authenticated observation for
the same intent, approval and candidate was successful; a later failure blocks earlier success. Read-only receipt reconciliation remains possible while new
writes are paused. This gate uses existing audit/operation rows without another table or step protocol.
The runtime must freshly probe and compose downstream child writers from the returned permanent
client; stored evidence alone does not prove the signer selected by an arbitrary mutation callback.

The matched laptop API, assets and worker are installed on 8445. The held setup runner uses the
permanent signer for downstream recovery, owner and baseline steps. Actual child password
authentication, effective Console policy, exact temporary-access retirement and final registry
activation remain pending.

Independent source review closed workspace-crossing, mutable-handoff selection, duplicate native
queueing, unsupported SDK arguments, request-only SCIM projection, executable policy/return override,
and lower-transport replay findings. Redirect regressions use real case-insensitive response headers
and an unguarded finite-redirect control, so a rejected3xx is not mistaken for tested redirect
handling. Provider errors are suppressed before private network values can reach a caller's traceback.
At this targeted source checkpoint, the backend complete-source unit gate passed4,251 tests with
95.0672% line coverage across248 modules and no failures, errors or skips. Fifteen disposable
PostgreSQL cases passed. Inline documentation, Ruff, design-document links, publication and secret
checks passed. This is backend/component evidence, not a complete milestone or deployed UI receipt;
frontend/browser and full integration qualification are still required with the composed runtime.

Signer review also closed cross-operation Vault selection, mailbox-bearing proof, unchecked returned
clients and operation-history contract-version selection. Focused units and disposable PostgreSQL
cover proof tampering, wrong signer, failure ordering, in-flight cancellation and public history.
These are foundation qualifications, not completion of the remaining signer, recovery, baseline and
registry orchestration. The simulator-only publication/enrollment triggers must not be bypassed or
fed fabricated simulation receipts to register real identities.


### Conditional writes and pending registry source follow-up

Approved non-prod canaries qualified the actual conditional operations independently. A description-only
PATCH to an inactive, unassigned SignOn policy succeeded with its current SCIM `meta.version`; a
stale version returned HTTP412 and left the description unchanged. A separate inactive user with
all credential capabilities disabled, no password, no API keys and no groups rejected stale-version
DELETE with HTTP412. Deletion using its current version returned HTTP204. Independent reads
confirmed both exact canaries were removed. Existing accounts and policy assignments were unchanged.
The client received SCIM version metadata rather than an HTTP ETag; no wildcard compare token is
accepted by the adapter. Qualification receipts remain private.

Oracle documents [conditional user deletion](https://docs.oracle.com/en-us/iaas/tools/oci-cli/latest/oci_cli_docs/cmdref/identity-domains/user/delete.html).
These canaries qualify conditional description updates and account deletion, not whether an API-key
attachment changes the containing user's version. Keep external changes to the temporary accounts
paused during the first-child cleanup. Positive native and SCIM inventories plus an independently
readable permanent-account anchor must corroborate absence; two ambiguous404 responses are insufficient.

The password probe is separately claimed. It reads the exact operation-owned Vault version, performs
one immutable-GUID authentication and retains a nonsecret receipt before subsequent reads. The
password-set timestamp is captured before authentication. Receipt reconciliation checks it against
the later observed timestamp and holds if the read fails or differs, without another authentication.
An already verified step returns its retained receipt; final cleanup must freshly recheck password
state before retiring temporary access. Timestamp readback does not prove instantaneous detection
of every concurrent reset. The timestamp is an explicitly requested,
read-only [Oracle password-state attribute](https://docs.oracle.com/en/cloud/paas/identity-cloud/idcsa/op-admin-v1-users-id-get.html).
This proves the exact password only; Console network/MFA enforcement still needs the first-child pilot.

Migration0039 admits the recovery Console and password-verification steps. Migration0040 permits an
observed real child and reserved owner to be registered together as pending, with no invented native
owner identity or active access. The immutable registration event, exact creation event, owner
reservation and current frozen intent must agree. Replay preserves the original child, association,
audit and registration time. An unsuccessful local registration preserves the cloud receipt and
holds handoff for local recovery. Native continuation can be enqueued in the same transaction as the
verified cloud result. Active OCI publication remains blocked until completion is qualified.

Migration0041 reserves OCI worker audit, step, registry and membership writes to the existing worker
capability. API permission to append human audit does not permit manufacturing worker proof. Both
old and new membership parents are checked; absent parent context fails closed. It adds no login,
secret or privileged function. Disposable PostgreSQL tests cover pending registration, exact replay,
reservation conflict and a restricted API role attempting to forge an OCI outcome.

The operator confirmed USD in OCI Billing after the read-only billing API returned404. Private
qualification binds that confirmation to the exact parent. Creation freezes the qualified currency
and resource environment; an authored baseline with another budget currency is rejected. This
confirmation neither selects a budget amount nor qualifies another subscription's currency.

OCI also rejected a synthetic `.test` user contact during the isolated qualification. The operator approved the existing activation mailbox as the Oracle contact for all three pilot
account purposes. The frozen activation policy determines that Oracle contact, while the intended
owner identity and captured Atlas invitation route remain unchanged. Welcome notifications remain
suppressed and ordinary Atlas email remains disabled. It must never silently substitute another
address. Production retains the exact intended owner contact under its no-override policy. The qualification canary used a reserved
example-domain contact with notifications suppressed and was deleted.

These are targeted source and live canary qualifications. Final credential publication and the
user-stepped child pilot remain pending. The installation preserved the saved 8443 listener.
These canaries did not create, import or delete a child tenancy.


### Recovery password and orchestration qualification follow-up

The approved Default-domain password canaries exposed two concrete integration requirements.
This subscription's domain rejects passwords longer than40 characters; generated recovery material
now contains36 characters. Creating a user with a known password sets `mustChange=true`.
The dedicated UserPasswordChanger PUT returned200 and independent reads showed `mustChange=false`,
`expired=false` and a changed password-set timestamp. Passwordless creation also supplies an initial
password-set timestamp, as independently observed. The changer response identifies the exact SCIM
user GUID, but its OCID and version must not be treated as the User resource's native ID/version.
A stale password-change request returned400, so conditional password-change semantics remain
**unqualified**; the installation is still claim-once, with no automatic resend after uncertainty.

Explicit `passwordState:User:mustChange`, `passwordState:User:expired` and
`passwordState:User:lastSuccessfulSetDate` leaf projections are required. Requesting only the
extension container omitted these returned-on-request values. The source now requests each leaf.
These are actual metadata observations; they do not establish a password-authentication success.

The isolated account had no explicit groups, app assignments, resource grants or API keys.
After password replacement, PasswordAuthenticator returned a sign-on-policy denial, including with
Console context. No domain policy or account privilege was broadened to get a success. All exact
canary accounts were deleted and absence verified. The subsequent actual-child machine checks
also returned HTTP 401. The operator separately reported recovery Console sign-in from an approved
source, denial outside approved sources, and continued MFA for another administrator.

The 1 December setup order below is historical; its early signer handover is superseded by
[bootstrap through full setup](#bootstrap-through-full-setup--2-december-2026). That composition
ordered automation user/group/role, Vault key preparation/upload, independent permanent-key
authentication, recovery custody and user/group/role, one separately
receipted password installation, the Console rule graph, owner grants and the frozen baseline.
The operator approved proceeding without an automated password login. Before owner provisioning
and after baseline application, the source requires a verified scoped password PUT receipt, exact
Vault `CURRENT` reference and pinned installation digest, the active bound recovery user,
`mustChange=false`, `expired=false`, and a password-set timestamp within the original installation
window. This proves installation readback. The interactive sign-in result comes from the operator.
The original automated failures stay in audit history. A receipt-free `OCI_SETUP_NOT_REQUIRED`
disposition is limited to the obsolete `oci:verify_recovery` step and bars later receipt or
verification publication for that attempt. The operator directed Atlas to preserve the installed
password and omit a supplemental Atlas audit event for the manual test. The 8445 update installed
on 1 December 2026 recorded the retired requirement as **Not required**. That earlier composition
returned only the permanent signer for downstream child effects; the current setup retains bootstrap.
Receipt reconciliation can restore a previously authenticated permanent client without resetting an
unknown mutation or using retired bootstrap credentials. Verified receipts alone are not a fresh
completion proof. Each confirmed cleanup run or resume rereads the complete pinned baseline,
current credential state, grants, Console assignment and key lifetime. Within an uninterrupted run,
exact observations can be reused as described below; a human hold starts a new verification pass.

The current-step retry handles only authenticated accepted receipts, exact Vault request/commitment
lookup, OCI observation or local pending registration. Unknown child writes without receipts need
owned manual settlement. An unfinished readback is held visibly instead of leaving a completed
native job behind a progress spinner. UI polling preserves typed handoff IDs and the complete
original command across an unedited transport retry; OCI child IDs are read-only and simulator
autofill stays simulator-only. The pending registry interval remains a machine wait.

### Optional laptop API and worker composition

The optional 8445 composition builds against a checked settings snapshot and the exact approved
development parent signer. The private configuration pins its user OCID and API-key fingerprint.
Parent discovery, Organizations and Vault share the loaded parent identity within each graph.
The native worker is bound to the private installation state, workspace queue and loopback worker
database URL. It receives no MFA directory. The installed checkpoint registers creation. The
updated laptop source also registers the signing-key and recovery-password tasks. The official
launcher sets `OCI_HEADER_PARSING_ERROR_MAX_RETRIES=0`. Sanitized startup failures hold creation
routes while preserving local recovery sign-in. Disabling creation blocks new onboarding writes
and permits authorized read-only reconciliation of retained evidence. Registered credential
obligations remain independently governed. [Laptop composition runbook](../how-to/laptop-oci-development.md#optional-laptop-creation-composition)

The first manual child checkpoint stopped at verified handoff. A later installed checkpoint used
`oci_creation.setup_operation_id` and `oci_creation.setup_tenancy_ocid` to qualify one child. The
current source removes both settings and the finalization allowlist. Eligibility comes from the
authenticated creation receipt for the exact operation and a child distinct from the parent.
Multiple pending children in the same workspace can independently qualify. Operation details and
the readiness projection retain their exact operation IDs. The follow-up is installed on 8445.

For a historical `oci_qualification` operation, **Verify handoff** refreshes read-only proof and
moves that operation to `onboarding_review` with new audit evidence. **Start setup** still requires
the responsible administrator's approval for the exact child and any conditional retirement consent.
The approval records `cleanup_confirmed=true` only for explicit consent. Earlier setup-only approvals
omit the field and remain readable with its default `false`. Finalization retains fresh authority,
replacement access and exact temporary-target checks for each operation.
[Operator procedure](../how-to/laptop-oci-development.md#existing-child-setup-qualification)

The fresh bootstrap check reads the exact native **Administrators** membership and the selected
user's Oracle identity extension `appRoles` for the effective **Identity Domain Administrator**
role on `IDCSAppId`. An empty filtered Grants response alone cannot establish absence where OCI
still reports the exact effective role. Missing key, membership, role or exact scope holds the
handoff. The operator corrects the same child and temporary user, then verifies the existing
handoff again. The installed current-child checkpoints and next rollout are recorded in the
[real OCI test manifest](../how-to/real-oci-test-manifest.md#existing-child-setup-qualification).

In the earlier one-child checkpoint, the native worker verified owner provisioning, owner grants
and all ten baseline resources. It
reconciled the first accepted tag through an exact-ID GET after the strict URL encoding fix,
without sending another create. Fresh independent reads verified the owner and grants, all ten
baseline bindings and values, the unchanged recovery installation against Vault `CURRENT`, and
both still-active temporary accounts. At that checkpoint the child held at `oci_pilot` with pending
registration and no queued work. An exact eligible operation with prior cleanup approval can offer
**Finalize setup**. The responsible
administrator reviews the temporary targets and gives fresh cleanup consent. That action queues
finalization. The worker then independently rechecks readiness before cleanup and again before
publishing Active. The ordinary OCI password disclosure and hosted qualification remain pending.

The retirement source now admits four typed journal steps in a fixed order: remove the exact
bootstrap API key, delete the bootstrap user, delete the activation user, and schedule the
original bootstrap secret for deletion. Each step retains its acknowledgement before an
independent absence or schedule read. An acknowledged step can resume by readback; a missing
acknowledgement remains held for owned manual settlement. Verified key absence is retained before
deleting its user. Unexpected API keys on either temporary user block account deletion. A fresh
positive management check precedes each step, and a separately composed transactional authorizer
must recheck management readiness in `oci_finalize` before dispatch. Missing wiring denies cleanup.
Migration `0043_oci_retirement` admits those step keys. The laptop source wires the runner and
transactional authorizer. Both the migration and this composition await installation on 8445.

The signing engine commits a staging-dispatch checkpoint before custody egress. After a crash,
it only reconciles the exact operation-bound candidate; an absent candidate cannot authorize
another allocation. The simulator and the OCI adapter implement this read-only lookup. The OCI
adapter is wired in laptop source and live rotation qualification remains pending.
The installed checkpoint advanced the laptop database to `0042_oci_recovery_install`
while preserving public-table row hashes and the 8443 listener. No work was queued or nonterminal
before creation was enabled. Enablement made no live OCI mutations. Subsequent verification found
OCI baseline v1 already published. Admission reads the latest published recipe independently of the
legacy `org_workspace.current_baseline_id` pointer. [Installed checkpoint evidence and correction](../how-to/real-oci-test-manifest.md#installed-8445-first-manual-child-checkpoint)

The 1 December 2026 organization directory hotfix is installed on 8445. It aligns the response
contract with the mounted OCI workflow while preserving the published baseline and workspace data.
[Targeted hotfix evidence](../how-to/real-oci-test-manifest.md#organization-directory-hotfix-on-1-december-2026)

The creation-preflight follow-up installed on 8445 records a durable no-effect hold when validation stops a native
delivery before any dispatch claim or Vault write. **Retry creation** (`retry_creation`) is limited to the existing
operation with authenticated worker evidence, no persisted step or external effect, and a current
responsible administrator grant and write policy. The retry uses the original operation and pinned
intent. It records the distinct `retry_creation` audit step. Existing `retry_oci` clients retain the
reconciliation path and cannot invoke the initial send with that command. Native redelivery of a held
operation returns before key preparation. The new command cannot resend a claimed create or retarget
the published baseline. The earlier 8445 job remains failed. It stopped before creating a Vault
credential or sending a child request. An audited SQL-only transition placed the existing operation
in `needs_attention` with `oci_preflight`, without enqueueing work or calling OCI. The responsible
administrator can reload the same operation and explicitly select **Retry creation**. Actual child
creation remains pending. [Observed preflight evidence](../how-to/real-oci-test-manifest.md#creation-preflight-follow-up)

### First-child recovery and password replacement

The integrated first-child pilot remains unmounted. For the current child, the operator explicitly
approved the manual credential exposure, reported the interactive checks and directed Atlas to
preserve the installed password without a supplemental manual-test audit event. In the earlier
integrated-pilot design, while a child is held at
`oci_pilot`, the operator reads the initial recovery password (V1) from the exact
credential in the OCI Vault Console. The operator verifies recovery sign-in from an approved
source, denial outside the approved CIDRs, and continued MFA for another administrator. These
checks establish interactive behavior for that child. The password is replaced before it becomes
the final recovery credential. [Operator procedure](../how-to/laptop-oci-development.md#first-child-operator-recovery-procedure)

For future rotation the operator accepted successful installation and exact readback as the
verification requirement. Atlas stages an undisclosed Vault candidate, pins its version and digest
to the exact recovery subject and worker operation, and requires a successful password PUT and
matching user/password-state readback. The readback binds the installation to the observed password
timestamp and exact user revision before conditional promotion to Vault `CURRENT` against the
expected prior version. This evidence does not establish a machine login. A different OCI
administrator's reset in the same indistinguishable write window can still defeat attribution of
the observed password state to Atlas's PUT. The operator accepted that concurrency limit. An
uncertain write holds the original attempt, blocks disclosure and promotion, and cannot resend the
PUT. The current child's existing password stays unchanged.

Fresh reads of the Console policy graph, applied baseline and permanent signer must qualify
retirement. Only after the checks pass may Atlas retire the exact bootstrap API key, bootstrap
account, activation account and bootstrap Vault secret. Normal Atlas password disclosure remains
disabled until four-hour rotation is qualified for the real child.

The [OCI recovery-password adapter](../../backend/src/otm/providers/recovery_password_oci.py)
implements the existing Vault and target protocols. It binds the candidate to its exact worker
operation and content digest. The password write requires final `CURRENT` and claim-authorization
callbacks and fails closed when they are absent. The new receipt journal retains the accepted PUT
acknowledgement before independent password-state readback. The source also includes existing
credential registration, OCI management runtime and the signing-key rotation adapter. These pieces
are wired in the laptop source. Deployment and live qualification remain pending. Migrations
`0043_oci_retirement`, `0044_oci_management` and `0045_oci_credentials` remain unapplied on 8445.

The source pilot contracts bind the original V1 reference, child and Console graph to a single
start and a four-hour remediation deadline. A retry cannot extend that deadline. The completion
report requires three distinct, timestamped operator observations, a different administrator for the
MFA check, and confirmation that the test session is closed and cleanup is confirmed. A stale or
late report cannot authorize retirement. These contracts validate reported evidence against the
supplied context. The controller must authenticate that context, persist the original start and own
the remediation deadline even if the operator abandons the pilot. Those integrations remain pending.

Separate offline signing-key rotation tests cover the no-resend fence for an already dispatched old-key
retirement. If the old key is still visible, the engine holds the step. Later verified absence and a
successful permanent-signer probe can reconcile it without a second DELETE. This does not qualify
the first-child four-target retirement workflow, which remains pending integration and live execution.


### OCI finalization database qualification

Migration `0046_oci_management_guards` extends the existing enrollment and activation triggers
for the OCI workflow. Initial bindings, connection, recovery versions and signing metadata must
match a protected worker genesis, the current creation intent, exact reserved child, original Vault
references and the complete pinned baseline receipt set. The existing simulated enrollment and
subsequent update guards remain in force. Activation requires the original finalization consent,
four exact retirement receipts and the matching active owner; the transaction publishes completion,
registry, ownership and reservation release together. No raw credential material enters PostgreSQL.

Disposable PostgreSQL coverage runs production registration and activation under the laptop
worker's grants, including enrollment after the original key's preparation date, final-insert
rollback, missing-source and missing-cleanup rejection, and credential reservation release.
Synthetic provider receipts isolate these database contracts from cloud acceptance. The existing
recovery password is registered by reference and is not reset or replaced during finalization.
Live qualification status is recorded in the [OCI test manifest](../how-to/real-oci-test-manifest.md).


### Bounded finalization verification

The finalizer verifies the complete pinned baseline once per uninterrupted confirmed cleanup run.
A hold or restart discards this observation. Its original timestamp and protected evidence reference
remain separate from access readiness; refreshing access never makes the baseline observation newer.
The observation is bound to the exact operation, intent, cleanup consent, management genesis, child,
pinned baseline and permanent signer. Any context change holds the operation.

Credential reconstruction and complete baseline observation have a 120-second deadline. Only
after that observation passes does the separate 30-second access-readiness window begin, before
the access reads. That pass rechecks the IAM policy and live child binding. The baseline retains
its actual earlier observation timestamp; completing slow baseline reads cannot mint fresh access
evidence or extend the retirement window. Both phases retain the original revision, consent and key.

Within one verification pass, identical reads with identical projections share an observation.
Returned data is copied per consumer; errors, writes and deletion readbacks are not cached. Baseline
objects share one parent/child scope check while retaining each object's ownership, content, lifecycle
and version checks. No shared quota tracker or fixed waiting period is introduced.

Before each cleanup write, the existing journal reauthenticates current database authority and the
exact target. Access readiness expires after 30 seconds. Expiry rereads permanent identities, grants,
credential state, Console policy, the pinned IAM policy and live parent/active-child scope, without
repeating quota, budget or tag reads. A verified step carries the same observation time only across
its exact claim/result revisions. Acknowledged requests reconcile by readback without another send;
unknown effects remain held. Final uncached absence and Vault scheduling reads precede atomic
activation. Run-local observations are cleared on every exit.

Before the next retirement step, readiness aged 20 seconds triggers that same access refresh, leaving
headroom for claim and egress validation. This does not extend the hard 30-second write gate or reset
an existing claim, accepted receipt or unknown effect.

An authenticated bootstrap-user `NOT_SENT` outcome leaves the user's prior key-absence check in
scope. A subsequent guarded attempt retains the original refusal evidence and verified key step.
The prefix omits a user-scoped key reread only when deletion may have started or was accepted.

Disposable PostgreSQL cases exercise the complete four-step path, access expiry, changed revisions,
pre-send expiry and lost acknowledgements, including bootstrap-user reconciliation after key deletion.
Live qualification and measured request counts are tracked in the
[OCI test manifest](../how-to/real-oci-test-manifest.md#finalization-request-reduction).


Temporary-account retirement uses Oracle's `forceDelete` option on the exact handoff-bound user
to request removal of that exact user and its references, including group memberships and role grants.
Only these two temporary-user DELETEs omit `If-Match`: the qualified conditional request was
rejected during UsersGroup cleanup, while the request without that header succeeded. This is the normal qualified request shape, never an
automatic retry or fallback after a failed send. Permanent identities, additional API keys, child/domain identity,
cleanup consent and durable no-resend guards remain enforced. Forced deletion does not select
groups or other users for deletion. Before each forced deletion, preflight checks the exact native/SCIM group membership,
matching built-in role grants, app-account references, inverse group ownership and manager references,
and complete credential inventories. Missing required metadata, incomplete pagination or mismatched references hold. The operator also
inspects both exact temporary-account references before an approved manual recovery of an already
rejected request. These bounded inventories do not claim exhaustive discovery of every possible
server-side relation. A documented pre-effect rejection,
correlated to the exact scoped request and independently confirmed unchanged account state, can
support one audited successor attempt; an ambiguous or lost response cannot. Rejected attempts
and their immutable audit events are retained. A source/unit test cannot qualify live acceptance
of the force-delete option or establish exhaustive discovery of every server-side reference.


### Owner identity and Oracle welcome notifications

New OCI creation intents freeze the `email-1` owner profile at admission. The owner username is
its original organization email, independent of delivery redirection. All eight user capabilities
are enabled for that owner; Atlas does not create API keys or other credentials merely by enabling
their capabilities. Automation remains API-key-only and recovery remains Console-only. The owner
create request permits Oracle's welcome notification; the operational accounts suppress it.

The primary work email is selected by the guarded Oracle contact route. Development and staging
use their approved redirected contact; production rejects overrides and uses the original owner
email. Readback requires exactly one matching primary work email and permits nonprimary addresses.
A create acknowledgement does not prove invitation delivery. The identity domain must enable its
Welcome notification, and live recipient routing must be qualified before enabling a new
non-production owner setup. The current laptop exact-operation binding remains on its completed
child; it must not be advanced to another child until that qualification passes. This is an
operator qualification gate, with no additional end-user UI or invitation workflow.

Already-accepted intents without this profile retain their original username, capabilities and
notification behavior. Their immutable bytes, receipts and audit history are preserved. Reads and
completed-operation replay do not resend welcome mail. Updating an existing account does not
resend the create-only Oracle notification; correction and invitation of a legacy owner require a
separately approved, account-bound procedure.

Fresh temporary-user reference checks are point-in-time checks. Because `forceDelete` is not an
atomic conditional graph operation, a concurrent OCI administrator could attach a new reference
between inspection and deletion of the same approved temporary user. Atlas never broadens the
target to another user or deletes a group. Unknown outcomes remain held without automatic resend.


### Asynchronous creation polling

An accepted child creation can take many minutes. Atlas polls the exact retained work request every
30 seconds for up to 60 observations (about 30 minutes of nominal polling, plus request and queue
latency). While it is ACCEPTED, IN_PROGRESS or CANCELING, the worker verifies the work ID, expected
parent compartment and CREATE_CHILD_TENANCY operation without fetching the full parent inventory.
After SUCCEEDED, complete parent/organization discovery and the exact CREATED child resource,
active lifecycle and requested name are required before binding the child or advancing setup.

Known network failures, HTTP 404/408/429, HTTP 409 IncorrectState/LockConflict and 5xx except
501 remain in progress within this same budget. HTTP 401/403, unknown HTTP-less errors, TLS
failures, other 4xx, HTTP 501, a confirmed failed/canceled work request, or known immutable-link
failures hold immediately. Exhaustion holds for a read-only operator retry. None of these paths resubmits
creation, generates a new request key or interprets failure to read as proof that creation failed.
Safe diagnostics retain status and operation classification while excluding provider bodies.

If a successful child result is recovered after an earlier observation hold, authenticated pending
registration resolves that hold into activation/bootstrap handoff. Both first registration and exact
replay validate the frozen intent, child, owner reservation and immutable worker audit. Existing
children, pending owner IDs and all prior creation/error audit records remain unchanged. Handoff,
setup and finalization consent remain separate; verified creation does not authorize setup writes.


### Propagation backoff during child setup

Read-only handoff, bootstrap authentication, permanent-signer probes and post-acknowledgement
resource verification allow six attempts with equal-jitter waits capped at 1, 2, 4, 8 and 16 seconds.
Each wait is uniformly selected between half and all of its cap; successful reads have no delay.
The caps add up to at most 31 seconds of waits plus provider request latency for one
verification check; they are separate from the asynchronous creation work-request polling window.
A check can contain multiple GET/list requests. It does not restart a completed setup phase or
reapply the baseline. Missing assignment, exact-key visibility and pending object state may be
retried; returned foreign identities, binding/content mismatches, invalid metadata and TLS failures
stop immediately. Read-side HTTP 401/403/404/408/429, HTTP 409 IncorrectState/LockConflict,
5xx except 501 and known SDK network failures may retry.
A genuinely wrong key or missing grant therefore still holds after this bounded visibility window.

The custody-readback follow-up uses eight attempts with equal-jitter caps of 1, 2, 4, 8,
16, 32 and 64 seconds. At most 127 seconds of waits, plus request latency, apply to one custody
reconciliation group. Other read groups keep the six-attempt default. Exact-version material reads
keep one ownership metadata check and one bundle read. A single-page create reconciliation keeps
the name inventory, metadata before and after version inventory, and the exact digest-checked
bundle. The original mutation remains outside the retry callback. [Read retry audit](oci-read-retry-audit.md)

Repeated reads use the same frozen targets. Post-acknowledgement readback also uses the original
accepted mutation receipt. The mutation callback is outside the retry closure. Unknown mutation outcomes remain held without a resend.
Each delayed bootstrap, handoff, signer or resource read rechecks current authority and operation
revision before obtaining credential material or issuing provider reads. Network calls and waits
occur outside SQL transactions. Cancellation, changed scope or revoked authority stops another
probe. No shared quota tracker, additional coordinator, database journal or fixed inter-step sleep
is introduced.

Handoff failures retain only a closed failure category and optional HTTP status in worker evidence,
after either a definitive failure or exhausted retry. They exclude provider messages, URLs,
addresses, authentication headers and secret material. Omitted fields preserve historical audit
bytes; successful handoff evidence cannot carry failure diagnostics. Previous historical read
failures without those diagnostics cannot retrospectively be attributed to propagation alone.

The [read retry audit](oci-read-retry-audit.md) inventories preflight, checkpoint and finalization coverage, including per-group cache invalidation and the single-owner SDK retry policy.
