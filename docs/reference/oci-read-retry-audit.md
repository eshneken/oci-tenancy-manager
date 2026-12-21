# OCI creation read retry audit

This inventory covers the current real child-creation path. It records source behavior, not a claim
that every propagation condition has been reproduced in OCI. Live qualification remains separate.

Signing-rotation sections below retain dated historical checkpoints. The [simplified rotation section](#simplified-signing-rotation--3-december-2026) describes the current source; earlier 13-read proofs and 123-read operation models are historical.

## Temporary access readiness renewal

The 30-second proof still starts before access checks. The worker already refreshes
between targets at 20 seconds. A slow inspection can also expire after a claim.
Only expiry of otherwise valid authority before the send gate closes that attempt
as unsent and permits one automatic renewal for that target. The worker rechecks
the original consent, intent, management registration, signer and retirement receipts,
then reclaims the identical plan and repeats target inspection. No setup writes
or baseline inventory repeat. A second expiry or changed authority stops cleanup.
An acknowledged or uncertain send cannot enter this path.

Normal traffic adds zero calls. Each renewal costs one existing read-only readiness
pass plus one target preflight, with unchanged pagination and per-read backoff.
The worker never retries a DELETE inside a read callback. Verified earlier targets
retain their original receipts. No extra job or scheduled delay is required.

## Hosted email delivery

After the database outbox claim and a local settings check the worker signs one
`SubmitEmail` POST with OKE workload identity. No mail credential lookup, discovery,
pagination, polling or follow-up read is required. SDK retries and redirects are off.
A positive acknowledgement with message ID and no suppression means accepted.
Suppression and explicit refusals including 429 are terminal failures. Timeout,
server error or ambiguous acceptance stays unknown. Neither outcome authorizes
a resend. Worker authorization and inbox receipt require separate live qualification.

## Shared retry owner

`backend/src/otm/providers/read_backoff_oci.py` owns bounded read retries. Six attempts use
equal-jitter waits capped at 1, 2, 4, 8 and 16 seconds: at most 31 seconds of waits, plus request
latency, for one read group. A group may issue multiple GET/list requests. Successful checks return
immediately. Mutation callbacks are outside the retry closure. SDK retries are explicitly disabled
for these calls to prevent multiplying attempts. This includes SDK transport failures and Atlas
validation of successful HTTP responses whose expected state is not yet visible.

Known transient transport/status failures and closed propagation codes may retry. Foreign bindings,
wrong content, malformed metadata, TLS verification failures and terminal lifecycle states stop.
Stable refresh reads stop on HTTP 401/403 by default. Candidate 401 retries require the
guarded candidate-authentication opt-in and its bounded propagation window.
HTTP 409 retries only for IncorrectState/LockConflict; HTTP 501 is terminal.

## Explicit OCI write throttling

The shared OCI transport recognizes a direct HTTP 429 below SDK error translation. An admitted
dispatch can reuse the same serialized request after bounded exponential backoff, with its original
signer, payload, target, conditional headers and retry token. The transport checks current authority
immediately before a successor. It keeps the existing write fence and receipt workflow. If a
process stops or a later response is ambiguous, the original fence requires reconciliation.
Authentication and read requests retain their existing retry owners. Recovery replacement uses
[durable scheduled successors](recovery-network-repair.md#recovery-replacement-write-throttling).

| 8445 write workflow | Authority rechecked after a refusal |
| --- | --- |
| Child tenancy creation | Frozen intent, parent and operator authority, original mail route and request token. |
| Bootstrap custody, onboarding and finalization | Exact attempt, child handoff and prerequisites, with retirement consent where applicable. |
| Shared members and owner transfer | Current membership action and ownership, exact workspace, child and signer. |
| Baseline rollout, override and configuration repair | Exact category or leaf, assigned baseline, scoped signer and original verification deadline. |
| Approved-network-only repair | Same child, policy reservation, perimeter ETag and original 30-second capture deadline. |
| Signing-key and password rotation and deprecated-version scheduling | Same candidate and phase, current signer/custody, with signing promotion’s original proof expiry. |
| Tenancy termination, its user purge and final Vault cleanup | Exact termination claim, post-acceptance user validation, or the original post-fence cleanup journal. An unconditional user purge DELETE independently rechecks the exact user revision before resending. |
| Corporate OCI enrollment, when configured on 8445 | Existing file hold and administrator lock. The caller rechecks the session on its own thread and retries the frozen SDK call within the enrollment deadline. |

Infrastructure plan upload and apply-marker writes run in GitHub Actions, outside the 8445
application. Their resource-principal and streaming transport remains separately qualified.

## Current path

| Read boundary | Retry owner and guard | Mutation boundary |
| --- | --- | --- |
| Child creation work request and resulting inventory | Existing persisted 30-second polling, at most 60 observations; retained request and exact child/parent validation. No inner six-attempt loop; 401/403 and 501 hold immediately. | Original create token is retained; polling never resubmits create. |
| Bootstrap, automation-key and recovery-password Vault preparation | `OciBootstrapPreparation.reconcile`: exact original request-named version and material digest; authority, revision and preparation checked before each attempt. This group allows eight attempts and at most 127 seconds of equal-jitter waits. Metadata is checked before version inventory and again before exact bundle read. | One create; uncertain outcomes settle only by reads. A superseded reader cannot downgrade another worker's verified receipt. |
| Handoff and bootstrap authentication | Shared helper around read-only inspector; exact approval, requested child, native/SCIM identity, key and administrator references remain bound. | Handoff observation creates no account or child. |
| Permanent signer qualification | Consent-gated finalization: frozen candidate, approval, consent and revision rechecked before each attempt; rechecked under the management-registration lock. | Full setup continues with bootstrap; no new key or registration inside the retry callback. |
| User creation preflight | `preflight_read` with kernel-owned `DispatchReadGate`; current authority checked separately from marking egress. | Final callback immediately precedes the single create. |
| Group, role and API-key preflight | Small scope/target/user read groups through the same dispatch gate. | One original mutation and retained receipt. |
| Password installation preflight | Exact user, current password state/version, scope and Vault material digest read through the dispatch gate. | One conditional password write; no retry of an uncertain write or authentication claim. |
| Scheduled recovery-password Vault preflight | Retain the safe retry category and HTTP status. The same operation waits 2½–5 minutes between reads after the short deferrals if its journal has no send fence or candidate. | After a send fence, the readback budget stays bounded and writes cannot replay. Migration 0065 permits a worker to reopen the original expired attempt once after checking that no staging was sent, without changing the disclosure deadline. |
| Acknowledged recovery-password installation | Confirm the exact OCI user, advanced SCIM revision and password timestamp, and cleared password flags. The password timestamp may be up to 250 ms ahead of the recorded write acknowledgment. Retries keep that original time bound. | Migration 0066 permits reopening the original expired attempt once with the exact staged version and acknowledged password-write receipt. The worker resumes verification before promoting Vault CURRENT. The original disclosure deadline and password-write fence stay in force. |
| Accepted tenancy user removal | Before the termination send, read every child compartment from the root and each scope's domains, enabled sign-in providers and SCIM accounts. A single root/default-domain inventory takes five reads, including a read-only social-provider SCIM search with projected fields. Reuse preflight in the same delivery, then independently inventory after acceptance even when preflight found zero accounts to delete. Delayed initiation requires a fresh post-acceptance inventory. Each native or SCIM inventory is capped at 32 pages of up to 100 records and only the affected page is retried. | Verify both managed accounts and the exact tenancy. Each user needs one fresh exact revision GET before its fenced force DELETE. OCI's cascade rejects the caller's user `If-Match` on group references. A fenced user that is still visible stops additional writes. An incomplete roster or active upstream federation requires review. |
| Post-termination Vault cleanup | Reuse verified initiation and user cleanup after the 30-day interval. Vault reads use the parent Vault region and never fetch a secret bundle. | Each whole-secret scheduling write commits its own fence. Positive schedule readback and final removal are separate. A final GET 404 requires an authorized complete Vault inventory. See [call counts and qualification](tenancy-deletion.md#parent-vault-cleanup). |
| Recovery Console preflight | Scope and exact prior assignment graph/ETag checked through the dispatch gate. | Object creation and conditional policy update each remain single-send. |
| Baseline preflight | Scope and exact parent binding read separately through the dispatch gate. | Each baseline object has its original durable step/token. |
| Every accepted setup resource | Kernel `run` retries only the verification callback after durable receipt capture; authority/revision checked before each attempt. | Verification never invokes the mutation callback. |
| Inter-step Console snapshot and recovery installation checks | Kernel `observe_read` pins current approval and operation revision; callback validates its exact input references. | Later write claims independently authenticate their frozen plans. |
| Finalization access and baseline checks | Small read groups, original caller-selected signer and consent, current runtime qualification and revision guard. Baseline objects verified individually; passed objects are not replayed. | Registration, retirement and activation remain outside read retry closures. |
| Finalization pass-local HTTP 200 metadata cache | Semantic propagation invalidates the pass-local metadata views before retry. Transport failures do not evict already verified metadata. | Cached views are never supplied to mutation adapters. |
| Exact temporary key/user deletion and Vault retirement preflight | Dispatch-gated exact references, protected-user exclusion and credential checks. | Only the two approved temporary accounts can be deleted; no uncertain mutation resend. |
| Retirement absence and final schedule checks | Shared helper with current finalization guard; uncached exact native/SCIM inventory and retained Vault schedule checks. | A failed read is never proof of absence and cannot authorize another deletion. |

READY remains valid for at most 30 seconds. Retry waits do not extend or backdate it. An expired
proof must be refreshed through the existing readiness path before retirement can proceed. Full
registry/source validation runs before publishing readiness and at the mutation/activation gates.
The complete baseline observation has a separate 120-second deadline before access reads start.
Its original timestamp is preserved; the later access pass rechecks the IAM policy and child binding.
Between read attempts, the guard checks active authority, exact revision/consent/child and the
current usable, unexpired signing key. It does not rescan every setup dependency around each GET.
Full graph validation still runs before READY publication, each destructive operation and activation.

## Vault deletion-schedule readback

After a durable scheduling acknowledgement, `SCHEDULING_DELETION` and `UPDATING` are retryable
only for the exact owned secret and original version, with no timestamp yet or with the frozen
timestamp (including its exact millisecond truncation). They never verify completion. The shared
six-attempt read helper owns the backoff; it cannot call `schedule_secret_deletion`. Only
`PENDING_DELETION` with the exact accepted time verifies the retained receipt. A different secret,
ownership marker, version or timestamp stops immediately. Existing absent-date checks for `ACTIVE`
and `PENDING_DELETION` remain retryable; an `ACTIVE` response with a date is not newly accepted.

Oracle documents these lifecycle values in its [Secret model](https://docs.oracle.com/en-us/iaas/tools/python/latest/api/vault/models/oci.vault.models.Secret.html)
and the final scheduling result in [ScheduleSecretDeletion](https://docs.oracle.com/en-us/iaas/tools/oci-cli/latest/oci_cli_docs/cmdref/vault/secret/schedule-secret-deletion.html).
These contracts explain the retry policy; they do not prove which intermediate response caused
the earlier live hold. Exhausted readback retains the original acknowledgement and holds safely;
redelivery can verify it through reads without scheduling deletion again.

The approved disposable-secret qualification observed five real `SCHEDULING_DELETION` responses
followed by `PENDING_DELETION`, with one scheduling request and automatic read retries. See the
[live qualification manifest](../how-to/real-oci-test-manifest.md#vault-retirement-readback-correction--2-december-2026)
for measured timing and the remaining fresh-creation acceptance boundary.

## Required-user refresh

The [OCI tenancy detail](required-users-screen.md#oci-tenancy-detail) reads stored results.
The explicit refresh worker has one native claim with a 30-second result window. One key page
uses 26 reads: two Vault reads, one child-home domain lookup, two SCIM user reads, two native
administrator memberships, two direct SCIM grants, a public-key list page, and 16 distinct
Console graph reads. The key inventory permits at most four pages and 16 keys. The Console reader
checks the expected rule IDs and order before following references and reuses identical reads
within the pass. Refresh makes no OCI writes. Each eligible
read owns its 429 retry with equal jitter under the 1, 2 and 4 second caps. A later throttled GET
does not repeat an earlier successful GET. The worker verifies current grant, claim, connection
and unexpired signer before retries. An ambiguous user 404 cannot establish absence, and exhausted
reads retain existing audit history while recording the affected result as unverified. After
rechecking authority, a late optional observation does not invalidate earlier timely observations.

## Shared member access

The Add member picker requests the native IAM compartment inventory only after the OCI
preview loads. It uses the registered child's current Vault signing version in that child's
verified home region. The picker uses two Vault reads and one `ListCompartments` per page,
with no separate root lookup. Up to 100 pages and 10,000 rows are accepted. Duplicate IDs,
repeated continuation tokens, broken ancestry and unverified scopes fail the inventory.
An inactive compartment or ancestor excludes that path. The tenancy root is available as a
creation parent. Existing assignments require a non-root compartment.

The worker loads one current Vault version, verifies the exact identity domain and selected
path, then sends one SCIM `CreateUser`. The account receives standard domain sign-in and
the approved Oracle welcome route. The new profile enables the same complete OCI account
capability set as new owner accounts, including API keys, auth tokens and console sign-in.
The worker checks the accepted identity and capability set with `GetUser`. IAM policy
continues to define resource authorization.

New additions use one `otm-shared-member-access` policy attached to the registered child
root. The policy contains one `manage all-resources` statement for each active shared
member. Each statement binds the exact OCI user OCID and assigned non-root compartment.
Multiple users assigned to the same compartment keep separate statements. Grants include
compartment IAM and inherit to subcompartments. The root attachment keeps the grant policy
under child-tenancy administration.

The first addition uses one `CreatePolicy`. Later additions read the exact existing policy
OCID, check its complete body, and send one `UpdatePolicy` with its ETag. Independent
`GetPolicy` confirms the exact statement set. An unbound collision or unexpected statement
holds for review. The worker checks the 50-statement capacity before creating an identity
or compartment.

For **P** inventory pages, the first existing-compartment addition uses **P + 5 reads and
two writes**. Subsequent additions use **P + 6 reads and two writes**. Creating a compartment
adds one read and one write. The picker is separate. The inventory has a 30-second deadline.
Each attempt rechecks authority, reservation and signer. After a create acknowledgement,
`GetCompartment`, SCIM `GetUser`, and `GetPolicy` can each retry a temporary 404 or
recognized pending state for the exact retained ID. Equal-jitter delays have caps of 1,
2, 4, 8 and 16 seconds. Direct 401 and 403 and mismatched readbacks stop verification.
A possible send without an acknowledgement holds for settlement. The registry marks
the member active only after all readbacks verify.

Remove member uses the original worker-verified enrollment, the same child signer and identity
domain, and the recorded shared policy OCID. The normal path makes nine reads: two Vault
reads, one `GetDomain`, two exact SCIM `GetUser` reads, two IAM `GetPolicy` reads, one
native IAM `GetUser` by OCID and one filtered SCIM `ListUsers` by immutable SCIM ID.
The two writes are an ETag-guarded `UpdatePolicy` and a version-conditional SCIM `DeleteUser`.
The second account read checks for protected references immediately before the non-forced
delete. A native 404 requires a successful, complete, empty exact SCIM lookup.

The policy update preserves every other verified member statement. After the final removal,
the same policy OCID holds only a time-expired statement that grants no access. OCI rejected
an empty update in the development canary. A later Add member replaces the expired statement.
The worker never deletes the shared policy or the member's compartment. No compartment list
is needed to remove access from the original recorded scope.

Each read retries only eligible transport failures, throttling or exact known propagation
state, with equal jitter under 1, 2 and 4 second caps. An unclear write is reconciled using
the existing receipt and readback. The worker does not send it again. A failed verification
after egress holds the operation and its reservation for settlement.

Previously accepted per-member and workload profile intents retain their original receipts.
An explicitly authorized pilot consolidation updated the bound common policy, verified the
two exact full-access statements, then conditionally deleted the exact former per-member
policy. The registry and historical evidence were preserved. A child with an older policy
layout must have its existing grants consolidated and verified before new additions can update
the common policy. Active members with unverified bindings block updates. Operator qualification
of actual removal remains pending.

The updated addition path is covered by synthetic provider and restricted-role PostgreSQL
tests. On 4 December 2026, both new- and existing-compartment additions completed on
8445 under the consolidated profile. The operator completed testing for this slice.

## Tenancy ownership transfer

Transfer uses one Vault signing version and the registered child's home region and Default
identity-domain endpoint. It reads the exact seeded root policy, the native and SCIM
Administrators group, and the built-in Identity Domain Administrator role. The worker grants
and independently reads back both assignments for the replacement's exact account. A new
recipient uses one guarded account create and exact SCIM readback. Promoting an enrolled
member instead uses one conditional common-policy update to retire only their now-redundant
compartment statement. Existing statements for other members are preserved.

Keep changes the former owner's registry role only. The former owner's account, group and
direct administrator grant are preserved. Remove rechecks replacement scope, active account,
root policy and both assignments before retiring the former administrator grants, before
the final account delete, and before publishing the ownership change. The native membership
has an immutable ID. OCI omitted its ETag in the read-only development probe. The SCIM grant
and user deletes use non-force transport. The exact direct grant uses conditional deletion
when OCI returns an HTTP ETag. A SCIM `meta.version` does not substitute for that header on
grant retirement. Account deletion still requires its independently checked user version.
Exact scoped inventories must establish absence. No compartment, resource, automation account or recovery account is deleted.

Existing-recipient Keep has a normal bound of 16 OCI reads and three writes. Remove adds
16 reads and three writes. A new account replaces the policy update, adds a domain preflight
and exact SCIM readback, and avoids one existing account read. The read count includes repeat
replacement proofs across the separate destructive boundaries. Recipient readbacks retry
eligible transport errors and exact acknowledged propagation state separately. A verified
read of one grant is reused while the other propagates. The worker sends each mutation once
and holds unresolved effects for reconciliation. Live operator transfer qualification is Pending.

A former owner retained by a completed Keep transfer can be promoted again using the original
owner proof or the protected receipt from their prior promotion. The worker verifies their
existing administrator grants and leaves the common shared-policy body alone. In this path
Keep uses 14 reads and no OCI writes. Remove uses 30 reads and deletes only the current
outgoing owner's two recorded grants and account. Standalone removal of a retained former
owner uses 26 reads and the same three deletes after confirming the current accountable
owner's access. It does not read or write the shared policy.

A held development reverse transfer returned HTTP 500 while OCI updated the built-in role's
members. The grant response contained only a SCIM resource version. A separately authorized
one-time recovery verified that the exact grant was still active with no deletion in progress,
then removed it without the substituted `If-Match` value. Readback verified both former
assignments and the exact account absent before the same operation published its new owner.
The original failed dispatch and the recovery were recorded separately.

## Signing-key rotation qualification

A historical source trace of the original one-page, uninterrupted worker path counted 140 OCI reads
and three intended writes; the confirmed-CURRENT follow-up below adds a fourth intended write. The writes stage one version in the existing Vault secret, upload one
candidate key, and retire the exact old fingerprint after independent candidate verification.
The candidate probe now checks shared administrator targets and the exact user once per pass
while independently checking group membership, the direct role grant, and root policy visibility.
The key inventory rejects returned records with a different user, even when the fingerprint matches.
The shared proof removes a projected 36 reads across four probes. Reusing verified discovery
within each scoped client construction also removes a second domain read. Candidate probes and
inventory use guarded per-request backoff for directory and identity reads, exact-version
custody, Vault staging metadata, and individual version-inventory pages. Synthetic tests cover
throttling recovery, exhaustion, loss of authority while waiting, and one staging mutation even
when a later page is throttled. After dispatch, the exact old view on a complete first page
can also be retried while the named Vault version, uploaded fingerprint or old-key absence
becomes visible. Signing rotation now queues a bounded read-only continuation after a complete
single- or multi-page inventory lacks the exact staged operation token. Other semantic mismatches
remain held for review. Live rotation counts remain pending. Independent
probes before activation and after retirement remain in place. Signing-key inventory allows at
most 32 pages per pass. Vault version inventory allows at most 100 pages, 1,024 records and
30 seconds per pass.

The development preflight used the existing registered signer against one exact active child.
One inventory page showed one key. The read-only run used 26 OCI GETs and verified both
required users, both administrator assignments per user and the recovery Console policy graph.
The approved early rotation subsequently completed on 3 December 2026 after manually recovering
Vault visibility and candidate authentication delays. This confirms the original end-to-end path,
not automatic propagation recovery. Automated delay handling remains pending live qualification.

### Queued propagation recovery — 3 December 2026

The existing sealed rotation checkpoint stores one operation-wide budget of six delayed deliveries
and an earliest UTC admission time. Equal-jitter delay caps are 15, 30, 60, 120, 120 and 120 seconds
(half to full cap); success has no fixed pause. The checkpoint and native enqueue commit together.
An early duplicate returns before OCI I/O, and a restarted worker reuses the same stage/upload/retire
receipts. No new coordinator, table or mutation retry is introduced. Expiry, exhausted budget,
revoked authority, malformed inventory and changed immutable bindings hold for operator review.

Propagation waits initially covered two observations: an exact staged token absent after complete
Vault enumeration and a 401 from the uploaded candidate's first native home-region domain GET.
The confirmed-CURRENT follow-up below also covers unresolved pointer publication after dispatch. Denied reads and fatal Vault validation failures still stop immediately; the staging follow-up
below classifies temporary post-egress and reconciliation failures before their category is lost. Each delivered signer proof starts a fresh 30-second
capability window; waiting does not extend a proof. Vault staging writes once, then delayed work
reconciles the exact operation token without creating another version. No cross-region probe or
old-signer fallback is used. Signing selection remains the recorded immutable numeric Vault version;
the earlier propagation-only update did not move Vault `CURRENT`. The follow-up below now promotes
the confirmed candidate and reconciles its pointer before database activation.

For `P` complete Vault inventory pages, the current source trace is `4 + 2P` reads plus one stage
write on an uninterrupted stage, `P + 5` reads for staged reconciliation, and 13 reads for one engine
candidate capability proof. A candidate first-domain 401 stops after five reads and zero writes.
Transport throttling retries only the affected read/page; each delayed delivery rebuilds current
authority and independent proof. These are source counts, not a measured live rotation budget.

The local API option `local_server.oci_signing_manual_rotation_enabled` defaults to false. After
qualification, true enables the existing Rotate key action only for otherwise eligible registered
OCI children; reload the API to apply. It does not rotate any key by itself, resume held operations,
or change scheduled deadlines. The optional qualification-operation UUID remains available for a
single-operation pilot when broad manual admission is disabled. The saved 8443 review instance
retains its own configuration and private assets.

### Targeted source qualification — 3 December 2026

Backend complete-source units: 5,474 passed, no skips, 95.0323% line coverage across 274 modules.
Frontend complete-source units: 720 passed, 96.23% line coverage across 49 modules. All 60 targeted
disposable PostgreSQL cases passed, including delayed stage/candidate verification, process restart,
early delivery and one stage/upload/retire. The native-worker Playwright journey passed, including
320px and desktop layouts. Its initial sandbox-only launch failure was rerun successfully with
Chromium process-launch permission. The frontend build, Ruff, inline documentation, contract export,
design links, publication/secret checks and runtime dependency audits passed. Bandit's three prior
presence-read warnings were independently reviewed: failed reads produce unknown/unavailable, never
positive access. Exact comments document those fail-closed dispositions without changing executable
Python AST. Independent security, documentation, OCI-efficiency and UI source reviews found no
remaining blocker in this slice; the approved three UI background clauses were removed.

The matched private API/worker/assets update was installed on 8445 with a private database backup,
exact before/after business-row digests and settings checks. Manual rotation is enabled for otherwise
eligible children; no OCI jobs were enqueued by the update. The 8443 listener was preserved. Outbound
notifications remain disabled. The existing configuration, schedules, audit history and tenant data
were retained; only the approved manual-rotation boolean was added to the local configuration.

This is targeted local qualification, not a complete milestone/CI run. Real automatic propagation
recovery remains Pending in the manual manifest; no additional live key rotation was performed.

## Confirmed signing-key CURRENT publication — 3 December 2026

Signing rotation now uses this order: independent exact-candidate capability proof, durable
`promote_dispatched` checkpoint, one conditional Vault CURRENT update and readback, database head
activation, then exact old-key retirement and final verification. CURRENT selects the operation's
confirmed replacement numeric version, never an unrelated highest/newest version. Atlas continues
selecting its signer from the database's immutable numeric version. A rotation is not reported
complete while CURRENT remains unconfirmed.

Before dispatch, CURRENT must equal the exact old managed version. One compatibility case allows
the original bound genesis version when replacing generation 2: the earlier qualified rotation
selected generation 2 without promoting Vault's original label. This exception is not a general
historical fallback; later generations or any unrelated pointer hold for review. The secret OCID,
original name and ownership markers remain unchanged. The candidate must retain the operation token,
content commitment, expected generation/fingerprint, nondeleted version and PENDING/CURRENT stage.
The final mutation callback rechecks attempt, source, revision, exact candidate and old-key expiry.

All preflight/readback GETs have one bounded read owner, including the exact version inventory,
bundle, version metadata, ETag and final CURRENT read. A throttled page or GET does not repeat
successful reads. The UpdateSecret uses the ETag and disabled SDK retries. An acknowledged stale
pointer or uncertain update yields to the same bounded native continuation. Every replay after
`promote_dispatched` is read-only: it either confirms CURRENT equals the exact candidate, waits on
the permitted predecessor, or stops on drift/invalid metadata. TLS failures, including the pinned
SDK's wrapped request exception, stop immediately. Waiting never repeats promotion, upload, staging
or retirement, and each delivered candidate proof retains its own 30-second limit.

For `P` complete version-inventory pages, the new promotion hook uses `11 + P` reads and one update
on its normal path, and three reads with zero writes for already-current or replay reconciliation.
The fresh candidate capability probe adds 13 reads. These are source counts; live request counts
remain Pending. A normal rotation now has four intended writes: stage, upload, CURRENT and retire.
The simulator mirrors the same checkpoint/pointer ordering in private synthetic custody.

Live qualification is Pending: verify a user-requested eligible rotation completes without manual
resume, CURRENT points to the exact confirmed replacement, and the old public key is retired only
after that confirmation. No existing completed operation is reopened and no live rotation or
standalone pointer repair is performed while installing this change.

### Promotion targeted checkpoint and 8445 installation

The promotion follow-up passed 5,502 complete-source backend unit tests with no skips and 95.0271%
line coverage across 274 modules. Sixty targeted disposable PostgreSQL cases passed, including lost
promotion response, native delayed delivery and restart with exactly one pointer update. The native
worker/browser journey passed with the existing responsive checks. Focused tests also cover SDK-wrapped
TLS, denied mutation, stale ETag, allowed legacy anchor, unexpected pointer, interrupted egress and
CURRENT confirmation before activation. Ruff, inline docs, contract checks, design links, Bandit and
publication/secret checks passed. Dependency lockfiles are unchanged from this session's passing
runtime/development audits. Independent security, documentation and OCI retry reviews passed.

The matched backend was installed on 8445 after a private backup, with exact business-row digests,
configuration bytes and private frontend assets preserved. The 8443 listener remained unchanged;
no OCI rotation, pointer repair or new OCI job was initiated. This is a targeted local checkpoint,
not full milestone qualification. The next user-requested rotation can test propagation and CURRENT
promotion together; earlier completed rotations retain their existing labels until a later rotation
or a separately scoped repair.

## Staging exception recovery and held resume — 3 December 2026

A live rotation created its exact operation-named Vault version but held before recording the
candidate. CURRENT promotion and public-key upload were not reached. The retained generic error
does not establish whether OCI returned UPDATING, throttling or a transport failure; the scoped
Audit lookup returned no usable evidence. Synthetic tests reproduced all three through the real
Vault writer, OCI adapter and worker exception boundary. The earlier recovery covered successful
version enumeration with no exact match, but not these other temporary exceptions.

Signing staging now classifies temporary failures only after its conditional update may have
reached egress. Durable reconciliation applies the same classification only when the dispatch
checkpoint already exists; initial preflight does not inherit this permission. Eligible causes
are pending objects, transport failures, HTTP 408/429, documented transient 409 and non-501 server
errors. Any explicit denied/noneligible status anywhere in the exception chain, TLS, malformed
content, wrong bindings or revoked authority still stops. The original dispatch flag and operation
token remain unchanged. Delayed jobs perform exact-token GETs only and never create another version.
The existing finite operation-wide budget, expiry and native queue ETA still govern recovery.
On a dispatched activation, CURRENT/material readiness is reconciled before attempting the next
fresh signer capability proof; otherwise the proof's own material read could recreate the hold.
Acknowledged signing stage and CURRENT updates now yield before any postwrite GET, because Vault
acceptance is not readiness. The native queue schedules bounded jittered readiness checks rather
than reading immediately after acknowledgement. Successful checks incur no fixed pause. Normal
async staging consumes one delayed delivery and CURRENT acknowledgement another, leaving four
additional continuations in the existing six-delivery operation budget. Successful pages within
a delivery are not repeated when a later page is throttled.

With `P` inventory pages, stage acceptance uses `3 + P` GETs and one update; its later exact-token
reconciliation uses `3 + P` GETs and no write. That reconciliation reuses the validated immutable
envelope rather than fetching the same bundle again. The CURRENT acceptance hook uses `10 + P`
GETs and one update. Its later reconciliation uses three GETs, then a fresh candidate capability
proof uses 13 GETs. Both accepted updates perform zero immediate postwrite GETs. These current
source counts supersede the earlier synchronous-path counts above.

An admitted resume of a held rotation may already own the child pause. After verifying current
policy/source, immutable checkpoint evidence and queue eligibility, the worker atomically restores
that exact credential head from attention to rotating. It retains the original reservation, key,
version, deadlines and dispatch flags. This restores provider-read eligibility without replacing
the operation or reopening held work through unsolicited native redelivery.

The composed unit tests use actual writer/adapter/engine/worker exception routing with mocked SDK
transport and durable host callbacks. PostgreSQL tests separately qualify atomic deferral, budget,
restart and a held OCI resume under the actual worker database grants. No live resume is performed
until the matched 8445 update and relevant checks pass. The saved 8443 application is excluded.

## Candidate proof across independently accepting endpoints — 3 December 2026

After the authorized staging-recovery resume, the original version was recovered and uploaded.
Candidate proof used three automatic propagation waits, then held at a different verification
boundary. A subsequent read-only trace with the exact candidate authenticated domain and subject
reads but received HTTP 401 on a group read during administrator verification. This is evidence of
a candidate proof read failing after earlier endpoints accepted it; it does not identify the
original staging error. No diagnostic write or additional Vault stage was sent.

The initial first-domain-only 401 exception was too narrow. Every child IAM GET in the exact uploaded
candidate's capability proof can now opt into the same bounded native 401 continuation: initial
domain discovery, SCIM subject, repeated domain ownership proof, SCIM/native group, role, membership,
direct grant and root policy. The option defaults false and requires a current read guard. The
runtime still verifies exact candidate, uploaded receipt, operation attempt and allowed phase.
A 401 sends the affected GET once and yields; 403/404, TLS, wrong returned bindings and revoked
authority remain fatal. Inventory, upload, retirement and other mutation preflights do not opt in.
No mutation runs in a retry callback and no signer, domain endpoint or region fallback is added.

A normal engine capability proof remains 13 serial GETs. A failure at native group occurs after
nine reads; root policy is the thirteenth read. Prior successful reads are reused for ordinary
429/transport retries within that delivery. A queued 401 discards its partial capability proof:
its next delivery must produce a fresh complete proof within 30 seconds instead of carrying stale
permissions through a queue wait. The same original checkpoint, key deadline and six-delivery
operation budget survive an authorized resume without reset.

Endpoint-specific regressions cover 401 recovery and fatal 403/404 at eight proof boundaries,
plus the initial configured-domain test. Separate cases prove established inventory/upload/retire
401 failures do not become candidate propagation waits and a missing authority guard prevents I/O.

## Initial identity propagation pause — 3 December 2026

Application-managed signing rotations persist a 240-second minimum after independently confirming the exact
uploaded public key and before first authenticating the candidate. This conservative starting point
is at least 240 seconds after upload acknowledgement. The existing sealed `propagation_not_before`
checkpoint drives delayed native enqueue; early or duplicate deliveries recheck authority and
checkpoint integrity, then return without provider I/O. No worker sleep, new table or coordinator is
introduced. The minimum consumes no `propagation_attempts`; longer propagation still uses the same
bounded exponential backoff and fresh readiness proof. It adds zero OCI calls or mutations.
OCI and simulated application workers enable it. Standalone engines default to immediate phase
progression, allowing callers with their own scheduling policy and fixed-clock test fixtures.

This slice implements the minimum for signing rotation only; onboarding and other identity
first-use boundaries are deferred and are not qualified by this change.

The user limited this change to replacement-key rotation. Other working identity flows, including
onboarding and bootstrap, remain deferred unless separately requested. The rotation-specific
initial pause supersedes the earlier blanket preference against fixed waits only at this boundary. Failed-authentication caching has not been established for the observed run;
the implementation relies only on delayed identity readiness. An initial minimum does not
guarantee propagation is complete.

The original retained rotation now succeeded, using confirmed version 3 as Vault CURRENT and the
selected signer, with independent administrator/root configuration proof and old-key absence.
One original request and two manual resumes were recorded; the final resumed segment completed
automatically. No duplicate stage was found, and 8443 retained its original process. This qualifies
recovery and CURRENT promotion, not a fresh uninterrupted rotation or the newly added minimum.

Targeted checkpoint: 5,567 backend unit tests passed, with 95.0169% complete-source line coverage
(22,176/23,339 statements across 274 modules), no failures, errors or skips. All 62 selected
PostgreSQL tests and the native-worker browser case passed, including restart/early-delivery
protection for the one-second minimum. Ruff, inline documentation, design links, publication and
secret checks passed; Bandit reported zero findings. Independent security, documentation and OCI
request-efficiency reviews found no remaining blocker. This is a targeted checkpoint, not a full
milestone suite or hosted qualification.

The qualified update is installed on 8445 with a private database backup and exact business-row,
settings and private frontend preservation checks. No OCI job was added by the update; 8443's
listener was unchanged. The later fresh live rotation with the minimum enabled passed; see the qualification below.

### Fresh uninterrupted rotation qualification

The user-started 8445 rotation on 3 December completed from 12:24:54 to 12:31:19 p.m. ET without
an attention outcome or resume. Independent GET-only verification confirmed selected generation 4,
Vault CURRENT 4, candidate administrator/root configuration access, a single active candidate key,
old-key absence, no duplicate staged version and the next rotation schedule. Saved 8443 was
unchanged. This is one successful fresh laptop run, not hosted or other-flow qualification.

The six native waits comprised two during staging, three candidate-proof 401 continuations and
one after CURRENT acknowledgement. First complete candidate proof succeeded about four minutes
six seconds after upload readback. The exact failing endpoint/request ID was not retained, so
propagation and negative caching cannot be distinguished from the available evidence. The precise
second staging read condition is also unproven. See the
[live manifest](../how-to/real-oci-test-manifest.md#fresh-uninterrupted-signing-rotation--3-december-2026).

### Ten-second initial pause experiment

After the first uninterrupted run, the user requested an initial minimum of ten seconds instead
of one second for the next 8445 test. This changes only the upload-readback-to-first-candidate-proof
queue eligibility time. The exponential backoff schedule, six-continuation budget, exact-target
guards and fresh readiness proof remain unchanged. The earlier successful live run used one second;
it did not qualify the ten-second setting. The later ten-second live result and manual recovery
are recorded below. Compare candidate-verification 401 continuations
and total elapsed time against the one-second baseline (three candidate continuations, approximately
6 minutes 24 seconds overall). Report staging and CURRENT readback waits separately. If ten seconds
still incurs candidate continuations, the planned next experiment was thirty seconds; the user
has now authorized that preparation, described below.

The ten-second update passed 162 focused units, the PostgreSQL restart/early-delivery regression
(no candidate proof at 0, 1 or 9 seconds; eligible at 10), and the native-worker browser case.
Ruff, inline documentation, document links, publication/secret checks and independent documentation,
security and request-efficiency reviews passed. This targeted timing checkpoint reuses the prior
complete-source coverage qualification; it is not a new complete suite run. It was installed on
8445 with a private backup and exact business-row/settings/private-asset preservation checks.
Saved 8443 was unchanged and no rotation was started by the update. The subsequent ten-second
result required one resume; see below.

### Ten-second live result and resumed-page diagnosis

The ten-second experiment started at 12:40:01 p.m. ET on 3 December. It incurred two staging
continuations and four candidate-proof 401 continuations, exhausting the shared six-wait budget.
Candidate proof subsequently passed, and CURRENT promotion was dispatched, but the mandatory
post-acknowledgement wait could not be queued. The operation held in activation after approximately
6 minutes 34 seconds. This failed both the zero-candidate-retry and uninterrupted-completion goals.

The user explicitly resumed the same operation once. It completed at 12:47:45 p.m. ET; the total
7 minutes 44 seconds includes the human recovery interval and is not an uninterrupted timing
comparison. Independent GET-only checks confirmed CURRENT/selected version 5, administrator/root
access, a single active candidate public key and old-key absence. Saved 8443 remained unchanged.
The one-second baseline had three candidate continuations, no resume, and completed in 6 minutes
24 seconds. One run per setting and randomized backoff do not establish a causal timing benefit.

The browser retained generation 4/attention after the successful resume. A read-only page reload
showed generation 5 and the next schedule. Source inspection identifies the race: OCI resume queues
the operation while retaining its attention head until the worker claims it. An immediate status
read therefore reports attention with no available action. The UI stops polling attention states,
so it can retain that transitional response after completion. This observation is recorded for a
separate approved UI/status fix; the timing experiment does not change presentation or polling.

### Thirty-second initial pause preparation

The user subsequently authorized preparing a thirty-second initial pause and installing it after
the active ten-second rotation completes. The working source and synthetic timing tests use thirty seconds. Preparation and tests ran
while the saved 8445 runtime retained its private ten-second snapshot. The original operation has
now completed after one user resume and independent CURRENT/retirement verification.
The first-proof pause still consumes no retry allowance and adds no provider calls or mutations.
Exponential backoff, authority checks, readiness lifetime and the six-continuation limit are
unchanged. Native early-delivery regression checks admission at 30 seconds after rejecting
deliveries at 0, 1, 10 and 29 seconds. Browser polling allows the deliberate longer pause.
No subsequent live rotation is started by preparing this change. Keep 8443 untouched.

The thirty-second setting is installed on 8445 after the prior operation completed and independent
CURRENT/old-key checks passed. Its 162 focused units, PostgreSQL timing/restart test, browser test,
static/privacy checks and independent reviews passed. Private backup and exact business-row,
settings and frontend-asset checks passed, with 8443 unchanged and no new OCI job enqueued.
The shared wait-budget and resumed-page status issues remain recorded separately. This is a
targeted timing checkpoint. Its later live result required one resume, as recorded below.

### Sixty-second initial pause preparation

The user requested sixty seconds for the next experiment while the thirty-second rotation was
still active. Preparation changed only the next upload-readback-to-first-proof deadline, while
8445 retained its private thirty-second snapshot. That operation has now completed after one user
resume, with independent CURRENT 6 and old-key absence verified.
The sealed minimum consumes no continuation allowance and remains outside the fresh thirty-second
capability-proof window. Backoff, six-continuation limit and exact mutation/authority guards are
unchanged. Tests reject early deliveries at 0, 1, 10, 30 and 59 seconds and admit at 60 seconds;
the browser test allows the deliberate longer wait. Install only after the current rotation
finishes and independent CURRENT/old-key verification passes. No next live rotation is started
automatically. Keep 8443 unchanged.

### Thirty-second live result and approved resume-status fix

The thirty-second run started at 12:51:24 p.m. ET on 3 December. It used one staging continuation
and five candidate-proof 401 continuations, exhausted the six-wait limit, and held during CURRENT
publication after approximately 6 minutes 55 seconds. The pointer update had been accepted. A
GET-only held check confirmed CURRENT 6 with both public keys active and retirement undispatched.
One user resume completed it at 1:00:03 p.m. ET: 8 minutes 39 seconds total including recovery.
Independent final checks confirmed selected/CURRENT 6, candidate administrator/root access, one
active key, old-key absence, no duplicate staged version and a successor schedule. Saved 8443
remained unchanged.

The three observed settings produced candidate continuations of 3, 4 and 5 for initial minima of
1, 10 and 30 seconds. Only the one-second run completed without intervention. Their overall times
were 6:24, 7:44 and 8:39 respectively; the latter two include human recovery. Randomized/shared
backoff and one sample per setting prevent causal timing conclusions. None avoided candidate 401s.

The user then approved fixing the stale post-resume error. A queued operation whose credential
head remains attention now projects `rotating` with no available action. The real head/read gate
remains held until the worker claims it. This keeps the existing UI polling through completion
instead of retaining a transitional attention response. Genuine held work still shows attention.
No labels, layout, controls or provider traffic changed. A focused regression failed before the
fix and passed after it; PostgreSQL checks preserve the read gate, and component/browser tests
prove progress to the next schedule without refresh. The browser response fixture is isolated;
it does not claim a new live OCI qualification of this UI correction.

The sixty-second minimum and approved queued-resume projection fix are installed on 8445 after
independent confirmation of the prior operation's CURRENT 6 and old-key retirement. Backend
complete-source units passed 5,569 tests at 95.0169%; frontend complete-source units passed 721
tests at 96.2376%. Four selected PostgreSQL regressions and the native-worker browser test passed,
including the isolated resume response fixture without a post-submit reload. Ruff, TypeScript,
inline/design/privacy checks and independent documentation, security, efficiency and responsive
reviews passed. This remains a targeted checkpoint rather than a full milestone suite.

The update retained an owned private backup and exact business-row/settings/private-frontend
checks, preserved 8443 and enqueued no rotation. The shared six-wait limit is unchanged. At installation, live
sixty-second timing and the corrected display during a naturally occurring OCI resume were Pending.
The later sixty-second timing result required one resume, as recorded below; live confirmation of
the corrected display remains distinct from backend completion.
The private ordered call report separates modeled worker traffic from 19 captured
diagnostic GETs; it does not claim a measured worker wire total.

### 120-second initial pause preparation

The user requested a 120-second initial pause while the sixty-second rotation remained active.
Preparation changed only the next upload-readback-to-first-proof deadline, while 8445 retained
its private sixty-second runtime. That operation has now completed after one user resume, and
independent checks confirmed CURRENT/selected version 7 and old-key absence. The initial pause remains outside the separate thirty-second capability proof
window and consumes no continuation allowance. Retry budgets, backoff, region selection, mutation
fences and the queued-resume status fix remain unchanged. Timing regressions reject delivery at
0, 1, 30, 60 and 119 seconds and admit it at 120 seconds. Browser completion polling allows the
deliberate longer pause. No next rotation is started automatically; preserve 8443.

### Sixty-second live result

The sixty-second run began at 1:33:25 p.m. ET on 3 December. Two staging continuations plus four
candidate-proof 401 continuations consumed the six-wait budget. Candidate proof subsequently
passed, but the mandatory post-CURRENT continuation could not be scheduled. It held after about
7 minutes 25 seconds. One user resume completed it at 1:42:37 p.m. ET, for 9 minutes 12 seconds
overall including manual recovery. Independent GET-only verification confirmed CURRENT/selected 7,
candidate administrator/root access, one active new key, old-key absence and the next schedule.
The saved 8443 listener was unchanged. The exact rejecting endpoint remains unrecorded.

The 1/10/30/60-second settings produced 3/4/5/4 candidate 401 continuations respectively. Only
the one-second run completed without a resume. Overall times were 6:24, 7:44, 8:39 and 9:12; the
last three include recovery. These single samples and randomized/shared backoff do not establish
a causal delay effect. None eliminated candidate 401s.

The 120-second minimum is installed on 8445 after independent verification of CURRENT/selected 7
and old-key absence. Its 162 focused units, PostgreSQL timing test and native-worker browser case
passed, with static/privacy checks and independent reviews. The browser retains its no-refresh
resume regression. This timing-only checkpoint reuses the prior complete-source coverage gates;
it is not a full milestone suite. Private backup and exact business-row/settings/private-asset
checks passed, 8443 was preserved, and no new rotation was enqueued. Live qualification subsequently completed automatically with four candidate 401 continuations,
as recorded below. No redundant-read optimization, per-request tracing or retry-budget change
is included.

### 120-second live result and client isolation

The 120-second run on 3 December started at 1:47:56 p.m. ET and completed at 1:56:55 p.m. ET,
about 8 minutes 59 seconds. It recorded one rotate request, no attention outcome and zero resumes.
Independent GET-only verification confirmed selected generation/CURRENT 8, candidate native/domain
administrator and root configuration access, one active new public key, old-key absence, exactly
eight Vault versions and a successor schedule. Saved 8443 remained unchanged.

It used four candidate-proof 401 continuations, one staging continuation and one CURRENT
continuation: all six wait slots, without holding. The 120-second pause did not eliminate 401s or
reduce their count relative to the sixty-second run. Unlike that run, it used one rather than two
staging slots and could therefore schedule CURRENT confirmation. Initial minima of 1/10/30/60/120
seconds produced 3/4/5/4/4 candidate continuations, 0/1/1/1/0 resumes and overall times of
6:24/7:44/8:39/9:12/8:59. Times with resumes include human recovery. One sample per setting and
randomized/shared backoff do not establish a causal delay effect. The exact rejecting endpoint
still cannot be recovered from the retained worker trace.

The user asked whether a candidate reused the previous signer's client. Installed source matches
the inspected runtime/factory: every construction allocates a new explicit API signer, native
Identity client, domain client and their sessions/adapters. A new real-pinned-SDK offline regression
constructs old/new/new-retry sets and proves three distinct signers, six clients, six sessions and
six HTTPS adapters. It checks prepared Authorization key IDs and cryptographically verifies all
six request signatures using the expected old or new public key. Network egress alone is replaced.
This proves the exercised factory behavior; it does not log live worker object IDs or explain OCI
401s. No runtime/client code was changed during the operation. The isolated/runtime/transport
selection passed 66 tests, with Ruff, inline checks and independent security/documentation review.

The 13-read capability proof includes two duplicate Vault reads because the engine and provider
both load the same exact material, plus a repeated domain read in the access helper. This is an
implementation inventory, not an OCI minimum. Reusing verified facts within an attempt is a
separate potential optimization; freshness across queue/mutation boundaries must be reviewed
independently. No such optimization was introduced into these timing experiments.

### 240-second initial pause preparation

After the automatic 120-second run, the user requested 240 seconds for the next local experiment.
Preparation changes only the upload-readback-to-first-candidate-call deadline. The explicit fresh
API signer/client construction, six-wait limit, exponential backoff and separate thirty-second
capability-proof window remain unchanged. Timing regressions reject delivery at 0, 1, 30, 60,
120 and 239 seconds and admit it at 240 seconds.

The signing browser journey now needs its deliberate four-minute pause: its completion poll is
270 seconds, the case is bounded at 300 seconds, and that journey's parent subprocess is bounded
at 300 seconds. Other journey limits remain unchanged, as does the aggregate 900-second gate.
The success assertions are unchanged. The user subsequently clarified that local value-only
adjustments should use focused unit and database timing checks, rather than another browser run.
The 240-second change passed those focused gates; the optional browser run is not a deployment
gate. Required milestone/CI suites remain unchanged. Install on 8445 after the newly user-started
120-second repeat operation completes, preserving its data/settings/private assets and leaving
8443 untouched. No live rotation is started by the update. Live effectiveness remains Pending.

### Repeat 120-second run and installed 240-second setting

The user started a further operation before the 240-second update was installed. It therefore
remained a 120-second repeat. It completed automatically with no hold/resume in 447.783 seconds;
independent verification confirmed CURRENT/selected 9, required new-signer access, one active key
and exact old-key absence. Audit hashes were independently checked. Two staging waits, one
verification-proof 401, one fresh activation-proof 401 before promotion, and one CURRENT wait
consumed five continuations. In particular, a full proof passed before another proof returned 401.
Future counting must include pre-promotion activation proofs; phase alone is insufficient to
classify every post-promotion wait. Exact rejected request names remain unrecorded.

The 240-second setting is now installed on 8445 after focused units/database timing checks, static
checks and independent reviews. The optional browser run also completed, but is not a local gate
for value-only changes under the user's clarified cadence. Its parent/case bounds accommodate
the deliberate four-minute delay for later required CI/milestone runs. Private backup and exact
business-row/settings/assets preservation passed, 8443 was unchanged and no rotation was started.
The shared retry budget and fresh-client implementation remain unchanged. The later historical-path 240-second live result is recorded in the current simplified-flow
section; it does not qualify the changed proof/promotion/retirement implementation.

## Simplified signing rotation — 3 December 2026

The current rotation reuses exact, independently verified receipts instead of rechecking unchanged
administrator assignments and root policy at each phase. It uses a 300-second initial
upload-readback-to-first-authentication minimum, the original six-continuation budget, child home
region, exact domain endpoint, immutable key/version bindings and one-send mutation fences.
Other identity workflows are unchanged.

The engine's candidate proof now uses four GETs: owned Vault metadata, the exact immutable bundle,
native `get_domain`, and SCIM `get_user`. The two child responses must authenticate with the exact
candidate and match the bound domain and subject. This proves native/domain access, not a new full
administrator-assignment or root-policy audit. Successful proof flows directly into promotion in
the same worker attempt; it is not queued for another identical proof. The deadline begins before
the original proof's material load. The final promotion callback must still run before that start
plus 30 seconds, with current authority and revision; intermediate reads cannot renew the deadline.
A restart before promotion dispatch requires a new proof. A guarded candidate-proof 401 can defer
only that read-only phase; its partial proof is discarded.

Promotion makes two preflight GETs: the exact candidate's version metadata (including operation
name, nondeleted state and PENDING/CURRENT stage), then owned secret metadata with CURRENT/ETag.
The successful same-attempt proof and retained stage receipt supply custody provenance, so no
version enumeration or bundle reread is needed here. The original secret/name/ownership binding,
expected predecessor and narrow generation-2 legacy anchor remain checked. One ETag-conditional
CURRENT update follows the final authority/deadline callback. Acceptance yields to the native queue.
Any delivery after `promote_dispatched` performs only one owned CURRENT metadata GET; it never
repeats the update or the child proof. Confirmed CURRENT permits database activation.

Retirement loads the exact confirmed candidate once (two Vault GETs) and constructs a fresh
native-only client without domain/SCIM rediscovery. Before fencing DELETE, a complete native
`ListApiKeys` preflight must authenticate the candidate and show exactly the active old/candidate
pair. If positive complete inventory already proves the candidate active and old absent, retirement
can finish without a DELETE. Unexpected slots or wrong/incomplete records hold before dispatch.
One DELETE then targets the frozen old user/fingerprint; positive complete native readback must
show the candidate active and the exact old key absent. Each normal listing costs one GET, giving
four retirement reads. A 404 alone proves no absence. The subject provenance is the previously
independently authenticated enrollment receipt, not a fresh SCIM observation. A new unexpected slot
introduced after preflight is left untouched and holds completion; the exact old key may already
have been removed when post-delete readback detects it.

A 401 on either exact retirement list is eligible for the existing guarded, finite native
continuation. This opt-in does not cover DELETE, ordinary inventory or unrelated principals;
403/404, TLS, changed bindings and revoked authority remain fatal. Successful pages are retained
when a later eligible page retries. The adapter distinguishes explicit no-send (`effect=none`)
from unknown egress: only an attested no-send clears the delete fence and records
`SIGNING_KEY_RETIREMENT_UNVERIFIED`. An unknown result retains its fence, permitting readback only,
never a blind DELETE resend. A sent/uncertain retirement resumes from complete positive inventory.

| Normal one-page source model | GET/list calls | Mutations |
| --- | ---: | --- |
| Stage, reconciliation, upload and upload readback (unchanged) | 30 | One stage and one public-key upload |
| Candidate proof | 4 | None |
| Confirmed CURRENT preflight | 2 | One conditional pointer update |
| CURRENT reconciliation | 1 | None |
| Retirement material, native preflight and complete key readback | 4 | One exact old-key DELETE |
| **Total** | **41** | **4** |

These are source counts for an uninterrupted one-page path without extra retries, not measured
wire totals. The earlier 40-read simplified model omitted native retirement preflight; the 123-read
completed-phase model and 13-read capability proofs also describe historical implementations. Eligible throttling/transport retries repeat only the affected GET or
page within a delivery; successful pages are retained. Delayed deliveries rebuild only the required
phase, with no mutation replay, unrelated write or signer/region fallback.

The last live 240-second run used the historical implementation. It completed automatically in
562.383 seconds with two verification-phase 401 continuations; independent GET-only checks confirmed
selected/CURRENT 10, required signer access, one active key and old-key absence. That run does not
qualify this simplification. The first simplified-flow live run reached CURRENT 11 but held
with both old/candidate public keys active. A read-only reproduction observed `ListApiKeys` HTTP
401. The retained delete fence records authorization/possible egress, not proof of a sent DELETE;
the scoped Audit lookup did not establish a DELETE request. It is unsafe to infer no-send from that
gap. This observation motivates the native preflight and bounded list-401 handling above. The
corrected flow is **Pending deployment and live recovery qualification**; no recovery or successful
retirement is claimed here. Measured worker request accounting also remains Pending.

At that held checkpoint, Vault version 10 carried PREVIOUS and versions 1–9 carried DEPRECATED.
These stages do not authorize cleanup. Only DEPRECATED versions may enter any later cleanup
eligibility review; PREVIOUS, CURRENT, PENDING and retained operation pins remain protected. Version
deletion/scheduling would require separately approved, narrowly scoped IAM grants and exact-target
review. The retirement correction itself added no such grant or scheduling action; the later
[exact cleanup source](#exact-retired-vault-version-cleanup--3-december-2026) remains separately
Pending live IAM/deployment/qualification.
Source/unit/database checks and their exact results remain distinct from live qualification.

## Exact retired Vault version cleanup — 3 December 2026

After verified public-key retirement, the current worker source can schedule only the exact earlier
retired version authenticated by the successful predecessor rotation receipt. The source lookup
checks its sealed outcome/hash, subject, credential, secret, contiguous generation and matching
uploaded key. It never enumerates all historical versions, reads private bundles or changes CURRENT
to manufacture eligibility. The current old version is normally PREVIOUS and stays protected;
the target is the earlier predecessor's retired version when it is DEPRECATED.

The normal eligible path adds two preflight GETs: owned ACTIVE secret metadata proving exact
CURRENT, then exact-version metadata proving DEPRECATED and supplying its ETag. The final callback
commits one cleanup dispatch fence and rechecks current attempt/version authority. One
`ScheduleSecretVersionDeletion` request uses that ETag with empty details, selecting OCI default
retention. There is no immediate postwrite GET. Accepted/uncertain egress defers to the existing
bounded native queue, then two metadata GETs independently recheck owned CURRENT, exact target and
positive `time_of_deletion`. Successful pages/reads are not repeated to retry an unrelated failure.

`vault_cleanup_dispatched` permits reconciliation only; absence of a deletion date never permits a
second schedule. An existing date is preserved. A temporarily PREVIOUS target or eligible transient
read can wait only within the remaining six-continuation budget and original expiry. Caught cleanup failure or
exhaustion produces a separate `vault_cleanup_result=unverified`, preserving verified signing
rotation/public-key retirement. `scheduled` means positive scheduling metadata, not completed
physical deletion. Optional unused cleanup fields remain omitted from sealed historical payloads.

Core signing rotation remains the 41-GET/four-write one-page source model. One newly eligible
cleanup adds four normal GETs and one scheduling mutation across two deliveries: a combined
45-GET/five-write model, excluding retries or pagination. Missing/unverified predecessor evidence
holds cleanup separately rather than selecting a broader target. These are source counts, not
measured worker request totals.

Development and hosted IAM source validation passed for operation-specific application-worker
grants; live worker IAM is not yet applied. Deployment and live scheduling/readback qualification
remain Pending. This source update claims no live scheduling, recovery or operator backfill.
See the [cleanup contract](signing-key-rotation.md#retired-vault-version-cleanup) and
[live manifest](../how-to/real-oci-test-manifest.md#retired-vault-version-worker-cleanup--3-december-2026).

### Other identity first-use boundaries

The read-only inventory below is deferred background context, not planned work or a demonstrated
defect in the working flows. The user chose to keep this change scoped to signing-key rotation:

- Initial permanent-key enrollment: `OciAutomationSigner.run` selects authenticated group, role and
  upload receipts, then calls `inspect_automation_signer` without an explicit initial minimum.
  Use the existing owned setup continuation and authenticated receipt times for this follow-up.
- User creation and administrator assignments: `identity_setup_oci` verifies write receipts, but
  dependent grants, key uploads and password installation can follow immediately. Review the
  write-to-dependent-use transition without replaying a successful setup baseline.
- Active recovery-password installation verifies the password-state receipt and Vault content;
  it intentionally performs no password authentication. Preserve that design. The legacy password
  verifier's single durable authentication claim must remain single-send.
- Externally installed bootstrap keys have no application-owned upload acknowledgement. Do not
  invent a timestamp or infer that the application installed them.

No change to these paths is required by this rotation slice. The verified current implementation
covers replacement-key rotation only.

## Exceptions and future operations

Pure database reads do not use network backoff. Standalone adapter callers without the kernel's
explicit dispatch gate retain single-pass preflight behavior. The legacy machine-login verifier is
not the production recovery-password qualification path. No shared quota coordinator is introduced.

Future import, delete, user enrollment, rotation and repair work must inventory preflight, polling,
post-acknowledgement, checkpoint and completion reads at implementation time. This inventory does
not automatically qualify those future paths. See the standing requirement in
[AGENTS.md](../../AGENTS.md) and the
[OCI SDK call design](../engineering-design/08-oci-sdk-call-design.md).

Tests must exercise delayed HTTP 200 state, actual SDK exception classes, exhausted reads,
authority/revision changes during waits, stale caches and exact call counts. Unit and disposable
PostgreSQL evidence supplement live qualification; neither substitutes for it.


### 300-second initial pause experiment

The 8445 experiment extends the minimum from 240 to 300 seconds after independent upload
readback and before any replacement-key authentication. The worker persists the queue deadline
and keeps the existing retry budget. The generation-12 baseline completed in 413.019 seconds
with zero Proof 401 continuations and one retirement wait. A new live run is needed to compare.
Vault staging, CURRENT confirmation and deletion scheduling still use their normal readback waits.
The signing browser journey reserves 330 seconds for completion and 360 seconds for the case
and its parent subprocess. The aggregate integration budget remains 900 seconds.

The live 300-second trial completed automatically in 483.050 seconds, compared with 413.019
seconds for the preceding 240-second run. It used four queued continuations: two for Vault
staging, one for CURRENT confirmation, and one for deletion schedule readback. It had no Proof
401 continuation or retirement wait. In the staging audit window, the write and recorded reads
returned HTTP 200. The extra staging wait followed four metadata responses before version listing,
consistent with the secret still being unavailable for readback. No 429 was recorded there.
Independent reads confirmed CURRENT 13, generation-12 public-key absence, and Vault version 11
scheduled for deletion. No manual resume was requested and 8443 was untouched.

## OCI tenancy override application

| Phase | Normal OCI interactions | Retry and authority |
| --- | --- | --- |
| Editor, preview, and acceptance | None | The assigned baseline, exact child, administrator revision and reviewed values are frozen in SQL. |
| Child signer and scope | Two exact parent Vault GETs and one native child tenancy GET for an effective change | Existing Vault read guard and shared bounded native read retry; the child signer and home region remain fixed throughout one run. |
| Changed category preflight | One exact policy, quota, or budget GET | Verify immutable setup receipt, ownership marker, child scope, resource ID, expected old value and ETag. No mutation is authorized by a read guard. |
| Conditional update | At most one PUT per changed category; none for an already matching value | Persist the category's possible dispatch before egress. Use If-Match and the client's one-send transport. No mutation retry on rate limit, lost reply, expiry, or CAS conflict. |
| Independent readback | One exact GET per acknowledged or possible update on the normal path | Bounded backoff with a rechecked operation, signer and assignment. Read back a possible dispatch on redelivery or resume. Verified prefixes remain sealed. |

A mismatched identity, ownership marker, TLS error or foreign value stops the pass. A temporarily
visible old value can be read again within the configured budget. The worker sends no tag, list,
bootstrap or unrelated writes. SQL transactions end before every network request. Synthetic
SDK and PostgreSQL tests cover throttling on reads and writes, revoked authority, partial outcomes,
and exact-one dispatch across retries. Independent live write qualification is pending.

An explicit HTTP 400 from the update is a definitive rejection and triggers no post-write GET or
resend. A sole rejected dispatch releases the child with its previous assignment and verification
intact. If a previous category already verified, Atlas retains the reservation for the partial result.
A legacy unknown receipt can be closed as rejected only with independently correlated positive
provider evidence and exact unchanged object readback.

## OCI recovery network repair

The normal preview makes 20 GETs. Two parent Vault reads verify the exact automation key version.
One child domain read and one direct administrator grant read establish identity and authority.
The 16 distinct domain reads verify the retained Console graph and perimeter. Repeated references
to the same resource share the graph's read cache. The required-user refresh uses that same graph
to distinguish network-only drift without adding a perimeter GET.

The worker normally makes 36 GETs and one conditional PATCH. It repeats the 20-read preflight
under its own claim, checks the original capture's 30-second limit before sending and reads the
16-resource graph independently after acknowledgement. Each eligible GET has one retry owner
with 1, 2 and 4 second jittered caps. The post-write read starts with the exact perimeter.
A stale network list retries only that GET, before the other 15 reads. A 412 proves the compared
revision changed. An uncertain PATCH result holds the operation for review without resending.
Synthetic regressions count requests and verify exhausted reads and conditional rejection.
Operator qualification against a deliberately drifted managed perimeter remains pending.

## Manual automation access verification

The authenticated **Replace automation account** preview performs two parent Vault reads against
the exact registered secret and version. It returns only the derived public PEM and matching
fingerprint. Submission queues a replacement under the reviewed custody and operator session.

The worker resolves the same Vault version and constructs a fresh signer for the replacement OCID.
It reads the verified domain, proves absence of the old SCIM user through a complete scoped
inventory, and reads the new user, membership, role and root policy. The role query accepts an
exact user grant or a grant to the same verified built-in Administrators group. A later user check
requires current group membership before it can verify inherited access. The proof normally
makes eight reads, including the two Vault reads, with one bounded retry owner per request. It
performs no OCI writes or Vault changes.

For manually recreated automation users, OCI may omit the separate Console-access flag.
Verification and later signing still require API keys enabled, the local password disabled,
and all other credential capabilities explicitly disabled. An explicitly enabled Console-access
flag still fails verification.

The worker checks the initiating session, child revision, custody and the still-unstarted original
rotation before publication. Its 30-second proof budget includes the final authority checks.
Publication retires the old binding, advances the presence connection revision, changes the
signing target, and replaces the pending native schedule in one transaction. The new schedule
keeps the original due date. Key age, fingerprint and Vault version are preserved. Verification
or publication failure leaves the original database binding and job intact.

After success, the dialog closes and requests the existing full required-user check and an
independent assigned-configuration check for the same child. The replacement operation UUID is
the configuration request key, so replay cannot dispatch a duplicate. The required-user check
normally uses 25 reads plus one to four API-key inventory pages. The configuration check normally
uses seven reads plus two per tag default. See the
[live qualification matrix](../how-to/real-oci-test-manifest.md#manual-automation-access-qualification).

## Hosted database bootstrap

Each hosted Job, API and worker process constructs a shared OKE workload signer.
Each signature checks the cached lifetime locally. Renewal adds one proxy token
POST when due, with no pagination or SDK retries. Concurrent callers serialize
renewal and signing. Renewal failure stops before service dispatch and cannot
trigger read backoff. A service 401 never triggers automatic write replay.
Live qualification across the renewal boundary remains pending.

For the database bootstrap Job, four serial
GetSecretBundle CURRENT reads use exact IDs without discovery or pagination.
Each routine qualification reads its own credential once and requires explicit
authorization denials on the other three verified IDs. A successful first run,
repeat and three role checks total 20 bundle requests. Each eligible transient
failure adds up to three requests for that ID only, with jitter capped at 1, 2
and 4 seconds. The local immutable binding is rechecked before each attempt.
The SDK retry policy and implicit OKE 401 replay are disabled. A 401 fails the
proof. Stable 403/404 responses leave the retry loop immediately and only expected
authorization codes count toward the negative tests. No SQL, authentication,
or Kubernetes write is inside a retry callback. Verify the acknowledged Job UID
through status reads. Reconcile an interrupted Job before a new dispatch.
Live IAM propagation, managed PostgreSQL privileges and denial codes need
independent qualification in each environment.

## Staging tunnel and release migration

The pgAdmin helper lists database systems and Bastions once per page, then reads one
connection detail. One CreateSession is followed by up to 60 work-request polls and
one GetSession. After matching the returned key, session and target, only SSH can
retry. One initial attempt and up to four retries share the same key and exact
session, with waits of 2, 4, 8 and 16 seconds only on explicit public-key rejection.
The helper sends one DeleteSession on exit after validating the creation receipt.
SSH retries add no OCI reads or writes. Do not rerun an ambiguous create.
In staging, the same session connected after two rejections and 2- and 4-second
waits. PostgreSQL hostname and CA validation succeeded over TLS 1.3.

The staging migration task reads the migration secret's CURRENT bundle once, with
the same per-ID transient retry limit as bootstrap. It never performs bootstrap's
administrator or runtime password reads. Migration and SQL checks are outside all
read retries. The deployment must reconcile any ambiguous Job result. Verify live
before activating the web application.


### Hosted sign-in and administrator enrollment

The API uses one exact CURRENT database bundle read on startup. OAuth callbacks use
provider discovery, one Vault metadata read, one CURRENT bundle read, one code exchange
and a signing-key read. Each Vault GET has its own bounded retry budget and checks
the installation binding. Bundle throttling preserves verified metadata. Do not retry
the authorization code exchange. An interrupted callback requires a fresh sign-in.
The hosted adapter uses the development enrollment sequence with database reservations
instead of files. Confirm identity and membership against the exact Default domain and
environment group. Live IAM and replica failure qualification remain pending.

## Hosted first recovery enrollment

The operator helper reads only the pinned migration and recovery credentials. Per
credential, one Vault metadata GET verifies the environment name and compartment,
then the custody reader checks the immutable Vault and secret bindings with one
metadata GET immediately before its bundle GET. The human password prompt can
separate the initial MFA check from use. Six GETs total, sequential, no list,
pagination, fan-out, authentication retry or OCI mutation. Both SDK and reader
retries are disabled for this interactive procedure. An unavailable read ends
the session before enrollment. Verify account state after uncertain database
commit. Never replay a password write or rotate a seed to resolve uncertainty.
