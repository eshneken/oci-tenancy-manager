# Delete an individual or shared tenancy

Development tracker · Local simulation qualified; OCI termination under qualification

[Registry guide](organization-workflows.md) · [Production journey](../engineering-design/01-domain-and-journeys.md) ·
[Implemented ER](../architecture/diagrams/organization-workflows-implemented.mmd)

## Screen flow and meaning

Open **Tenancies → tenancy name → Delete tenancy**. This is a tenancy-level decision and works for
both individual and shared registered children. The preview shows exact child/parent OCIDs, every
registered owner/member, their last-known manager role and other current tenancy associations. Removing this tenancy never removes anyone from the managed directory, including absent people with no other associations. Explicit absent-person offboarding is a separate decision; the configured root remains protected. Source and audit history are retained.

The list is OTM’s tracked associations, not a complete inventory of OCI users an owner may have created.
The action initiates termination of the **entire tenancy and its resources**, including untracked users. It is different from
Remove shared member, which removes only one user's access and leaves resources for manual cleanup.
Shared-impact and manager warnings are shown before one explicit confirmation. All affected
managers, including members, trigger the manager warning. No reason field or extra approver is added.

Acceptance creates one durable operation for one child. The tenancy becomes `terminating`; all its
current associations become `removing`, with every affected person reserved by the same operation.
These remain tracked obligations. Successful **simulated termination initiation** retires all target
links and marks the tenancy `terminated` (the UI says Termination initiated). This does not mean OCI
has completed permanent deletion. OCI handles permanent deletion during its suspension lifecycle.

Each person's associations remain independently tracked, but whole-tenancy termination preserves
their existing directory status and removed_capture_at. It never settles an independent absence
review, even when this was the last association and the employee is absent. For an included,
source-present person losing their final association, existing setup flags can mark onboarding as
needed for the next organization reconciliation without changing source identity or creating a
replacement tenancy. Explicit Offboard employee remains separate and is refused while an actual
current employee row is present. No source snapshot, audit history or completed association is
rewritten or restored.


Failures keep the tenancy and every mapping visible as pending work. A second deletion cannot bypass
that reservation. Before any known simulated effect, the existing owner-context Cancel local
simulation restores all target memberships and participant reservations. It never terminates a
second tenancy or compensates for real OCI effects. Real uncertain outcomes remain a later provider
qualification concern; this local facade makes no external calls.

## Admission, dispatch and storage

The browser submits a closed command with a tenancy UUID and preview context. It cannot supply
member IDs or the internal whole-delete flag. Under existing session/grant and workspace locks,
the service derives the complete target set, refuses wrong-parent/parent/unregistered/unqualified
children, rejects conflicting work and checks confirmations. Immutable intent/audit, all reservations
and the native UUID-only job commit together. Replay compares a separate typed deletion-request
hash, so an unchanged retry recovers the same operation even after the original preview is stale.

The worker rechecks authorization/policy and **equality of the entire frozen membership set** before
calling the simulated facade once. It compares each recorded person, role, user/compartment binding,
tenancy revision, target/parent/organization and reservation. Added/changed membership or a newly
unacknowledged manager role blocks execution. Source absence is not a prerequisite for an explicit
tenancy-level decision. Other-tenancy rows are never termination targets.

The simulator uses the existing tables and columns. Migration `0064_oci_tenancy_termination`
extends the existing OCI operation and transition guards without adding a table or column:

| Field / UI value | Persisted or derived source |
|---|---|
| Internal whole-tenancy scope | `OrganizationIntent.whole_tenancy_deletion`; server-only, default `false` for historical accepted intents. |
| Complete member identity and last-known role | Existing immutable `intent.associations`, extended with `FrozenAssociation.person_id` and `person_was_manager`; nullable/default `false` preserve old person workflows. |
| Exact target IDs/roles/bindings | Existing FrozenAssociation tenancy/user/compartment/revision fields, not browser-supplied member targets. |
| Pending deletion | Existing tenancy `status=terminating`, memberships `status=removing`, person/link/tenancy operation pointers. |
| Verified local initiation | Existing lifecycle outcome, tenancy status/time and removed membership history. |
| Per-person final disposition | Existing directory_status and absence capture boundary are preserved; release the operation reservation. Existing setup flags may mark source-present last-link onboarding as needed, without offboarding or new infrastructure. |
| Related cases/history | Existing lifecycle-history items remain. Standalone termination does not close independent absence decisions or role/mapping defects merely because no association remains. |

Worker review-column privileges remain bounded. Termination preserves independent absence decisions.
The API can reserve the exact accepted plan. Only the worker can record OCI initiation evidence and
publish retirement. Neither path requires access to authentication secrets.

## OCI initiation and verification

The OCI path uses the same tenancy-level consent and complete frozen membership plan. The source
must be an active registered child whose exact OCID, parent, organization and home region match
its verified lineage. Created tenancies use the original OCI creation and registry receipts.
Migration `0080_oci_import_termination` allows finalized imports to use the frozen import intent,
pending registry receipt, verified handoff and immutable finalization that installed the active
managed connection. The preview, admission, worker and PostgreSQL transition guards all require
the exact source. Active or uncertain password changes and active or unresolved signing maintenance
exclude termination. For a disclosed recovery password whose rotation is still queued and unsent,
the worker cancels the exact native rotation job in the same transaction as the termination send
fence. The first live test requires a designated disposable development child.

The provider verifies the parent's organization through its scoped listing, then reads the exact
child. It sends one termination request using the bound child administrator in the child's verified
home region, with an ETag when available. After acknowledgment it reads the exact OCI work request
in the child home region. Accepted, in-progress or succeeded work proves initiation when its ID,
operation type, compartment and resource match the acknowledged child. If the work request is
unavailable or lacks a visible resource, the parent can verify a positive lifecycle change.
Failed, cancelled or mismatched work requests do not qualify. An acknowledged request remains
Waiting while the parent still reports Active. After the short checks, the native job waits
between 2½ and five minutes between verification attempts. Retryable reads check current authority
and never resend DELETE. A missing target,
timeout or unrelated state does not confirm initiation. Verified initiation permits atomic publication.
For newly confirmed OCI commands, Forge removes users after OCI accepts termination and before
publishing the result. The worker first performs a read-only inventory so it can reject an
unsupported setup before requesting termination. It uses the child's bound automation signer in
the verified home region to check child identity domains, users, and enabled sign-in providers.
OCI's built-in local username/password provider remains eligible.
It preserves the two immutable users from setup evidence and holds if a verified inventory is
incomplete or a federation configuration could reprovision an account. Immediately before each
deletion, an exact SCIM GET must match the frozen user ID, domain, tenancy and revision. OCI
rejects the compare header when the forced cascade reaches group membership, so the approved
whole-tenancy DELETE omits it. Changes between that GET and DELETE remain possible. Each force
delete has a separate durable send fence. Complete readback must find only the automation and
recovery users. The worker preserves all send fences on automatic redelivery.

Publication retires the exact membership and local credential bindings while preserving employee
status, other tenancies, history and Vault custody. It records a cancelled recovery rotation if one
was queued. A definite OCI refusal restores the rotation at its original deadline or queues it
immediately if overdue. Unknown results keep reservations and suspend the cancelled job pending
reconciliation. Neither result triggers a second termination request.

The parent signer needs Organizations entity inspection and tenancy read.
It receives no deletion authority from the family grants. The worker checks the configured
parent before reading credentials and matches the signer tenancy, client tenancy and
home region to the registered child before constructing the deletion client. The child administrator
and home-region write route use `DeleteOrganizationTenancy`. OCI makes the final eligibility
decision. Oracle requires a tenancy that started standalone and later joined by invitation to
be remapped to its original subscription and detached before its administrator can request
deletion. This flow does not remap subscriptions or detach tenancies, and performs no user
purge or Vault cleanup when OCI refuses the request. Live deletion qualification for transferred
children is pending. [Oracle tenancy deletion instructions](https://docs.oracle.com/en-us/iaas/Content/General/Tasks/deleting_tenancy.htm)

## Active import lifecycle parity

After finalization, the Tenancy Details and fleet views use the same active registry, assigned
baseline, managed connection and credential commands for created and imported children. The
source audit covers cost refresh, required-user and fleet refresh, configuration checks,
overrides, drift repair, individual and fleet baseline updates, recovery access and repair,
automation replacement and signing-key rotation. Individual and shared tenancies use the same
owner-transfer command. Shared tenancies also use the same Add member and Remove member
actions, with adopted-account evidence where the existing identity was mapped at import.

Deletion is exercised in restricted-role PostgreSQL for both imported tenancy kinds, including
verified OCI acceptance, user purge and delayed Vault cleanup with a fake OCI provider. A
provider refusal releases the imported child and never starts user or Vault deletion. The
browser regression exercises the same confirmation and consent for created and imported
children. Live coverage is tracked in the
[OCI test manifest](../how-to/real-oci-test-manifest.md#transferred-child-tenancy-deletion).

## Parent Vault cleanup

New OCI terminations with verified user removal queue a follow-up in the original
completion transaction. It becomes due 30 days after the acknowledged OCI work request started.
When the start is unavailable, use Forge's publication time. OCI owns permanent child deletion
after the initial acceptance. The cleanup job makes no additional tenancy or work-request calls.
The same native operation lock serializes cleanup and its independent worker audit records.
Historical operations are outside automatic enrollment.

The exact automation-key and recovery-password secret OCIDs are taken from the retired child
credential bindings and their original immutable management evidence. The worker uses the
configured parent Vault in its own region and verifies Vault, compartment, key, bound name and
ownership marker through metadata. Each whole-secret request has an exact ETag and its own
durable send fence. The deletion date is one day and one minute after the send preflight,
allowing a minute for clock and transport overhead around OCI's one-day minimum. The worker
matches the scheduled timestamp by readback, then confirms permanent removal. An exact 404
after the recorded schedule and deletion time requires a complete, authorized Vault inventory
for the recorded name. Cleanup never reads secret contents. [Oracle's Vault secret deletion instructions](https://docs.oracle.com/en-us/iaas/Content/secret-management/Tasks/delete-secret.htm)

On the normal path, each secret takes three metadata reads and one scheduling call. Final GET
404 responses add a
name-filtered inventory of up to five pages of 20. Eligible reads have one bounded retry
owner. A pending scheduling or removal check is revisited after two minutes for up to an
hour. The stored next-check time fences early redelivery. Once a send is fenced, retries
only read its result. Completed per-secret checkpoints are reused.

## Complete public contract dictionary

| Contract | Every field | Meaning/defaults |
|---|---|---|
| `TenancyDeletionCommand` (7) | `kind`, `client_request_key`, `tenancy_id`, `context`, `confirm_manager`, `confirm_shared`, `confirm_deletion` | Fixed kind delete_registered_tenancy; request UUID, registered UUID, full org/registry context. Confirmations default `false`. UI sends warning acknowledgments only after visible impact review and explicit consent. |
| `DeletionPerson` (7) | `person_id`, `name`, `email`, `role`, `is_manager`, `other_tenancy_count`, `leaves_directory` | Server-derived stable identity, current/last-known labels/role and consequences. Other count excludes this target and includes outstanding obligations. leaves_directory is retained for compatibility and is always false for every person; this operation never offboards anyone. |
| `TenancyDeletionPreview` (5) | `context`, `tenancy`, `people`, `manager_warning`, `shared_warning` | Current fenced context, registered TenancyView, complete affected people and required warning flags. |

`GET /api/tenancies/{id}/deletion-preview` is read-only. `POST /api/tenancy-deletions` accepts at most
4,096 bytes of closed JSON, uses the existing session/Origin/CSRF boundary and returns ActionReceipt:
202 queued acceptance or 200 replayed terminal result. Unknown/foreign records are not disclosed.
Malformed bodies, arbitrary affected identities, stale previews and missing confirmations fail
without enqueuing. Generated JSON/TypeScript contracts remain authoritative.

Fresh preview context clears consent, including after background reconnection. Consent/submission
are disabled during preview refresh. Unchanged uncertain retries retain request identity; manual
Reload preview requires new consent. Cancel/Escape closes the native dialog and restores focus.
On sign-out/expiry, one central private-query inventory cancels/removes onboarding/deletion and
other privileged caches. No private preview survives into another administrator's session.

## Directory/consent correction — source checkpoint

Local qualification, independent reviews and preserved-preview publication pass for the
[completed correction](../history/employee-restoration-consent-checkpoint-2026-11-06.md). Real OCI remains unqualified. Existing
TenancyDeletionCommand still has seven fields and requires confirm_deletion with manager/shared
impact acknowledgments. Its preview change is semantic only: DeletionPerson.leaves_directory is
always false. Person-centric OrganizationAction deletion separately requires the new explicit
confirm_destructive acknowledgment; authenticated exact historical replay retains its receipt.
No new table, migration or field is added to the tenancy-level deletion API.
