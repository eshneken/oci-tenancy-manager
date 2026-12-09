# Selected configuration repair

Configuration drift detail now supports an explicit preview and confirmation for selected confirmed
Missing/Different categories. Both paths use the existing native configuration worker. The [OCI path](#live-oci-configuration-repair)
supports in-place repair and confirmed missing-object recreation.
[Check semantics](configuration-drift.md) and [assigned baseline/overrides](tenancy-overrides.md)
remain authoritative; repair never chooses the latest publication or creates a desired revision.

## Screen flow

Open a tenancy's Configuration drift detail after a fresh complete check confirms a difference.
**Repair configuration** opens a modal with the confirmed categories selected. Deselect categories
that should remain unchanged, choose **Preview repair**, then **Repair selected objects**. The modal shows the fresh server-resolved assigned version and expected/observed values. The server
revalidates the exact selection before atomically recording and enqueuing the operation. Changes to
evidence, assignment, bindings or observed values invalidate the preview. Unknown/incomplete, stale,
unregistered, paused or busy contexts cannot authorize repair. The button is hidden when a fresh
complete check is required; the server independently enforces eligibility.

Acceptance keeps prior confirmed findings visible and reserves that tenancy. The durable worker
rechecks administrator authorization, runtime policy, assignment and all four exact retained
bindings before writing. Only the selected owned objects can be changed. The assigned baseline and
accepted statement-list/budget overrides are preserved, even if a newer baseline is published.
Owner-created objects and unrelated resources are outside scope.

Complete selected readback plus complete overall observation permits completion; unselected
differences remain confirmed drift. The simulator advances the whole-configuration verification
time only when all categories match. A failed/incomplete
read leaves the operation unverified and prior findings open, preserving partial local effects for
an explicit supported retry in Operations. It does not seal a misleading success check. A changed
assignment/binding is a blocked target, not authorization to adopt another object.

## Contracts and storage

| Boundary | Stored/request fields and behavior |
| --- | --- |
| POST `/api/configuration/repairs/preview` | `ConfigurationRepairRequest`: exact `tenancy_id`, 1–4 unique `categories` from policy/quota/budget/tags. Returns `ConfigurationPreview` with fresh `repair_expected` and `repair_observed` category/payload maps for confirmation; no client-authored content or credentials. |
| POST `/api/configuration/updates` | Existing `ConfigurationUpdate` gains optional `repair_categories`; a repair must be one tenancy, with no override editing or saved rollout plan. Exact `preview_hash` and request UUID retain normal replay rules. |
| Immutable `ConfigurationIntent` | Existing `configuration_update` kind gains `change_kind=repair`. Each target freezes `repair_categories`, `repair_bindings` (all four exact OCIDs), `repair_context_hash`, `repair_observation_hash`, `repair_check_id`. Other kinds cannot carry repair metadata. |
| `otm_operation` / `otm_operation_step` | Existing reservation, queue, scoped intent, per-target outcome and supported retry; no additional coordinator. Acceptance does not advance the tenancy revision or desired/verified heads, preserving the source finding context. |
| `otm_configuration_check` / immutable audit | Successful complete verification seals a check against the actual final released tenancy revision. Its operation FK points to the repair operation; no fabricated standalone check operation is introduced. Existing read-only check step records the acquisition evidence. |

Preview map keys are policy/quota/budget/tags; each payload is bounded to 700,000 characters.
`repair_observed` null means confirmed authorized absence, never a failed read. An uncertain
submission freezes its selection, preview and key across modal close/reopen; Retry same request
preserves them. A full browser reload requires reviewing Operations before new work.

The first dispatch requires the original observation fingerprint. A known partial local attempt may
retry after independently rereading the same retained bindings; its own partial effects do not
invalidate the original target. Workspace, administrator, operation and child locks serialize
local state changes. OCI requests run outside database transactions. Completion advances the
tenancy revision and seals current-context evidence in
that same transaction. Older queued checks become superseded and cannot green the repaired context.
Repeated native deliveries skip verified targets and cannot duplicate the sealed check.

The original simulator path required no migration. Repair fields are typed immutable intent JSON.
Existing accepted update
JSON remains readable, and request hashing omits empty new fields to retain replay compatibility.
The [configuration model](../engineering-design/10-configuration-data-model.md) still describes the
larger future OCI binding model. This local implementation does not qualify real OCI recreation,
SCIM access, permission probes or network-write ambiguity/reconciliation; live adapters require
separate qualification. No local scheduler or cloud drift-injection scaffolding is added.

## Regression coverage and manual review

Unit cases cover closed request scope, stale/unknown evidence, parent/policy/binding fences,
selected-only writes, readback failures, admission and worker boundaries. Disposable PostgreSQL cases
cover unchanged configuration revisions, preserved unselected findings, request replay, partial
failure/retry, later publication and older pending check supersession. Native HTTPS/worker Playwright
covers preview/confirm, completion, reload and widths 1280/390/320. Ordinary local users cannot
manufacture drift through a new simulator UI; interactive cloud-drift qualification remains pending
a controlled OCI tenancy. Existing [check runbook](../how-to/configuration-drift-runbook.md) still
covers nonmutating checks.


## All-category repair qualification — 6 November 2026

The coverage follow-up changes tests and documentation only. There is no production-code, schema,
settings, UI or saved-instance change and no additional product simulation control.

| Layer | Added evidence |
| --- | --- |
| Unit repair writes | 16 cases: policy/quota/budget/tags × Missing/Different × inherited/override profile. Only the selected apply capability runs; exact authored payloads, complete independent readback and unchanged unselected state are asserted. |
| PostgreSQL/native worker | The same 16-case matrix goes through real onboarding, accepted overrides, check acquisition, fresh preview, atomic admission and worker completion. A later publication cannot replace the assigned version; no desired revision is created; exact values/verification generation/replay are checked. |
| Concurrent admission | Two simultaneous distinct request keys from the same administrator produce one accepted operation and one blocked competing request, through real SQL authorization/workspace locks. This is not a multi-administrator entitlement test. |
| Native browser | One isolated installation accepts non-default policy/quota/budget overrides, then repairs each category individually. It verifies current/expected payloads, unchanged remaining findings, completion/reload and mobile layouts. The browser sample has missing quota plus different policy, budget and tag content. |
| UI units | Budget preview renders 650 in whole units; tag preview renders defined values as escaped text. Both submit only selected-category references, never authored override content. |

The override profile replaces both statement lists and sets a $650 monthly budget; tags always inherit
the assigned baseline because V1 has no tag overrides. Shared fixture examples express independent
authored expectations, not values copied from repair output. The tag simulator still represents one
aggregate namespace/default bundle. These tests do not qualify all real OCI tag subobjects, service
syntax, credentials, permissions, network failures or new identities after recreation. All
[live manual cases](../how-to/configuration-drift-runbook.md#pending-real-oci-manual-validation)
remain Pending. The earlier single-policy browser checkpoint remains dated history.

## Live OCI configuration repair

The OCI path updates present, owned policy statements, quota statements and monthly budget amounts.
It also recreates confirmed missing policy, quota and budget objects, tag defaults and the
missing tag definitions those defaults depend on. **Check now** captures fresh evidence in the
child's home region. A provider 404 alone does not establish absence. An authorized inventory
must cover the original slot and exclude both the old ID and a competing object. Denied,
truncated or conflicting reads cannot authorize recreation. A same-name replacement remains
outside Atlas ownership.

When a complete child inventory proves the managed namespace was deleted, OCI's cascade also
establishes absence of its managed definitions. Atlas reads the compartment's tag-default
inventory once per check, identifies any surviving defaults by their original IDs and parents,
and previews the full assigned tag configuration. Repair creates and verifies a replacement
namespace first, then each assigned definition and its default. The worker activates the new
namespace and child bindings together after complete readback. Existing resource tag values
removed by OCI during deletion are outside the assigned configuration restored by this operation.
On a one-page inventory path with N retained defaults, repair uses 9 + 4N GETs and 1 + 2N
creates. The count includes the shared Vault and tenancy reads, the namespace absence and
readback, the destination inventory and readback for each child, and the final reads of policy,
quota and budget. A default that was already absent adds its original-ID preflight GET. A
later delivery reconciles any acknowledged replacement ID and reuses verified bindings without
resending creates. Unacknowledged default creates remain held for review.

OCI can retain a default after its tag definition is deleted, including defaults that appear as
Failed in the console and return 404 on direct lookup. Once Atlas confirms the definition is
gone, the child inventory can identify the retained default by its original ID and parent.
Repair verifies the new definition and checks the destination slot before creating a default
with the assigned value. Atlas records the new bindings after readback. The old default stays
in OCI and continues to count toward the compartment limit until removed separately.

A retired, owned tag definition with matching configuration is confirmed drift. Repair reactivates
that exact definition with an ETag-conditional update and verifies that it is active before
recreating missing dependent defaults. The tag definition retains its OCI ID. Retirement requires
one preflight GET, at most one update and one readback on the normal path. The verified readback
also covers the parent for default creation and the final tag observation in the same delivery.

An owned retired namespace is also repairable. Atlas reactivates the namespace and verifies it
is active before individually reactivating the reviewed retired definitions. Existing matching
defaults keep their bindings. OCI's namespace update has no If-Match option. Atlas compares
the reviewed ETag during the final preflight, changes only the retirement flag on the exact
namespace ID, and independently verifies the result before proceeding. OCI can accept a concurrent
change after the namespace preflight.

The preview and confirmation require a complete latest check and bind it to the assignment, effective values and
selected IDs using local records. Budget comparisons show the observed amount. Policy and quota
previews show observed statement counts and exact assigned statements. Raw OCI statement text
stays out of persisted check evidence. A worker verifies the selected fingerprints before
conditional updates and independently reads back each selected object. Only selected targets
can receive a write. The stored baseline and override assignment remain intact.

A normal in-place policy, quota or budget repair for M selected categories and N assigned tag
defaults uses 7 + 2N + M GETs and at most M conditional updates. Two parent Vault reads and one
native tenancy read are shared.
Each selected preflight GET reads its exact object and supplies the conditional-update ETag.
Selected readbacks also serve as that object's final observation during the same delivery. On a
later delivery, the worker rereads previously verified objects for fresh evidence and skips their
writes. If a previously verified object has drifted again, the new finding stays visible for a
separate repair. The worker reads each remaining object once. Each eligible GET uses scoped bounded
backoff, with no mutation replay.
An uncertain write is read-only reconciled, and earlier verified writes remain sealed.
Changed observation before the first dispatch releases the tenancy for a fresh review.

Recreation uses the onboarding create request with the assigned baseline and any accepted
overrides. The worker rechecks absence immediately before a single create for each selected leaf.
When a tag definition is missing, the worker verifies its replacement before creating the default
against the new tag OCID. It saves an acknowledged replacement ID before verification and seals
new bindings together when selected writes are verified and the final check is complete.
An ambiguous create can reconcile a uniquely marked replacement by exact ID and values. OCI tag
defaults cannot carry a dispatch marker, so a lost acknowledgement with no retained ID needs
operator review. No ambiguous create is resent.

Recreation checks the destination with a bounded inventory search and normally verifies the
original ID first. Definitions under a verified replacement namespace and orphaned defaults
use the new parent and destination inventory directly. The replacement GET supplies that
leaf's final observation. An existing shared tag parent GET also supplies its final observation.
Budget recreation adds a second inventory search after exact-ID readback because budget display
names can collide. Each inventory page uses its own bounded retry and checks current authority.

Verified selected writes and complete readback release the reservation and seal current check
evidence. Unselected differences remain visible. An incomplete read keeps the reservation and
the earlier confirmed findings; a selected repair does not advance whole-configuration verification fields.
Migrations 0051 through 0055 restrict reservation, release and binding updates to worker-protected
evidence for the exact child. Repair leaves the original onboarding proof in the audit history.
The navigation badge uses the existing confirmed-tenancy count from stored evidence.
