# Laptop development against non-production OCI

Approved 14 November 2026: continue running Atlas/API/workers and Rancher PostgreSQL on the laptop,
while real OCI adapters use a dedicated named API-key profile in `~/.oci/config`. Hosted staging and
production use OKE workload identity. No browser login or session-token flow is required for laptop
development. These are explicit selections, not fallback authentication methods.

## Resources and ownership

The non-production tenancy has sibling **development** and **staging** compartments. Each environment
keeps one compartment, without further application subcompartments. Development needs only its own
application Vault and software-protected key and managed test children; its database/queue, MFA custody and application
processes remain local. Staging retains the full OKE/managed PostgreSQL platform and its separate
application and database-provisioning Vaults. Production remains in a separate tenancy.

Development and staging children come from the same non-production parent. Each instance's own
PostgreSQL inventory is authoritative for the children it manages. There is no global child registry,
new cross-environment collision service or additional environment-label approval gate. Existing
registered-target, parent/child, credential-binding and destructive-action checks remain unchanged.
Use separate test children in normal operation and do not intentionally import one child into both
instances. Baselines, operations and credentials remain independent through their databases and Vaults.
Tags/names are useful labels, not a new authorization mechanism.

## Explicit application settings

The public `backend/config/development-oci.application.toml` is a synthetic template, not an active
configuration. Relevant fields are:

```toml
environment = "local"
provider_mode = "oci"

[testing]
email_override = "developer@example.test"

[oci]
auth_method = "api_key_profile"
region = "us-ashburn-1"
tenancy_ocid = "ocid1.tenancy.oc1..synthetic"
config_file = "~/.oci/config"
profile = "ATLAS_DEV"
```

Keep actual OCIDs and private operator settings outside version control. The email override is
mandatory for laptop OCI mode even when SMTP is disabled: OCI-generated activation/contact messages
must also reach the testing administrator, not the employee represented in organization data.
`environment="local"` selects the laptop execution profile; `provider_mode` independently selects
simulated versus real OCI effects. Existing local installations default to `simulated` with no OCI
configuration and continue unchanged. A development OCI profile is not a hosted staging release.

Hosted candidates select `auth_method="oke_workload_identity"` without `config_file` or `profile`.
API-key authentication in staging/production, OKE authentication in local mode, OCI settings in
simulated mode and OCI mode without settings are rejected before constructing clients.

## Named OCI profile

Supply the local application's public signing key to operator bootstrap, which owns its OCI registration. Put a complete `[ATLAS_DEV]` API-key section in the private OCI configuration file.
The section must explicitly provide `user`, `tenancy`, `fingerprint`, `key_file` and `region`.
An optional `pass_phrase` supports an encrypted PEM. It must not rely on credentials inherited from
`[DEFAULT]`. Other profiles may coexist in the same file and are not selected by Atlas.

Use an absolute or `~/` path to the config and private key. Files must be current-user-owned,
regular, nonempty, no larger than 64 KiB, single-linked, and inaccessible to group/others; use mode
0600. Symlink leaves, relative paths and `..` traversal are rejected. Atlas never writes or fixes
permissions on these files. The 14 November source checkpoint used synthetic profiles.

`platform_identity(settings)` validates the complete application profile, selects the exact named
section, checks its tenancy and region, and constructs a real SDK API-key signer. Only known signer
fields reach the SDK; profile-controlled endpoints, debug logging, session tokens and alternate auth
selectors are rejected. Config/profile/key failures return only `OCI_AUTHENTICATION_UNAVAILABLE`;
there is no browser prompt, DEFAULT profile, instance-principal or simulator fallback.

`configured_vault_reader(settings, scope)` uses that identity with the same guarded reader used by
OKE. Vault region must agree before private files are read. The local platform profile is for its
approved Vault/parent operations; child calls still use each registered child's automation credential.
An application admin login and a platform SDK identity are separate authorities.

## Development laptop enrollment policy

The optional bootstrap `local_app_iam` input owns the signer, group, membership and public
signing key. Supply the verified Default domain OCID and public PEM in the private bootstrap
inputs. The development infrastructure root owns the existing tenancy-root
`otm-development-localapp` policy. It verifies the exact signer group through a same-tenancy,
metadata-only SCIM lookup and holds the two approved enrollment and two Organizations inventory
grants. The signer has `use groups` and `use users` throughout the tenancy, including updates.
Atlas independently checks the development app group and its exact GUID before changing membership.

`application_create_federated_users` is false by default in the infrastructure input.
The separately approved private development value preserves the existing Default-domain
`CreateUser` grant. Atlas supplies the federated-only, notification-suppressed request and
has its own private `create_users` switch. Parent tenancy creation and deletion require
separate qualification. [Runtime policy ownership](terraform-state-bootstrap.md#runtime-application-policy-delegation)

## Development infrastructure through GitHub Actions

The approved development target is a compartment named `otm-development`, directly under the non-production
tenancy. The laptop profile remains private and is used for laptop SDK calls and approved operator
bootstrap. [Development infrastructure](../engineering-design/26-administrator-sso.md#development-terraform-ownership)
is the single Terraform build after local bootstrap. Terraform owns the OTM-created compartment,
state bucket, GitHub authentication and trust, scoped IAM, and shared domain setting in the
local bootstrap, then the Vault, software key, Atlas app, assignment group, group-to-app grants,
policies and rules in the environment root. The existing upstream corporate identity federation
is the external configuration. Atlas manages individual membership in its app-only group.

The Terraform source declares the bootstrap and environment resources. Review exact existing IDs,
ownership and effective IAM before a live apply. The current 8445 app keeps its existing
configuration until a separately approved cutover.

1. **Verify the target before requesting approval.** Independently check the named profile's
   principal, tenancy, region, namespace and the intended compartment name and parent. Bootstrap
   owns the compartment. Match an existing compartment by its exact ID and reconcile the
   Terraform state before approval to apply. The shared Actions renderer
   currently accepts `us-ashburn-1`.
2. **Bootstrap state with separately approved operator authority.** Use
   `infra/environments/development/bootstrap` with an explicit absolute owner-only local backend
   path and private tfvars. Supply `oci_profile`, `hosting_compartment_ocid`, and a `target` object
   containing `environment = "development"`, `tenancy_ocid`, `object_storage_namespace` and
   `region`. Supply `github_identity_domain_ocid`, `github_repository` and `github_delivery`
   in private `github-policy.tfvars.json`. Verify the repository and owner IDs, identity domain
   and tenancy. Use the [existing exchange transition reference](terraform-state-bootstrap.md#github-exchange-client-rollout)
   to preserve the current App without importing it. Keep the plan's scope to the intended
   compartment, private bucket and approved identity/IAM foundation.
   Preserve the bootstrap state privately. With `OTM_DEV_BOOTSTRAP_DIR` set to the absolute,
   owner-only directory containing the private `bootstrap.tfvars.json`, prepare and inspect a plan
   from the repo root:

   ```sh
   terraform -chdir=infra/environments/development/bootstrap init \
     -backend-config="path=${OTM_DEV_BOOTSTRAP_DIR}/bootstrap.tfstate"
   terraform -chdir=infra/environments/development/bootstrap plan \
     -var-file="${OTM_DEV_BOOTSTRAP_DIR}/bootstrap.tfvars.json" \
     -var-file="${OTM_DEV_BOOTSTRAP_DIR}/github-policy.tfvars.json" \
     -out="${OTM_DEV_BOOTSTRAP_DIR}/bootstrap.tfplan"
   terraform -chdir=infra/environments/development/bootstrap show \
     "${OTM_DEV_BOOTSTRAP_DIR}/bootstrap.tfplan"
   ```

   Bootstrap covers the compartment, private versioned `otm-development-tfstate` bucket,
   scoped GitHub IAM, exchange trust and shared non-production signing-key setting. A fresh
   exchange client requires separate provider qualification. Reconcile existing objects by
   immutable ID before applying. The `infrastructure` component keeps the historical state key
   `custody/development/terraform.tfstate` and saved-plan prefix
   `infrastructure-plans/development/custody/` to preserve state history and existing IAM scope.
   If custody was ever applied with the older local
   backend, stop and review state migration before initializing the new backend. Bootstrap also
   owns the `otm-development-github-infrastructure` policy as `oci_identity_policy.github_infrastructure`. To adopt an existing
   policy, verify its identity and statements, back up the current private local state, then run
   `terraform import` against the initialized bootstrap backend with both private variable files
   and the existing policy OCID. Require a zero-change plan once the imported policy's live
   statements match the source. Review and approve any scope correction as a separate IAM update.
   OCI policy names are immutable. Replacing a policy requires separate approval.
3. **Qualify the protected `development` GitHub Environment and bootstrap trust.** During the
   authorized maintenance window, temporarily remove the development Environment required-reviewer
   rule for plan and apply. Keep deployments restricted to protected `master`. The five
   required Checkpoint checks and PR-only merge protection still govern changes entering
   `master`. Restore and verify the prior development Environment configuration when the
   window ends. The bootstrap retains its normal reviewer defaults. Hosted reviewer rules
   remain in force throughout the window.
   Verify the existing GitHub token-exchange client by GUID and review adoption of its active trust before rollout.
   Qualify the exact repository, workflow, environment and audience
   `otm-infrastructure-development`. Verify propagation of `ext_workflow_ref` and
   `ext_environment` from signed GitHub claims to the OCI `identityfederateddomainapp`
   principal. Prove the exchanged credentials can reach only the approved development resources.
   Use the named laptop key only on the laptop.
4. **Verify the scoped workflow configuration.** The bootstrap's [GitHub Environment module](terraform-state-bootstrap.md#github-environment-and-protected-inputs) sets
   `OTM_INFRA_IDENTITY_DOMAIN_URL`, `OTM_INFRA_CLIENT_ID`, `OTM_INFRA_CLIENT_SECRET`,
   `OTM_HOSTING_COMPARTMENT_OCID` and `OTM_INFRASTRUCTURE_INPUTS_JSON` as environment secrets.
   When adopting a deployment still using `OTM_CUSTODY_INPUTS_JSON`, reconcile it with the new
   managed `OTM_INFRASTRUCTURE_INPUTS_JSON` input before dispatch. Generate a fresh plan because receipts
   bind the component name. The legacy object prefix retains earlier plan history.
   The candidate source accepts the existing `target` object and an `atlas_sso` object with
   `corporate_idp_id`, the verified upstream corporate IdP SCIM GUID in the selected domain
   (32 lowercase hexadecimal characters). Provide `adopt_group_ocid` only when reconciling the
   exact existing native OCI group. The group and policy bindings come from Terraform.
   The workflow reuses the token-exchange domain URL and fixes the callback to 8445 in HCL.
   Atlas runtime credentials belong outside this input. The compartment policy includes initial Vault
   and key creation in development. Both dispatches share that OCI authority. The planning command
   does not apply the plan. Private saved-plan review, separate apply enablement and the exact
   plan digest govern apply. Verify the compartment policy's application-Vault and cross-environment
   denials. The tenancy-root Identity Domains grant has its own qualification.
   Set `OTM_INFRASTRUCTURE_ENABLED=true` only after approval and setup validation.
   Leave `OTM_INFRASTRUCTURE_APPLY_ENABLED` off until the first apply is separately approved.
5. **Review the exact plan privately.** In **Actions → Development infrastructure** on `master`,
   select `plan`. The plan can write a lock and a saved plan object in the development bucket.
   Plan after operator authorization. For the retired development HSM key, the Terraform
   `removed` block prevents recreation and uses `destroy = false` so it leaves the OCI deletion
   schedule in effect. If the old address is still in state, reconcile its state-only retirement
   separately before reviewing the replacement client plan. Expect no retirement action in that plan. Check that the Vault and software key both have no-op actions.
   The existing reviewed-apply command rejects receipts containing `forget`. Keep apply held
   and reconcile that state entry separately before a future deployment if it remains tracked.
   Terraform does not write application secret values. The separate
   apply dispatch takes the successful plan run ID and reviewed SHA-256 and rejects any delete
   or replacement. Confirm the exact reviewed effects before approving apply. An interrupted
   apply requires state reconciliation and a fresh plan.

Review the complete ownership plan across the bootstrap and development roots. Require the existing group, app
grants, policies and rules to be preserved during Terraform adoption. Review the exact locked
provider behavior, including whether plans and state exclude client credentials and individual
memberships. Qualify the workflow principal's exact Identity Domains permissions separately.
Require the Vault and software key and all unrelated resources to have no changes.

### Development Atlas browser client activation

The 27 November protected development apply created nine resources, including the replacement App.
OCI rejected its group-to-app grant with HTTP 400 while the target App was inactive. The
temporary dynamic group and its Application Administrator role assignment were removed after
that attempt. The original 8445 client carried sign-in until the later cutover.

Reconcile the successful resource writes with the current development state and generate a fresh
protected plan. Terraform's desired state now sets the replacement active so OCI can attach its
group grant. The reviewed change set is one in-place inactive-to-active App update and one
group-to-app grant create for the exact existing development group, in the same plan. Verify
the App and grant addresses, exact resource identities and absence of any other changes.
Preserve the original application, grants and effective access. A fresh active App create
requires its own qualification.
Existing group members may see the new App in OCI after the grant. The running 8445
configuration switches only during the separately approved cutover.

The approved apply and no-change verification used the
[development domain-role binding](terraform-state-bootstrap.md#temporary-development-application-administrator).
For any later apply, use the exact reviewed saved plan with separate apply enablement and its digest. Verify the
replacement's active state, sign-in policies, exact group assignment and preserved original access.
Inspect private plan/state for credential exclusion. Run a fresh plan using the same workflow
principal and record zero changes only if the plan confirms that result. Use the bootstrap's
[named development IAM subject procedure](terraform-state-bootstrap.md#named-development-workflow-subject)
to adopt the current group and role. Reconcile the private state and provider effects before
any retry.

In the protected follow-up, restoring the temporary role re-established the workflow's
`GetCondition` read. The saved plan had 13 managed no-op resources, zero imports and zero
resource actions. Refresh reported only grant metadata changes in `idcs_last_modified_by`,
`is_fulfilled` and `meta`. The group and domain role are currently retained for operational
plans. The subsequent named-policy workflow also confirmed zero resource actions.

During separately approved cutover, deliver the generated secret directly to private runtime
custody. Update the private Atlas client, app and assignment references together and
retain the original configuration for rollback. Test 8445 with a fresh browser and an
existing native OCI session. Atlas manages membership during normal operation. Retire the
previous client only after a separate approval. The saved 8443 review instance is independent.

See the [shared plan and apply procedure](infrastructure-plans.md) for saved-plan custody and
recovery. Development creates no hosted network, compute, database, or child tenancy.

## Development group adoption proof

An authorized protected development plan returned **10 creates, one no-op native group import,
zero updates and zero deletes**. The application Vault and software key had no changes. The
successful `GetGroup` condition matched the exact group name and operator-verified native OCID
inside the existing `inspect groups` statement. Pairing the name with either the target domain
name or the target domain OCID did not authorize that point read. The plan proposed no
membership mutation and did not apply the import or any OCI resource change.

The read-only check also verified the effective assignment GUID against the projected directory
group and found no existing rules, conditions or policies using the proposed names. A separate
empty-state preview of the same root with the adoption input omitted proposed creating all
13 managed resources. Isolated local import previews of the live shared domain Settings and
active GitHub issuer trust each showed no change. The existing compartment GitHub policy
comparison changed its description and substituted the verified compartment name for its OCID;
the operation and resource permissions were equivalent.

An isolated local import preview under the operator identity also compared the original
group-to-app assignment and eight sign-in objects against the proposed rules. The assignment
was a no-op. All three condition predicates, rule results and policy rule sequences matched
the live graph. On first import the released provider omitted the policies' rule lists even
though a projected OCI read returned them. An apparent policy update in such an import is
insufficient evidence of drift. Keep the pilot policies in place during the cutover.

The compartment policy `otm-development-github-infrastructure` covers the Vault, key, state
and reviewed plan objects. Development bootstrap owns the shared non-production
[tenancy-root identity policy](terraform-state-bootstrap.md#domain-owned-github-identity-policy)
`otm-github-identity`. Use the same protected `atlas_sso.adopt_group_ocid` for the operator
metadata check and workflow import. The read qualification left create/update and staging grants
unchanged. Staging trust activation and dispatch remain held. Fresh-group reads before an
operator can pin the OCID remain unqualified. The
[bounded client activation](#development-atlas-browser-client-activation) uses a separately
authorized temporary domain role. Broad or durable SCIM write access remains unqualified.

The 26 November independent security and adversarial reviews covered the three environment roots,
the operator bootstrap, the protected workflow, and OCI provider 9.13.0. Development references
the existing exchange App by verified GUID. The metadata lookup returned its expected identity
and the domain reported zero directly assigned grants, granted AppRoles and allowed scopes. The
GitHub trust retained its exact audience, workflow, repository, owner, branch and environment
bindings. In a separate live test, the local operator created an inactive, unassigned browser
client with the released OCI provider 9.13.0, updated its description and obtained a no-change
refresh plan. The projected API responses and inspected saved plans and state contained no
client secret or secret hash. OCI requires `loginMechanism=OIDC` on update when
`isLoginTarget=true`; the Atlas module sets and reads both fields. Temporary clients were
deleted by verified GUID. The existing pilot and exchange trust retained their identities and
active status. The subsequent protected workflow proved resource creation with a temporary
domain role and stopped at the inactive-target grant. Hosted federation remains open.
See the [bootstrap restrictions](terraform-state-bootstrap.md).

The replacement client was activated and its development assignment and credential exclusion
were verified. The operator confirmed regular SSO on 8445 with an existing native OCI session.
The former manually managed browser App and its two policies were removed after that test.
The protected follow-up confirmed zero planned resource actions under the workflow principal.

## What is implemented and what comes next

The [isolated OCI laptop launcher](../reference/local-application.md#local-oci-provider-development)
already supports the [8445 corporate identity pilot](../reference/corporate-sso.md), using its own
database and private configuration. The launcher can enable scoped administrator enrollment
and reads the pilot's client secret from owner-only local custody. The simulator API entry point
rejects OCI mode. The generic worker entry point selects the dedicated isolated OCI worker when
configured for OCI. Real child setup requires an exact verified handoff and explicit approval.

Open **Parent Tenancy Info** under **Application settings**, or visit `/oci/discovery` after signing in.
The screen is available when the server advertises the administrator discovery capability.
The simulated launcher supplies the same interface from its configured sandbox catalog and
existing simulated region and compartment providers, with a visible simulation notice.
The authenticated navigation acquires one shared observation for the page and its badge.
Use **Refresh discovery** to acquire a new observation. The page shows parent and organization
identifiers, observation time and subscribed regions in READY state, ten per page.
**Unregistered child tenancies** shows only OCI child OCIDs absent from this workspace's
Atlas registry for the configured parent. Its separate ten-item pagination supports large
organizations. A positive count appears beside **Parent Tenancy Info** in navigation; failed
or pending reads have an unavailable count. Neither discovery nor drift imports records,
assigns owners, changes organization data or creates/deletes resources.
Atlas remains the source of truth for its Tenancies list: records enter through reviewed
create or import workflows. Any recorded state, including pending or terminated, suppresses
that exact OCID from unmanaged drift; names never establish a match. A failed cloud or
registry read displays an error with retry, while an expired session requires sign-in.

The first real creation adapter is implemented and mock-tested in
[`creation_oci.py`](../../backend/src/otm/providers/creation_oci.py). It checks a fresh parent
observation, subscribed home region, locally observed name collisions and the frozen mail
route before one explicit `CreateChildTenancy` call with a stable intent key as its OCI retry
token. Submission acceptance does not claim a created tenancy or invent an OCID. An ambiguous
response requires reconciliation, with no automatic resubmission or destructive compensation.
The laptop uses the existing creation routes and an isolated native worker with private OCI creation
settings. This checkpoint is installed and enabled on 8445. Real import and deletion are outside
this path. To author an OCI baseline,
open **Configuration**, choose **New baseline** when empty, enter the
recipe, save and explicitly publish the exact saved revision. No hardcoded recipe is seeded.
A draft alone does not satisfy tenancy-operation prerequisites. Publication records OCI structural
provenance and does not claim live policy grammar, billing-currency or application qualification.
New lifecycle admissions and the independent configuration, access-maintenance, financial-refresh
and check command services require a published baseline for their execution profile before enqueue
or egress. The creation source persists the intent and custody claim, observes the exact child
through its work request, and registers the child and reserved owner as pending before human
handoff. No actual tenancy creation, import or deletion was exercised here.
Global name availability and service-limit admission remain OCI decisions at real submission;
a successful read-only preflight cannot reserve a globally unique name or prove write access.
The source accepts OCI tenancy names of at most 50 characters. Start with a lowercase letter,
use lowercase letters, digits and internal dashes, and end with a letter or digit. Live OCI creation
with a dashed name still needs a manual test. Atlas rejects name collisions it already knows about.
OCI determines global availability. If OCI rejects a name or the create result is uncertain, settle
the original request and its effects before considering another request. Atlas does not rename or
automatically replay the create.
Ordinary Atlas mail remains disabled for this pilot. The separately approved external mailbox is
used for OCI child activation and OCI account contacts only. Live message delivery and notification
suppression still require qualification during the operator pilot.

### Optional laptop creation composition

The creation routes are absent when the private `oci_creation` section is omitted. Composition
requires the exact loopback 8445 origin, a verified parent/organization, approved application
Vault and software-key bindings, confirmed billing currency, and the private recovery Console policy.
Set `local_signer_user_ocid` and `local_signer_fingerprint` in `oci_creation` to the approved
development application signer. The source compares the combined parent tenancy, user OCID and
fingerprint with the actual loaded OCI API signer. The API and worker build their creation graphs
from a checked settings snapshot. Within each graph, parent discovery, Organizations and Vault
clients share that same pinned identity.

The official isolated launcher supplies `OCI_HEADER_PARSING_ERROR_MAX_RETRIES=0` for the guarded
SDK transport. The worker entry point checks the private installation state, loopback database URL
and the dedicated worker credentials. It consumes only the workspace's OCI creation task and
does not receive the API's MFA directory. A sanitized provider startup failure leaves creation
routes unmounted while preserving local recovery sign-in. Invalid private configuration and
custody-path mismatches still fail startup. Setting `oci_creation.enabled=false` blocks new creation
admissions and writes while permitting authorized read-only reconciliation of retained evidence.

The first manual child checkpoint stopped at verified handoff. The development workspace
already has published OCI baseline v1. Review the recipe in **Configuration** before creating a
child. Publish a new version only if the intended recipe needs changes. Creation uses the latest
published recipe and freezes it at admission. The operator can initiate creation, complete human
activation and bootstrap handoff, and request
read-only verification of the exact child, domain, accounts and bootstrap key. The worker can
prepare bootstrap custody, observe the accepted work request and register the exact child and
reserved owner as pending. That first checkpoint used **Setup paused** and preserved both temporary
accounts and bootstrap access until setup and finalization were qualified.

#### Existing-child setup qualification

The earlier installed follow-up used a private allowlist for one operation and child. The current
source removes both `oci_creation.setup_operation_id` and `oci_creation.setup_tenancy_ocid` from the
settings schema. Remove those entries from private configuration when migrating to this source.
The change is installed on 8445 and those private fields are absent.

Each created child qualifies through its authenticated creation receipt, bound to its own operation
and distinct from the parent. An operation held at `oci_qualification` needs a fresh **Verify
handoff** to enter review. Verify the exact child, Default identity domain, two distinct temporary
accounts, app-provided public key, native **Administrators** membership and effective **Identity
Domain Administrator** role for the bootstrap account. Review **Temporary access to retire** and
give the required consent before **Start setup**. Finalization rechecks the operation's own registered
child and replacement access before retirement. A pending operation for another child supplies no
authority. The worker and each operation detail use only that operation's exact targets.

For a new setup, recovery-group verification requires the
recovery user as the sole static member and zero owners. Atlas records a separate, conditional
ownership-clear step before creating the perimeter. The original reference and new readback must
agree on the exact group and membership. Legacy work retains its frozen recipe. See the
[ownerless recovery group design](../reference/tenancy-onboarding.md#ownerless-recovery-group) and
[live qualification](real-oci-test-manifest.md#recovery-group-ownership-qualification).

At the earlier one-child checkpoint, independent read-only checks verified the existing bootstrap key, native group membership,
effective role, stock Console graph and reserved names. Published OCI baseline v1 remains pinned
and its USD currency matches the confirmed billing currency. Those checks did not run the in-app
handoff or qualify user provisioning, permanent Vault credential creation or baseline writes.

The first live **Start setup** attempt stopped at automation user creation. OCI audit showed one
HTTP 400 for the missing structured SCIM `name`. Exact username and ownership-marker reads found
no user. Atlas recorded that attempt as uncertain and held it with no runnable setup work. It
created no users or permanent Vault credentials and made no baseline writes. Source now supplies
given and family names for both operational users and derives the owner's structured name from the
frozen Atlas display name. The corrected API and worker were installed on 8445 on 1 December 2026
at 12:17 p.m. EST. Installation preserved the held attempt, business rows, configuration and baseline.
It queued no work, made no OCI writes and left 8443 unchanged. After read-only settlement, the
separately approved successor created the automation user and verified its native group membership
and effective domain role. Both original audit records retained their hashes.

OCI Vault accepted the automation secret create asynchronously. The 8445 update installed at
12:40 p.m. EST on 1 December fixed the operation revision check so retry could verify the existing
secret without another create. It also fixed how Operations displays unsupported historical
onboarding records and preserved all audit rows. Setup verified both Vault secrets, independently
authenticated the permanent automation key, and verified the recovery user, its group membership,
its domain role, and its password installation.

The next hold occurred at Console group readback. The 8445 update installed at 12:55:59 p.m. EST
requires the static membership extension and the exact single recovery user. Atlas verified the
original group by read at 12:56:09 p.m. EST and queued the native worker to continue. No duplicate
group was created. Atlas then verified all eight Console objects and the conditionally updated
sign-on policy, including the preserved stock MFA rule configuration. Rule readback tolerates
Oracle's read-only condition-group name. The PATCH still carries consent and justification, which
Oracle treats as write-only. Policy reconciliation used reads and sent no repeat PATCH.

Machine authentication returned HTTP 401 with the original ID request, the username request, one
operator-approved Console-context request, and the alternate HTTP Authenticator endpoint. Atlas
retained the original `oci:verify_recovery` failure without a receipt. Domain Audit identified a
sign-on policy denial for the original attempt. The operator subsequently reported successful child
Console recovery from an approved source, denial outside approved sources, and continued MFA for
another administrator.

The operator approved removing automated login from fixed setup. The new source accepts the
scoped password installation receipt and checks the exact Vault `CURRENT` reference, frozen
material digest and exact active recovery account. The readback requires explicit
`mustChange=false` and `expired=false` and a password-set timestamp within the original
installation window. Atlas makes these checks before owner provisioning and after baseline
application. The 8445 update installed at 1:35:35 p.m. EST on 1 December kept the original audit
history and closed the obsolete authentication requirement as **Not required**. The installed
password stayed unchanged. Atlas created no supplemental manual-test audit event.

The native worker verified the owner, native **Administrators** membership, effective domain role,
and all ten baseline objects. The first tag create was accepted, then its readback held on an SDK
keyword error. The matched 8445 update installed at 1:41:34 p.m. EST let the worker read the existing
tag by its exact ID and continue without sending another create. At 1:43:29 p.m. EST, fresh
independent reads verified the owner and grants, all ten baseline objects and their bindings, and
the unchanged recovery password installation. Both temporary administrators remained active.
At that checkpoint the operation held at `oci_pilot` with an empty queue and a pending registry
record.
[Installed qualification and follow-up evidence](real-oci-test-manifest.md#existing-child-setup-qualification)

If the app-provided key is missing or wrong, correct it on the same bootstrap user in the exact
child domain. Attach the public key already shown by Atlas. For a missing **Administrators**
membership or effective **Identity Domain Administrator** role, restore the approved assignment to
that same user in the child domain. Reopen the existing operation and run **Verify handoff** again.
If either built-in target is absent or the read remains denied, leave the operation held and review
the exact child and domain. Do not create another child, substitute a lookalike group or role, or
retire either temporary account.

The clean laptop run later verified credential registration, four-target retirement and atomic
activation. Ordinary password disclosure, rotation and the separate D41 financial-read surface
remain under their own qualification.
[Onboarding source boundary](../reference/tenancy-onboarding.md#oci-creation-implementation-boundary--30-november-2026)
· [D41 child Budget source](../engineering-design/05-cost-and-observability.md#accepted-v1-financial-source-d41)

The 1 December follow-up on 8445 permits only the three approved OCI tag variables in published defaults and
shows OCI region identifiers without a second display name. It also adds **Retry creation** for a
verified preflight hold with no retained step or external effect. This retries the original request
under current grant and write-policy checks. The existing **Retry current step** action continues to
reconcile retained evidence. Automatic redelivery does not start a held creation. At that checkpoint
the original job had failed before any Vault or child request. Atlas put the operation in an audited
no-effect hold and offered **Retry creation**, preserving the original name, region and published
baseline pin.
[Installed preflight follow-up](real-oci-test-manifest.md#creation-preflight-follow-up)
· [OCI tag-default authoring](../reference/baseline-authoring.md#approved-oci-tag-variables)

8445 received the matched API source, frontend assets and native worker with forward migration
`0042_oci_recovery_install`. Migration and startup preserved public-table row hashes. The 8443
listener was preserved. The 8445 queue was empty and no operations were nonterminal before creation
was enabled. Installation and enablement made no live OCI mutations. [Checkpoint test evidence](real-oci-test-manifest.md#installed-8445-first-manual-child-checkpoint)

### First-child operator recovery procedure

The mounted pilot integration remains pending. The operator already reported the interactive
checks for this child and directed Atlas to keep its installed password unchanged. The procedure
below records the earlier design for an integrated pilot after fixed setup reaches `oci_pilot`.
Keep all temporary access in place while pilot orchestration and retirement remain pending.

1. Read the initial recovery password, V1, from the exact child credential in the OCI Vault Console.
   Keep the value private. Sign in to the child Console from an approved source CIDR and verify that
   the same recovery sign-in is denied outside the approved CIDRs. Verify that another administrator
   still must complete MFA. Close the test session and confirm cleanup. The planned start record
   fixes the original four-hour remediation deadline. A retry or abandoned test cannot extend it.
   Record the outcomes without the password, addresses or account details.
2. After the checks pass, Atlas must stage an undisclosed replacement, V2, for the same Vault secret
   and recovery account. Install and positively authenticate V2. Promote it to Vault `CURRENT` only
   if the expected V1 and exact V2 candidate still match. A failed or uncertain step keeps retirement
   on hold.
3. Reread the effective Console policy graph, applied baseline and permanent signer after the human
   wait and password replacement. Only after these checks pass may Atlas retire the exact bootstrap
   API key, bootstrap account, activation account and bootstrap Vault secret. Vault retirement schedules
   delayed deletion and requires exact-state readback.

Normal Atlas recovery-password disclosure remains disabled until the existing four-hour rotation
workflow is qualified against the real child. [Implementation and qualification boundaries](../reference/tenancy-onboarding.md#first-child-recovery-and-password-replacement)

The OCI provider supplies explicit administrator discovery reads on the laptop:
`GET /api/oci/discovery` returns the configured parent, its organization, unregistered child tenancies
and subscribed ready regions. `GET /api/oci/discovery/{tenancy_ocid}/compartments` first verifies
fresh active-child membership in that organization, then reads its compartment tree. Open these
URLs in the authenticated development browser for the initial API checkpoint. Compartment
reads accept a verified active OCI child regardless of Atlas registration. A failed, denied or incomplete inventory returns
`OCI_DISCOVERY_UNAVAILABLE` with HTTP 503. The configured laptop profile needs separately
qualified read permissions for the organization and child targets.

For manual qualification, compare drift child OCIDs, names and states with OCI after subtracting
Atlas-registered OCIDs for the same workspace and parent. Compare
subscribed regions and nested compartments, and test a parent OCID and an unrelated tenancy as
compartment targets. Verify authorization before granting discovery permissions. Keep names and
inventory private. Reserve tenancy creation, deletion and import confirmation for the operator's
interactive walkthrough. Agree one dedicated test-child name before creating it, then reuse that
child for policy, tag and configuration tests. Use disposable resources inside that child with
explicitly reviewed cleanup.

Compose and qualify the remaining real OCI service adapters and non-production parent/child
flows on 8445. Keep the saved 8443 demo on its simulator configuration.

Live profile signing/permissions, Vault reads/writes, activation email redirection and independent
local/staging inventories belong in the [manual qualification manifest](real-oci-test-manifest.md#laptop-api-key-development).

Official references: [OCI SDK configuration profiles](https://docs.oracle.com/en-us/iaas/tools/python/latest/configuration.html)
and [API signing keys](https://docs.oracle.com/en-us/iaas/Content/API/Concepts/apisigningkey.htm).

## Source validation receipt — 14 November 2026

The complete backend unit gate passed 2,798 cases, no failures/errors/skips, with 95.37% complete-source
line coverage across 195 modules. All 96 focused platform-auth/Vault cases passed. Four disposable
TLS PostgreSQL compatibility cases passed; Rancher's Docker CLI must be available on the test
command's PATH. The full mock-only infrastructure gate passed 141 cases and seven exact replacement
rejection guards, including the development Vault/key. No provider API or Terraform apply was used.

Inline-purpose, Ruff, Bandit, documentation/link, publication, credential and whitespace checks
passed. Independent documentation/security reviews passed. No UI changed; the full integration/
Playwright suite remains a milestone/PR gate. No saved 8443 code/configuration was published or
changed for this slice, and its health endpoint remained successful. Actual OCI IAM/profile and
full live service composition remain pending.

## Development infrastructure workflow validation

The development workflow and bootstrap source passed independent documentation and security
review. The security review identified the need to verify exact compartment placement. The
bootstrap now requires OCI readback of the active compartment name and its direct root parent
before planning the bucket, and the reviewer verified the guard and its negative mock test.

The targeted infrastructure workflow tests passed 201 cases. The complete backend unit gate
passed 3,321 cases at 95.0685% line coverage. Terraform passed 168 mock cases and eight expected
replacement rejections. GitHub environment activation, live federation, remote state locking,
and Vault/key apply remain pending separate qualification and approval.

The first approved bucket apply was rejected because OCI free-form tag keys cannot contain
periods. A read-only bucket lookup and the local Terraform state confirmed that no bucket was
created. The state module and development Vault and key now use hyphenated tag keys. The revised
plan contained only one private versioned bucket creation. On 24 November 2026, the approved
laptop apply succeeded. OCI readback confirmed the Standard bucket in the intended development
compartment, with public access disabled and versioning enabled. The owner-only local bootstrap
state contains exactly that bucket.


### Complete real-creation qualification scope

The user-driven 8445 creation on 2 December 2026 ET passed the normal sequence through Active
registration in Phoenix. Use the table below to distinguish the qualified laptop creation path
from remaining failure cases and hosted work.
[Clean laptop creation qualification](real-oci-test-manifest.md#clean-laptop-creation-qualification--2-december-2026-et)

| Stage | Required behavior | Current real-provider status |
| --- | --- | --- |
| Initial baseline | Human-authored empty editor; save/review/publish; immutable pin at admission | Published OCI baseline used and verified in the clean run |
| Admission | Existing owner/org selection, naming review, fresh parent regions, published baseline, frozen contact routing | Qualified for the clean 8445 run. Exact live create-time duplicate handling remains pending |
| Create request | One frozen intent/retry key, no invented child ID, accepted versus unknown outcome | One Organizations create dispatch in the clean run |
| Creation observation | Reconcile actual organization child and exact OCID, preserve pending request through restart; never retry by name alone | Expected read-only work-request polls led to verified child and pending registration in Phoenix |
| Activation and bootstrap | Existing human activation/bootstrap-key handoff, exact child/domain/user proof | User-driven activation and verified handoff completed |
| Permanent identities | Create/read-back owner, automation and independent recovery users and exact grants; preserve unrelated identities | Owner, automation and recovery setup and permanent access verified |
| Credential custody | Vault-backed bootstrap/signing keys, recovery password and MFA as required; only public handoff leaves server | Required custody and registration verified. Ordinary disclosure and rotation remain separate qualification |
| Baseline application | Apply pinned policy/quota/budget/tags through child access; retain exact object bindings and partial progress | Live application and independent readback completed |
| Verification and retirement | Independently verify automation/recovery and baseline, then retire only exact temporary access | Four exact retirement steps verified. Recovery group had zero owners and retained its sole static member |
| Registry completion | Mark active only after required proof; owner assignment and audit persist; discovery never auto-imports | Operation succeeded with 43 verified steps and the child became Active in Phoenix |
| Failure recovery | Resume verified steps, reconcile unknown writes, survive restart, block stale authority; no destructive rollback | Source resumes exact accepted receipts and approved read-only lookups. Unknown writes without receipts require manual settlement |

The saved simulated instance remains unchanged until a separately qualified matched update.
Actual OCI create/import/delete operations and globally unique names stay operator-controlled.

## Creation workflow IAM qualification proposal

The protected infrastructure input `application_tenancy_onboarding` is a strict boolean and defaults
to `false` in development, staging and production. No live grant or application write capability is
enabled merely by adding these source files. The same flag participates in the hosted promotion
parity digest. Development's existing application policy is extended; there is no separate discovery,
user, creation or secret policy. Hosted grants remain in each environment's one application policy.

When explicitly enabled, development retains `use groups`, `use users`, its independently selected
federated-user creation grant, and `inspect organizations-entity`, and proposes these statements.
`<application-vault-ocid>` and `<software-key-ocid>` below are the exact Terraform-managed IDs;
these two selector types retain IDs because a readable name is not an equivalent documented scope.

```text
Allow group Default/otm-development-localapp to inspect organizations-tenancy in tenancy
Allow group Default/otm-development-localapp to manage organizations-tenancy in tenancy where all {request.operation = 'CreateChildTenancy', request.permission = 'ORGANIZATIONS_TENANCY_CREATE'}
Allow group Default/otm-development-localapp to inspect tenancies in tenancy
Allow group Default/otm-development-localapp to use vaults in compartment otm-development where target.vault.id = '<application-vault-ocid>'
Allow group Default/otm-development-localapp to use keys in compartment otm-development where all {target.key.id = '<software-key-ocid>', any {request.permission = 'KEY_READ', request.permission = 'KEY_ENCRYPT', request.permission = 'KEY_DECRYPT'}}
Allow group Default/otm-development-localapp to read secret-family in compartment otm-development where target.vault.id = '<application-vault-ocid>'
Allow group Default/otm-development-localapp to manage secrets in compartment otm-development where all {target.vault.id = '<application-vault-ocid>', request.operation = 'CreateSecret', request.permission = 'SECRET_CREATE'}
Allow group Default/otm-development-localapp to manage secrets in compartment otm-development where all {target.vault.id = '<application-vault-ocid>', request.operation = 'UpdateSecret', request.permission = 'SECRET_UPDATE'}
Allow group Default/otm-development-localapp to manage secrets in compartment otm-development where all {target.vault.id = '<application-vault-ocid>', request.operation = 'ScheduleSecretDeletion', request.permission = 'SECRET_DELETE', target.secret.name = /otm-bootstrap-key-*/}
```

The Organizations write grant gives the principal permission to create children. Secret writes
cover creation, version updates and scheduled deletion of bootstrap secrets in the application
Vault. The key statement also permits direct encryption and decryption. Before a live IAM apply,
review the exact plan and qualify the narrowed operation and secret-name conditions. The laptop
creation receipt used the earlier live grants. See [Oracle's Organizations policy reference](https://docs.oracle.com/en-us/iaas/Content/Identity/Reference/organizationsreference.htm)
and [Vault/key policy reference](https://docs.oracle.com/en-us/iaas/Content/Identity/policyreference/keypolicyreference.htm).

Staging and production use the same capabilities under their exact OKE worker workload tuple:
cluster OCID, namespace `otm-<environment>`, and service account `otm-worker`. The API remains a
reader. The worker additionally receives organization inventory inspection for preflight. Each root
passes its application-secrets Vault and software key from its own secret-foundation module.
No hosted environment is authorized for application or Terraform writes by this proposal.

After approval, first verify an exact development policy-only plan and apply it locally, keeping the
IaC and protected GitHub inputs consistent. Qualify `GetTenancy`, subscribed-region lookup,
Organizations `GetWorkRequest`, and exact Vault/key selector behavior with the application profile.
Any Vault mutation needs an approved synthetic disposable secret and exact retained ID/version;
never use a real credential as a test payload. Verify unrelated Vaults/keys remain denied. Do not
create, import, delete or restore any tenancy during qualification. Notification suppression,
child-domain grants and child bootstrap remain Pending until the operator walks through a child.

### Development IAM and Vault qualification — 30 November 2026

The approved proposal above was applied locally through the consolidated development infrastructure
root and shared state: one existing application policy changed from five to nine statements, with
no resource creation/deletion. The complete follow-up development plan was zero-change. The
existing Vault, software key and SSO resources were preserved. Staging and production remain
unapplied; their equivalent opt-in defaults are false.

The non-admin local application profile passed parent/subscribed-region and organization reads,
exact application Vault access and synthetic secret create/read/stage/promote/retirement. The one
test secret is scheduled for7 December2026 at18:49:29UTC and independently observed as
`PENDING_DELETION`. Immediate readback was transiently unavailable, including429. Create, stage and promotion
were reconciled through original request/version/commitment evidence; scheduled deletion was
verified by exact-secret state and scheduled-time readback. No mutation was resent.

Organizations `ListWorkRequests` returned404 for the application while an operator read returned
an empty list. Listing is not used by the creation adapter; exact `GetWorkRequest` remains Pending
because no request ID exists. Do not expand IAM or create a tenancy merely to qualify this read.
Unrelated-Vault denial also remains Pending because no comparison Vault was available.

An approved external OCI activation and account-contact recipient is stored only in ignored
owner-readable local settings.
The source field `local_server.oci_activation_email_override` accepts a single mailbox of at most
254 characters only for local OCI mode. Its separate `activation_mail_policy()` supplies the
optional creation composition's OCI activation and account-contact routes. It does not change Atlas
SMTP or owner invitation routing. Do not place
actual recipients in source, tests, public documentation or GitHub artifacts. No activation email
has been sent by this qualification.

The new protected-input payload is prepared privately but has not been uploaded to GitHub:
publish and qualify the corresponding input-contract source first, regenerate the sealed bootstrap
plan against current shared state, then synchronize the payload and require a zero-change protected
development plan. Dispatching the older published input contract with the new flag is not qualified.
Workflow apply remains disabled. This input synchronization is separate from the locally completed
OCI policy apply. No Git publication or new live resource change is implied by this procedure.

### Post-merge Vault cleanup policy qualification

The existing live `otm-development-localapp` policy grants `manage secret-family` in its
exact application Vault. Development Terraform preserves that grant. It covers whole-secret
deletion and version deletion, so tenancy cleanup requires no separate development IAM apply.

On 7 December 2026, the configured development signer used the exact worker scheduling and
readback methods on one disposable synthetic recovery-password secret. The single
`ScheduleSecretDeletion` request returned HTTP 200. Independent metadata verified
`PENDING_DELETION` and the requested time on 8 December. Physical removal remains pending
the OCI retention period. The qualification left live IAM and existing credentials untouched.

1. On merged `master`, run **Development infrastructure → Plan** with the existing protected
   development inputs. Verify the plan retains the exact live Vault grant and its signer,
   compartment and Vault OCID. Treat a plan that replaces or broadens that grant as a
   review finding. A zero-change plan completes the check.
2. Any separately approved infrastructure change still uses the protected **Apply** dispatch
   with the successful plan run ID and the exact reviewed digest. Independently read back the
   live policy and require a subsequent zero-change plan.
3. Before enabling hosted tenancy management, qualify the operation-specific staging and
   production worker grants with disposable secrets and the exact environment worker signer.
   Verify both whole-secret schedules and both deprecated-version scheduling paths against the
   appropriate environment Vault. Preserve the hosted API's read-only role.

[Development infrastructure workflow](../../.github/workflows/infra-development.yml) ·
[Oracle Vault policy reference](https://docs.oracle.com/en-us/iaas/Content/Identity/policyreference/keypolicyreference.htm)
