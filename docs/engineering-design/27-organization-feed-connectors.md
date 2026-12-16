# Organization feed connectors

Approved V1 design. The Atlas receiver is implemented. Hosted activation is pending. An organization can maintain its own feed adapter and release it independently of Atlas. Atlas owns the versioned submission contract, source authority, employee mapping, publication and review. The administrator's existing CSV upload remains available alongside scheduled ingestion.

## Repository and deployment ownership

| Owner | Deliverables |
| --- | --- |
| Atlas repository | Internal feed listener, shared CSV parser and publication service, synthetic contract fixtures, application image and listener Service manifests |
| Installing organization | Private repository with its upstream authentication, paging and mapping, connector image, tests and nightly CronJob manifests |
| Environment platform owner | Cluster, namespaces, approved network paths, registry access, server certificate trust, and permission for each repository to deploy its own resources |

Each adapter produces the same four-column CSV. It can use any language. Atlas loads no third-party code and the connector needs no database access. An installation opts in by enabling a listener bound to one configured workspace, source and population. Development can exercise the protocol with synthetic data. Staging and production run independently in their existing clusters.

## Admission and publication

Serve the [V1 feed contract](../contracts/organization-feed-v1.md) from a dedicated internal listener using the Atlas image and a ClusterIP Service. Give it a separate process entry point and port from the browser API. The private flexible load balancer forwards to the browser port. Keep the feed route off that router. Use server-authenticated TLS for employee data and verify the Service DNS name using environment-managed trust. The connector needs no Atlas client credential.

The installation trusts any workload able to reach that listener. A separate connector namespace scopes deployment rights and secret access. The server assigns a stable service actor representing its cluster feed channel. Audit can identify the channel and delivery. It cannot identify a particular calling pod. Before activation, verify isolation from the external ingress, adjacent networks, and other environments, including direct routing to pod IPs.

The browser and listener share a publication transaction. The browser locks administrator authority. The listener requires its own restricted database login. Preserve the browser's session and grant checks. Resolve the listener's binding from trusted deployment settings and recheck the saved organization configuration under its workspace lock before accepting the feed. Fail closed on an absent or changed binding. Never turn a service actor into an administrator or accept caller-provided identity, scope, mapping or policy. The listener's process serves only feed submission and operational health. Qualify the minimum DB grants needed by that transaction. [Existing ingestion transaction](../../backend/src/otm/storage/organization.py)

## Seed and reset

In each environment, an authorized operator saves Organization Mapping (including root and LOB leaders) and publishes a full manual CSV against that definition. Keep the CronJob suspended until this succeeds. Atlas independently enforces both prerequisites on every new automated delivery, including CLI runs. A saved definition alone, a failed upload, a historical partial feed or a configuration-only reapplication cannot seed automation.

Add one nullable `org_workspace.manual_seed_feed_id` referencing a same-workspace published manual receipt. Start empty, including on upgrade where prior evidence is uncertain. Set it only in the successful authenticated full upload transaction. Clear it under the same workspace lock whenever source, population, root, LOB identities, leaders or identity aliases change, including a change later reverted. Label-only edits preserve it. Verify scope and seed provenance at admission. Use the current applied head’s underlying published feed for rolling comparisons. A configuration-only revision reuses the original receipt. This pointer avoids scanning historical versions on each push. [Snapshot storage](../reference/organization-storage.md)

A successful manual upload replaces the comparison baseline immediately. Only this authenticated path bypasses connector guardrails. It still enforces administrator access, configuration, file limits, parsing, ordering, reconciliation and audit. A Job that finishes extraction after a manual upload competes by receipt time against the new baseline. For any reset that must take precedence, suspend the schedule, settle active deliveries, save any revised definition, publish and verify the new full CSV, then resume. A failed reset leaves the previous publication intact.

## Full uploads and time

Both paths accept full snapshots only. Atlas assigns the time for both paths. Atlas records UTC when the complete body arrives, before waiting on the workspace lock. Use this first receipt instant for intake ordering and the displayed “Organization data as of” time once published. Reuse the original instant on replay. Reject an older or equal observation after a newer publication wins the lock. Preserve historical source timestamps and use the current applied feed’s receipt for display, including after configuration-only edits. The timestamp measures successful delivery freshness. It cannot prove when the upstream directory changed.

This revises the current [manual adapter](../../backend/src/otm/organization/web.py) and [source-time rules](../../backend/src/otm/organization/reconcile.py). Mark new intake evidence as receipt-timed and use the receipt as the effective observation clock in the envelope. Preserve any independently verified source date separately if a later contract supports it. Require a current export for a manual reset. An old file submitted today would otherwise appear current.

Full coverage is the submission requirement. Keep absence inference independently gated by authoritative source policy, confirmed census, freshness, profile and rooted-path checks. Require explicit per-channel qualification of receipt-time evidence for absence use (default off for new receipt-timed inputs). Until qualified, allow metadata publication with absence inference disabled. Preserve pending human reviews. A missing row never directly deletes a person or triggers a tenancy command.

## Automated admission

Serialize both channels under the existing workspace lock. Check binding and exact replay first. For a new delivery, check the seed and ordering, parse and normalize under the active configuration, then run these checks before changing either head, identities or reviews. No connector-supplied override is accepted.

| Check | Proposed acceptance rule |
| --- | --- |
| Top managers | Compare the distinct canonical `TOP_MGR` emails with the latest published full input. Require the same set. Reject unknown or missing leaders, blank hints on non-root rows and hints inconsistent with the resolved LOB leader. Allow the existing direct-report convention where a leader names the configured root. Exclude the root employee and normalize that convention to the leader’s own email on both sides. Reject an unusable baseline until corrected manually. |
| Size | Count unique employee rows in that input and the candidate, excluding inferred or retained people. For baseline B and candidate N, accept `75 × B ≤ 100 × N ≤ 125 × B`. The proposed inclusive ±25% band allows 76–126 employees for B = 101. Absolute parser limits still apply. |

Each successful full publication becomes the next comparison point. This rolling size check detects abrupt changes and can miss gradual drift. Reuse the existing proposal calculation to check reporting paths before writing versions. Reject unresolved non-root paths or unmapped leaders on automated intake. Return the [contract error](../contracts/organization-feed-v1.md) and commit only rejected receipt evidence and audit for guardrail failures. A rejected replay stays rejected after a reset. A new run evaluates the new baseline. For accepted feeds, publish through the existing transactional proposal, application, review and audit path.

## Organization screen

In the existing [Organization header](../../frontend/src/Organization.tsx), place **Organization data as of {UTC date and time}** beside a text status with an icon. Use **Current** through exactly 48 hours and **Overdue** with warning emphasis beyond 48 hours. Before first publication show **No organization data**. Remove the entire absence qualification suffix in both states. Keep **Upload CSV** visible as a neutral secondary action with existing permission and mapping checks. Follow the [Field Console button roles](../../DESIGN.md).

Return the applied feed’s `received_at` and server UTC in the organization read model. Recompute age at the boundary using elapsed time since that response. Refresh on successful upload, tab focus and every minute while visible so an overnight push appears without reload. Show refresh failure distinctly if current status cannot be verified. A rejected, superseded or duplicate delivery and a mapping edit cannot refresh the clock. A manual publication can. Monitor scheduled success separately so a manual reset cannot conceal a broken job from operators.

## Acceptance and rollout

1. Use synthetic contract and disposable PostgreSQL cases for missing definition, definition alone, failed seed, cross-scope seed, mapping changes and reversions, concurrent reset and push, stale ordering, response loss, conflicting replay and rejected replay after reset. Assert unchanged heads, identities, reviews and freshness on rejection. Exercise both census qualification states and denied administrator access.
2. Test counts 75, 76, 126 and 127 against 101. Cover manager substitution at equal count, missing leaders, aliases, root conventions, invalid paths, valid manual bypass and subsequent automated success. Verify historical partial receipts stay readable.
3. Exercise simulated and hosted read models and browser states before, at and after 48 hours, including focus, refresh failure, recovery and keyboard access.
4. Qualify internal TLS, ingress isolation, private image pulls, deployment permissions and CLI/Job parity in staging. Seed staging manually. Demonstrate publication, diagnostic logs, rejection, recovery and missed-run alerts. Run full milestone gates before release. Promote the same digest after approval and seed production independently. To roll back, suspend scheduling, settle active Jobs and restore the prior image digest. Correct published data through manual upload.
