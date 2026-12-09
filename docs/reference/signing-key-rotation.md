# Managed automation signing-key rotation

10 November 2026 · Implemented source subset; **targeted local qualification and saved installation PASS**.

**Availability correction:** targeted source/unit/PG/native-browser checks PASS; saved republication
PASS for recovery-window waiting. Prior passing receipts retain their original scope.

[Execution accounting](../engineering-design/23-signing-key-rotation.md) ·
[Editable ER source](../architecture/diagrams/signing-credentials-implemented.mmd) ·
[Observed inventory](automation-signing-keys.md) ·
[Live qualification](../how-to/real-oci-test-manifest.md#credential-security-lifecycles)

This reference describes candidate source/migration 0028, not a completed full milestone.
[Targeted evidence and installation status](../history/signing-key-rotation-checkpoint-2026-11-10.md)
remain separate from live qualification. Saved 8443 now runs this preserved targeted-qualified
installation; no second local instance is authorized. Targeted unit, restricted-role, native worker, notification and browser checks have passed;
complete-integration/PR/live qualification remains Pending. No live
OCI, RSA/PEM signing or Vault SDK capability is claimed. The selected simulator stores deliberately
nonusable material markers privately; exact metadata references never contain private material.

Current OCI source is described in [simplified signing rotation](#simplified-oci-proof-promotion-and-retirement).
The November simulator qualification and earlier full-proof descriptions below retain their
historical scope; they do not describe the current OCI request model or qualify its live behavior.

## Enrollment, schedule and execution

Fresh opted-in create/import intent adds `prepare_automation_signer` after canonical identity capture
and before recovery-password preparation/temporary cleanup. Its own asynchronous setup operation
verifies the exact source principal before publishing custody and resuming onboarding. A new opted
profile starts with empty public inventory; prior captured keys/children are never adopted/backfilled.
Setup publication checks credential ID, creating operation, exact target, expected next generation,
and original `material_created_at <= uploaded_at <= now < retire_at`.

One managed head owns the setup or scheduled successor operation. Successful preparation/rotation
pre-creates the next immutable rotation intent and native ETA at day 29. Its FK is scheduling
ownership, not an active pause. The bounded `queue-signing-rotations` rescue selects at most 100
usable heads joined to `waiting/signing_rotation_due` operations due within one day of retirement,
ordered by `(retire_at,id)`, and requeues the same operations transactionally. No hourly OKE CronJob
is deployed. See the execution chapter for complete query, lock and drain accounting.

Requested/due rotation first waits for any existing recovery-password window without pausing
ordinary provider reads. New recovery windows are blocked; same-window redisclosures retain the
original deadline. After closure it marks the head rotating, briefly drains active provider I/O and
reserves the child for replacement. The original hard key-retirement deadline still gates reads. Short administrator/workspace/operation/child/head transactions
end before provider/custody I/O. Every phase authenticates current source evidence, principal/domain,
connection, policy, operation and attempt. Candidate stage/upload/reconcile/probe/activation/retirement
checkpoints use existing operation-step and immutable audit records. Upload dispatch is durable before
the call; absence after an uncertain upload does not authorize a resend. Activation preserves the old
original deadline until exact old ID/fingerprint absence and continuing replacement proof.

A completed nonterminal phase commits `queued` plus its next native job; priority 100 password jobs
can run between phases. Initial future admission alone sets `scheduled_rotation=True` (priority -1);
immediate/manual/resume/phase/drain jobs use priority 0. This avoids an earlier scheduled job on the
same operation lock blocking a manual run, without adding a queue or changing lock identity. Automatic delivery cannot take over `running` or resume `needs_attention`.
Guarded Resume is explicit. A hard-crashed running operation requires owned paused-worker/manual
recovery, not timed takeover or simply clearing its state. Cached views and other children continue.

## Physical field dictionary

Migration 0028 adds **one** `otm_signing_credential` table, with 17 columns; it extends existing
operation/audit/step constraint branches. Installed totals are 29 OTM tables / 33 public tables including runner tables. The checkpoint
preserved all 32 preexisting public tables and added only this managed signing head.
No signing-version, attempt, schedule or notification table is added.

| Column | Meaning and constraint |
| --- | --- |
| `id` | Stable managed credential UUID, primary key |
| `workspace_id` | Workspace scope in composite unique/FK identities |
| `tenancy_id` | Exact registered child; partial unique active head per workspace/child |
| `principal_binding_id` | Exact canonical automation user binding; unique per workspace |
| `connection_id` | Existing immutable active presence connection for this child |
| `source_operation_id` | Fresh owned create/import onboarding operation |
| `source_evidence_event_id` | Exact onboarding outcome; composite workspace/operation/event FK |
| `target` | Closed `RequiredUserTarget` JSON, never a name-based lookup |
| `target_hash` | Canonical metadata hash verified before use |
| `current_key` | Nullable typed `ManagedSigningKey` JSON; null during generation-zero preparation |
| `current_hash` | Canonical current-key hash, null iff no current key |
| `generation` | Zero for staging, then positive current managed generation; unchanged or +1 on SQL update |
| `state` | `staging`, `usable`, `rotating`, `attention`, `retired` |
| `retire_at` | Original earliest unresolved retirement deadline; null only before initial publication |
| `rotation_operation_id` | Required scoped setup/current/scheduled operation FK, deferrable during atomic admission |
| `created_at` | Immutable initial allocation timestamp |
| `updated_at` | Monotone head transition timestamp; also invalidates older cached public inventory |

Insertion is limited by fresh simulated create/import, selected rotation contract and exact source
bindings. Trigger guards protect anchors, prohibit deletion/truncation and prohibit updates to retired
heads. Scoped FKs join the existing tenancy, managed binding, presence connection, operations and
audit evidence. Typed service validation additionally authenticates JSON/hash/clock/intent coherence;
SQL JSON shape checks alone are not provider authority. Partial index `ix_signing_credential_due`
uses `(workspace_id,retire_at,id) WHERE state='usable'`.

## JSON, request and derived-view field dictionary

These are typed existing-column payloads or transient projections, **not new SQL columns**.

| Contract | Named fields and persistence |
| --- | --- |
| `RequiredUserTarget` | `workspace_id`, `tenancy_id`, `purpose=automation`, `subject_binding_id`, `binding_generation`, `identity_domain_binding_id`, `domain_ocid`, `scim_resource_id`, `provider_ocid`, `user_name`, `organization_id`, `parent_tenancy_ocid`, `tenancy_ocid`; stored in head and frozen intent |
| `SigningKeyVersion` | `credential_id`, `created_operation_id`, `generation`, `target`, `secret_reference`, `secret_version`, `fingerprint`, `material_created_at`; nonsecret exact-version metadata in head/step/audit, not normal public API |
| `ManagedSigningKey` | `version`, `provider_key_id`, `uploaded_at`; retirement derives from the earlier material/upload timestamp +30 days, never a refreshed read/activation clock |
| `SigningKeyIntent` | `contract_version`, `kind`, `phase`, `workspace_id`, `credential_id`, `subject`, `connection_id`, `connection_revision`, `policy_hash`, `expected_generation`, `source_operation_id`, `source_evidence_event_id`, `target`, optional `old`/`due_at`; existing immutable `operation_intent` audit JSON |
| `SigningRotationState` | `old`, `phase`, `candidate`, `uploaded`, `stage_dispatched`, `upload_dispatched`, `promote_dispatched`, `retire_dispatched`, `vault_cleanup_dispatched`, `vault_cleanup_result`, `propagation_attempts`, `propagation_not_before`; existing sealed step outcome/audit preserves candidate and old history through pointer changes |
| `SigningKeyEvidence` | `contract_version`, `operation_id`, `credential_id`, `tenancy_id`, `phase`, `state`, `safe_code`, optional `checkpoint`/`current`, `checked_at`; `signing_key_outcome` audit and authenticated step outcome |
| `SigningKeyRequest` | `client_request_key`, `preview_hash`, `acknowledged`, `action=rotate/resume`; transient command, with actor-derived authorization |
| `SigningKeyRequestEvidence` | `contract_version`, `operation_id`, `tenancy_id`, `client_request_key`, `request_digest`, `action`, `acknowledged`, `safe_code`; `signing_key_requested` audit, unique workspace/actor/request key |
| `SigningKeyView` | `tenancy_id`, `tenancy_name`, `provider_mode=simulated`, `state`, `generation`, `available`, `preview_hash`, `operation_id`, `starts_at`, `retire_at`, `safe_code`, `last_rotation_operation_id`, `last_rotated_at`; derived metadata GET, no custody/provider read |

Public states are `not_prepared`, `preparing`, `scheduled`, `waiting`, `rotating`, `attention`, `overdue`,
`inactive`, `unavailable`. Availability also depends on active child/approved parent/current trusted
policy and supported operation state. Preview hashes bind actor, child revision, credential generation,
head state/current hash and operation ID/revision. Current and historical private version locators
never appear in this public view. Current inventory is marked stale when the active head's
`updated_at` is newer than its sealed check; changing custody never invents a new provider observation.
Historical inventory retains its original captured age/provenance. A rotating head that reaches
its original deadline displays `overdue`, including while accepted recovery access is draining.

## Failure email and permission boundary

Written WIP `stage_failure` adds one existing outbox intent per original operation/active administrator,
with transition hash over operation ID, administrator ID and `signing_key_attention`. Repeated holds
of that operation do not repeat notices or silently change recipients. Delivery rechecks the active
administrator authorization revision/email, exact head/current operation/generation/deadline, current
unresolved attention state or exact-operation queued/running/waiting resume/drain state, child status and frozen
route/application/transport. Predeadline queued/running/waiting resume and generation+1 activation do not discard a notice while that same
operation and original retirement obligation remain unresolved. Obsolete context supersedes a
known unsent notice; blocked routing remains visible. There is no new notification table. The drain worker also stages this same deduplicated incident at/after the original deadline.
This does **not** establish a separate overdue scheduler or qualified live mail-service behavior. Local SMTP coverage is recorded in the targeted checkpoint.

`SigningKeyFailureNotice` fields in existing outbox `intent` JSON are `contract_version`,
`operation_id`, `tenancy_id`, `credential_id`, `generation`, `administrator_id`,
`authorization_revision`, `original_recipient`, `delivery_recipient`, `route`, `application_origin`,
`delivery_profile_hash`, `event=signing_key_attention`, nullable `retire_at`, `created_at`.
Existing outbox status, attempts, transition key and audit evidence retain delivery history.

Local role setup grants both API and worker SELECT. The API gets only head UPDATE of `state` and
`updated_at`; the trusted worker gets INSERT plus UPDATE of `current_key`, `current_hash`,
`generation`, `state`, `retire_at`, `rotation_operation_id`, `updated_at`. Neither gets head DELETE,
anchor UPDATE or implicit owner fallback. These are SQL table/column grants plus typed application/
trigger guards, not SQL row-kind permission filters. Targeted installed-role checks pass; hosted-role qualification remains Pending.

## Confirmed termination

The worker defers a child still `terminating`, preserving the signer while its outcome is uncertain.
The existing lifecycle retirement hook tombstones a head only for the scoped `terminated` child and
cancels its waiting/queued/attention future key operation. Custody and immutable history remain;
pending/failed termination is not confirmation. No OCI final-termination monitoring is added.

## Remaining boundaries

No actual keypair, OCI upload/delete/signing, Vault integration, current dynamic privilege-loss proof,
OKE schedule or live restore drill is qualified. The simulator currently derives capability flags from
retained onboarding grants/static root fixture, so dynamic current-grant/configuration failure cases
remain work. Password CURRENT selection and original four-hour rotation remain separate; API keys
always require exact immutable version references. The checkpoint receipt records targeted unit/integration/review/preserved-publication results;
no complete-suite/PR/live qualification is claimed here.

## Current key versus future operation — source follow-up

Combined clarity targeted gates, final UX and preserved saved republication PASS; earlier targeted
feature evidence remains separate. The tenancy panel now says **Current key: generation N** alongside **Next rotation scheduled**.
The generation describes the active key, not a generation waiting to be created. Labels are Next
automatic rotation (UTC) and Last completed rotation (UTC). Rotate key opens an unchecked confirmation;
Rotate now starts the SAME scheduled operation early. Resume and lost-response retry describe their
original unresolved operation/request, not a new keypair. Completion alone creates a new successor.

Operations uses optional `OperationSummary.scheduled_for` from frozen intent `due_at` only while
`waiting/signing_rotation_due`; Accepted remains admission time. The date is earliest execution
eligibility, may be delayed by prior work/recovery access and is omitted for expedite/running/drain/
terminal states. A future waiting operation does not pause provider work. This is derived read-only
metadata; no SQL column, migration, setting or custody/provider behavior changes.

### Fixed signing event descriptions — source follow-up

The installed combined clarity patch adds optional omitted-null `OperationEventView.summary` from
validated immutable `SigningKeyEvidence`, using shared `signing_event_summary` in Operations/Audit.
Labels distinguish staged, upload authorized/verification pending, public key observed, signer verified,
activated/old retirement pending, removal authorized/verification pending, old absent/access verified,
completed and attention. A dispatch fence never implies provider success. Existing records gain
friendly display labels on refresh without history rewrite; no SQL field/migration is added. The UI
uses this heading and suppresses only redundant `SIGNING_KEY_PROGRESS`, preserving failure/final codes.
Combined clarity targeted gates, final history-visual UX and preserved saved republication PASS; earlier two-case schedule
receipts remain separate and do not qualify these later labels.


## Setup authority and ship regression checks — 10 November 2026

Initial signer enrollment requires its exact source onboarding operation to remain in
`waiting/onboarding_signer`. The worker reuses the integrity-checked onboarding intent and audited
responsibility lookup, then requires the current responsible administrator's active grant, captured
authorization revision and exact issuer/subject. Held parent work or changed/revoked authority cannot
enroll a signer or resume onboarding. An explicitly transferred responsibility uses the replacement
administrator, rather than reviving the original actor. Each setup checkpoint revalidates this scope.
Later system-owned rotations retain their independence from the original requester's session.

The ship regression matrix adds setup authority/held-parent/takeover cases, actual requester
revocation before password closure, installed signing-table API/worker privilege denials and ordinary
worker guard-wiring tests. These supplement source unit gates; their final native execution result
belongs to the milestone PR, not the earlier targeted checkpoint receipts. A fully native overlapping
password-window/signing-drain timing journey remains a pending qualification case; isolated helper
and consumer tests do not establish live OCI/OKE timing.

## Recovery window waiting

Source correction approved 10 November 2026; targeted qualification PASS, saved republication PASS. Earlier
receipts retain their original scope. `SigningKeyView.state=waiting` displays Waiting to rotate for
queued work or a usable head waiting in `signing_recovery`; it is a derived DTO state, not a new
SQL state/table/migration. The existing operation uses `waiting/signing_recovery` and a short native
requeue while a recovery window remains open. Ordinary reads stay available only while the original
signer remains otherwise usable and before its hard retirement deadline. New-window admission is a
separate stricter gate; repeated disclosures in the existing window cannot extend its original due time.

After that window closes, the worker marks rotating, drains short in-flight provider work and takes
the child reservation. An uncertain resumed/effectful rotation is never reopened by this wait rule.
For an older untouched `waiting/signing_drain` head only, the worker may normalize rotating to usable
when the exact original key/current context still match, no logical step exists and the child has no
reservation. Queued resume, running or attention work is excluded. This is guarded worker behavior,
not an operator SQL repair or blanket permission to reopen provider work. Notices remain tied to
the original unresolved operation/deadline through the new usable-head wait. Live OCI remains Pending.

### Availability correction targeted evidence — 10 November 2026

Targeted source/unit/PG/native-browser qualification PASS; **saved republication PASS**. Backend
complete-source units: 2,356 passed at 95.1148%; frontend 640 passed at 97.10%. Source security and
actual 1280/320 panel UX reviews PASS. No production source changed after those unit results.

Batch `.local-dev/quality/backend-postgres-ij5zhueu` had 23 passing cases, including both native
browser journeys, and two new PG test-only failures (serialized UUID and rejection expectation).
After correcting those expectations, `.local-dev/quality/backend-postgres-tv1rjknb` passed all 3
selected PG cases (both overlap variants plus opposite admission order), with 0 failures/skips.
This is combined evidence across runs, **not** one clean combined/full-suite execution. Earlier
nonpassing fixture/browser attempts are diagnostic history, not substitutes for these results.

The overlap cases exercise actual persisted services with direct worker calls. Native browser
journeys independently qualify the UI/runtime path; they do not prove a simultaneous native-queue
four-hour closure overlap or live provider timing. OCI/OKE/full-suite qualification remains Pending.
The preserved saved republication on sole `https://localhost:8443` PASS: matched frozen API,
assets and worker; private custom backup catalog verified (not a restore drill); all 33 existing
tables preserved exactly, no new tables/migration; `application.toml` and `pgadmin-connection.txt`
byte-preserved. Read-only post-startup checks found the affected signer usable at generation 3,
its original operation waiting in `signing_recovery`, and both original hard retirement deadline
and existing four-hour recovery window unchanged. Ordinary admission passes. The normal worker
performed the guarded untouched-wait normalization; no SQL repair, replay or saved-data reset.
These local results do not qualify OCI/OKE or the complete integration suite.


## Confirmed CURRENT follow-up — 3 December 2026

The [OCI retry audit](oci-read-retry-audit.md#confirmed-signing-key-current-publication--3-december-2026)
describes the current ordering: fresh candidate proof, fenced Vault CURRENT promotion/readback,
database activation and exact old-key retirement. Promotion replay is read-only and uses the
existing bounded native continuation. The local simulator mirrors pointer publication; real
signer selection remains the exact database-bound numeric Vault version. A legacy generation-2
rotation may still have its original genesis CURRENT label; that one predecessor is accepted
when the next confirmed replacement is promoted. An unrelated pointer holds for review.


## Accepted OCI resume status

An accepted OCI resume queues the original operation while retaining its attention credential head
until the worker validates and claims it. During that queued interval, the metadata projection
reports `rotating`, with `available=false`. This preserves the existing in-progress presentation and
metadata polling without changing the head, allowing another command or granting provider reads.
A genuine `needs_attention` operation still projects attention and its guarded Resume action.
The deadline may independently project overdue. No provider calls occur in this status read.

## Simplified OCI proof, promotion and retirement

The [current request inventory](oci-read-retry-audit.md#simplified-signing-rotation--3-december-2026)
replaces historical repeated full administrator/root audits with one exact-candidate native/domain
access proof. Two Vault GETs plus `get_domain` and exact `get_user` form that four-read proof.
`SigningKeyProbe` carries `context`, `version`, `checked_at`, `complete`, `oci_identity` and
`identity_domain_access`; it does not claim newly observed administrator grants or root-policy access.

The successful proof immediately precedes promotion in the same attempt. Its original start plus
30 seconds bounds the final authority callback. Two promotion preflight GETs validate exact version
operation/stage and owned CURRENT/ETag before one CAS update. A dispatched promotion reconciles only
CURRENT, without another child proof or update. Retirement uses two exact-version Vault reads,
a positive complete native `ListApiKeys` preflight, one frozen old-key DELETE, and positive complete
native key readback: four normal one-page reads. Before dispatch, inventory must prove exactly the
active old/candidate pair, or independently prove retirement already complete. Previously
authenticated subject provenance is retained; no fresh SCIM identity assertion is made.

A guarded 401 on the exact pre/post retirement list uses the existing bounded native continuation;
DELETE and unrelated reads do not gain this permission. A proven adapter no-send clears the fence
and records `SIGNING_KEY_RETIREMENT_UNVERIFIED`; an unknown egress outcome retains it for readback only.
Unexpected keys are untouched and block preflight. A new extra slot introduced after preflight may
be detected after the old key was removed, at which point completion still holds. Dispatch fences
survive restarts and uncertain outcomes. The initial pause (now 300 seconds), original deadlines, six-wait
budget and exact target checks remain unchanged. The normal one-page source model is 41 GETs and
four writes; prior 40/123-read accounting is historical.

The first simplified live run reached CURRENT 11 but held with both keys active; child-home
OCI Audit recorded a native key-list 401. Audit evidence did not establish a DELETE request,
and the delete fence alone cannot prove one was sent or not sent. The corrected retirement path is installed on 8445 after targeted checks. Live recovery
qualification remains Pending. At the held checkpoint, Vault version
10 was PREVIOUS and versions 1–9 were DEPRECATED. Only DEPRECATED versions may be considered for a
separate cleanup review; PREVIOUS/current/pending/pinned versions stay protected. No version cleanup
or extra IAM grant is included here; that would require separate narrowly scoped authorization.


Targeted validation for this slice passed 5,607 backend unit tests with 95.0246% complete-source
unit coverage, 62 disposable PostgreSQL worker/guard tests, and 40 focused minimal-call OCI
regressions. Inline documentation, Ruff, exported-contract consistency and documentation-link
checks passed. Independent security, documentation and OCI call-efficiency reviews passed.
This is targeted slice validation; it does not replace the full milestone/CI suite or the pending
live qualification of the simplified flow. No UI assets changed.

### Retired Vault version cleanup

The worker source now follows only the exact earlier successful rotation receipt after current
public-key retirement has been independently verified. It authenticates the predecessor outcome,
its immutable audit hash, the same credential/subject/secret, contiguous generation, and agreement
between that receipt's uploaded key and the current operation's old key. The cleanup target is that
predecessor's retired old version, not a name search, arbitrary historical version or whole secret.
Generation-one predecessors have no earlier owned rotation target and skip cleanup.

Two preflight GETs require the owned secret ACTIVE with the exact current version, then the exact
retired version with stage exactly DEPRECATED and its version ETag. CURRENT, PREVIOUS, PENDING,
wrong bindings and unrelated versions are never scheduled. PREVIOUS visibility can defer under the
existing bounded queue budget; no CURRENT promotion is performed to make a version eligible.
An existing timezone-aware `time_of_deletion` is preserved. Otherwise the worker seals
`vault_cleanup_dispatched` immediately before one ETag-conditional version-deletion scheduling
request. Empty scheduling details select OCI's default retention; no custom date is supplied.

An acknowledged or uncertain scheduling outcome yields before readback. A later native delivery
rechecks owned CURRENT and the same exact version: two GETs, with a positive `time_of_deletion`
required for `vault_cleanup_result=scheduled`. It reads no private bundle and never replays the
schedule after its dispatch fence. Cleanup may use remaining bounded native continuations only
while the original expiry permits. Exhaustion, unavailable permissions or invalid proof records
`vault_cleanup_result=unverified` separately; it does not turn verified public-key retirement into
failure or claim that a Vault deletion was scheduled. These optional checkpoint fields are omitted
when unused, preserving historical outcome serialization. Physical deletion after OCI retention
is not proven by a scheduled result.

Development preserves its existing `manage secret-family` grant for the exact development
application Vault. Hosted IAM source and mock checks scope `SECRET_UPDATE` and
`SECRET_VERSION_DELETE` for `ScheduleSecretVersionDeletion` to the worker, exact application
Vault, and automation and recovery credential names. No live IAM change was required on 8445.
The worker is installed on 8445. See the test manifest for live schedule and readback evidence;
source checks and any separately authorized operator backfill are distinct evidence. Bootstrap
whole-secret deletion permission remains a separate action. No broad historical-version sweep
or live cleanup is claimed by this source change.

See [OCI secret-version deletion](https://docs.oracle.com/en-us/iaas/tools/oci-cli/latest/oci_cli_docs/cmdref/vault/secret-version/schedule-deletion.html)
and the [Vault IAM permission reference](https://docs.oracle.com/en-us/iaas/Content/Identity/policyreference/keypolicyreference.htm).

### Earlier sealed schedule

An earlier due timestamp may be sealed in a new intent revision before first dispatch. The timestamp
must be at or after original key material creation and no later than the default day-29 due time.
Original material age and expiry still bound all reads and mutations. The native worker uses the
current revision for its first step and OCI authority checks. The normal successor schedule still
derives from the newly confirmed key's expiry. The local qualification advanced one untouched
8445 operation and its existing native ETA in a single transaction, retaining the earlier immutable
intent. The app exposes no rescheduling control through this change.
