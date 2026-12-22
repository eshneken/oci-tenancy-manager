# Organization feed connectors

Approved V1 design. The OTM receiver is implemented. Hosted activation is pending. An organization can maintain its own feed adapter and release it independently of OTM. OTM owns the versioned submission contract, source authority, employee mapping, publication and review. The administrator's existing CSV upload remains available alongside scheduled ingestion.

## Repository and deployment ownership

| Owner | Deliverables |
| --- | --- |
| OTM repository | Receiver, CSV contract, synthetic fixtures, listener Service and centralized deployment workflow for approved workloads |
| Installing organization | Independent private connector source, tests, image publication and reference CronJob specification |
| Platform operator | Namespaces, network access, manual Secret installation and recovery, approval of workload configuration and image digests |

Each adapter produces the same four-column CSV. It can use any language. OTM loads no third-party code and the connector needs no database access. An installation opts in by enabling a listener bound to one configured workspace, source and population. Development can exercise the protocol with synthetic data. Staging and production run independently in their existing clusters.

## Centralized deployment and operator-managed Secrets

This is the approved deployment design. Staging qualification is pending. The two repositories build and publish independently. A connector build ends at the registry. An operator starts a separate deployment in OTM by selecting the environment, approved workload and immutable image digest. Updating one image leaves other workloads unchanged. No cross-repository dispatch, checkout of private source or transfer of credentials is required.

Use one protected application deployment identity per environment, separate from Terraform provisioning. Apply the [environment and promotion controls](24-environments-and-promotion.md) and [network admission rules](../how-to/oke-network-traffic.md). Verify the release and target, admit only the approved job's temporary address, authenticate to Kubernetes and remove that admission on exit. Qualify abandoned-rule cleanup before activation. The connector build needs no cluster access or OCI federation.

Bind the selection to an operator-reviewed workload template, registry, digest, namespace, command, Secret references and public CA configuration. Keep installation-specific values outside the public repository. Reject arbitrary manifests, commands and Secret selectors. A pod that can mount a Secret can expose it, so restrict workload updates even when direct Secret reads are denied. Use namespace-scoped RBAC and omit service account tokens from connector pods with no Kubernetes API dependency.

Before first deployment in each environment, an operator installs three namespace-local Secrets using an approved Kubernetes client. Separate upstream credentials, read-only private registry authentication and the connector client certificate and key. Only the workload references belong in the template. The deployment job requires no permissions to read or mutate any Secret. Exclude all three from reconciliation, pruning, rollback and teardown. The platform manages the public listener CA in a separate ConfigMap. Use `otm` in internal resource names, configuration keys and paths.

Deploy suspended. Verify the three Secret references, image pull, trust chain and manual seed before enabling scheduled deliveries. For rotation, suspend scheduling, settle active runs, update the affected Secret manually, then verify a fresh Job and receipt before resuming. After namespace loss, restore all three Secrets from approved credential sources before redeploying. Reestablish a manual baseline if the receiver also lost its data. The connector operator guide owns the exact installation commands and recovery checks.

## Admission and publication

Serve the [V1 feed contract](../contracts/organization-feed-v1.md) from a dedicated internal listener using the OTM image and a ClusterIP Service. Give it a separate process entry point and port from the browser API. The private flexible load balancer forwards to the browser port. Keep the feed route off that router. Use mutual TLS. Verify the Service DNS name against the environment server CA and require a client certificate issued by a separate environment CA dedicated to this connector.

The listener rejects unauthenticated connections even when a workload can reach its pod IP. A separate connector namespace scopes deployment rights and secret access. The server assigns a stable service actor representing its cluster feed channel. Audit can identify the channel and delivery. It cannot identify a particular calling pod. Before activation, verify isolation from the external ingress, adjacent networks, and other environments, including direct routing to pod IPs.

The browser and listener share a publication transaction. The browser locks administrator authority. The listener requires its own restricted database login. Preserve the browser's session and grant checks. Resolve the listener's binding from trusted deployment settings and recheck the saved organization configuration under its workspace lock before accepting the feed. Fail closed on an absent or changed binding. Never turn a service actor into an administrator or accept caller-provided identity, scope, mapping or policy. The listener's process serves only feed submission and operational health. Qualify the minimum DB grants needed by that transaction. [Existing ingestion transaction](../../backend/src/otm/storage/organization.py)

## Seed and reset

In each environment, an authorized operator saves Organization Mapping (including root and LOB leaders) and publishes a full manual CSV against that definition. Keep the CronJob suspended until this succeeds. OTM independently enforces both prerequisites on every new automated delivery, including CLI runs. A saved definition alone, a failed upload, a historical partial feed or a configuration-only reapplication cannot seed automation.

Add one nullable `org_workspace.manual_seed_feed_id` referencing a same-workspace published manual receipt. Start empty, including on upgrade where prior evidence is uncertain. Set it only in the successful authenticated full upload transaction. Clear it under the same workspace lock whenever source, population, root, LOB identities, leaders or identity aliases change, including a change later reverted. Label-only edits preserve it. Verify scope and seed provenance at admission. Use the current applied head’s underlying published feed for rolling comparisons. A configuration-only revision reuses the original receipt. This pointer avoids scanning historical versions on each push. [Snapshot storage](../reference/organization-storage.md)

A successful manual upload replaces the comparison baseline immediately. Only this authenticated path bypasses connector guardrails. It still enforces administrator access, configuration, file limits, parsing, ordering, reconciliation and audit. A Job that finishes extraction after a manual upload competes by receipt time against the new baseline. For any reset that must take precedence, suspend the schedule, settle active deliveries, save any revised definition, publish and verify the new full CSV, then resume. A failed reset leaves the previous publication intact.

## Full uploads and time

Both paths accept full snapshots only. OTM assigns the time for both paths. OTM records UTC when the complete body arrives, before waiting on the workspace lock. Use this first receipt instant for intake ordering and the displayed “Organization data as of” time once published. Reuse the original instant on replay. Reject an older or equal observation after a newer publication wins the lock. Preserve historical source timestamps and use the current applied feed’s receipt for display, including after configuration-only edits. The timestamp measures successful delivery freshness. It cannot prove when the upstream directory changed.

This revises the current [manual adapter](../../backend/src/otm/organization/web.py) and [source-time rules](../../backend/src/otm/organization/reconcile.py). Mark new intake evidence as receipt-timed and use the receipt as the effective observation clock in the envelope. Preserve any independently verified source date separately if a later contract supports it. Require a current export for a manual reset. An old file submitted today would otherwise appear current.

Full coverage is the submission requirement. Keep absence inference independently gated by authoritative source policy, confirmed census, freshness, profile and rooted-path checks. Require explicit per-channel qualification of receipt-time evidence for absence use (default off for new receipt-timed inputs). Until qualified, allow metadata publication with absence inference disabled. Preserve pending human reviews. A missing row never directly deletes a person or triggers a tenancy command.

## Automated admission

Serialize both channels under the existing workspace lock. Check binding and exact replay first. For a new delivery, check the seed and ordering, parse and normalize under the active configuration, then run these checks before changing either head, identities or reviews. No connector-supplied override is accepted.

| Check | Proposed acceptance rule |
| --- | --- |
| Root profile | A descendants-only publication can continue to omit the configured root row. Full manual CSV and connector feeds omit the missing-manager diagnostic and review only for a configuration-only root. The next successful publication resolves a previous warning for that boundary and preserves historical receipts. Reject a newly missing required root or any missing intermediate manager on automated intake. Completeness and absence-review rules still apply. |
| Top managers | Compare both the canonical root direct reports and distinct normalized `TOP_MGR` values with the latest published full input. Require both sets to match. Exclude the root employee. Any number of approved direct reports can name themselves or the root as their top manager, even without a segment. Normalize both conventions to the direct report's own address. This exception never extends to their descendants. Other employees need a hint matching the resolved segment leader. Reject blank non-root hints and unusable baselines. |
| Size | Count unique employee rows in that input and the candidate, excluding inferred or retained people. For baseline B and candidate N, accept `75 × B ≤ 100 × N ≤ 125 × B`. The proposed inclusive ±25% band allows 76–126 employees for B = 101. Absolute parser limits still apply. |

Each successful full publication becomes the next comparison point. This rolling size check detects abrupt changes and can miss gradual drift. Reuse the existing proposal calculation to check reporting paths before writing versions. Reject unresolved non-root paths or unmapped leaders on automated intake. Return the [contract error](../contracts/organization-feed-v1.md) and commit only rejected receipt evidence and audit for guardrail failures. A rejected replay stays rejected after a reset. A new run evaluates the new baseline. For accepted feeds, publish through the existing transactional proposal, application, review and audit path.

## Organization screen

In the existing [Organization header](../../frontend/src/Organization.tsx), place **Organization data as of {UTC date and time}** beside a text status with an icon. Use **Current** through exactly 48 hours and **Overdue** with warning emphasis beyond 48 hours. Before first publication show **No organization data**. Remove the entire absence qualification suffix in both states. Keep **Upload CSV** visible as a neutral secondary action with existing permission and mapping checks. Follow the [Field Console button roles](../../DESIGN.md).

Return the applied feed’s `received_at` and server UTC in the organization read model. Recompute age at the boundary using elapsed time since that response. Refresh on successful upload, tab focus and every minute while visible so an overnight push appears without reload. Show refresh failure distinctly if current status cannot be verified. A rejected, superseded or duplicate delivery and a mapping edit cannot refresh the clock. A manual publication can. Monitor scheduled success separately so a manual reset cannot conceal a broken job from operators.

When an applied directory exists, show the latest rejected or superseded attempt
as an amber warning beside its freshness timestamp on both organization pages.
Show the attempt's separate UTC receipt time, error and continued use of the
previous data on hover, focus or tap. Keep detailed diagnostics below the
metrics for initial failures and applied feeds with issues.

## Acceptance and rollout

1. Use synthetic contract and disposable PostgreSQL cases for missing definition, definition alone, failed seed, cross-scope seed, mapping changes and reversions, concurrent reset and push, stale ordering, response loss, conflicting replay and rejected replay after reset. Assert unchanged heads, identities, reviews and freshness on rejection. Exercise both census qualification states and denied administrator access.
2. Test counts 75, 76, 126 and 127 against 101. Cover manager substitution at equal count, missing leaders, aliases, root conventions, invalid paths, valid manual bypass and subsequent automated success. Verify historical partial receipts stay readable.
3. Exercise simulated and hosted read models and browser states before, at and after 48 hours, including focus, refresh failure, recovery and keyboard access.
4. Qualify internal TLS, ingress isolation, private image pulls, deployment permissions and CLI/Job parity in staging. Seed staging manually. Demonstrate publication, diagnostic logs, rejection, recovery and missed-run alerts. Run full milestone gates before release. Promote the same digest after approval and seed production independently. To roll back, suspend scheduling, settle active Jobs and restore the prior image digest. Correct published data through manual upload.
