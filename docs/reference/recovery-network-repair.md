# Recovery access and network repair

8 December 2026 · Simulated network repair qualified. Full OCI recovery replacement awaits operator testing.

[Recovery policy checks](recovery-console-verification.md) · [Selected design](../engineering-design/22-credential-security-lifecycles.md) · [Live qualification](../how-to/real-oci-test-manifest.md#recovery-network-repair-qualification)

## Full OCI recovery replacement

On the OCI tenancy detail page, **Required users → Repair recovery access** opens a confirmation
when a fresh check proves a missing recovery account, a missing administrator assignment, or drift
in the managed Console controls. The browser sends the preview hash and explicit account
replacement acknowledgement. Repair can start during an open recovery-password window when the
scheduled rotation has not started. The repair temporarily blocks password retrieval and preserves
the original deadline. After successful repair the same scheduled rotation targets the replacement
account with the verified binding.

Atlas verifies the independent child owner and the seeded Console MFA rules, then reads the exact
CURRENT password from the existing parent Vault secret. It retires the original `otm-recovery`
account if present,
verifies the name is free, and creates a new account with both administrator assignments. A
conditional Console policy update installs the replacement rules and preserves Oracle's MFA
fallback. Atlas verifies the password installation and checks that Vault CURRENT is unchanged
before publishing the new identity generation. The operator verifies Console sign-in. Existing-account
replacement includes the approved recovery sign-in interruption. Repair performs two Vault metadata
reads and one exact bundle read,
with no Vault write.

Migration **0068_oci_recovery_replacement** uses the existing operation, step, binding, credential
and audit records. Migration **0070_oci_repair_current** preserves any open window and publishes a
new local binding to the same Vault secret version. Migration **0071_oci_repair_installation** bases
publication on verified installation without submitting a separate authentication request. Each
mutating request owns a durable send fence. Confirmed user absence can reconcile after response loss.
Other uncertain writes hold for review. A shared stock policy with missing or changed protections
requires restoration through the independently verified child administrator.

### Recovery replacement write throttling

The shared OCI transport identifies a direct HTTP 429 from the single write made under a repair
step's send fence. The worker records the rejected attempt and queues a successor on the same
operation. It uses the shared 1, 2, 4, 8 and 16 second exponential caps with jitter, honors an
integer-seconds `Retry-After` minimum, and permits up to five successors within the original
intent deadline. Throttled reads and sign-in attempts retain their own existing handling.

The retried step rechecks authority, then the transport compares the exact target, serialized
payload, retry token and conditional headers when present. Creates check that the exact recovery
username and marker or staged Console name is free before retrying. A changed request, receipt of
acceptance, transport loss, or any other write error retains the operation's existing safeguards.
Already-verified mutations are never repeated. For this workflow the transport classifies the rejection and the durable dispatcher owns the
retry. Other live write workflows use their [admitted dispatch and current authority](oci-read-retry-audit.md#explicit-oci-write-throttling).

Full repairs retain the exact Atlas-owned perimeter under the environment's stable name, such as
`otm-development-recovery-perimeter`. If approved networks changed, Atlas uses a conditional
PATCH on that perimeter. If the perimeter is missing and inventory confirms the stable name is
free, Atlas recreates it. For a legacy suffixed perimeter, Atlas can move the rules back to the
recorded onboarding perimeter if that perimeter's networks already match. An occupied name or
changed detached perimeter requires review.

Full repair builds the replacement Console graph under fixed staging names, such as
`otm-development-recovery-replacement-console`. Once OCI verifies the new assignment and
the preceding graph has been retired, Atlas updates the descriptive fields to the canonical
names. The selector group is `otm-development-recovery-console`. The two rules, two condition
groups, and two conditions use the same environment prefix and their fixed role suffixes.
The operation ID stays in the durable receipts. An occupied staging or canonical name holds
the operation unless the occupant is the exact bound resource allowed for that phase.
Migration **0075_oci_canonical_names** records the conditional rename of each resource separately.
Older proof records also accept the one canonical alias on their original OCI ID with the same
managed content.

After OCI confirms the replacement rule assignment, Atlas retires both detached rules, both
condition groups, the network and subject conditions, and the old selector group. It deletes the
old perimeter if the verified replacement uses a different ID. Each deletion has a separate
durable phase and requires an authorized inventory to confirm absence. Cleanup uses the sealed
predecessor bindings. Earlier historical objects require a separate inventory and review.

If the detached Atlas-owned selector group still has members, Atlas conditionally clears its
membership list and verifies that it is empty before deletion. The immutable group binding
establishes Atlas ownership.
The group ownership update is part of group setup and creates no separate object. The shared
Console policy, Oracle's two fallback rules, and the child administrator group are outside
cleanup. Account deletion already handles the former user's OCI assignments. The replacement
continues to use the existing Vault secret and CURRENT version.

Migration **0073_oci_console_cleanup** extends the deletion phases added by
**0072_oci_recovery_perimeter**. OCI can remove a condition when deleting a rule while a detached
condition group still points to it. Migration **0074_oci_dangling_cleanup** records a scoped
temporary condition, one conditional link replacement, and temporary-condition retirement when
this occurs. Atlas verifies that no rule or other condition group references the detached group
before relinking it. The replacement condition stays outside the active Console graph.

Each present predecessor object normally takes two reads and one non-force DELETE. A surviving
condition group also requires an exact read of each linked condition. If the old selector group
still has members, the conditional PATCH adds one write and one read. OCI can reject a SCIM
metadata version as an HTTP ETag on DELETE. Atlas sends a conditional DELETE when an HTTP ETag
is available and uses the documented exact non-force DELETE otherwise. Only an affected
read retries on delayed visibility. Historical cleanup was verified live. Automated execution
of the dangling-condition path and Console sign-in remain pending operator qualification.

Canonical naming adds two sets of four scoped inventory reads, seven exact rename readbacks,
and one final policy read. Each rename changes one descriptive field with a conditional PATCH.
The stable perimeter uses its canonical name throughout repair.

## Network-only workflow scope

This action conditionally replaces the network list on one retained, owned recovery perimeter for
one registered child. It preserves the exact recovery user, selector group, application, policy,
ordered rules and standing MFA exemption. It cannot edit MFA, rule priority/selectors, administrator
assignments, passwords, users or workload resources. It is not fleet propagation or user recreation.

A current complete check must establish recovery presence, a verified exact-user MFA exemption and
network-only drift. Missing/unknown/stale evidence, unsupported rules, unexpected group membership,
wrong ownership, unconfigured desired networks, a busy child or unavailable inspecting authority
block repair. Successful user presence/group reads do not establish write authority. The provider
must independently establish permission and ownership for this exact conditional perimeter update.

Preview and provider calls run outside database transactions. Before sending, the worker rechecks
current administrator entitlement, registered-child lifecycle, exact identity/connection generations,
source ownership/binding provenance, desired fingerprint and retained policy objects. The latest
sealed policy check supplies the actual-before fingerprint; setup or last-repair facts do not
substitute for a newer independent observation. Preview and first worker authority must both match
that sealed fingerprint. It uses a provider compare token;
a changed target is not permission to overwrite newer state. It does not remove restrictive rules
or create an unrestricted interval. The real adapter must separately qualify those properties.

## Screen and command flow

From tenancy detail → Required users, a confirmed eligible network difference offers
**Repair approved networks**. The modal shows the tenancy, current/replacement network counts and
safe fingerprints. The current count comes from fresh matching provider authority; the observed
fingerprint comes from the latest sealed check. It does not expose actual CIDRs or raw policy facts. The acknowledgment starts
unchecked and explains that replacement can restrict or expand recovery sign-in locations. Both
the UI and server require acknowledgment; cancellation before admission changes nothing.

- `GET /api/tenancies/{identifier}/recovery-network-preview` returns a bounded safe preview.
- `POST /api/tenancies/{identifier}/recovery-network-repair` accepts only request UUID,
  `preview_hash` and `acknowledged`; authority, source and networks are server-selected.
- Acceptance atomically records the existing operation/audit/queue continuation and reserves the
  child. A request retry recovers its own receipt; it does not authorize a second provider write.
- Operations tracks the one-shot conditional update and independently observed readback. Verified
  success requires the intended networks and unchanged remaining policy facts. It does not certify
  passwords, all privileges or live OCI access.
- After known completion, a separate user-data refresh acquires newly dated presence/policy results.
  The repair progress panel closes after that refresh starts. The operation remains in Operations.
  Existing check history is not rewritten to manufacture a successful repair observation.

Unknown dispatch/write/readback effects remain held for independent reconciliation, with no automatic
write retry or ordinary Retry action. A known applied change whose context became obsolete retains
private applied evidence as superseded, without certifying the latest desired revision. Merely
navigating away cannot cancel accepted work or clear uncertainty. Manual reconciliation uses the
existing owned procedure; this slice does not add a reconciliation service or credential fallback.

## Fields and existing storage

Migration **0026_recovery_network_repair** extends existing operation-kind, audit-kind and step
constraint branches. It creates no table, column or competing ER model. The existing operation,
step, immutable audit evidence, child reservation and native queue carry this capability.

Migration **0067_oci_network_reservation** allows the restricted API role to set the operation
reservation on one active OCI tenancy using its accepted repair intent and latest matching drift
evidence. No other tenancy field can change through this transition. A worker can release the
reservation after publishing a determinate matching result. An uncertain effect retains it.

| Contract / record | Fields and meaning |
| --- | --- |
| `RecoveryNetworkRequest` | `client_request_key`, `preview_hash`, `acknowledged`; no CIDRs, credentials or caller-selected provider IDs |
| `RecoveryNetworkPreview` | `tenancy_id`, `tenancy_name`, `preview_hash`, `desired_fingerprint`, `observed_fingerprint`, `current_network_count`, `desired_network_count`, `expires_at`, `provider_mode` (simulated or OCI) |
| `RecoveryNetworkIntent` | `contract_version`, `kind`, `workspace_id`, `administrator_id`, `authorization_revision`, exact `snapshot`, `source_check_id`, `source_hash`, desired/observed fingerprints, preview hash, exact `target`, `expires_at` |
| Source identity | `source_check_id` names the source check **operation UUID**, not the physical presence-check row ID; `source_hash` authenticates retained ownership/binding/producer provenance, not current before-state. `observed_fingerprint` pins the latest sealed actual policy check. The snapshot binds both exact subjects and the desired policy fingerprint. |
| Existing step `inputs` | Before dispatch, private `RecoveryNetworkAuthority`: exact command/context/target/binding/desired policy, `captured_at`, independently observed `facts`, `can_replace_perimeter`, `conditional_update`, `owns_perimeter`, opaque `compare_token` |
| `RecoveryNetworkEvidence` | `contract_version`, `operation_id`, `tenancy_id`, `snapshot`, `effect`, `state`, `safe_code`, `checked_at`, private `capture` |
| Result states | verified/known, blocked/none, unknown/unknown, superseded/known; exact capture exists only for verified or applied-but-superseded outcomes |
| Read projection | Later simulated reads reuse the latest authenticated applied capture. Live checks read the actual child policy. Separate check dates and operation links retain their original meaning. |

Retained known applied captures are selected by the existing source check’s monotonic
`acquisition_sequence`, joining its operation UUID through the immutable repair intent. Equal wall
clock times or UUID ordering cannot select an arbitrary older result. The original intent/evidence
hashes and exact binding compatibility are checked; desired settings alone cannot replace capture. Retained capture establishes ownership/binding and
simulator continuity, not a requirement that actual networks still equal setup. A legitimate external
network edit can be repaired after a fresh complete check; an unrefreshed third state or a change
after admission blocks the write.

Private captures/authority can contain configured CIDRs and normalized rules. They remain in private
server-side evidence/backups; public Operations, APIs, audit exports and errors use explicit safe
projections. No plaintext password, key or MFA seed is introduced. Unknown effects retain the child
reservation; known outcomes release it. No new generic access-plan or credential table is required.

## Live OCI behavior

The following records describe the earlier OCI network-only workflow.

The live check reads the retained recovery Console graph in the registered child's verified home
region and exact domain. It can report confirmed drift when the perimeter's CIDR list differs
while the other policy components still match the verified setup. It reports Unable to verify
when evidence is incomplete or the graph differs. The first live slice covers changes to a
supported CIDR list under the approved settings used at setup.

Preview reads the current signer version from parent Vault, resolves the child domain and
verifies the automation user's recorded domain administrator grant, then reads the exact
Console graph. A worker repeats these checks under its own claim, commits its dispatch fence
and sends one conditional perimeter PATCH with `If-Match`. It verifies the replacement with a
fresh graph read. A stale perimeter retries only the exact GET before any other post-write
graph reads. A rejected compare token blocks the repair. Ambiguous effects hold for review.
The change keeps member and recovery account bindings, passwords, Console rule order and MFA
settings intact.

For the 8445 operator test, edit only the recovery network perimeter in the child Default
domain. Keep the existing ranges and add one documentation-only test CIDR such as
`192.0.2.123/32`. In Atlas, select **Refresh user data** and verify that the recovery card flags
the approved-network restriction. Review and confirm **Repair approved networks**. Check that
the extra range is gone in OCI and the subsequent Atlas user check verifies both recovery controls.
Keep a separately verified child administrator session available throughout the test.

## Manual local checkpoint runbook

For local simulator testing, complete setup for a newly created or imported simulated tenancy
before selecting **Refresh user data**. Refreshing reads the recorded state and does not configure
access. When **Repair approved networks** loads its preview, it verifies the exact owned perimeter
and the authority to make a conditional update before showing the review values.

**Interactive recovery-network repair testing is deferred by the user until real OCI is available**
and an actual approved policy difference can be introduced and repaired. Do not create another local
instance or modify main settings/provider fixtures to manufacture drift. Main8443 is the only local
application; the former8444 instance has been [retired](../how-to/parallel-local-instance.md).

The complete430-case automated simulator qualification, independent responsive UI review and
preserved main publication remain valid in the [final receipt](../history/recovery-network-repair-checkpoint-2026-11-09.md).
This deferral concerns additional interactive qualification, not reversal of that automated evidence.
A healthy saved child need not expose Repair, and refreshing a legacy record does not backfill policy.

When an approved real OCI child becomes available, use the [pending live matrix](../how-to/real-oci-test-manifest.md#recovery-network-repair-qualification)
for actual break/check/preview/acknowledgment/repair/readback testing. Actual ownership, conditional
API authority, propagation and sign-in remain unqualified. No new local environment is required.
Password custody, four-hour rotation,30-day key retirement and broader repairs remain subsequent work.


## Live API surface and remaining qualification

The pinned Python SDK exposes a conditional network-perimeter PATCH with an `if_match`
argument. Qualify a SCIM replacement of only `ipAddresses` using the exact returned ETag.
This is narrower than replacing the whole resource. Oracle documents the request shape.
[OCI network-perimeter PATCH](https://docs.oracle.com/en-us/iaas/tools/oci-cli/latest/oci_cli_docs/cmdref/identity-domains/network-perimeter/patch.html)

The disposable live test used the bound automation signer and documentation-only IP addresses.
Using the pinned SDK’s upper-case `REPLACE` enum, an exact conditional PATCH changed only
`ipAddresses`. An update with the stale ETag returned HTTP 412, and independent readback
confirmed the first update remained in place. The unassigned test object was deleted and verified
absent. Qualifying the actual Atlas repair still requires proof against the owned recovery graph.
[Live canary results](../how-to/real-oci-test-manifest.md#isolated-child-credential-and-perimeter-qualification--3-december-2026-et)
