# OCI creation read retry audit

This inventory covers the current real child-creation path. It records source behavior, not a claim
that every propagation condition has been reproduced in OCI. Live qualification remains separate.

## Shared retry owner

`backend/src/otm/providers/read_backoff_oci.py` owns bounded read retries. Six attempts use
equal-jitter waits capped at 1, 2, 4, 8 and 16 seconds: at most 31 seconds of waits, plus request
latency, for one read group. A group may issue multiple GET/list requests. Successful checks return
immediately. Mutation callbacks are outside the retry closure. SDK retries are explicitly disabled
for these calls to prevent multiplying attempts. This includes SDK transport failures and Atlas
validation of successful HTTP responses whose expected state is not yet visible.

Known transient transport/status failures and closed propagation codes may retry. Foreign bindings,
wrong content, malformed metadata, TLS verification failures and terminal lifecycle states stop.
HTTP 401/403 retry only within this bounded read window; retries do not grant missing permissions.
HTTP 409 retries only for IncorrectState/LockConflict; HTTP 501 is terminal.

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
